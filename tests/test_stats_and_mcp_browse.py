import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parents[1] / "coldvault.py"
SYNTH_TOKEN = "ghp_" + "c" * 36
SYNTH_KEY_LABEL = "PRIVATE" + " KEY"


def _tree_snapshot(root):
    entries = []
    for base, dirs, files in os.walk(root, followlinks=False):
        dirs.sort()
        files.sort()
        rel_base = Path(base).relative_to(root).as_posix()
        for name in dirs:
            entries.append(("dir", name if rel_base == "." else f"{rel_base}/{name}"))
        for name in files:
            entries.append(("file", name if rel_base == "." else f"{rel_base}/{name}"))
    return sorted(entries)


class StatsAndMcpBrowseTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)
        self.home = self.base / "home"
        self.home.mkdir()
        self.vault = self.base / "vault"
        self.vault.mkdir()
        self.env = {
            "HOME": str(self.home),
            "PATH": os.environ.get("PATH", ""),
            "PYTHONDONTWRITEBYTECODE": "1",
        }

    def run_kit(self, *argv, stdin="", env=None):
        return subprocess.run(
            [sys.executable, str(KIT), *map(str, argv)],
            input=stdin,
            env=env or self.env,
            capture_output=True,
            text=True,
            timeout=60,
        )

    def serve(self, *messages, vault=None, argv=(), env=None):
        target = self.vault if vault is None else vault
        stdin = "".join(msg if isinstance(msg, str) else json.dumps(msg) + "\n" for msg in messages)
        result = self.run_kit("mcp", "--vault", str(target), *argv, stdin=stdin, env=env)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual("", result.stderr)
        return [json.loads(line) for line in result.stdout.splitlines()]

    def call_tool(self, name, arguments, *, vault=None, argv=(), env=None):
        reply, = self.serve(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}},
            vault=vault,
            argv=argv,
            env=env,
        )
        result = reply["result"]
        return result["isError"], json.loads(result["content"][0]["text"])

    def _populate_sample_vault(self):
        (self.vault / "Sessions").mkdir()
        (self.vault / "Projects").mkdir()
        (self.vault / "Writing").mkdir()
        (self.vault / ".coldvault").mkdir()
        (self.vault / ".coldvault" / "hidden.md").write_text("# Hidden\nshould never appear\n", encoding="utf-8")

        (self.vault / "Sessions" / "2026-01-05-alpha-1111.md").write_text(
            "---\n"
            "source: claude-code\n"
            "date: 2026-01-05\n"
            'project: "alpha"\n'
            'session-id: "sess-alpha-1"\n'
            "---\n\n"
            "# Alpha Kickoff\n\n"
            + ("alpha detail line\n" * 40),
            encoding="utf-8",
        )
        (self.vault / "Sessions" / "2026-02-10-beta-2222.md").write_text(
            "---\n"
            "source: codex\n"
            "date: 2026-02-10\n"
            'project: "beta"\n'
            'session-id: "sess-beta-2"\n'
            "---\n\n"
            "# Beta Review\n\n"
            "Short codex note.\n",
            encoding="utf-8",
        )
        (self.vault / "Projects" / "alpha.md").write_text(
            "---\n"
            'repo: "acme/alpha"\n'
            "pushed-at: 2026-03-01T12:00:00Z\n"
            "untrusted: true\n"
            "---\n\n"
            "# alpha\n\n"
            "Untrusted repo summary.\n",
            encoding="utf-8",
        )
        (self.vault / "Writing" / "journal.md").write_text(
            "---\n"
            "title: Field Notes\n"
            "date: 2026-01-20\n"
            "authorship: me\n"
            "tags: [project/beta, journal]\n"
            "---\n\n"
            "Personal thoughts without heading.\n",
            encoding="utf-8",
        )
        (self.vault / "plain.md").write_text(
            "Plain root note with no frontmatter.\nSecond line.\n",
            encoding="utf-8",
        )
        os.utime(self.vault / "plain.md", (1767225600, 1767225600))  # 2026-01-01T00:00:00Z

        # Secret note to verify redaction across stats & list_notes
        (self.vault / "Writing" / "secret.md").write_text(
            f"---\n"
            f"title: Token {SYNTH_TOKEN}\n"
            f"project: {SYNTH_TOKEN}\n"
            f"date: 2026-02-15\n"
            f"---\n\n"
            f"-----BEGIN RSA {SYNTH_KEY_LABEL}-----\n"
            f"hiddenkeymaterialXYZ\n"
            f"-----END RSA {SYNTH_KEY_LABEL}-----\n",
            encoding="utf-8",
        )

        # Outside vault targets + symlinks inside vault
        outside = self.base / "outside"
        outside.mkdir()
        (outside / "escape.md").write_text("# Escaped\n" + ("x" * 5000) + "\n", encoding="utf-8")
        (self.vault / "LinkedNote.md").symlink_to(outside / "escape.md")
        (self.vault / "LinkedDir").symlink_to(outside, target_is_directory=True)

        # FIFO named .md must not block
        os.mkfifo(self.vault / "Projects" / "pipe.md")

        # Invalid UTF-8 note must be counted in skipped_notes without crashing
        (self.vault / "Writing" / "corrupt.md").write_bytes(b"\xff\xfe\x80\x81invalid-utf8")

    def test_cli_stats_handles_unreadable_file_gracefully(self):
        (self.vault / "ok.md").write_text("# OK\nhello\n", encoding="utf-8")
        (self.vault / "bad-utf8.md").write_bytes(b"\xff\xfe\x00\x80")
        unreadable = self.vault / "locked.md"
        unreadable.write_text("# Locked\nsecret\n", encoding="utf-8")
        locked_tested = False
        if hasattr(os, "geteuid") and os.geteuid() != 0:
            os.chmod(unreadable, 0o000)
            locked_tested = True
        try:
            res = self.run_kit("stats", "--vault", str(self.vault), "--json")
            self.assertEqual(0, res.returncode, res.stderr)
            stats = json.loads(res.stdout)
            if locked_tested:
                self.assertEqual(1, stats["total_notes"])
                self.assertEqual(2, stats["skipped_notes"])
            else:
                self.assertEqual(2, stats["total_notes"])
                self.assertEqual(1, stats["skipped_notes"])
        finally:
            if locked_tested:
                os.chmod(unreadable, 0o600)

    def test_cli_stats_json_text_filters_empty_and_errors(self):
        # Empty vault -> exit 0 with zeroed metrics
        empty_res = self.run_kit("stats", "--vault", str(self.vault), "--json")
        self.assertEqual(0, empty_res.returncode, empty_res.stderr)
        empty = json.loads(empty_res.stdout)
        self.assertEqual(1, empty["schema_version"])
        self.assertEqual(0, empty["total_notes"])
        self.assertEqual(0, empty["total_bytes"])
        self.assertEqual(0, empty["total_lines"])
        self.assertEqual(0, empty["skipped_notes"])
        self.assertEqual(0, empty["frontmatter_notes"])
        self.assertEqual(0, empty["untrusted_notes"])
        self.assertIsNone(empty["earliest_date"])
        self.assertIsNone(empty["latest_date"])
        self.assertEqual({}, empty["by_source"])
        self.assertEqual({}, empty["by_project"])
        self.assertFalse(empty["by_project_truncated"])
        self.assertEqual([], empty["largest"])

        empty_text = self.run_kit("stats", "--vault", str(self.vault))
        self.assertEqual(0, empty_text.returncode, empty_text.stderr)
        self.assertIn("Notes: 0 (0 bytes, 0 lines; 0 skipped)", empty_text.stdout)
        self.assertIn("Date range: none", empty_text.stdout)

        # Populate vault with real notes, symlinks, FIFO, hidden files, corrupt UTF-8, secrets
        self._populate_sample_vault()

        res = self.run_kit("stats", "--vault", str(self.vault), "--json", "--top", "3")
        self.assertEqual(0, res.returncode, res.stderr)
        stats = json.loads(res.stdout)
        raw_out = res.stdout

        # Zero host home paths or raw secret tokens in output
        self.assertNotIn(str(self.home), raw_out)
        self.assertNotIn(str(self.vault), raw_out)
        self.assertNotIn(SYNTH_TOKEN, raw_out)
        self.assertNotIn("hiddenkeymaterialXYZ", raw_out)

        # 6 readable regular notes (symlink, hidden, FIFO ignored; corrupt counted in skipped_notes)
        self.assertEqual(1, stats["schema_version"])
        self.assertEqual(6, stats["total_notes"])
        self.assertEqual(1, stats["skipped_notes"])
        self.assertEqual(5, stats["frontmatter_notes"])
        self.assertEqual(1, stats["untrusted_notes"])
        self.assertEqual("2026-01-01T00:00:00Z", stats["earliest_date"])
        self.assertEqual("2026-03-01T12:00:00Z", stats["latest_date"])
        self.assertGreater(stats["total_bytes"], 0)
        self.assertGreater(stats["total_lines"], 40)

        # Source breakdown includes claude-code, codex, github, local, Writing, root
        self.assertEqual(1, stats["by_source"]["claude-code"]["count"])
        self.assertEqual(1, stats["by_source"]["codex"]["count"])
        self.assertEqual(1, stats["by_source"]["github"]["count"])
        self.assertEqual(1, stats["by_source"]["local"]["count"])
        self.assertEqual(1, stats["by_source"]["root"]["count"])
        self.assertEqual(1, stats["by_source"]["Writing"]["count"])

        # Project breakdown includes alpha (session + github repo) and beta (session + tag)
        self.assertEqual(2, stats["by_project"]["alpha"]["count"])
        self.assertEqual(2, stats["by_project"]["beta"]["count"])
        self.assertNotIn(SYNTH_TOKEN, stats["by_project"])

        # Top 3 largest notes, strictly sorted by bytes desc, no escaped symlink note
        self.assertEqual(3, len(stats["largest"]))
        self.assertEqual("Sessions/2026-01-05-alpha-1111.md", stats["largest"][0]["path"])
        for entry in stats["largest"]:
            self.assertEqual({"path", "bytes", "lines", "source", "project", "date"}, set(entry))
            self.assertNotIn("Linked", entry["path"])
            self.assertNotIn("escape", entry["path"])

        # Text mode renders readable table without host paths or secrets
        text_res = self.run_kit("stats", "--vault", str(self.vault), "--top", "2")
        self.assertEqual(0, text_res.returncode, text_res.stderr)
        self.assertIn("Vault stats", text_res.stdout)
        self.assertIn("Notes: 6", text_res.stdout)
        self.assertIn("1 skipped", text_res.stdout)
        self.assertIn("By source:", text_res.stdout)
        self.assertIn("By project:", text_res.stdout)
        self.assertIn("Largest notes (top 2):", text_res.stdout)
        self.assertNotIn(str(self.vault), text_res.stdout)
        self.assertNotIn(SYNTH_TOKEN, text_res.stdout)

        # Repeatable --source, --project, --since, --until filters
        filtered = json.loads(
            self.run_kit(
                "stats", "--vault", str(self.vault), "--json",
                "--source", "claude-code", "--source", "codex",
                "--since", "2026-01-01", "--until", "2026-02-15",
            ).stdout
        )
        self.assertEqual(2, filtered["total_notes"])
        self.assertEqual({"claude-code", "codex"}, set(filtered["by_source"]))

        by_proj = json.loads(
            self.run_kit(
                "stats", "--vault", str(self.vault), "--json",
                "--project", "alpha", "--since", "2026-02-01",
            ).stdout
        )
        self.assertEqual(1, by_proj["total_notes"])
        self.assertEqual(["Projects/alpha.md"], [item["path"] for item in by_proj["largest"]])
        self.assertEqual(1, by_proj["untrusted_notes"])

        # Invalid CLI args exit 2 with schema_version=1 in --json mode
        not_a_dir = self.base / "file.txt"
        not_a_dir.write_text("hi", encoding="utf-8")
        bad_invocations = [
            ("--vault", str(self.base / "missing")),
            ("--vault", str(not_a_dir)),
            ("--vault", str(self.vault), "--top", "0"),
            ("--vault", str(self.vault), "--top", "-3"),
            ("--vault", str(self.vault), "--top", "101"),
            ("--vault", str(self.vault), "--since", "2026-02-30"),
            ("--vault", str(self.vault), "--until", "not-a-date"),
            ("--vault", str(self.vault), "--since", "2026-03-01", "--until", "2026-01-01"),
            ("--vault", str(self.vault), "--source", "  "),
        ]
        for extra in bad_invocations:
            with self.subTest(args=extra):
                bad = self.run_kit("stats", *extra, "--json")
                self.assertEqual(2, bad.returncode, bad.stdout + bad.stderr)
                err = json.loads(bad.stdout)
                self.assertEqual(1, err["schema_version"])
                self.assertIn("error", err)

    def test_mcp_tools_list_vault_stats_and_list_notes(self):
        self._populate_sample_vault()

        # Verify tools/list exposes all 8 strictly read-only tools
        listed, = self.serve({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        tools = {tool["name"]: tool for tool in listed["result"]["tools"]}
        self.assertEqual({"search_vault", "fetch_session", "read_note", "vault_stats", "list_notes", "vault_doctor", "vault_verify", "vault_links"}, set(tools))
        for tool in tools.values():
            self.assertTrue(tool["annotations"]["readOnlyHint"])
            self.assertFalse(tool["annotations"]["destructiveHint"])
            self.assertTrue(tool["annotations"]["idempotentHint"])
            self.assertFalse(tool["annotations"]["openWorldHint"])

        # vault_stats matches CLI stats --json payload
        cli_stats = json.loads(self.run_kit("stats", "--vault", str(self.vault), "--json", "--top", "5").stdout)
        failed, mcp_stats = self.call_tool("vault_stats", {"top": 5})
        self.assertFalse(failed)
        self.assertEqual(cli_stats, mcp_stats)

        # vault_stats with list filters
        failed, multi = self.call_tool(
            "vault_stats",
            {"source": ["claude-code", "github"], "project": ["alpha"]},
        )
        self.assertFalse(failed)
        self.assertEqual(2, multi["total_notes"])
        self.assertEqual(1, multi["untrusted_notes"])
        self.assertEqual({"claude-code", "github"}, set(multi["by_source"]))

        # list_notes: date_desc (default)
        failed, desc_page = self.call_tool("list_notes", {})
        self.assertFalse(failed)
        self.assertEqual(6, desc_page["total"])
        self.assertEqual(0, desc_page["offset"])
        self.assertEqual(25, desc_page["limit"])
        self.assertFalse(desc_page["has_more"])
        self.assertIsNone(desc_page["next_offset"])
        self.assertFalse(desc_page["truncated"])
        expected_desc = [
            "Projects/alpha.md",                   # 2026-03-01T12:00:00Z
            "Writing/secret.md",                   # 2026-02-15
            "Sessions/2026-02-10-beta-2222.md",    # 2026-02-10
            "Writing/journal.md",                  # 2026-01-20
            "Sessions/2026-01-05-alpha-1111.md",   # 2026-01-05
            "plain.md",                            # 2026-01-01T00:00:00Z (mtime)
        ]
        self.assertEqual(expected_desc, [n["path"] for n in desc_page["notes"]])

        # Verify fields, title extraction, redaction, and untrusted flag
        by_path = {n["path"]: n for n in desc_page["notes"]}
        for item in desc_page["notes"]:
            self.assertEqual({"path", "title", "date", "bytes", "source", "project", "untrusted"}, set(item))
        self.assertEqual("Field Notes", by_path["Writing/journal.md"]["title"])
        self.assertEqual("Alpha Kickoff", by_path["Sessions/2026-01-05-alpha-1111.md"]["title"])
        self.assertEqual("plain", by_path["plain.md"]["title"])
        self.assertTrue(by_path["Projects/alpha.md"]["untrusted"])
        self.assertFalse(by_path["Writing/journal.md"]["untrusted"])
        self.assertNotIn(SYNTH_TOKEN, json.dumps(desc_page))
        self.assertEqual("Token [REDACTED]", by_path["Writing/secret.md"]["title"])

        # Secret must not act as a project filter oracle
        failed, oracle = self.call_tool("list_notes", {"project": SYNTH_TOKEN})
        self.assertFalse(failed)
        self.assertEqual([], oracle["notes"])

        # list_notes: date_asc, path, size_desc
        failed, asc_page = self.call_tool("list_notes", {"sort": "date_asc"})
        self.assertFalse(failed)
        self.assertEqual(list(reversed(expected_desc)), [n["path"] for n in asc_page["notes"]])

        failed, path_page = self.call_tool("list_notes", {"sort": "path"})
        self.assertFalse(failed)
        self.assertEqual(sorted(expected_desc), [n["path"] for n in path_page["notes"]])

        failed, size_page = self.call_tool("list_notes", {"sort": "size_desc"})
        self.assertFalse(failed)
        self.assertEqual("Sessions/2026-01-05-alpha-1111.md", size_page["notes"][0]["path"])
        sizes = [n["bytes"] for n in size_page["notes"]]
        self.assertEqual(sizes, sorted(sizes, reverse=True))

        # Pagination: walk pages of limit=2 via next_offset
        walked = []
        offset = 0
        while True:
            failed, page = self.call_tool("list_notes", {"sort": "path", "limit": 2, "offset": offset})
            self.assertFalse(failed)
            self.assertEqual(6, page["total"])
            self.assertFalse(page["truncated"])
            walked.extend(n["path"] for n in page["notes"])
            if not page["has_more"]:
                self.assertIsNone(page["next_offset"])
                break
            self.assertEqual(offset + len(page["notes"]), page["next_offset"])
            offset = page["next_offset"]
        self.assertEqual(sorted(expected_desc), walked)

        # Out-of-range offset returns empty list cleanly
        failed, past_end = self.call_tool("list_notes", {"offset": 50})
        self.assertFalse(failed)
        self.assertEqual([], past_end["notes"])
        self.assertFalse(past_end["has_more"])
        self.assertIsNone(past_end["next_offset"])

        # Budget truncation: small --max-output-chars truncates cleanly and preserves pagination continuity
        budget_walked = []
        offset = 0
        saw_truncated = False
        while True:
            failed, page = self.call_tool(
                "list_notes",
                {"sort": "path", "limit": 25, "offset": offset},
                argv=("--max-output-chars", "512"),
            )
            self.assertFalse(failed)
            self.assertLessEqual(len(json.dumps(page, ensure_ascii=False)), 512)
            self.assertGreater(len(page["notes"]), 0)
            if page["truncated"]:
                saw_truncated = True
            budget_walked.extend(n["path"] for n in page["notes"])
            if not page["has_more"]:
                break
            offset = page["next_offset"]
        self.assertTrue(saw_truncated)
        self.assertEqual(sorted(expected_desc), budget_walked)

        # vault_stats stays within small --max-output-chars budget without failing
        failed, small_stats = self.call_tool("vault_stats", {"top": 5}, argv=("--max-output-chars", "512"))
        self.assertFalse(failed)
        self.assertEqual(6, small_stats["total_notes"])
        self.assertLessEqual(len(json.dumps(small_stats, ensure_ascii=False)), 512)

        # list_notes with filters
        failed, filtered_list = self.call_tool(
            "list_notes",
            {"source": ["codex", "local"], "project": "beta", "since": "2026-01-15", "until": "2026-02-15"},
        )
        self.assertFalse(failed)
        self.assertEqual(
            ["Sessions/2026-02-10-beta-2222.md", "Writing/journal.md"],
            [n["path"] for n in filtered_list["notes"]],
        )

    def test_mcp_strict_validation_and_oversized_frame_recovery(self):
        (self.vault / "a.md").write_text("# A\nhello\n", encoding="utf-8")

        bad_tool_calls = [
            ("vault_stats", {"extra": 1}),
            ("vault_stats", {"top": True}),
            ("vault_stats", {"top": False}),
            ("vault_stats", {"top": 0}),
            ("vault_stats", {"top": 51}),
            ("vault_stats", {"source": True}),
            ("vault_stats", {"source": ""}),
            ("vault_stats", {"source": []}),
            ("vault_stats", {"source": [True]}),
            ("vault_stats", {"project": 123}),
            ("vault_stats", {"since": "2026-02-30"}),
            ("vault_stats", {"until": True}),
            ("vault_stats", {"since": "2026-03-01", "until": "2026-01-01"}),
            ("list_notes", {"unknown_key": "x"}),
            ("list_notes", {"sort": "invalid"}),
            ("list_notes", {"sort": True}),
            ("list_notes", {"sort": None}),
            ("list_notes", {"limit": True}),
            ("list_notes", {"limit": 0}),
            ("list_notes", {"limit": 101}),
            ("list_notes", {"offset": False}),
            ("list_notes", {"offset": -1}),
            ("list_notes", {"source": [""]}),
            ("list_notes", {"project": [1]}),
            ("list_notes", {"since": "bad-date"}),
        ]
        bad_messages = [
            {"jsonrpc": "2.0", "id": index, "method": "tools/call", "params": {"name": tool_name, "arguments": bad_args}}
            for index, (tool_name, bad_args) in enumerate(bad_tool_calls, 1)
        ]
        bad_replies = self.serve(*bad_messages)
        self.assertEqual(len(bad_tool_calls), len(bad_replies))
        for (tool_name, bad_args), reply in zip(bad_tool_calls, bad_replies):
            with self.subTest(tool=tool_name, args=bad_args):
                self.assertTrue(reply["result"]["isError"], reply)
                payload = json.loads(reply["result"]["content"][0]["text"])
                self.assertIn("error", payload)

        # Protocol-level -32602 for falsy non-dict params/arguments + oversized frame recovery
        replies = self.serve(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": []},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "vault_stats", "arguments": []}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "list_notes", "arguments": False}},
            "z" * (1024 * 1024 + 32) + "\n",
            {"jsonrpc": "2.0", "id": 4, "method": "ping"},
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "vault_stats", "arguments": {}}},
        )
        self.assertEqual(-32602, replies[0]["error"]["code"])
        self.assertEqual(-32602, replies[1]["error"]["code"])
        self.assertEqual(-32602, replies[2]["error"]["code"])
        self.assertEqual(-32600, replies[3]["error"]["code"])
        self.assertEqual({"jsonrpc": "2.0", "id": 4, "result": {}}, replies[4])
        self.assertFalse(replies[5]["result"]["isError"])
        self.assertEqual(1, json.loads(replies[5]["result"]["content"][0]["text"])["total_notes"])

    def test_zero_disk_writes_in_fresh_home_and_vault(self):
        (self.vault / "Sessions").mkdir()
        (self.vault / "Sessions" / "2026-01-02-demo-abc.md").write_text(
            "---\nsource: claude-code\ndate: 2026-01-02\nproject: demo\nsession-id: demo-1\n---\n\n# Demo\n\nneedle word\n",
            encoding="utf-8",
        )
        before_vault = _tree_snapshot(self.vault)

        # 1. Fresh HOME with no XDG_CACHE_HOME override: stats, vault_stats, list_notes, fetch_session write ZERO files anywhere
        fresh_home = self.base / "fresh-home-1"
        fresh_home.mkdir()
        fresh_env = {"HOME": str(fresh_home), "PATH": os.environ.get("PATH", ""), "PYTHONDONTWRITEBYTECODE": "1"}

        cli_res = self.run_kit("stats", "--vault", str(self.vault), "--json", env=fresh_env)
        self.assertEqual(0, cli_res.returncode, cli_res.stderr)
        replies = self.serve(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "vault_stats", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "list_notes", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "fetch_session", "arguments": {"path_or_id": "demo-1"}}},
            env=fresh_env,
        )
        self.assertTrue(all(not r["result"]["isError"] for r in replies))
        self.assertEqual([], _tree_snapshot(fresh_home))
        self.assertEqual(before_vault, _tree_snapshot(self.vault))

        # 2. With fresh empty HOME and XDG_CACHE_HOME UNSET, calling search_vault leaves the vault 100% unchanged
        #    and only creates its documented FTS5 cache under ~/.cache/coldvault/mcp-v1/
        fresh_home_search = self.base / "fresh-home-search"
        fresh_home_search.mkdir()
        search_env = {"HOME": str(fresh_home_search), "PATH": os.environ.get("PATH", ""), "PYTHONDONTWRITEBYTECODE": "1"}
        self.assertNotIn("XDG_CACHE_HOME", search_env)
        search_replies = self.serve(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "search_vault", "arguments": {"query": "needle"}}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "fetch_session", "arguments": {"path_or_id": "demo-1"}}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "vault_stats", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "list_notes", "arguments": {}}},
            env=search_env,
        )
        self.assertTrue(all(not r["result"]["isError"] for r in search_replies))
        self.assertEqual(before_vault, _tree_snapshot(self.vault))
        home_entries = _tree_snapshot(fresh_home_search)
        for kind, rel_path in home_entries:
            self.assertTrue(
                rel_path in (".cache", ".cache/coldvault", ".cache/coldvault/mcp-v1")
                or rel_path.startswith(".cache/coldvault/mcp-v1/"),
                f"unexpected {kind} created in HOME: {rel_path}",
            )
        if any(kind == "file" for kind, _ in home_entries):
            self.assertTrue((fresh_home_search / ".cache" / "coldvault" / "mcp-v1" / "search.sqlite").is_file())

    def test_list_notes_long_paths_make_forward_progress_under_small_budget(self):
        long_dir = "d" * 240
        long_stem_1 = "a" * 235
        long_stem_2 = "b" * 235
        (self.vault / long_dir).mkdir()
        rel_1 = f"{long_dir}/{long_stem_1}.md"
        (self.vault / rel_1).write_text("# Long Path One\nbody one\n", encoding="utf-8")

        def raw_list_call(args, *, vault=None, budget="512"):
            reply, = self.serve(
                {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "list_notes", "arguments": args}},
                vault=vault,
                argv=("--max-output-chars", str(budget)),
            )
            result = reply["result"]
            raw_text = result["content"][0]["text"]
            return result["isError"], raw_text, json.loads(raw_text)

        # 1a. Single 479-char path at --max-output-chars 512: NEVER exceeds 512, omits oversized & terminates cleanly
        failed, raw_text, single = raw_list_call({"offset": 0}, budget=512)
        self.assertFalse(failed)
        self.assertLessEqual(len(raw_text), 512)
        self.assertEqual(1, single["total"])
        self.assertEqual([], single["notes"])
        self.assertEqual(1, single["omitted_oversized"])
        self.assertFalse(single["has_more"])
        self.assertIsNone(single["next_offset"])
        self.assertTrue(single["truncated"])

        # 1b. Two 479-char paths at --max-output-chars 512: strictly advances offset 0 -> 1 -> done without looping
        rel_2 = f"{long_dir}/{long_stem_2}.md"
        (self.vault / rel_2).write_text("# Long Path Two\nbody two\n", encoding="utf-8")
        pages = []
        offset = 0
        for _ in range(5):
            failed, raw_text, page = raw_list_call({"sort": "path", "offset": offset}, budget=512)
            self.assertFalse(failed)
            self.assertLessEqual(len(raw_text), 512)
            self.assertEqual(2, page["total"])
            self.assertEqual([], page["notes"])
            self.assertEqual(1, page["omitted_oversized"])
            self.assertTrue(page["truncated"])
            pages.append(page)
            if not page["has_more"]:
                self.assertIsNone(page["next_offset"])
                break
            self.assertGreater(page["next_offset"], offset)
            offset = page["next_offset"]
        else:
            self.fail("pagination failed to terminate")
        self.assertEqual(2, len(pages))
        self.assertEqual(1, pages[0]["next_offset"])
        self.assertFalse(pages[1]["has_more"])

        # 1c. A normal note after two 479-char notes IS reached and returned on the following page
        (self.vault / "z-normal.md").write_text("# Normal Note\nnormal body\n", encoding="utf-8")
        collected = []
        offset = 0
        for _ in range(6):
            failed, raw_text, page = raw_list_call({"sort": "path", "offset": offset}, budget=512)
            self.assertFalse(failed)
            self.assertLessEqual(len(raw_text), 512)
            collected.extend(n["path"] for n in page["notes"])
            if not page["has_more"]:
                self.assertIsNone(page["next_offset"])
                break
            self.assertGreater(page["next_offset"], offset)
            offset = page["next_offset"]
        else:
            self.fail("pagination with trailing normal note failed to terminate")
        self.assertEqual(["z-normal.md"], collected)

        # 2. Same 479-char note at --max-output-chars 1024 (where path fits): returned with len <= 1024 & fetchable
        failed, raw_text, wide = raw_list_call({"sort": "path", "offset": 0, "limit": 1}, budget=1024)
        self.assertFalse(failed)
        self.assertLessEqual(len(raw_text), 1024)
        self.assertEqual(1, len(wide["notes"]))
        self.assertEqual(rel_1, wide["notes"][0]["path"])
        failed, fetched = self.call_tool("fetch_session", {"path_or_id": wide["notes"][0]["path"]})
        self.assertFalse(failed)
        self.assertIn("body one", fetched["content"])

        # 3a. Note with 200-char title at --max-output-chars 512 compacts title so note IS returned with len <= 512
        title_vault = self.base / "title-vault"
        title_vault.mkdir()
        (title_vault / ("s" * 100)).mkdir()
        short_rel = f"{'s' * 100}/note.md"
        (title_vault / short_rel).write_text(f"---\ntitle: {'T' * 200}\n---\nbody\n", encoding="utf-8")
        failed, raw_text, compacted = raw_list_call({"offset": 0}, vault=title_vault, budget=512)
        self.assertFalse(failed)
        self.assertLessEqual(len(raw_text), 512)
        self.assertEqual(1, len(compacted["notes"]))
        self.assertEqual(short_rel, compacted["notes"][0]["path"])
        self.assertGreater(len(compacted["notes"][0]["title"]), 0)
        self.assertLess(len(compacted["notes"][0]["title"]), 200)
        self.assertFalse(compacted["has_more"])
        self.assertIsNone(compacted["next_offset"])
        self.assertTrue(compacted["truncated"])

        # 3b. Medium 208-char path (whose 200-char folder source also pushes over 512) compacts source and keeps path intact
        med_vault = self.base / "med-vault"
        med_vault.mkdir()
        (med_vault / ("m" * 200)).mkdir()
        med_rel = f"{'m' * 200}/note.md"
        (med_vault / med_rel).write_text(f"---\ntitle: {'Q' * 200}\n---\nmedium body\n", encoding="utf-8")
        failed, raw_text, med_page = raw_list_call({"offset": 0}, vault=med_vault, budget=512)
        self.assertFalse(failed)
        self.assertLessEqual(len(raw_text), 512)
        self.assertEqual(1, len(med_page["notes"]))
        self.assertEqual(med_rel, med_page["notes"][0]["path"])
        self.assertTrue(med_page["truncated"])
        failed, med_fetched = self.call_tool("fetch_session", {"path_or_id": med_rel}, vault=med_vault)
        self.assertFalse(failed)
        self.assertIn("medium body", med_fetched["content"])

    def test_mcp_closed_stdout_pipe_exits_zero_with_empty_stderr(self):
        # Create a note large enough that multiple replies overflow OS pipe buffers reliably
        (self.vault / "big.md").write_text("# Big\n" + ("alpha beta gamma " * 1500) + "\n", encoding="utf-8")
        proc = subprocess.Popen(
            [sys.executable, str(KIT), "mcp", "--vault", str(self.vault)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=self.env,
        )
        try:
            # Close stdout reader BEFORE sending requests that write replies -> triggers BrokenPipeError
            proc.stdout.close()
            batch = "".join(
                json.dumps({
                    "jsonrpc": "2.0",
                    "id": i,
                    "method": "tools/call",
                    "params": {"name": "fetch_session", "arguments": {"path_or_id": "big.md", "max_chars": 20000}},
                }) + "\n"
                for i in range(1, 30)
            ).encode("utf-8")
            try:
                proc.stdin.write(batch)
                proc.stdin.flush()
            except BrokenPipeError:
                pass
            finally:
                proc.stdin.close()
            returncode = proc.wait(timeout=20)
            stderr = proc.stderr.read().decode("utf-8", errors="replace")
        finally:
            proc.stderr.close()
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
        self.assertEqual(0, returncode, f"expected exit 0 on closed stdout pipe, got {returncode}; stderr={stderr!r}")
        self.assertEqual("", stderr)

    def test_mcp_unexpected_exception_returns_sanitized_error_and_stays_alive(self):
        (self.vault / "ok.md").write_text("# Ok\nhealthy note\n", encoding="utf-8")
        (self.vault / "weird.md").write_bytes(b"---\ntitle: \"unterminated\n---\n\xff\xfe\n")
        os.mkfifo(self.vault / "fifo.md")

        # 1. Real malformed vault files never crash the server and subsequent ping succeeds
        replies = self.serve(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "vault_stats", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "list_notes", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "fetch_session", "arguments": {"path_or_id": "weird.md"}}},
            {"jsonrpc": "2.0", "id": 4, "method": "ping"},
        )
        self.assertFalse(replies[0]["result"]["isError"])
        self.assertEqual(1, json.loads(replies[0]["result"]["content"][0]["text"])["skipped_notes"])
        self.assertFalse(replies[1]["result"]["isError"])
        self.assertTrue(replies[2]["result"]["isError"])
        self.assertEqual({"jsonrpc": "2.0", "id": 4, "result": {}}, replies[3])

        # 2. Unexpected internal Exception in a tool handler returns sanitized isError without host path or traceback,
        #    and the server stays alive to answer a subsequent ping
        script = (
            "import sys, coldvault\n"
            "def boom(*args, **kwargs):\n"
            "    raise RuntimeError('corrupt internal state at ' + sys.argv[1])\n"
            "coldvault._vault_stats_data = boom\n"
            "sys.argv = [sys.argv[0], 'mcp', '--vault', sys.argv[1]]\n"
            "coldvault.main()\n"
        )
        requests = "".join(
            json.dumps(msg) + "\n"
            for msg in (
                {"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "vault_stats", "arguments": {}}},
                {"jsonrpc": "2.0", "id": 11, "method": "ping"},
            )
        )
        result = subprocess.run(
            [sys.executable, "-c", script, str(self.vault)],
            cwd=KIT.parent,
            input=requests,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual("", result.stderr)
        err_reply, ping_reply = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual(10, err_reply["id"])
        self.assertTrue(err_reply["result"]["isError"])
        err_payload = json.loads(err_reply["result"]["content"][0]["text"])
        self.assertEqual({"error": "cannot read the vault (RuntimeError)"}, err_payload)
        self.assertNotIn(str(self.vault), json.dumps(err_reply))
        self.assertEqual({"jsonrpc": "2.0", "id": 11, "result": {}}, ping_reply)


if __name__ == "__main__":
    unittest.main()
