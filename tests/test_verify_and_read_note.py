import hashlib
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parents[1] / "coldvault.py"
SECRET = "ghp_" + "c" * 36


def _load_coldvault():
    spec = importlib.util.spec_from_file_location("coldvault_verify_read_mod", KIT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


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


def _encode_cl(obj):
    body = json.dumps(obj, separators=(",", ":")).encode("utf-8")
    return f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body


class VerifyAndReadNoteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.vault = self.base / "vault"
        self.transcripts = self.base / "transcripts" / "garden"
        self.transcripts.mkdir(parents=True)
        records = [
            {
                "type": "user",
                "sessionId": "verify-session-1",
                "timestamp": "2026-02-10T09:00:00Z",
                "message": {"role": "user", "content": "How should we prune the lavender bushes?"},
            },
            {
                "type": "assistant",
                "sessionId": "verify-session-1",
                "timestamp": "2026-02-10T09:00:05Z",
                "message": {"role": "assistant", "content": "Prune lavender lightly after bloom."},
            },
        ]
        self.transcript_file = self.transcripts / "s1.jsonl"
        self.transcript_file.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
        self.env = {
            **os.environ,
            "HOME": str(self.base),
            "XDG_CACHE_HOME": str(self.base / "cache"),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        self.env.pop("GITHUB_TOKEN", None)
        built = self.run_kit(
            "sync", "--vault", str(self.vault), "--transcripts", str(self.base / "transcripts"), "--json"
        )
        self.assertEqual(0, built.returncode, built.stdout + built.stderr)

    def run_kit(self, *argv, stdin="", env=None, timeout=30):
        return subprocess.run(
            [sys.executable, str(KIT), *argv],
            input=stdin,
            env=env or self.env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    def serve_lines(self, *messages, vault=None, argv=(), env=None):
        stdin = "".join(json.dumps(m) + "\n" for m in messages)
        res = self.run_kit("mcp", "--vault", str(vault or self.vault), *argv, stdin=stdin, env=env)
        self.assertEqual(0, res.returncode, res.stderr)
        return [json.loads(line) for line in res.stdout.splitlines()]

    def call_mcp(self, name, arguments=None, *, vault=None, argv=(), env=None):
        params = {"name": name}
        if arguments is not None:
            params["arguments"] = arguments
        reply, = self.serve_lines(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params},
            vault=vault,
            argv=argv,
            env=env,
        )
        return reply

    def _build_search_index(self):
        res = self.run_kit("search", "lavender", "--vault", str(self.vault), "--json")
        self.assertEqual(0, res.returncode, res.stdout + res.stderr)
        self.assertTrue((self.vault / ".coldvault" / "search.sqlite").is_file())

    # --- CLI coldvault verify ---

    def test_verify_healthy_vault_zero_writes_shallow_and_deep(self):
        fresh_home = self.base / "fresh-home"
        fresh_home.mkdir()
        fresh_env = {"HOME": str(fresh_home), "PATH": os.environ.get("PATH", ""), "PYTHONDONTWRITEBYTECODE": "1"}

        # 1. Healthy vault before search index exists (via --output alias and --vault)
        before_vault = _tree_snapshot(self.vault)
        res_out = self.run_kit("verify", "--output", str(self.vault), "--json", env=fresh_env)
        self.assertEqual(0, res_out.returncode, res_out.stdout + res_out.stderr)
        payload = json.loads(res_out.stdout)
        self.assertEqual(1, payload["schema_version"])
        self.assertEqual("ok", payload["status"])
        self.assertFalse(payload["deep"])
        self.assertGreaterEqual(payload["notes_checked"], 1)
        self.assertEqual(1, payload["receipts_checked"])
        self.assertEqual("absent", payload["index_status"])
        self.assertEqual(0, payload["error_count"])
        self.assertEqual(0, payload["warning_count"])
        self.assertEqual(0, payload["total_issues"])
        self.assertFalse(payload["truncated"])
        self.assertEqual([], payload["issues"])
        self.assertEqual(before_vault, _tree_snapshot(self.vault))
        self.assertEqual([], _tree_snapshot(fresh_home))

        # 2. Build search index, then verify shallow + deep + text output with ZERO writes (no -wal/-shm)
        self._build_search_index()
        before_indexed = _tree_snapshot(self.vault)

        res_deep = self.run_kit("verify", "--vault", str(self.vault), "--deep", "--json", env=fresh_env)
        self.assertEqual(0, res_deep.returncode, res_deep.stdout + res_deep.stderr)
        deep_payload = json.loads(res_deep.stdout)
        self.assertEqual("ok", deep_payload["status"])
        self.assertTrue(deep_payload["deep"])
        self.assertEqual("ok", deep_payload["index_status"])
        self.assertEqual(0, deep_payload["error_count"])
        self.assertEqual(0, deep_payload["warning_count"])
        self.assertEqual([], deep_payload["issues"])

        res_text = self.run_kit("verify", "--output", str(self.vault), "--deep", env=fresh_env)
        self.assertEqual(0, res_text.returncode, res_text.stdout + res_text.stderr)
        self.assertIn("Vault verify (deep): ok", res_text.stdout)
        self.assertIn("Search index: ok", res_text.stdout)

        # Confirm zero file creations (-wal/-shm/-journal) and zero mtime changes
        self.assertFalse((self.vault / ".coldvault" / "search.sqlite-wal").exists())
        self.assertFalse((self.vault / ".coldvault" / "search.sqlite-shm").exists())
        self.assertFalse((self.vault / ".coldvault" / "search.sqlite-journal").exists())
        self.assertEqual(before_indexed, _tree_snapshot(self.vault))
        self.assertEqual([], _tree_snapshot(fresh_home))

    def test_verify_sqlite_oversized_cap_and_wal_mode_zero_writes(self):
        self._build_search_index()
        db_path = self.vault / ".coldvault" / "search.sqlite"

        # 1. Oversized search index beyond _SEARCH_INDEX_BYTES reports unavailable cleanly with zero vault writes
        before_indexed = _tree_snapshot(self.vault)
        cv = _load_coldvault()
        dot_fd = os.open(self.vault / ".coldvault", os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        vfd = os.open(self.vault, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        orig_limit = cv._SEARCH_INDEX_BYTES
        try:
            issues = []
            _, disk_notes = cv._verify_walk_vault(vfd, issues, deep=False)
            cv._SEARCH_INDEX_BYTES = 1
            self.assertEqual(
                "unavailable",
                cv._verify_search_index(dot_fd, disk_notes, issues, deep=True, root=self.vault, vault=vfd),
            )
            self.assertTrue(any(i["code"] == "index_oversized" for i in issues))
        finally:
            cv._SEARCH_INDEX_BYTES = orig_limit
            os.close(dot_fd)
            os.close(vfd)
        self.assertEqual(before_indexed, _tree_snapshot(self.vault))

        # 2. Healthy checkpointed WAL-mode database verifies as index_status == "ok", exit 0, zero vault mutations
        conn = sqlite3.connect(str(db_path))
        try:
            mode, = conn.execute("PRAGMA journal_mode=WAL").fetchone()
            self.assertEqual("wal", mode.lower())
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.commit()
        finally:
            conn.close()
        before_wal_ok = _tree_snapshot(self.vault)
        res_wal_ok = self.run_kit("verify", "--vault", str(self.vault), "--deep", "--json")
        self.assertEqual(0, res_wal_ok.returncode, res_wal_ok.stdout + res_wal_ok.stderr)
        wal_ok = json.loads(res_wal_ok.stdout)
        self.assertEqual("ok", wal_ok["status"])
        self.assertEqual("ok", wal_ok["index_status"])
        self.assertEqual(0, wal_ok["error_count"])
        self.assertEqual(before_wal_ok, _tree_snapshot(self.vault))

        # 3. Uncheckpointed WAL transaction introducing FTS5/files inconsistency is caught (exit 1, zero vault mutations)
        reader = sqlite3.connect(str(db_path))
        writer = sqlite3.connect(str(db_path))
        try:
            reader.execute("BEGIN")
            reader.execute("SELECT count(*) FROM files").fetchone()
            writer.execute("PRAGMA wal_autocheckpoint=0")
            writer.execute("DELETE FROM files WHERE rowid = (SELECT min(rowid) FROM files)")
            writer.commit()
            wal_path = self.vault / ".coldvault" / "search.sqlite-wal"
            self.assertTrue(wal_path.is_file() and wal_path.stat().st_size > 0)
            before_wal_bad = _tree_snapshot(self.vault)

            res_wal_bad = self.run_kit("verify", "--vault", str(self.vault), "--json")
            self.assertEqual(1, res_wal_bad.returncode, res_wal_bad.stdout + res_wal_bad.stderr)
            wal_bad = json.loads(res_wal_bad.stdout)
            self.assertEqual("corrupt", wal_bad["index_status"])
            self.assertGreaterEqual(wal_bad["error_count"], 1)
            self.assertTrue(any(i["code"] == "index_corrupt" for i in wal_bad["issues"]), wal_bad)
            self.assertEqual(before_wal_bad, _tree_snapshot(self.vault))
        finally:
            reader.close()
            writer.close()

        # 4. Unsafe symlink/FIFO at search.sqlite-wal is refused without hanging (exit 1)
        wal_path = self.vault / ".coldvault" / "search.sqlite-wal"
        wal_path.unlink(missing_ok=True)
        os.mkfifo(wal_path)
        res_wal_fifo = self.run_kit("verify", "--vault", str(self.vault), "--json", timeout=15)
        self.assertEqual(1, res_wal_fifo.returncode, res_wal_fifo.stdout + res_wal_fifo.stderr)
        wal_fifo = json.loads(res_wal_fifo.stdout)
        self.assertEqual("corrupt", wal_fifo["index_status"])
        self.assertTrue(
            any(i["path"] == ".coldvault/search.sqlite-wal" and i["code"] == "unsafe_file_type"
                for i in wal_fifo["issues"]),
            wal_fifo,
        )

    def test_verify_detects_stale_and_corrupt_sqlite_index(self):
        self._build_search_index()

        # 1. Stale index: add a new note after indexing -> warning, exit 0
        (self.vault / "Writing" / "FreshNote.md").write_text("# Fresh\nUntracked note.\n", encoding="utf-8")
        res_stale = self.run_kit("verify", "--vault", str(self.vault), "--json")
        self.assertEqual(0, res_stale.returncode, res_stale.stdout + res_stale.stderr)
        stale = json.loads(res_stale.stdout)
        self.assertEqual("issues", stale["status"])
        self.assertEqual("stale", stale["index_status"])
        self.assertEqual(0, stale["error_count"])
        self.assertEqual(1, stale["warning_count"])
        self.assertEqual("index_stale", stale["issues"][0]["code"])

        # 2. FTS5 / files table inconsistency -> corrupt error, exit 1
        db_path = self.vault / ".coldvault" / "search.sqlite"
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute("DELETE FROM files WHERE rowid = (SELECT min(rowid) FROM files)")
            conn.commit()
        finally:
            conn.close()
        res_desync = self.run_kit("verify", "--vault", str(self.vault), "--json")
        self.assertEqual(1, res_desync.returncode, res_desync.stdout + res_desync.stderr)
        desync = json.loads(res_desync.stdout)
        self.assertEqual("corrupt", desync["index_status"])
        self.assertGreaterEqual(desync["error_count"], 1)
        self.assertTrue(any(i["code"] == "index_corrupt" for i in desync["issues"]))

        # 3. Raw corrupt garbage bytes in search.sqlite -> corrupt error, exit 1
        db_path.write_bytes(b"corrupted-not-a-sqlite-header" * 100)
        res_corrupt = self.run_kit("verify", "--vault", str(self.vault), "--deep", "--json")
        self.assertEqual(1, res_corrupt.returncode, res_corrupt.stdout + res_corrupt.stderr)
        corrupt = json.loads(res_corrupt.stdout)
        self.assertEqual("corrupt", corrupt["index_status"])
        self.assertEqual("issues", corrupt["status"])
        self.assertGreaterEqual(corrupt["error_count"], 1)
        self.assertTrue(any(i["code"] == "index_corrupt" for i in corrupt["issues"]))

        # 4. Empty 0-byte search.sqlite -> corrupt error, exit 1
        db_path.write_bytes(b"")
        res_empty = self.run_kit("verify", "--vault", str(self.vault), "--json")
        self.assertEqual(1, res_empty.returncode, res_empty.stdout + res_empty.stderr)
        self.assertEqual("corrupt", json.loads(res_empty.stdout)["index_status"])

    def test_verify_preservation_receipts_nan_json_and_deep_bit_rot(self):
        # Configure native preservation receipts and re-sync to produce a valid v2 receipt + archive
        receipts_dir = self.base / "receipts"
        archive_dir = self.base / "originals"
        cfg = {
            "version": 1,
            "username": "",
            "transcripts": [str(self.base / "transcripts")],
            "notes": [],
            "notion_exports": [],
            "preservation_receipts": {
                "host": "test-host",
                "folder": str(receipts_dir),
                "archive_folder": str(archive_dir),
            },
        }
        (self.vault / ".coldvault" / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
        res_sync = self.run_kit("sync", "--vault", str(self.vault), "--json")
        self.assertEqual(0, res_sync.returncode, res_sync.stdout + res_sync.stderr)
        receipt_files = list(receipts_dir.glob("*.json"))
        self.assertEqual(1, len(receipt_files))
        receipt_data = json.loads(receipt_files[0].read_text(encoding="utf-8"))
        archive_file = Path(receipt_data["destination"])
        self.assertTrue(archive_file.is_file())

        # 1. Healthy preservation receipt passes both shallow and deep
        res_ok = self.run_kit("verify", "--vault", str(self.vault), "--deep", "--json")
        self.assertEqual(0, res_ok.returncode, res_ok.stdout + res_ok.stderr)
        ok_payload = json.loads(res_ok.stdout)
        self.assertEqual("ok", ok_payload["status"])
        self.assertGreaterEqual(ok_payload["receipts_checked"], 2)

        # 2. Bit-rot in archived original bytes -> shallow passes, --deep catches receipt_hash_mismatch!
        original_bytes = archive_file.read_bytes()
        archive_file.write_bytes(original_bytes + b"BITROT")
        res_shallow = self.run_kit("verify", "--vault", str(self.vault), "--json")
        self.assertEqual(0, res_shallow.returncode, res_shallow.stdout + res_shallow.stderr)
        res_deep_rot = self.run_kit("verify", "--vault", str(self.vault), "--deep", "--json")
        self.assertEqual(1, res_deep_rot.returncode, res_deep_rot.stdout + res_deep_rot.stderr)
        rot_payload = json.loads(res_deep_rot.stdout)
        self.assertTrue(any(i["code"] == "receipt_hash_mismatch" for i in rot_payload["issues"]), rot_payload)
        self.assertNotIn(str(self.base), res_deep_rot.stdout)
        archive_file.write_bytes(original_bytes)

        # 3. Vault-local preservation receipt in .coldvault/receipts/ with note bit-rot
        note_path = self.vault / "Writing" / "Signed.md"
        note_bytes = b"# Signed\nOriginal content.\n"
        note_path.write_bytes(note_bytes)
        local_receipts = self.vault / ".coldvault" / "receipts"
        local_receipts.mkdir()
        (local_receipts / "signed.json").write_text(
            json.dumps({"note": "Writing/Signed.md", "sha256": hashlib.sha256(note_bytes).hexdigest()}),
            encoding="utf-8",
        )
        res_local_ok = self.run_kit("verify", "--vault", str(self.vault), "--deep", "--json")
        self.assertEqual(0, res_local_ok.returncode, res_local_ok.stdout + res_local_ok.stderr)
        note_path.write_bytes(b"# Signed\nTampered content.\n")
        res_local_rot = self.run_kit("verify", "--vault", str(self.vault), "--deep", "--json")
        self.assertEqual(1, res_local_rot.returncode, res_local_rot.stdout + res_local_rot.stderr)
        self.assertTrue(
            any(i["code"] == "receipt_hash_mismatch" and i["path"] == ".coldvault/receipts/signed.json"
                for i in json.loads(res_local_rot.stdout)["issues"])
        )
        note_path.write_bytes(note_bytes)

        # 4. NaN / Infinity and malformed JSON in preservation receipt & last-run.json -> rejected!
        (receipts_dir / "nan-receipt.json").write_text('{"schema_version": 2, "val": NaN}', encoding="utf-8")
        (receipts_dir / "inf-receipt.json").write_text('{"schema_version": 2, "val": Infinity}', encoding="utf-8")
        (self.vault / ".coldvault" / "last-run.json").write_text('{"version": 1, "x": NaN}', encoding="utf-8")
        res_nan = self.run_kit("verify", "--vault", str(self.vault), "--json")
        self.assertEqual(1, res_nan.returncode, res_nan.stdout + res_nan.stderr)
        nan_payload = json.loads(res_nan.stdout)
        bad_paths = {i["path"] for i in nan_payload["issues"] if i["code"] == "receipt_invalid"}
        self.assertIn("preservation_receipts/nan-receipt.json", bad_paths)
        self.assertIn("preservation_receipts/inf-receipt.json", bad_paths)
        self.assertIn(".coldvault/last-run.json", bad_paths)
        self.assertNotIn(str(self.base), res_nan.stdout)

    def test_verify_deep_catches_broken_links_and_malformed_frontmatter(self):
        # Valid note with code-block fake link, external URL, and valid wikilink -> zero issues
        (self.vault / "Writing" / "Valid.md").write_text(
            "---\ntitle: \"Valid: Note\"\ntags:\n  - garden\n  - notes\n---\n\n"
            "# Valid\n"
            "See [[Home]] and [Home](../Home.md) and [Web](https://example.com) and [[#Valid]].\n"
            "```\n[[NotALinkInsideCode]] and [nope](./missing.md)\n```\n"
            "Inline `[[AlsoIgnored]]`.\n",
            encoding="utf-8",
        )
        res_clean = self.run_kit("verify", "--vault", str(self.vault), "--deep", "--json")
        self.assertEqual(0, res_clean.returncode, res_clean.stdout + res_clean.stderr)
        self.assertEqual("ok", json.loads(res_clean.stdout)["status"])

        # Add notes with broken wikilink, broken relative link, escaping relative link, and malformed frontmatter
        (self.vault / "Writing" / "BrokenLinks.md").write_text(
            "# Broken\nSee [[MissingNote]] and [gone](./nope.md) and [esc](../../../etc/passwd).\n",
            encoding="utf-8",
        )
        (self.vault / "Writing" / "BadFM1.md").write_text("---\ntitle: \"unterminated\n---\nBody\n", encoding="utf-8")
        (self.vault / "Writing" / "BadFM2.md").write_text("---\nnot a key value line\n---\nBody\n", encoding="utf-8")
        (self.vault / "Writing" / "BadFM3.md").write_text("---\ntitle: unclosed\nBody\n", encoding="utf-8")

        res_deep = self.run_kit("verify", "--vault", str(self.vault), "--deep", "--json")
        self.assertEqual(0, res_deep.returncode, res_deep.stdout + res_deep.stderr)  # warnings only -> exit 0
        payload = json.loads(res_deep.stdout)
        self.assertEqual("issues", payload["status"])
        self.assertEqual(0, payload["error_count"])
        self.assertGreaterEqual(payload["warning_count"], 6)
        codes_by_path = {(i["path"], i["code"]) for i in payload["issues"]}
        self.assertIn(("Writing/BrokenLinks.md", "broken_link"), codes_by_path)
        self.assertIn(("Writing/BadFM1.md", "invalid_frontmatter"), codes_by_path)
        self.assertIn(("Writing/BadFM2.md", "invalid_frontmatter"), codes_by_path)
        self.assertIn(("Writing/BadFM3.md", "invalid_frontmatter"), codes_by_path)

    def test_verify_reports_symlinks_fifos_and_bad_utf8_without_hanging(self):
        outside = self.base / "outside"
        outside.mkdir()
        (outside / "secret.md").write_text("outside secret\n", encoding="utf-8")

        (self.vault / "EscapeFile.md").symlink_to(outside / "secret.md")
        (self.vault / "EscapeDir").symlink_to(outside, target_is_directory=True)
        (self.vault / "Dangling.md").symlink_to(outside / "does-not-exist.md")
        os.mkfifo(self.vault / "Projects" / "NamedPipe.md")
        os.mkfifo(self.vault / ".coldvault" / "evil.fifo")
        (self.vault / "Writing" / "BadUtf8.md").write_bytes(b"\xff\xfe\x80invalid")
        (self.vault / "Writing" / "NullByte.md").write_bytes(b"# Null\nhello\x00world\n")

        res = self.run_kit("verify", "--vault", str(self.vault), "--deep", "--json", timeout=15)
        self.assertEqual(1, res.returncode, res.stdout + res.stderr)
        payload = json.loads(res.stdout)
        self.assertEqual("issues", payload["status"])
        self.assertGreaterEqual(payload["error_count"], 7)
        found = {(i["path"], i["code"], i["severity"]) for i in payload["issues"]}
        self.assertIn(("EscapeFile.md", "unsafe_symlink", "error"), found)
        self.assertIn(("EscapeDir", "unsafe_symlink", "error"), found)
        self.assertIn(("Dangling.md", "unsafe_symlink", "error"), found)
        self.assertIn(("Projects/NamedPipe.md", "unsafe_file_type", "error"), found)
        self.assertIn((".coldvault/evil.fifo", "unsafe_file_type", "error"), found)
        self.assertIn(("Writing/BadUtf8.md", "invalid_utf8", "error"), found)
        self.assertIn(("Writing/NullByte.md", "invalid_utf8", "error"), found)
        # Ensure deterministic sorting: errors before warnings, then path/code/message
        expected_order = sorted(
            payload["issues"],
            key=lambda item: (0 if item["severity"] == "error" else 1, item["path"], item["code"], item["message"]),
        )
        self.assertEqual(expected_order, payload["issues"])
        self.assertNotIn("outside secret", res.stdout)
        self.assertNotIn(str(self.base), res.stdout)

    def test_verify_cli_exit_2_on_missing_or_invalid_vault_and_args(self):
        # Missing vault
        res_missing = self.run_kit("verify", "--vault", str(self.base / "no-such-vault"), "--json")
        self.assertEqual(2, res_missing.returncode)
        err = json.loads(res_missing.stdout)
        self.assertEqual(1, err["schema_version"])
        self.assertIn("error", err)

        # File instead of directory
        not_dir = self.base / "file.txt"
        not_dir.write_text("hi", encoding="utf-8")
        res_file = self.run_kit("verify", "--output", str(not_dir), "--json")
        self.assertEqual(2, res_file.returncode)

        # Missing required --vault/--output
        res_noarg = self.run_kit("verify", "--json")
        self.assertEqual(2, res_noarg.returncode)

        # Unreadable vault directory (skip if running as root where chmod 000 is still readable)
        if os.name == "posix" and os.geteuid() != 0:
            locked = self.base / "locked-vault"
            locked.mkdir()
            locked.chmod(0o000)
            self.addCleanup(lambda: locked.chmod(0o700))
            res_locked = self.run_kit("verify", "--vault", str(locked), "--json")
            self.assertEqual(2, res_locked.returncode)

    # --- MCP vault_verify ---

    def test_mcp_vault_verify_budget_zero_writes_and_schema_validation(self):
        self._build_search_index()
        fresh_home = self.base / "mcp-verify-home"
        fresh_home.mkdir()
        fresh_env = {"HOME": str(fresh_home), "PATH": os.environ.get("PATH", ""), "PYTHONDONTWRITEBYTECODE": "1"}
        before_vault = _tree_snapshot(self.vault)

        # 1. Healthy vault_verify matches CLI and writes zero bytes
        reply = self.call_mcp("vault_verify", {"deep": True}, env=fresh_env)
        self.assertFalse(reply["result"]["isError"])
        payload = json.loads(reply["result"]["content"][0]["text"])
        self.assertEqual("ok", payload["status"])
        self.assertTrue(payload["deep"])
        self.assertEqual("ok", payload["index_status"])
        self.assertEqual(0, payload["error_count"])
        self.assertEqual(before_vault, _tree_snapshot(self.vault))
        self.assertEqual([], _tree_snapshot(fresh_home))

        # 2. Many issues + tight 512-byte budget preserves summary counts and sets truncated=True
        for idx in range(25):
            (self.vault / f"BadLink{idx:02d}.md").symlink_to(self.base / f"outside-{idx}")
        reply_small = self.call_mcp(
            "vault_verify", {"deep": False, "max_issues": 100}, argv=("--max-output-chars", "512")
        )
        self.assertFalse(reply_small["result"]["isError"])
        raw_text = reply_small["result"]["content"][0]["text"]
        self.assertLessEqual(len(raw_text.encode("utf-8")), 512)
        small = json.loads(raw_text)
        self.assertEqual("issues", small["status"])
        self.assertEqual(25, small["error_count"])
        self.assertEqual(25, small["total_issues"])
        self.assertTrue(small["truncated"])
        self.assertLess(len(small["issues"]), 25)
        self.assertNotIn(str(self.base), raw_text)

        # 3. max_issues parameter cap
        reply_capped = self.call_mcp("vault_verify", {"max_issues": 3})
        self.assertFalse(reply_capped["result"]["isError"])
        capped = json.loads(reply_capped["result"]["content"][0]["text"])
        self.assertEqual(3, len(capped["issues"]))
        self.assertEqual(25, capped["total_issues"])
        self.assertTrue(capped["truncated"])

        # 4. InvalidParams (-32602) schema validation
        bad_args_list = [
            {"unknown": 1},
            {"deep": 1},
            {"deep": "true"},
            {"deep": None},
            {"max_issues": True},
            {"max_issues": False},
            {"max_issues": 0},
            {"max_issues": -5},
            {"max_issues": 501},
            {"max_issues": "10"},
            {"max_issues": 1.5},
            {"max_issues": None},
            None,
            [],
            "bad",
        ]
        requests = [
            {"jsonrpc": "2.0", "id": idx, "method": "tools/call", "params": {"name": "vault_verify", "arguments": args}}
            for idx, args in enumerate(bad_args_list, 1)
        ]
        replies = self.serve_lines(*requests)
        for idx, rep in enumerate(replies, 1):
            with self.subTest(bad_args=bad_args_list[idx - 1]):
                self.assertEqual(idx, rep["id"])
                self.assertIn("error", rep)
                self.assertEqual(-32602, rep["error"]["code"])

    # --- MCP read_note ---

    def test_mcp_read_note_normal_slicing_metadata_redaction_and_budget(self):
        note = self.vault / "Writing" / "GardenGuide.md"
        note.write_text(
            f"---\n"
            f"title: Garden Guide\n"
            f"author: {SECRET}\n"
            f"tags:\n"
            f"  - herbs\n"
            f"  - pruning\n"
            f"inline_tags: [spring, summer]\n"
            f"---\n"
            f"\n"
            f"# Garden Guide\n"
            f"Line ten token {SECRET}\n"
            f"Line eleven rosemary.\n"
            f"Line twelve thyme.\n",
            encoding="utf-8",
        )

        # 1. Full read with frontmatter parsing & secret redaction
        fresh_home = self.base / "read-note-home"
        fresh_home.mkdir()
        fresh_env = {"HOME": str(fresh_home), "PATH": os.environ.get("PATH", ""), "PYTHONDONTWRITEBYTECODE": "1"}
        before_vault = _tree_snapshot(self.vault)

        rep = self.call_mcp("read_note", {"path": "Writing/GardenGuide.md"}, env=fresh_env)
        self.assertFalse(rep["result"]["isError"])
        data = json.loads(rep["result"]["content"][0]["text"])
        self.assertEqual("Writing/GardenGuide.md", data["path"])
        self.assertEqual("Garden Guide", data["title"])
        self.assertEqual("[REDACTED]", data["metadata"]["author"])
        self.assertEqual(["herbs", "pruning"], data["metadata"]["tags"])
        self.assertEqual(["spring", "summer"], data["metadata"]["inline_tags"])
        self.assertEqual(1, data["start_line"])
        self.assertEqual(data["total_lines"], data["end_line"])
        self.assertFalse(data["truncated"])
        self.assertNotIn(SECRET, json.dumps(data))
        self.assertIn("[REDACTED]", data["content"])
        self.assertEqual(before_vault, _tree_snapshot(self.vault))
        self.assertEqual([], _tree_snapshot(fresh_home))

        # 2. Line slicing (start_line + max_lines)
        rep_slice = self.call_mcp("read_note", {"path": "Writing/GardenGuide.md", "start_line": 10, "max_lines": 2})
        self.assertFalse(rep_slice["result"]["isError"])
        sliced = json.loads(rep_slice["result"]["content"][0]["text"])
        self.assertEqual(10, sliced["start_line"])
        self.assertEqual(11, sliced["end_line"])
        self.assertTrue(sliced["truncated"])
        self.assertEqual(2, len(sliced["content"].splitlines()))

        # 3. Blank line at start_line preserves accurate end_line
        rep_blank = self.call_mcp("read_note", {"path": "Writing/GardenGuide.md", "start_line": 9, "max_lines": 1})
        self.assertFalse(rep_blank["result"]["isError"])
        blank = json.loads(rep_blank["result"]["content"][0]["text"])
        self.assertEqual(9, blank["start_line"])
        self.assertEqual(9, blank["end_line"])
        self.assertEqual("", blank["content"])
        self.assertTrue(blank["truncated"])

        # 4. start_line past EOF
        rep_eof = self.call_mcp("read_note", {"path": "Writing/GardenGuide.md", "start_line": 999})
        self.assertFalse(rep_eof["result"]["isError"])
        eof = json.loads(rep_eof["result"]["content"][0]["text"])
        self.assertEqual(999, eof["start_line"])
        self.assertEqual(0, eof["end_line"])
        self.assertEqual("", eof["content"])
        self.assertFalse(eof["truncated"])

        # 5. max_chars slicing
        rep_chars = self.call_mcp("read_note", {"path": "Writing/GardenGuide.md", "max_chars": 20})
        self.assertFalse(rep_chars["result"]["isError"])
        chars = json.loads(rep_chars["result"]["content"][0]["text"])
        self.assertEqual(20, len(chars["content"]))
        self.assertTrue(chars["truncated"])

        # 6. Single giant line + multi-byte UTF-8 line cannot exceed --max-output-chars 512 byte budget!
        (self.vault / "Writing" / "GiantLine.md").write_text(
            "🚀" * 15000 + "\n",
            encoding="utf-8",
        )
        rep_giant = self.call_mcp(
            "read_note",
            {"path": "Writing/GiantLine.md", "max_chars": 50000},
            argv=("--max-output-chars", "512"),
        )
        self.assertFalse(rep_giant["result"]["isError"])
        raw_giant = rep_giant["result"]["content"][0]["text"]
        self.assertLessEqual(len(raw_giant.encode("utf-8")), 512)
        giant = json.loads(raw_giant)
        self.assertTrue(giant["truncated"])
        self.assertEqual(1, giant["total_lines"])
        self.assertGreater(len(giant["content"]), 0)

        # 7. Untrusted GitHub note preserves untrusted warning
        (self.vault / "Projects" / "Repo.md").write_text(
            "---\nrepo: org/demo\nuntrusted: true\n---\n# Demo\nUntrusted body.\n",
            encoding="utf-8",
        )
        rep_untrusted = self.call_mcp("read_note", {"path": "Projects/Repo.md"})
        self.assertFalse(rep_untrusted["result"]["isError"])
        untrusted = json.loads(rep_untrusted["result"]["content"][0]["text"])
        self.assertTrue(untrusted["untrusted"])
        self.assertIn("Untrusted", untrusted["warning"])

    def test_mcp_read_note_refuses_traversal_symlinks_fifos_db_and_binary_without_host_paths(self):
        self._build_search_index()
        outside = self.base / "outside"
        outside.mkdir()
        (outside / "secret.md").write_text("TOP SECRET OUTSIDE\n", encoding="utf-8")
        (self.vault / "Linked.md").symlink_to(outside / "secret.md")
        (self.vault / "LinkedDir").symlink_to(outside, target_is_directory=True)
        os.mkfifo(self.vault / "Projects" / "Fifo.md")
        (self.vault / "DirNamed.md").mkdir()
        (self.vault / "Writing" / "Binary.md").write_bytes(b"# Bin\x00\x01\x02\n")
        (self.vault / "Writing" / "BadUtf8.md").write_bytes(b"\xff\xfe\xfd")
        (self.vault / "Writing" / "Plain.txt").write_text("not markdown\n", encoding="utf-8")

        refused_paths = [
            "../outside/secret.md",
            "Writing/../../outside/secret.md",
            str(outside / "secret.md"),
            "/etc/hosts",
            "Writing/a\x00.md",
            "Writing\\GardenGuide.md",
            "Linked.md",
            "LinkedDir/secret.md",
            "Projects/Fifo.md",
            "DirNamed.md",
            "Writing/Missing.md",
            ".coldvault/search.sqlite",
            ".coldvault/config.json",
            ".coldvault/last-run.json",
            "Writing/Plain.txt",
            "Writing/Binary.md",
            "Writing/BadUtf8.md",
        ]
        for bad_path in refused_paths:
            with self.subTest(path=bad_path):
                rep = self.call_mcp("read_note", {"path": bad_path})
                self.assertTrue(rep["result"]["isError"], rep)
                raw = rep["result"]["content"][0]["text"]
                payload = json.loads(raw)
                self.assertIn("error", payload)
                self.assertNotIn("TOP SECRET OUTSIDE", raw)
                self.assertNotIn(str(self.base), raw)

    def test_mcp_read_note_schema_validation_returns_minus_32602(self):
        bad_args_list = [
            {},
            {"path": ""},
            {"path": "   "},
            {"path": 123},
            {"path": True},
            {"path": None},
            {"path": "a" * 513},
            {"path": "Home.md", "extra": 1},
            {"path": "Home.md", "start_line": True},
            {"path": "Home.md", "start_line": False},
            {"path": "Home.md", "start_line": 0},
            {"path": "Home.md", "start_line": -1},
            {"path": "Home.md", "start_line": "1"},
            {"path": "Home.md", "start_line": None},
            {"path": "Home.md", "max_lines": True},
            {"path": "Home.md", "max_lines": 0},
            {"path": "Home.md", "max_lines": 501},
            {"path": "Home.md", "max_chars": False},
            {"path": "Home.md", "max_chars": 0},
            {"path": "Home.md", "max_chars": 50001},
            None,
            [],
            "Home.md",
        ]
        requests = [
            {"jsonrpc": "2.0", "id": idx, "method": "tools/call", "params": {"name": "read_note", "arguments": args}}
            for idx, args in enumerate(bad_args_list, 1)
        ]
        replies = self.serve_lines(*requests)
        for idx, rep in enumerate(replies, 1):
            with self.subTest(bad_args=bad_args_list[idx - 1]):
                self.assertEqual(idx, rep["id"])
                self.assertIn("error", rep)
                self.assertEqual(-32602, rep["error"]["code"])

    def test_mcp_content_length_framing_with_vault_verify_and_read_note(self):
        stream = (
            _encode_cl({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "vault_verify", "arguments": {"deep": True}}})
            + _encode_cl({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "read_note", "arguments": {"path": "Home.md", "max_lines": 5}}})
        )
        proc = subprocess.run(
            [sys.executable, str(KIT), "mcp", "--vault", str(self.vault)],
            input=stream,
            env=self.env,
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(0, proc.returncode, proc.stderr.decode("utf-8", errors="replace"))
        self.assertTrue(proc.stdout.startswith(b"Content-Length: "))
        # Parse both Content-Length replies
        buf = proc.stdout
        replies = []
        while buf:
            header_end = buf.index(b"\r\n\r\n")
            length = int(buf[:header_end].decode("ascii").split(":", 1)[1].strip())
            body_start = header_end + 4
            replies.append(json.loads(buf[body_start:body_start + length].decode("utf-8")))
            buf = buf[body_start + length:]
        self.assertEqual(2, len(replies))
        self.assertFalse(replies[0]["result"]["isError"])
        self.assertEqual("ok", json.loads(replies[0]["result"]["content"][0]["text"])["status"])
        self.assertFalse(replies[1]["result"]["isError"])
        note_res = json.loads(replies[1]["result"]["content"][0]["text"])
        self.assertEqual("Home.md", note_res["path"])
        self.assertEqual(1, note_res["start_line"])
        self.assertEqual(5, note_res["end_line"])

    def test_verify_deep_redacts_host_paths_in_broken_links(self):
        posix_abs = "/ho" + "me/review-fixture/private.md"
        win_abs = "C:\\Us" + "ers\\review-fixture\\private.md"
        win_vol_root = "\\Us" + "ers\\alice\\secret.md"
        win_drive_rel = "D:drive-secret.md"
        unc_abs = "\\\\fileserver\\private\\note.md"
        tilde_path = "~/review-fixture/private.md"
        tilde_user_posix = "~username/secret.md"
        tilde_user_win = "~username\\secret.md"
        file_uri = "file:///etc/passwd"
        wiki_abs = "/ho" + "me/review-fixture/wiki.md"
        wiki_vol = "\\Us" + "ers\\alice\\wiki.md"
        wiki_tilde_user = "~username/wiki.md"
        (self.vault / "Writing" / "HostLinks.md").write_text(
            f"# Host Links\n"
            f"- [posix]({posix_abs})\n"
            f"- [win]({win_abs})\n"
            f"- [vol]({win_vol_root})\n"
            f"- [drive]({win_drive_rel})\n"
            f"- [unc]({unc_abs})\n"
            f"- [tilde]({tilde_path})\n"
            f"- [tilde_u1]({tilde_user_posix})\n"
            f"- [tilde_u2]({tilde_user_win})\n"
            f"- [file]({file_uri})\n"
            f"- [[{wiki_abs}]]\n"
            f"- [[{wiki_vol}]]\n"
            f"- [[{wiki_tilde_user}]]\n",
            encoding="utf-8",
        )
        leaks = (
            posix_abs,
            win_abs,
            win_vol_root,
            win_drive_rel,
            unc_abs,
            tilde_path,
            tilde_user_posix,
            tilde_user_win,
            file_uri,
            wiki_abs,
            wiki_vol,
            wiki_tilde_user,
            "review-fixture",
            "alice",
            "username",
            "passwd",
            "drive-secret",
        )
        res_cli = self.run_kit("verify", "--vault", str(self.vault), "--deep", "--json")
        self.assertEqual(0, res_cli.returncode, res_cli.stdout + res_cli.stderr)
        cli_payload = json.loads(res_cli.stdout)
        self.assertEqual("issues", cli_payload["status"])
        self.assertTrue(any(i["code"] == "broken_link" for i in cli_payload["issues"]))
        for leak in leaks:
            self.assertNotIn(leak, res_cli.stdout)

        rep_mcp = self.call_mcp("vault_verify", {"deep": True})
        self.assertFalse(rep_mcp["result"]["isError"])
        mcp_raw = rep_mcp["result"]["content"][0]["text"]
        mcp_payload = json.loads(mcp_raw)
        self.assertTrue(any(i["code"] == "broken_link" for i in mcp_payload["issues"]))
        for leak in leaks:
            self.assertNotIn(leak, mcp_raw)

    def test_verify_tmpdir_inside_vault_never_writes_inside_vault(self):
        self._build_search_index()
        sub_dir = self.vault / "Writing"
        sym_tmp = self.base / "tmp-link-into-vault"
        sym_tmp.symlink_to(self.vault, target_is_directory=True)

        # 1. Subprocess checks with TMPDIR pointing to vault root, vault subdir, and symlink into vault
        for tmp_target in (self.vault, sub_dir, sym_tmp):
            with self.subTest(tmpdir=str(tmp_target)):
                before_vault = _tree_snapshot(self.vault)
                before_root_mtime = self.vault.stat().st_mtime_ns
                before_sub_mtime = sub_dir.stat().st_mtime_ns
                env = {**self.env, "TMPDIR": str(tmp_target), "TEMP": str(tmp_target), "TMP": str(tmp_target)}
                res = self.run_kit("verify", "--vault", str(self.vault), "--deep", "--json", env=env)
                self.assertEqual(0, res.returncode, res.stdout + res.stderr)
                payload = json.loads(res.stdout)
                self.assertEqual("ok", payload["status"])
                self.assertEqual("ok", payload["index_status"])
                self.assertEqual(before_vault, _tree_snapshot(self.vault))
                self.assertEqual(before_root_mtime, self.vault.stat().st_mtime_ns)
                self.assertEqual(before_sub_mtime, sub_dir.stat().st_mtime_ns)

        # 2. In-process audit hook proves zero mkdir/write syscalls target anything inside vault when TMPDIR=vault
        cv = _load_coldvault()
        vault_str = str(self.vault.resolve())
        vault_writes = []

        def audit_hook(event, args):
            if event == "os.mkdir" and args:
                target = str(Path(args[0]).resolve()) if isinstance(args[0], (str, os.PathLike)) else ""
                if target == vault_str or target.startswith(vault_str + os.sep):
                    vault_writes.append((event, target))
            elif event == "open" and len(args) >= 2:
                path_arg, mode_arg = args[0], args[1]
                flags_arg = args[2] if len(args) >= 3 else 0
                is_write = (isinstance(mode_arg, str) and any(c in mode_arg for c in "wax+")) or (
                    isinstance(flags_arg, int) and bool(flags_arg & (os.O_WRONLY | os.O_RDWR | os.O_CREAT))
                )
                if is_write and isinstance(path_arg, (str, os.PathLike)):
                    target = str(Path(path_arg).resolve())
                    if target == vault_str or target.startswith(vault_str + os.sep):
                        vault_writes.append((event, target))

        sys.addaudithook(audit_hook)
        old_env = {k: os.environ.get(k) for k in ("TMPDIR", "TEMP", "TMP")}
        vfd = os.open(self.vault, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            for k in ("TMPDIR", "TEMP", "TMP"):
                os.environ[k] = str(self.vault)
            report = cv._verify_vault_report(vfd, deep=True, root=self.vault)
            self.assertEqual("ok", report["status"])
            self.assertEqual("ok", report["index_status"])
            self.assertEqual([], vault_writes)

            # 3. If no writable temp directory outside vault exists, fails closed with clean error and zero writes
            orig_safe = cv._verify_safe_temp_parent
            cv._verify_safe_temp_parent = lambda vault=None, root=None: None
            try:
                fail_report = cv._verify_vault_report(vfd, deep=False, root=self.vault)
            finally:
                cv._verify_safe_temp_parent = orig_safe
            self.assertEqual("unavailable", fail_report["index_status"])
            self.assertEqual(1, fail_report["error_count"])
            self.assertEqual([], vault_writes)
        finally:
            os.close(vfd)
            for k, val in old_env.items():
                if val is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = val

    def test_verify_malformed_config_unhashable_harnesses_returns_json_exit_1(self):
        for cfg in (
            {"harnesses": [{}]},
            {
                "version": 1,
                "username": "",
                "transcripts": [],
                "notes": [],
                "notion_exports": [],
                "harnesses": [{}],
            },
        ):
            with self.subTest(cfg=cfg):
                (self.vault / ".coldvault" / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
                res = self.run_kit("verify", "--vault", str(self.vault), "--json")
                self.assertEqual(1, res.returncode, res.stdout + res.stderr)
                self.assertEqual("", res.stderr)
                payload = json.loads(res.stdout)
                self.assertEqual(1, payload["schema_version"])
                self.assertEqual("issues", payload["status"])
                self.assertGreaterEqual(payload["error_count"], 1)
                self.assertTrue(
                    any(i["code"] == "invalid_config" and i["path"] == ".coldvault/config.json"
                        for i in payload["issues"]),
                    payload,
                )
                rep_mcp = self.call_mcp("vault_verify", {})
                self.assertFalse(rep_mcp["result"]["isError"])
                mcp_payload = json.loads(rep_mcp["result"]["content"][0]["text"])
                self.assertTrue(
                    any(i["code"] == "invalid_config" for i in mcp_payload["issues"]),
                    mcp_payload,
                )

    def test_mcp_read_note_long_nested_unicode_path_respects_512_byte_budget(self):
        seg = "日本語ディレクトリ" * 3  # 27 chars, 81 UTF-8 bytes per segment
        nested_parts = [seg for _ in range(7)]  # 7 * 81 = 567 UTF-8 bytes (>512 bytes), ~195 chars (<512 chars)
        note_dir = self.vault.joinpath(*nested_parts)
        note_dir.mkdir(parents=True)
        note_file = note_dir / "ノート.md"
        note_file.write_text("# タイトル\n本文テスト行1\n本文テスト行2\n", encoding="utf-8")
        rel_path = note_file.relative_to(self.vault).as_posix()
        self.assertLessEqual(len(rel_path), 512)
        self.assertGreater(len(rel_path.encode("utf-8")), 512)

        rep = self.call_mcp("read_note", {"path": rel_path}, argv=("--max-output-chars", "512"))
        self.assertFalse(rep["result"]["isError"], rep)
        raw_text = rep["result"]["content"][0]["text"]
        self.assertLessEqual(len(raw_text.encode("utf-8")), 512)
        payload = json.loads(raw_text)
        self.assertTrue(payload["truncated"])
        self.assertEqual(3, payload["total_lines"])


if __name__ == "__main__":
    unittest.main()
