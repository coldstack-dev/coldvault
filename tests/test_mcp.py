import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parents[1] / "coldvault.py"
SECRET = "ghp_" + "b" * 36
KEY = "PRIVATE" + " KEY"


class MCPServerTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        base = Path(self.temporary.name)
        self.env = {**os.environ, "HOME": str(base), "XDG_CACHE_HOME": str(base / "cache"), "PYTHONDONTWRITEBYTECODE": "1"}
        self.env.pop("GITHUB_TOKEN", None)
        transcripts = base / "transcripts" / "garden"
        transcripts.mkdir(parents=True)
        lines = [{"type": "user", "sessionId": "garden-session", "timestamp": "2026-01-02T00:00:00Z",
                  "message": {"role": "user", "content": f"Where should the marigolds go? {'filler ' * 400}"}},
                 {"type": "assistant", "sessionId": "garden-session", "timestamp": "2026-01-02T00:00:01Z",
                  "message": {"role": "assistant", "content": "Marigolds go beside the tomatoes."}}]
        (transcripts / "s.jsonl").write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
        self.vault = base / "vault"
        built = self.run_kit("--username", "", "--transcripts", str(base / "transcripts"), "--output", str(self.vault))
        self.assertEqual(0, built.returncode, built.stderr)
        self.session, = (path.relative_to(self.vault).as_posix() for path in (self.vault / "Sessions").glob("*.md"))
        (self.vault / "Projects" / "Secret.md").write_text(
            f"---\nauthorship: {SECRET}\n---\nmarigolds token {SECRET}\n", encoding="utf-8")
        (self.vault / "Projects" / "Key.md").write_text(
            f"deploy key\n-----BEGIN RSA {KEY}-----\nzinniasAAAABBBB\n-----END RSA {KEY}-----\n", encoding="utf-8")
        os.mkfifo(self.vault / "Projects" / "Pipe.md")
        (self.vault / "Projects" / "Deep" / "Er").mkdir(parents=True)
        (self.vault / "Projects" / "Deep" / "Er" / "Bulbs.md").write_text("marigolds in the deep folder\n", encoding="utf-8")
        (self.vault / "Folder.md").mkdir()
        outside = base / "outside"
        outside.mkdir()
        (outside / "private.md").write_text("marigolds outside the vault\n", encoding="utf-8")
        (self.vault / "Linked.md").symlink_to(outside / "private.md")
        (self.vault / "LinkedFolder").symlink_to(outside, target_is_directory=True)

    def tearDown(self):
        self.temporary.cleanup()

    def run_kit(self, *argv, stdin=""):
        return subprocess.run([sys.executable, str(KIT), *argv], input=stdin, env=self.env, capture_output=True, text=True, timeout=60)

    def serve(self, *messages, argv=()):
        stdin = "".join(message if isinstance(message, str) else json.dumps(message) + "\n" for message in messages)
        result = self.run_kit("mcp", "--vault", str(self.vault), *argv, stdin=stdin)
        self.assertEqual(0, result.returncode, result.stderr)
        return [json.loads(line) for line in result.stdout.splitlines()]

    def call(self, name, arguments, argv=()):
        reply, = self.serve({"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": name, "arguments": arguments}}, argv=argv)
        result = reply["result"]
        return result["isError"], json.loads(result["content"][0]["text"])

    def test_handshake_lists_eight_read_only_tools(self):
        initialize, listed = self.serve(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        self.assertEqual("2025-06-18", initialize["result"]["protocolVersion"])
        self.assertEqual("coldvault", initialize["result"]["serverInfo"]["name"])
        tools = {tool["name"]: tool for tool in listed["result"]["tools"]}
        self.assertEqual({"search_vault", "fetch_session", "read_note", "vault_stats", "list_notes", "vault_doctor", "vault_verify", "vault_links"}, set(tools))
        self.assertTrue(all(tool["annotations"]["readOnlyHint"] and not tool["annotations"]["destructiveHint"] for tool in tools.values()))

    def test_search_finds_sessions_redacts_and_skips_symlinks(self):
        failed, found = self.call("search_vault", {"query": "marigolds"})
        self.assertFalse(failed)
        paths = {hit["path"] for hit in found["hits"]}
        self.assertIn(self.session, paths)
        self.assertIn("Projects/Secret.md", paths)
        self.assertIn("Projects/Deep/Er/Bulbs.md", paths)
        self.assertFalse({"Linked.md", "LinkedFolder/private.md"} & paths)
        self.assertNotIn(SECRET, json.dumps(found))
        _, filtered = self.call("search_vault", {"query": "marigolds", "source": "claude-code"})
        self.assertEqual({self.session}, {hit["path"] for hit in filtered["hits"]})
        _, limited = self.call("search_vault", {"query": "marigolds", "limit": 1})
        self.assertEqual(1, len(limited["hits"]))
        self.assertTrue(limited["truncated"])

    def test_search_redacts_whole_notes_before_matching_lines(self):
        _, found = self.call("search_vault", {"query": "zinnias"})
        self.assertEqual([], found["hits"])
        _, key = self.call("search_vault", {"query": "deploy key"})
        self.assertNotIn("zinnias", json.dumps(key))

    def test_fifo_notes_are_refused_without_blocking(self):
        failed, payload = self.call("fetch_session", {"path_or_id": "Projects/Pipe.md"})
        self.assertTrue(failed)
        self.assertIn("plain file", payload["error"])
        failed, found = self.call("search_vault", {"query": "marigolds"})
        self.assertFalse(failed)
        self.assertNotIn("Projects/Pipe.md", {hit["path"] for hit in found["hits"]})

    def test_session_lookup_reads_folder_settings_through_the_jail(self):
        settings = self.vault / ".coldvault" / "folders.json"
        settings.parent.mkdir(exist_ok=True)
        settings.unlink(missing_ok=True)
        os.mkfifo(settings)
        failed, found = self.call("fetch_session", {"path_or_id": "garden-session"})
        self.assertFalse(failed)
        self.assertEqual(self.session, found["path"])

    def test_a_folder_named_like_a_note_is_refused_without_leaking_a_descriptor(self):
        spec = importlib.util.spec_from_file_location("coldvault_mcp_jail", KIT)
        coldvault = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(coldvault)
        if not os.path.isdir("/proc/self/fd"):
            self.skipTest("needs /proc/self/fd to count descriptors")
        vault = os.open(self.vault, os.O_RDONLY)
        try:
            before = len(os.listdir("/proc/self/fd"))
            for _ in range(3):
                with self.assertRaises(coldvault._ToolError):
                    coldvault._jailed_read(vault, "Folder.md")
            self.assertEqual(before, len(os.listdir("/proc/self/fd")))
        finally:
            os.close(vault)

    def test_search_reply_stays_inside_the_output_budget(self):
        _, found = self.call("search_vault", {"query": "marigolds", "limit": 50}, argv=("--max-output-chars", "600"))
        self.assertTrue(found["truncated"])
        self.assertLessEqual(len(json.dumps({"hits": found["hits"]})), 600)

    def test_fetch_by_path_and_session_id_pages_through_the_note(self):
        failed, page = self.call("fetch_session", {"path_or_id": self.session, "max_chars": 100})
        self.assertFalse(failed)
        self.assertEqual(100, len(page["content"]))
        self.assertTrue(page["has_more"])
        self.assertEqual(100, page["next_offset"])
        _, by_id = self.call("fetch_session", {"path_or_id": "garden-session", "offset": page["total_chars"] - 40})
        self.assertEqual(self.session, by_id["path"])
        self.assertIn("beside the tomatoes", by_id["content"])
        self.assertFalse(by_id["has_more"])
        _, secret = self.call("fetch_session", {"path_or_id": "Projects/Secret.md"})
        self.assertNotIn(SECRET, secret["content"])

    def test_fetch_refuses_anything_outside_the_vault(self):
        for path in ("../outside/private.md", "/etc/hosts.md", ".coldvault/config.json", "Linked.md",
                     "LinkedFolder/private.md", "Projects", "Sessions\\x.md", "no-such-session"):
            with self.subTest(path=path):
                failed, payload = self.call("fetch_session", {"path_or_id": path})
                self.assertTrue(failed)
                self.assertIn("error", payload)
                self.assertNotIn("outside the vault", json.dumps(payload))

    def test_protocol_errors_get_json_rpc_replies(self):
        replies = self.serve("not json\n",
                             {"jsonrpc": "2.0", "id": 3, "method": "resources/list"},
                             {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "delete_vault"}},
                             {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "search_vault", "arguments": {"query": "x", "extra": 1}}},
                             "x" * (1024 * 1024 + 10) + "\n",
                             {"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": [], "arguments": {}}},
                             {"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": {}, "arguments": {}}},
                             {"jsonrpc": "2.0", "id": 6, "method": "ping"})
        self.assertEqual(-32700, replies[0]["error"]["code"])
        self.assertEqual(-32601, replies[1]["error"]["code"])
        self.assertEqual(-32602, replies[2]["error"]["code"])
        self.assertTrue(replies[3]["result"]["isError"])
        self.assertEqual(-32600, replies[4]["error"]["code"])
        self.assertEqual([(9, -32602), (10, -32602)], [(reply["id"], reply["error"]["code"]) for reply in replies[5:7]])
        self.assertEqual({"jsonrpc": "2.0", "id": 6, "result": {}}, replies[7])

    def test_request_ids_are_bounded_and_every_frame_is_ascii(self):
        result = self.run_kit("mcp", "--vault", str(self.vault), stdin="".join(json.dumps(message) + "\n" for message in (
            {"jsonrpc": "2.0", "id": "x" * 129, "method": "ping"},
            {"jsonrpc": "2.0", "id": "\ud800", "method": "ping"},
            {"jsonrpc": "2.0", "id": 8, "method": "m" * 5000})))
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertTrue(result.stdout.isascii())
        too_long, surrogate, unknown = (json.loads(line) for line in result.stdout.splitlines())
        self.assertEqual({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}, too_long)
        self.assertEqual("\ud800", surrogate["id"])
        self.assertLess(len(json.dumps(unknown)), 200)

    def test_oversized_replies_become_a_small_error_frame(self):
        spec = importlib.util.spec_from_file_location("coldvault_mcp_frame", KIT)
        coldvault = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(coldvault)
        frame = coldvault._mcp_frame({"jsonrpc": "2.0", "id": "x" * 128, "result": {"text": "é" * (1024 * 1024)}})
        self.assertLessEqual(len(frame), 1024 * 1024)
        self.assertTrue(frame.endswith(b"\n"))
        self.assertEqual({"jsonrpc": "2.0", "id": "x" * 128, "error": {"code": -32603, "message": "Response too large"}},
                         json.loads(frame))

    def test_missing_vault_is_a_usage_error(self):
        result = self.run_kit("mcp", "--vault", str(self.vault / "missing"))
        self.assertEqual(2, result.returncode)
        self.assertIn("vault folder not found", result.stderr)


if __name__ == "__main__":
    unittest.main()
