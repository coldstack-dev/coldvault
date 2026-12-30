import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parents[1] / "coldvault.py"


def _load_coldvault():
    spec = importlib.util.spec_from_file_location("coldvault_mcp_framing_mod", KIT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _encode_cl(obj_or_bytes):
    body = obj_or_bytes if isinstance(obj_or_bytes, (bytes, bytearray)) else json.dumps(obj_or_bytes, separators=(",", ":")).encode("utf-8")
    return f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body


def _read_cl_message(stream, timeout=20.0):
    """Read one Content-Length framed JSON message from a binary pipe/stream with timeout."""
    result = {}
    error = {}

    def reader():
        try:
            headers = {}
            while True:
                line = stream.readline(16384)
                if not line:
                    result["eof"] = True
                    return
                if line in (b"\r\n", b"\n"):
                    break
                name, sep, value = line.decode("ascii").partition(":")
                if not sep:
                    raise AssertionError(f"malformed response header: {line!r}")
                headers[name.strip().lower()] = value.strip()
            if "content-length" not in headers:
                raise AssertionError(f"missing Content-Length in response headers: {headers!r}")
            length = int(headers["content-length"])
            chunks = []
            remaining = length
            while remaining > 0:
                chunk = stream.read(remaining)
                if not chunk:
                    raise AssertionError(f"EOF after reading {length - remaining}/{length} bytes")
                chunks.append(chunk)
                remaining -= len(chunk)
            raw = b"".join(chunks)
            result["raw"] = raw
            result["msg"] = json.loads(raw.decode("utf-8"))
        except BaseException as exc:
            error["exc"] = exc

    thread = threading.Thread(target=reader, daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        raise TimeoutError(f"timed out after {timeout}s waiting for Content-Length reply")
    if "exc" in error:
        raise error["exc"]
    if result.get("eof"):
        raise EOFError("unexpected EOF reading Content-Length reply")
    return result["msg"], result["raw"]


def _read_line_message(stream, timeout=20.0):
    """Read one newline-delimited JSON message from a binary pipe/stream with timeout."""
    result = {}
    error = {}

    def reader():
        try:
            line = stream.readline(1024 * 1024 + 64)
            if not line:
                result["eof"] = True
                return
            result["raw"] = line
            result["msg"] = json.loads(line.decode("utf-8"))
        except BaseException as exc:
            error["exc"] = exc

    thread = threading.Thread(target=reader, daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        raise TimeoutError(f"timed out after {timeout}s waiting for line-delimited reply")
    if "exc" in error:
        raise error["exc"]
    if result.get("eof"):
        raise EOFError("unexpected EOF reading line-delimited reply")
    return result["msg"], result["raw"]


def _tree_snapshot(root):
    entries = []
    if not root.exists():
        return entries
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        filenames.sort()
        base = Path(dirpath)
        for name in dirnames:
            path = base / name
            entries.append(("dir", path.relative_to(root).as_posix()))
        for name in filenames:
            path = base / name
            st = path.lstat()
            entries.append(("file", path.relative_to(root).as_posix(), st.st_size, st.st_mtime_ns))
    return entries


class LiveMcpSession:
    """Interactive subprocess coldvault mcp probe with stdin kept OPEN across exchanges."""

    def __init__(self, vault, env, extra_argv=()):
        self.proc = subprocess.Popen(
            [sys.executable, str(KIT), "mcp", "--vault", str(vault), *extra_argv],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )

    def send_raw(self, data):
        self.proc.stdin.write(data)
        self.proc.stdin.flush()

    def send_cl(self, obj):
        self.send_raw(_encode_cl(obj))

    def send_line(self, obj_or_bytes):
        data = obj_or_bytes if isinstance(obj_or_bytes, (bytes, bytearray)) else (json.dumps(obj_or_bytes) + "\n").encode("utf-8")
        self.send_raw(data)

    def recv_cl(self, timeout=20.0):
        return _read_cl_message(self.proc.stdout, timeout=timeout)

    def recv_line(self, timeout=20.0):
        return _read_line_message(self.proc.stdout, timeout=timeout)

    def close(self, timeout=20.0):
        try:
            if self.proc.stdin and not self.proc.stdin.closed:
                self.proc.stdin.close()
        except OSError:
            pass
        rc = self.proc.wait(timeout=timeout)
        stderr = self.proc.stderr.read().decode("utf-8", errors="replace")
        for pipe in (self.proc.stdout, self.proc.stderr):
            try:
                if pipe and not pipe.closed:
                    pipe.close()
            except OSError:
                pass
        return rc, stderr

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if self.proc.poll() is None:
            try:
                if self.proc.stdin and not self.proc.stdin.closed:
                    self.proc.stdin.close()
            except OSError:
                pass
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        for pipe in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            try:
                if pipe and not pipe.closed:
                    pipe.close()
            except OSError:
                pass


class McpFramingInProcessTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cv = _load_coldvault()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.vault = self.base / "vault"
        self.vault.mkdir()
        (self.vault / "Notes.md").write_text("# Notes\nmarigold lavender\n", encoding="utf-8")

    def _serve_bytes(self, raw_in, *, budget=24000):
        out = io.BytesIO()
        vault_fd = os.open(self.vault, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            self.cv._mcp_serve(vault_fd, io.BytesIO(raw_in), out, budget, root=self.vault, state={"mem_db": None})
        finally:
            os.close(vault_fd)
        return out.getvalue()

    def _parse_all_cl(self, raw_out):
        stream = io.BytesIO(raw_out)
        messages = []
        while stream.tell() < len(raw_out):
            msg, _ = _read_cl_message(stream, timeout=5.0)
            messages.append(msg)
        return messages

    def test_parser_parity_grammar_and_max_header_bytes(self):
        cv = self.cv
        self.assertEqual(8192, cv._MCP_MAX_HEADER_BYTES)

        # Horizontal spaces/tabs accepted identically in normal and mid-line modes
        for line, expected in (
            (b"Content-Length: 42\r\n", 42),
            (b"content-length\t:\t0042 \t\n", 42),
            (b"CONTENT-LENGTH:0\r\n", 0),
        ):
            self.assertEqual(expected, cv._mcp_parse_content_length_line(line, allow_mid_line=False))
            self.assertEqual(expected, cv._mcp_parse_content_length_line(b'{"abandoned":true}' + line, allow_mid_line=True))

        # \v and \f rejected identically in BOTH normal and mid-line modes
        for bad in (
            b"Content-Length:\x0b42\r\n",
            b"Content-Length:\x0c42\r\n",
            b"Content-Length: 42\x0b\r\n",
            b"Content-Length: 42\x0c\r\n",
            b"Content-Length\x0b: 42\r\n",
            b"Content-Length\x0c: 42\r\n",
            b"Content-Length: -1\r\n",
            b"Content-Length: +42\r\n",
            b"Content-Length: 42\r\r\n",
        ):
            with self.subTest(bad=bad):
                self.assertIsNone(cv._mcp_parse_content_length_line(bad, allow_mid_line=False))
                self.assertIsNone(cv._mcp_parse_content_length_line(b'{"abandoned":true}' + bad, allow_mid_line=True))

        # Exact 8192 vs 8193 byte boundary parity between normal header parsing and resync
        prefix = b"Content-Length: "
        suffix = b"40\r\n"
        exact_8192 = prefix + b"0" * (8192 - len(prefix) - len(suffix)) + suffix
        over_8193 = prefix + b"0" * (8193 - len(prefix) - len(suffix)) + suffix
        self.assertEqual(8192, len(exact_8192))
        self.assertEqual(8193, len(over_8193))

        self.assertEqual(40, cv._mcp_parse_content_length_line(exact_8192, allow_mid_line=False))
        self.assertIsNone(cv._mcp_parse_content_length_line(over_8193, allow_mid_line=False))

        # In resync mode: 8192-byte header succeeds even after 20000 non-whitespace bytes without newline,
        # while leading-whitespace-padded headers (short or >=8192 spaces) and >8192-byte headers are rejected.
        resync_ok = io.BytesIO(b"x" * 20000 + exact_8192)
        self.assertEqual(40, cv._mcp_resync_header(resync_ok))
        resync_over_spaces = io.BytesIO(b" " * 8192 + b"Content-Length: 40\r\n" + b"Content-Length: 7\r\n")
        self.assertEqual(7, cv._mcp_resync_header(resync_over_spaces))
        resync_leading_spaces = io.BytesIO(b"   Content-Length: 40\r\nContent-Length: 9\r\n")
        self.assertEqual(9, cv._mcp_resync_header(resync_leading_spaces))
        resync_nonws_then_8192_spaces = io.BytesIO(b"x" * 100 + b" " * 8192 + b"Content-Length: 40\r\nContent-Length: 11\r\n")
        self.assertEqual(11, cv._mcp_resync_header(resync_nonws_then_8192_spaces))
        resync_one_space_over = io.BytesIO(b" " + exact_8192 + b"Content-Length: 13\r\n")
        self.assertEqual(13, cv._mcp_resync_header(resync_one_space_over))
        resync_over = io.BytesIO(b"x" * 100 + over_8193 + b"Content-Length: 7\r\n")
        self.assertEqual(7, cv._mcp_resync_header(resync_over))

    def test_resync_handles_split_boundary_and_abandoned_payload_variants(self):
        cv = self.cv
        # Content-Length header split directly across the 8193-byte readline boundary after non-ws abandoned body
        split_stream = io.BytesIO(b"a" * 8185 + b"Content-Length: 39\r\n")
        self.assertEqual(39, cv._mcp_resync_header(split_stream))
        long_stream = io.BytesIO(b"x" * 20000 + b"Content-Length: 41\r\n")
        self.assertEqual(41, cv._mcp_resync_header(long_stream))

        # Abandoned payload containing only letters (total line <= 8192) followed immediately by Content-Length
        letters_stream = io.BytesIO(b"abandoned" + b"Content-Length: 55\r\n")
        self.assertEqual(55, cv._mcp_resync_header(letters_stream))

        # \v and \f lines are skipped during resync until a valid Content-Length arrives
        vt_ff_stream = io.BytesIO(
            b'{"abandoned":true}Content-Length:\x0b40\r\n'
            b'Content-Length:\x0c40\r\n'
            b'{"more":1}Content-Length: 40\r\n'
        )
        self.assertEqual(40, cv._mcp_resync_header(vt_ff_stream))

    def test_framed_reply_cap_and_nonstandard_json_constants(self):
        cv = self.cv
        big_reply = {"jsonrpc": "2.0", "id": "req-1", "result": {"text": "é" * (1024 * 1024)}}
        framed = cv._mcp_frame(big_reply, content_length=True)
        self.assertLessEqual(len(framed), cv._MCP_REPLY_BYTES)
        self.assertTrue(framed.startswith(b"Content-Length: "))
        msg, _ = _read_cl_message(io.BytesIO(framed))
        self.assertEqual({"jsonrpc": "2.0", "id": "req-1", "error": {"code": -32603, "message": "Response too large"}}, msg)

        # Serializer rejects NaN / Infinity / -Infinity with allow_nan=False in both framing modes
        for bad_float in (float("nan"), float("inf"), float("-inf")):
            bad_reply = {"jsonrpc": "2.0", "id": 1, "result": {"v": bad_float}}
            with self.subTest(bad_float=bad_float, content_length=True):
                with self.assertRaises(ValueError):
                    cv._mcp_frame(bad_reply, content_length=True)
            with self.subTest(bad_float=bad_float, content_length=False):
                with self.assertRaises(ValueError):
                    cv._mcp_frame(bad_reply, content_length=False)

        # Reject NaN, Infinity, -Infinity in both framed and line modes -> -32700
        for bad_const in (b"NaN", b"Infinity", b"-Infinity"):
            payload = b'{"jsonrpc":"2.0","id":1,"method":"ping","params":{"v":' + bad_const + b"}}"
            with self.subTest(mode="framed", constant=bad_const):
                out = self._serve_bytes(_encode_cl(payload))
                msgs = self._parse_all_cl(out)
                self.assertEqual(1, len(msgs))
                self.assertEqual(-32700, msgs[0]["error"]["code"])
            with self.subTest(mode="line", constant=bad_const):
                out = self._serve_bytes(payload + b"\n")
                self.assertEqual(-32700, json.loads(out.decode("utf-8"))["error"]["code"])

    def test_duplicate_conflicting_malformed_non_utf8_and_oversized_headers_in_process(self):
        ping = {"jsonrpc": "2.0", "id": 99, "method": "ping"}
        ping_bytes = json.dumps(ping, separators=(",", ":")).encode("utf-8")

        cases = [
            # Duplicate identical Content-Length
            b"Content-Length: 40\r\nContent-Length: 40\r\n\r\n" + ping_bytes,
            # Conflicting Content-Length
            b"Content-Length: 40\r\nContent-Length: 41\r\n\r\n" + ping_bytes,
            # Vertical tab in Content-Length
            b"Content-Length:\x0b40\r\n\r\n" + ping_bytes,
            # Form feed in Content-Length
            b"Content-Length:\x0c40\r\n\r\n" + ping_bytes,
            # Malformed second header (no colon)
            b"Content-Length: 40\r\nNotAHeader\r\n\r\n" + ping_bytes,
            # Missing Content-Length header
            b"Content-Type: application/vscode-jsonrpc; charset=utf-8\r\n\r\n",
            # Header line > 8192 bytes (8193 bytes)
            b"Content-Length: " + b"0" * (8193 - len(b"Content-Length: \r\n")) + b"\r\n\r\n",
            # Oversized X-Header > 8192 bytes before valid Content-Length (must NOT execute body!)
            b"X-Pad: " + b"a" * 8200 + b"\r\n" + _encode_cl(ping),
            # Non-ASCII / invalid-UTF-8 byte in header before valid Content-Length (must NOT execute body!)
            b"X-Header: \xff\r\n" + _encode_cl(ping),
            # Control bytes in header value (must NOT execute body!)
            b"X-Header: bad\x07val\r\n" + _encode_cl(ping),
            b"X-Header: bad\x7fval\r\n" + _encode_cl(ping),
        ]
        for idx, bad_frame in enumerate(cases):
            with self.subTest(case=idx):
                followup = {"jsonrpc": "2.0", "id": 200 + idx, "method": "ping"}
                out = self._serve_bytes(bad_frame + _encode_cl(followup))
                msgs = self._parse_all_cl(out)
                self.assertEqual(2, len(msgs), msgs)
                self.assertEqual(-32600, msgs[0]["error"]["code"])
                self.assertEqual({"jsonrpc": "2.0", "id": 200 + idx, "result": {}}, msgs[1])

        # Non-UTF-8 payload, empty Content-Length: 0, invalid JSON -> -32700, stream stays aligned
        bad_payloads = [
            b"Content-Length: 2\r\n\r\n\xff\xfe",
            b"Content-Length: 0\r\n\r\n",
            b"Content-Length: 5\r\n\r\n{bad}",
        ]
        stream_in = b"".join(bad_payloads) + _encode_cl(ping)
        msgs = self._parse_all_cl(self._serve_bytes(stream_in))
        self.assertEqual(4, len(msgs))
        for err_msg in msgs[:3]:
            self.assertEqual(-32700, err_msg["error"]["code"])
        self.assertEqual({"jsonrpc": "2.0", "id": 99, "result": {}}, msgs[3])


class LiveMcpFramingAndDoctorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.vault = self.base / "vault"
        self.source_notes = self.base / "source-notes"
        self.source_notes.mkdir()
        (self.source_notes / "Orchard.md").write_text("# Orchard\nApricot and rosemary harvest.\n", encoding="utf-8")
        self.env = {
            **os.environ,
            "HOME": str(self.base),
            "XDG_CACHE_HOME": str(self.base / "cache"),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        self.env.pop("GITHUB_TOKEN", None)
        built = self._run_kit("sync", "--vault", str(self.vault), "--notes", str(self.source_notes), "--json")
        self.assertEqual(0, built.returncode, built.stdout + built.stderr)
        self.receipt = json.loads(built.stdout)

    def _run_kit(self, *argv, env=None):
        return subprocess.run(
            [sys.executable, str(KIT), *argv],
            env=env or self.env,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def test_live_open_stdin_content_length_for_all_core_methods_and_tools(self):
        with LiveMcpSession(self.vault, self.env) as session:
            # 1. initialize (with Content-Type + Content-Length)
            init_body = json.dumps({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-06-18"},
            }).encode("utf-8")
            session.send_raw(
                b"Content-Type: application/vscode-jsonrpc; charset=utf-8\r\n"
                + f"Content-Length: {len(init_body)}\r\n\r\n".encode("ascii")
                + init_body
            )
            init_reply, _ = session.recv_cl()
            self.assertEqual(1, init_reply["id"])
            self.assertEqual("2025-06-18", init_reply["result"]["protocolVersion"])

            # Notification produces no reply; send tools/list immediately while stdin stays open
            session.send_cl({"jsonrpc": "2.0", "method": "notifications/initialized"})
            session.send_cl({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
            listed, _ = session.recv_cl()
            self.assertEqual(2, listed["id"])
            tools = {t["name"]: t for t in listed["result"]["tools"]}
            self.assertEqual({"search_vault", "fetch_session", "read_note", "vault_stats", "list_notes", "vault_doctor", "vault_verify", "vault_links"}, set(tools))
            self.assertTrue(tools["vault_doctor"]["annotations"]["readOnlyHint"])
            self.assertFalse(tools["vault_doctor"]["annotations"]["destructiveHint"])

            # 2. vault_doctor
            session.send_cl({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "vault_doctor", "arguments": {}}})
            doc_reply, _ = session.recv_cl()
            self.assertEqual(3, doc_reply["id"])
            self.assertFalse(doc_reply["result"]["isError"])
            doc_payload = json.loads(doc_reply["result"]["content"][0]["text"])
            self.assertEqual(1, doc_payload["schema_version"])
            self.assertTrue(doc_payload["ok"])
            self.assertEqual([{"source": "notes", "freshness": "fresh", "duplicates": 0}], doc_payload["sources"])
            self.assertEqual({"expected_hours": None, "state": "not_configured"}, doc_payload["schedule"])
            self.assertEqual([], doc_payload["issues"])

            # 3. vault_stats
            session.send_cl({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "vault_stats", "arguments": {}}})
            stats_reply, _ = session.recv_cl()
            self.assertFalse(stats_reply["result"]["isError"])
            stats_payload = json.loads(stats_reply["result"]["content"][0]["text"])
            self.assertGreaterEqual(stats_payload["total_notes"], 1)

            # 4. list_notes
            session.send_cl({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "list_notes", "arguments": {"limit": 50}}})
            list_reply, _ = session.recv_cl()
            self.assertFalse(list_reply["result"]["isError"])
            list_payload = json.loads(list_reply["result"]["content"][0]["text"])
            self.assertTrue(any(n["path"].endswith("Orchard.md") for n in list_payload["notes"]), list_payload)

            # 5. search_vault
            session.send_cl({"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "search_vault", "arguments": {"query": "rosemary"}}})
            search_reply, _ = session.recv_cl()
            self.assertFalse(search_reply["result"]["isError"])
            search_payload = json.loads(search_reply["result"]["content"][0]["text"])
            self.assertEqual(1, len(search_payload["hits"]))
            self.assertTrue(search_payload["hits"][0]["path"].endswith("Orchard.md"))

            rc, stderr = session.close()
        self.assertEqual(0, rc, stderr)
        self.assertEqual("", stderr)

    def test_live_open_stdin_truncated_oversized_frame_never_hangs_and_recovers(self):
        oversized_len = 1024 * 1024 + 1
        with LiveMcpSession(self.vault, self.env) as session:
            # Send declared oversized Content-Length followed by only 18 bytes while stdin stays OPEN
            session.send_raw(f"Content-Length: {oversized_len}\r\n\r\n".encode("ascii") + b'{"abandoned":true}')

            # Server must emit framed -32600 immediately WITHOUT waiting for 1 MiB or EOF
            err_reply, _ = session.recv_cl(timeout=20.0)
            self.assertEqual(-32600, err_reply["error"]["code"])
            self.assertEqual("Request too large", err_reply["error"]["message"])

            # Immediately send a valid framed request (mid-line after {"abandoned":true} with NO newline!)
            session.send_cl({"jsonrpc": "2.0", "id": 10, "method": "ping"})
            ping_reply, _ = session.recv_cl(timeout=20.0)
            self.assertEqual({"jsonrpc": "2.0", "id": 10, "result": {}}, ping_reply)

            # Second truncated oversized frame with non-JSON junk + fake \v/\f headers + >8192 header before real frame
            session.send_raw(f"Content-Length: {oversized_len + 500}\r\n\r\n".encode("ascii") + b"junk-no-newline")
            err_reply_2, _ = session.recv_cl(timeout=20.0)
            self.assertEqual(-32600, err_reply_2["error"]["code"])
            self.assertEqual("Request too large", err_reply_2["error"]["message"])

            # Inject non-matching \v, \f, and 8193-byte Content-Length lines before the real valid frame
            over_8193 = b"Content-Length: " + b"0" * (8193 - len(b"Content-Length: \r\n")) + b"\r\n"
            session.send_raw(
                b"Content-Length:\x0b40\r\n"
                b"Content-Length:\x0c40\r\n"
                + over_8193
                + _encode_cl({"jsonrpc": "2.0", "id": 11, "method": "tools/call", "params": {"name": "vault_doctor", "arguments": {}}})
            )
            doc_reply, _ = session.recv_cl(timeout=20.0)
            self.assertEqual(11, doc_reply["id"])
            self.assertFalse(doc_reply["result"]["isError"])
            self.assertTrue(json.loads(doc_reply["result"]["content"][0]["text"])["ok"])

            rc, stderr = session.close()
        self.assertEqual(0, rc, stderr)
        self.assertEqual("", stderr)

    def test_live_open_stdin_mixed_framing_and_error_recovery(self):
        with LiveMcpSession(self.vault, self.env) as session:
            # 1. Framed request -> framed reply
            session.send_cl({"jsonrpc": "2.0", "id": 1, "method": "ping"})
            r1, _ = session.recv_cl()
            self.assertEqual({"jsonrpc": "2.0", "id": 1, "result": {}}, r1)

            # 2. Line-delimited request -> line-delimited reply
            session.send_line({"jsonrpc": "2.0", "id": 2, "method": "ping"})
            r2, raw2 = session.recv_line()
            self.assertTrue(raw2.endswith(b"\n"))
            self.assertFalse(raw2.startswith(b"Content-Length:"))
            self.assertEqual({"jsonrpc": "2.0", "id": 2, "result": {}}, r2)

            # 3. Framed NaN -> framed -32700
            session.send_raw(_encode_cl(b'{"jsonrpc":"2.0","id":3,"method":"ping","params":{"x":NaN}}'))
            r3, _ = session.recv_cl()
            self.assertEqual(-32700, r3["error"]["code"])

            # 4. Line-delimited Infinity -> line-delimited -32700
            session.send_line(b'{"jsonrpc":"2.0","id":4,"method":"ping","params":{"x":Infinity}}\n')
            r4, _ = session.recv_line()
            self.assertEqual(-32700, r4["error"]["code"])

            # 5. Duplicate Content-Length -> framed -32600, then framed recovery
            session.send_raw(b"Content-Length: 10\r\nContent-Length: 10\r\n\r\n0123456789")
            r5, _ = session.recv_cl()
            self.assertEqual(-32600, r5["error"]["code"])

            session.send_cl({"jsonrpc": "2.0", "id": 6, "method": "ping"})
            r6, _ = session.recv_cl()
            self.assertEqual({"jsonrpc": "2.0", "id": 6, "result": {}}, r6)

            # 6. Header line > 8192 bytes -> framed -32600, then framed recovery
            session.send_raw(b"Content-Length: " + b"0" * 8190 + b"\r\n\r\n")
            r7, _ = session.recv_cl()
            self.assertEqual(-32600, r7["error"]["code"])

            session.send_cl({"jsonrpc": "2.0", "id": 8, "method": "ping"})
            r8, _ = session.recv_cl()
            self.assertEqual({"jsonrpc": "2.0", "id": 8, "result": {}}, r8)

            rc, stderr = session.close()
        self.assertEqual(0, rc, stderr)
        self.assertEqual("", stderr)

    def test_live_closed_stdout_pipe_with_content_length_exits_zero(self):
        (self.vault / "big.md").write_text("# Big\n" + ("marigold lavender " * 1500) + "\n", encoding="utf-8")
        proc = subprocess.Popen(
            [sys.executable, str(KIT), "mcp", "--vault", str(self.vault)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=self.env,
        )
        try:
            proc.stdout.close()
            batch = b"".join(
                _encode_cl({
                    "jsonrpc": "2.0",
                    "id": i,
                    "method": "tools/call",
                    "params": {"name": "fetch_session", "arguments": {"path_or_id": "big.md", "max_chars": 20000}},
                })
                for i in range(1, 30)
            )
            try:
                proc.stdin.write(batch)
                proc.stdin.flush()
            except BrokenPipeError:
                pass
            finally:
                proc.stdin.close()
            rc = proc.wait(timeout=20)
            stderr = proc.stderr.read().decode("utf-8", errors="replace")
        finally:
            proc.stderr.close()
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
        self.assertEqual(0, rc, f"expected 0 on closed stdout pipe, got {rc}; stderr={stderr!r}")
        self.assertEqual("", stderr)

    def _call_doctor(self, vault=None, arguments=None, extra_argv=(), env=None):
        params = {"name": "vault_doctor"}
        if arguments is not None:
            params["arguments"] = arguments
        with LiveMcpSession(vault or self.vault, env or self.env, extra_argv=extra_argv) as session:
            session.send_cl({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params})
            reply, _ = session.recv_cl()
            session.send_cl({"jsonrpc": "2.0", "id": 2, "method": "ping"})
            ping, _ = session.recv_cl()
            self.assertEqual({"jsonrpc": "2.0", "id": 2, "result": {}}, ping)
            rc, stderr = session.close()
        self.assertEqual(0, rc, stderr)
        self.assertEqual("", stderr)
        return reply

    def test_vault_doctor_healthy_duplicates_stale_and_cli_parity(self):
        # 1. Healthy vault matches CLI doctor --json on sources & schedule
        cli_doc = json.loads(self._run_kit("doctor", "--vault", str(self.vault), "--json").stdout)
        reply = self._call_doctor(arguments={})
        self.assertFalse(reply["result"]["isError"])
        doc = json.loads(reply["result"]["content"][0]["text"])
        self.assertEqual(1, doc["schema_version"])
        self.assertTrue(doc["ok"])
        self.assertEqual(cli_doc["sources"], doc["sources"])
        self.assertEqual(cli_doc["schedule"], doc["schedule"])
        self.assertEqual([], doc["issues"])
        self.assertNotIn(str(self.base), json.dumps(doc))

        # 2. Duplicate imported note
        original, = self.vault.rglob("Orchard.md")
        original.with_name("Orchard copy.md").write_bytes(original.read_bytes())
        reply_dup = self._call_doctor(arguments={})
        self.assertFalse(reply_dup["result"]["isError"])
        doc_dup = json.loads(reply_dup["result"]["content"][0]["text"])
        self.assertFalse(doc_dup["ok"])
        self.assertEqual([{"source": "notes", "freshness": "fresh", "duplicates": 1}], doc_dup["sources"])
        self.assertTrue(any("duplicate" in issue for issue in doc_dup["issues"]))
        self.assertNotIn(str(self.base), json.dumps(doc_dup))

        # 3. Stale vault
        old = "2000-01-01T00:00:00Z"
        stale_receipt = {**self.receipt, "started": old, "finished": old, "last_success": old}
        dot = self.vault / ".coldvault"
        for name in ("last-run.json", "runs.jsonl"):
            (dot / name).write_text(json.dumps(stale_receipt) + "\n", encoding="utf-8")
        reply_stale = self._call_doctor(arguments={})
        self.assertFalse(reply_stale["result"]["isError"])
        doc_stale = json.loads(reply_stale["result"]["content"][0]["text"])
        self.assertFalse(doc_stale["ok"])
        self.assertEqual([{"source": "notes", "freshness": "stale", "duplicates": 1}], doc_stale["sources"])
        self.assertTrue(any("stale" in issue for issue in doc_stale["issues"]))
        self.assertNotIn(str(self.base), json.dumps(doc_stale))

    def test_vault_doctor_corrupt_and_mismatched_receipt_history_and_config(self):
        dot = self.vault / ".coldvault"

        # 1. Mismatched runs.jsonl
        (dot / "runs.jsonl").write_text(json.dumps({**self.receipt, "ok": False}) + "\n", encoding="utf-8")
        reply_mismatch = self._call_doctor(arguments={})
        self.assertFalse(reply_mismatch["result"]["isError"])
        doc_mismatch = json.loads(reply_mismatch["result"]["content"][0]["text"])
        self.assertFalse(doc_mismatch["ok"])
        self.assertTrue(any("runs.jsonl" in issue for issue in doc_mismatch["issues"]))
        self.assertNotIn(str(self.base), json.dumps(doc_mismatch))

        # 2. Missing runs.jsonl
        (dot / "runs.jsonl").unlink()
        reply_missing_hist = self._call_doctor(arguments={})
        self.assertFalse(reply_missing_hist["result"]["isError"])
        doc_missing = json.loads(reply_missing_hist["result"]["content"][0]["text"])
        self.assertFalse(doc_missing["ok"])
        self.assertTrue(any("runs.jsonl" in issue for issue in doc_missing["issues"]))

        # 3. Corrupt last-run.json
        (dot / "last-run.json").write_text("{}", encoding="utf-8")
        reply_corrupt = self._call_doctor(arguments={})
        self.assertFalse(reply_corrupt["result"]["isError"])
        doc_corrupt = json.loads(reply_corrupt["result"]["content"][0]["text"])
        self.assertFalse(doc_corrupt["ok"])
        self.assertTrue(any("last-run.json" in issue for issue in doc_corrupt["issues"]))
        self.assertNotIn(str(self.base), json.dumps(doc_corrupt))

        # 4. Corrupt config.json
        (dot / "config.json").write_text("{not-json", encoding="utf-8")
        reply_bad_cfg = self._call_doctor(arguments={})
        self.assertFalse(reply_bad_cfg["result"]["isError"])
        doc_bad_cfg = json.loads(reply_bad_cfg["result"]["content"][0]["text"])
        self.assertFalse(doc_bad_cfg["ok"])
        self.assertTrue(any("config.json" in issue for issue in doc_bad_cfg["issues"]))
        self.assertNotIn(str(self.base), json.dumps(doc_bad_cfg))

    def test_vault_doctor_refuses_symlinks_and_fifos_cleanly_without_host_paths(self):
        outside = self.base / "outside"
        outside.mkdir()
        (outside / "secret.json").write_text("{}", encoding="utf-8")

        # 1. Symlinked .coldvault directory
        v1 = self.base / "v-sym-dot"
        v1.mkdir()
        (v1 / ".coldvault").symlink_to(outside, target_is_directory=True)
        r1 = self._call_doctor(vault=v1, arguments={})
        self.assertTrue(r1["result"]["isError"])
        p1 = json.loads(r1["result"]["content"][0]["text"])
        self.assertIn(".coldvault", p1["error"])
        self.assertNotIn(str(self.base), json.dumps(p1))

        # 2. Symlinked last-run.json
        v2 = self.base / "v-sym-receipt"
        (v2 / ".coldvault").mkdir(parents=True)
        (v2 / ".coldvault" / "last-run.json").symlink_to(outside / "secret.json")
        r2 = self._call_doctor(vault=v2, arguments={})
        self.assertTrue(r2["result"]["isError"])
        self.assertNotIn(str(self.base), r2["result"]["content"][0]["text"])

        # 3. Symlinked runs.jsonl
        v3 = self.base / "v-sym-history"
        (v3 / ".coldvault").mkdir(parents=True)
        (v3 / ".coldvault" / "runs.jsonl").symlink_to(outside / "secret.json")
        r3 = self._call_doctor(vault=v3, arguments={})
        self.assertTrue(r3["result"]["isError"])
        self.assertNotIn(str(self.base), r3["result"]["content"][0]["text"])

        # 4. FIFO at last-run.json and runs.jsonl (must refuse cleanly without blocking!)
        v4 = self.base / "v-fifo-receipt"
        (v4 / ".coldvault").mkdir(parents=True)
        os.mkfifo(v4 / ".coldvault" / "last-run.json")
        r4 = self._call_doctor(vault=v4, arguments={})
        self.assertTrue(r4["result"]["isError"])
        self.assertIn("plain file", json.loads(r4["result"]["content"][0]["text"])["error"])
        self.assertNotIn(str(self.base), r4["result"]["content"][0]["text"])

        v5 = self.base / "v-fifo-history"
        (v5 / ".coldvault").mkdir(parents=True)
        os.mkfifo(v5 / ".coldvault" / "runs.jsonl")
        r5 = self._call_doctor(vault=v5, arguments={})
        self.assertTrue(r5["result"]["isError"])
        self.assertIn("plain file", json.loads(r5["result"]["content"][0]["text"])["error"])
        self.assertNotIn(str(self.base), r5["result"]["content"][0]["text"])

        # 5. Non-directory regular file named .coldvault
        v6 = self.base / "v-file-dot"
        v6.mkdir()
        (v6 / ".coldvault").write_text("not a dir", encoding="utf-8")
        r6 = self._call_doctor(vault=v6, arguments={})
        self.assertTrue(r6["result"]["isError"])
        self.assertNotIn(str(self.base), r6["result"]["content"][0]["text"])

    def test_vault_doctor_invalid_arguments_return_jsonrpc_minus_32602(self):
        bad_args_cases = [
            None,
            {"unknown": 1},
            {"vault": str(self.vault)},
            [],
            "bad",
            123,
            True,
            False,
        ]
        with LiveMcpSession(self.vault, self.env) as session:
            for idx, bad_args in enumerate(bad_args_cases, 1):
                session.send_cl({
                    "jsonrpc": "2.0",
                    "id": idx,
                    "method": "tools/call",
                    "params": {"name": "vault_doctor", "arguments": bad_args},
                })
                reply, _ = session.recv_cl()
                with self.subTest(bad_args=bad_args):
                    self.assertEqual(idx, reply["id"])
                    self.assertIn("error", reply)
                    self.assertEqual(-32602, reply["error"]["code"])
            # Explicit null arguments also rejected with -32602 for other tools
            session.send_cl({
                "jsonrpc": "2.0",
                "id": 98,
                "method": "tools/call",
                "params": {"name": "vault_stats", "arguments": None},
            })
            stats_null_reply, _ = session.recv_cl()
            self.assertEqual(98, stats_null_reply["id"])
            self.assertEqual(-32602, stats_null_reply["error"]["code"])
            # Valid call with omitted arguments still succeeds right after
            session.send_cl({"jsonrpc": "2.0", "id": 99, "method": "tools/call", "params": {"name": "vault_doctor"}})
            ok_reply, _ = session.recv_cl()
            self.assertFalse(ok_reply["result"]["isError"])
            self.assertTrue(json.loads(ok_reply["result"]["content"][0]["text"])["ok"])
            rc, stderr = session.close()
        self.assertEqual(0, rc, stderr)
        self.assertEqual("", stderr)

    def test_live_open_stdin_missing_header_separator_space_padding_and_invalid_header_bytes(self):
        # 1. Missing header separator with open stdin must NEVER stall
        for idx, malformed in enumerate((
            b"Content-Length: 2\r\n{}",
            b"Content-Length: 3\r\n {}",
            b"Content-Length: 3\r\n {}\n",
            b"Content-Length: 2\r\n\r{}",
        ), 1):
            with self.subTest(malformed=malformed):
                with LiveMcpSession(self.vault, self.env) as session:
                    session.send_raw(malformed)
                    err, _ = session.recv_cl(timeout=20.0)
                    self.assertEqual(-32600, err["error"]["code"])
                    session.send_cl({"jsonrpc": "2.0", "id": 100 + idx, "method": "ping"})
                    ok, _ = session.recv_cl(timeout=20.0)
                    self.assertEqual({"jsonrpc": "2.0", "id": 100 + idx, "result": {}}, ok)
                    rc, stderr = session.close()
                self.assertEqual(0, rc, stderr)
                self.assertEqual("", stderr)

        # 2. Padded Content-Length (1 MiB spaces, 8192 spaces, AND short spaces) rejected on BOTH fresh server
        #    and recovery mode WITHOUT executing the rejected frame's body (even when followed by newline)
        for pad, bad_id, next_id in ((b" " * (1024 * 1024), 2, 3), (b" " * 8192, 4, 5), (b"   ", 6, 7)):
            with self.subTest(fresh_pad_len=len(pad)):
                with LiveMcpSession(self.vault, self.env) as fresh_session:
                    fresh_session.send_raw(
                        pad
                        + _encode_cl({"jsonrpc": "2.0", "id": bad_id, "method": "ping"})
                        + b"\n"
                        + _encode_cl({"jsonrpc": "2.0", "id": next_id, "method": "ping"})
                    )
                    fresh_err, _ = fresh_session.recv_cl(timeout=20.0)
                    self.assertEqual(-32600, fresh_err["error"]["code"])
                    fresh_next, _ = fresh_session.recv_cl(timeout=20.0)
                    self.assertEqual({"jsonrpc": "2.0", "id": next_id, "result": {}}, fresh_next)
                    rc, stderr = fresh_session.close()
                self.assertEqual(0, rc, stderr)
                self.assertEqual("", stderr)

        # 2a. True non-header oversized JSON line (> 1 MiB) stays in line mode and next line-mode ping succeeds
        with LiveMcpSession(self.vault, self.env) as line_session:
            line_session.send_raw(b"{" + b"a" * (1024 * 1024) + b"}\n")
            ov_line_err, _ = line_session.recv_line(timeout=20.0)
            self.assertEqual(-32600, ov_line_err["error"]["code"])
            self.assertEqual("Request too large", ov_line_err["error"]["message"])
            line_session.send_line({"jsonrpc": "2.0", "id": 700, "method": "ping"})
            ok_line, _ = line_session.recv_line(timeout=20.0)
            self.assertEqual({"jsonrpc": "2.0", "id": 700, "result": {}}, ok_line)
            rc, stderr = line_session.close()
        self.assertEqual(0, rc, stderr)
        self.assertEqual("", stderr)

        padded_ping = b" " * 8192 + _encode_cl({"jsonrpc": "2.0", "id": 500, "method": "ping"})
        with LiveMcpSession(self.vault, self.env) as resync_session:
            resync_session.send_raw(f"Content-Length: {1024 * 1024 + 1}\r\n\r\n".encode("ascii") + b'{"abandoned":true}\n')
            oversized_err, _ = resync_session.recv_cl(timeout=20.0)
            self.assertEqual(-32600, oversized_err["error"]["code"])
            # Send 8192-space-padded ping (must NOT execute!), then a short-space-padded ping (must NOT execute!),
            # then a legitimate framed ping (id 502) which MUST be the very next reply.
            resync_session.send_raw(
                padded_ping
                + b"\n"
                + b"   " + _encode_cl({"jsonrpc": "2.0", "id": 501, "method": "ping"})
                + b"\n"
                + _encode_cl({"jsonrpc": "2.0", "id": 502, "method": "ping"})
            )
            recovered, _ = resync_session.recv_cl(timeout=20.0)
            self.assertEqual({"jsonrpc": "2.0", "id": 502, "result": {}}, recovered)

            # 2b. Recovery after long abandoned bodies without newline (x * 8185 and x * 20000) with stdin open
            for junk_len, req_id in ((8185, 250), (20000, 251)):
                resync_session.send_raw(f"Content-Length: {1024 * 1024 + 1}\r\n\r\n".encode("ascii"))
                ov_err, _ = resync_session.recv_cl(timeout=20.0)
                self.assertEqual(-32600, ov_err["error"]["code"])
                self.assertEqual("Request too large", ov_err["error"]["message"])
                resync_session.send_raw(
                    b"x" * junk_len + _encode_cl({"jsonrpc": "2.0", "id": req_id, "method": "ping"})
                )
                ok_reply, _ = resync_session.recv_cl(timeout=20.0)
                self.assertEqual({"jsonrpc": "2.0", "id": req_id, "result": {}}, ok_reply)

            rc, stderr = resync_session.close()
        self.assertEqual(0, rc, stderr)
        self.assertEqual("", stderr)

        # 3. Non-ASCII / invalid-UTF-8 header byte (X-Header: \xff\r\n) prepended to valid ping must NOT execute ping
        with LiveMcpSession(self.vault, self.env) as session:
            session.send_raw(b"X-Header: \xff\r\n" + _encode_cl({"jsonrpc": "2.0", "id": 600, "method": "ping"}))
            bad_hdr_err, _ = session.recv_cl(timeout=20.0)
            self.assertEqual(-32600, bad_hdr_err["error"]["code"])
            session.send_cl({"jsonrpc": "2.0", "id": 601, "method": "ping"})
            next_ok, _ = session.recv_cl(timeout=20.0)
            self.assertEqual({"jsonrpc": "2.0", "id": 601, "result": {}}, next_ok)
            rc, stderr = session.close()
        self.assertEqual(0, rc, stderr)
        self.assertEqual("", stderr)

    def test_mcp_cli_rejects_max_output_chars_below_512(self):
        for bad_val in ("100", "0", "-1", "511"):
            with self.subTest(max_output_chars=bad_val):
                res = self._run_kit("mcp", "--vault", str(self.vault), "--max-output-chars", bad_val)
                self.assertEqual(2, res.returncode, res.stdout + res.stderr)
                self.assertIn("--max-output-chars must be at least 512", res.stderr)
        help_res = self._run_kit("mcp", "--help")
        self.assertEqual(0, help_res.returncode)
        self.assertIn("minimum 512", help_res.stdout)

    def test_vault_doctor_respects_budget_and_performs_zero_disk_writes(self):
        fresh_home = self.base / "fresh-home"
        fresh_home.mkdir()
        fresh_env = {"HOME": str(fresh_home), "PATH": os.environ.get("PATH", ""), "PYTHONDONTWRITEBYTECODE": "1"}
        before_vault = _tree_snapshot(self.vault)

        reply = self._call_doctor(arguments={}, extra_argv=("--max-output-chars", "512"), env=fresh_env)
        self.assertFalse(reply["result"]["isError"])
        raw_text = reply["result"]["content"][0]["text"]
        self.assertLessEqual(len(raw_text), 512)
        payload = json.loads(raw_text)
        self.assertTrue(payload["ok"])
        self.assertNotIn(str(self.base), raw_text)

        # Verify zero writes in both vault and fresh HOME
        self.assertEqual([], _tree_snapshot(fresh_home))
        self.assertEqual(before_vault, _tree_snapshot(self.vault))

    def test_vault_doctor_unsynced_schedule_attempt_and_budget_trimming(self):
        # 1. Unsynced vault with no .coldvault folder
        empty_vault = self.base / "empty-vault"
        empty_vault.mkdir()
        r_empty = self._call_doctor(vault=empty_vault, arguments={})
        self.assertFalse(r_empty["result"]["isError"])
        p_empty = json.loads(r_empty["result"]["content"][0]["text"])
        self.assertFalse(p_empty["ok"])
        self.assertEqual([], p_empty["sources"])
        self.assertEqual({"expected_hours": None, "state": "not_configured"}, p_empty["schedule"])
        self.assertTrue(any("no sync run" in issue for issue in p_empty["issues"]))
        self.assertNotIn(str(self.base), json.dumps(p_empty))

        # 2. Configured schedule (no crontab on PATH -> unknown) + unfinished sync attempt -> zero host paths leaked
        cv = _load_coldvault()
        (self.vault / ".coldvault" / "config.json").write_text(json.dumps({
            "version": 1, "username": "", "transcripts": [], "notes": [], "notion_exports": [], "schedule_hours": 2,
        }), encoding="utf-8")
        attempt_home = self.base / "attempt-home"
        attempt_home.mkdir()
        attempt_env = {"HOME": str(attempt_home), "PATH": "", "PYTHONDONTWRITEBYTECODE": "1"}
        old_home = os.environ.get("HOME")
        try:
            os.environ["HOME"] = str(attempt_home)
            attempt_file = cv._attempt_path(self.vault.resolve())
        finally:
            if old_home is not None:
                os.environ["HOME"] = old_home
            else:
                os.environ.pop("HOME", None)
        attempt_file.parent.mkdir(parents=True, exist_ok=True)
        attempt_file.write_bytes(b"1")

        r_sched = self._call_doctor(arguments={}, env=attempt_env)
        self.assertFalse(r_sched["result"]["isError"])
        raw_sched = r_sched["result"]["content"][0]["text"]
        p_sched = json.loads(raw_sched)
        self.assertFalse(p_sched["ok"])
        self.assertEqual(2, p_sched["schedule"]["expected_hours"])
        self.assertIn(p_sched["schedule"]["state"], ("missing", "unknown"))
        self.assertTrue(any("sync attempt" in issue for issue in p_sched["issues"]))
        self.assertTrue(any("schedule is" in issue for issue in p_sched["issues"]))
        self.assertNotIn(str(self.base), raw_sched)
        self.assertNotIn(str(attempt_home), raw_sched)

        # 3. Budget trimming when payload exceeds budget (in-process with tight budget=200)
        old = "2000-01-01T00:00:00Z"
        many_sources = {name: {"state": "ok", "count": 1} for name, _ in cv.SOURCES}
        stale_all = {
            "version": 1, "started": old, "finished": old, "ok": True,
            "last_success": old, "sources": many_sources,
        }
        (self.vault / ".coldvault" / "last-run.json").write_text(json.dumps(stale_all) + "\n", encoding="utf-8")
        (self.vault / ".coldvault" / "runs.jsonl").write_text("corrupt\n", encoding="utf-8")
        vfd = os.open(self.vault, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            trimmed = cv._mcp_doctor(vfd, {}, 200, root=self.vault)
        finally:
            os.close(vfd)
        encoded = json.dumps(trimmed, ensure_ascii=False)
        self.assertLessEqual(len(encoded), 200)
        self.assertTrue(trimmed.get("truncated"))
        self.assertFalse(trimmed["ok"])


if __name__ == "__main__":
    unittest.main()
