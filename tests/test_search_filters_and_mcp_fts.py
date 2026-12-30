import contextlib
import errno
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

CLI = Path(__file__).resolve().parents[1] / "coldvault.py"
SECRET = "ghp_" + "c" * 36
KEY = "PRIVATE" + " KEY"


class SearchFilterTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.vault = self.base / "vault"
        self.vault.mkdir()
        self.env = {
            **os.environ,
            "HOME": str(self.base),
            "XDG_CACHE_HOME": str(self.base / "cache"),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        self.env.pop("GITHUB_TOKEN", None)

    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, str(CLI), *args],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def search_json(self, *args, code=0):
        result = self.run_cli("search", *args, "--vault", str(self.vault), "--json")
        self.assertEqual(code, result.returncode, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def _populate_fixture_vault(self):
        (self.vault / "Sessions").mkdir()
        (self.vault / "Projects").mkdir()
        (self.vault / "Imported" / "atlas").mkdir(parents=True)
        (self.vault / "Writing").mkdir()

        (self.vault / "Sessions" / "2026-01-10-garden-a.md").write_text(
            '---\nsource: claude-code\ndate: 2026-01-10\nproject: "My Garden"\nsession-id: sess-a\n'
            'imported-at: 2026-01-20T09:00:00Z\n---\n'
            "Storage headroom alert on primary volume.\n",
            encoding="utf-8",
        )
        (self.vault / "Sessions" / "2026-01-15-rocket-b.md").write_text(
            '---\nsource: codex\ndate: 2026-01-15\nproject: "rocket"\nsession-id: sess-b\n'
            'imported-at: 2026-01-16T12:00:00Z\n---\n'
            "Storage volume compaction and telemetry snapshot.\n",
            encoding="utf-8",
        )
        (self.vault / "Projects" / "my-garden.md").write_text(
            '---\nrepo: "example/my-garden"\npushed-at: 2026-01-12T15:30:00Z\nuntrusted: true\n---\n'
            "Storage notes for the garden repo.\n",
            encoding="utf-8",
        )
        (self.vault / "Projects" / "nebula (Coldvault).md").write_text(
            "# Nebula\nStorage blueprint for nebula.\n",
            encoding="utf-8",
        )
        nebula_mtime = 1767225600  # 2026-01-01T00:00:00Z
        os.utime(self.vault / "Projects" / "nebula (Coldvault).md", (nebula_mtime, nebula_mtime))
        (self.vault / "Imported" / "atlas" / "guide.md").write_text(
            '---\nimported-at: 2026-01-18T08:00:00Z\ncoldvault-source-path: "atlas/guide.md"\n---\n'
            "Storage guide for atlas deployment.\n",
            encoding="utf-8",
        )
        (self.vault / "Writing" / "plan.md").write_text(
            "---\nauthorship: me\ntags:\n  - project/orchid\n  - notes\n---\n"
            "Storage plan for orchid release.\n",
            encoding="utf-8",
        )
        # Set deterministic mtime on Writing/plan.md (no frontmatter date -> falls back to mtime)
        mtime = 1768953600  # 2026-01-21T00:00:00Z
        os.utime(self.vault / "Writing" / "plan.md", (mtime, mtime))

        (self.vault / "Writing" / "inline-tags.md").write_text(
            '---\nauthorship: me\ndate: 2026-01-22\ntags: [planning, "#project/cobalt"]\n---\n'
            "Storage checklist for cobalt.\n",
            encoding="utf-8",
        )

    def test_source_filter_single_repeatable_folder_and_inferred_sources(self):
        self._populate_fixture_vault()

        claude_only = self.search_json("storage", "--source", "claude-code")
        self.assertEqual(["Sessions/2026-01-10-garden-a.md"], [h["path"] for h in claude_only["hits"]])

        github_only = self.search_json("storage", "--source", "GITHUB")
        self.assertEqual(["Projects/my-garden.md"], [h["path"] for h in github_only["hits"]])

        local_only = self.search_json("storage", "--source", "local")
        self.assertEqual(
            {"Writing/plan.md", "Writing/inline-tags.md"},
            {h["path"] for h in local_only["hits"]},
        )

        notes_only = self.search_json("storage", "--source", "notes")
        self.assertEqual(["Imported/atlas/guide.md"], [h["path"] for h in notes_only["hits"]])

        folder_only = self.search_json("storage", "--source", "Projects")
        self.assertEqual(
            {"Projects/my-garden.md", "Projects/nebula (Coldvault).md"},
            {h["path"] for h in folder_only["hits"]},
        )

        multi = self.search_json("storage", "--source", "claude-code", "--source", "codex")
        self.assertEqual(
            {"Sessions/2026-01-10-garden-a.md", "Sessions/2026-01-15-rocket-b.md"},
            {h["path"] for h in multi["hits"]},
        )

    def test_project_filter_matches_frontmatter_slug_repo_tags_and_folders(self):
        self._populate_fixture_vault()

        by_slug = self.search_json("storage", "--project", "my-garden")
        self.assertEqual(
            {"Sessions/2026-01-10-garden-a.md", "Projects/my-garden.md"},
            {h["path"] for h in by_slug["hits"]},
        )

        by_spaced = self.search_json("storage", "--project", "My Garden")
        self.assertEqual(
            {"Sessions/2026-01-10-garden-a.md", "Projects/my-garden.md"},
            {h["path"] for h in by_spaced["hits"]},
        )

        by_repo = self.search_json("storage", "--project", "example/my-garden")
        self.assertEqual(["Projects/my-garden.md"], [h["path"] for h in by_repo["hits"]])

        by_copy_stem = self.search_json("storage", "--project", "nebula")
        self.assertEqual(["Projects/nebula (Coldvault).md"], [h["path"] for h in by_copy_stem["hits"]])

        by_subfolder = self.search_json("storage", "--project", "atlas")
        self.assertEqual(["Imported/atlas/guide.md"], [h["path"] for h in by_subfolder["hits"]])

        by_block_tag = self.search_json("storage", "--project", "orchid")
        self.assertEqual(["Writing/plan.md"], [h["path"] for h in by_block_tag["hits"]])

        by_inline_tag = self.search_json("storage", "--project", "cobalt")
        self.assertEqual(["Writing/inline-tags.md"], [h["path"] for h in by_inline_tag["hits"]])

        multi = self.search_json("storage", "--project", "rocket", "--project", "orchid")
        self.assertEqual(
            {"Sessions/2026-01-15-rocket-b.md", "Writing/plan.md"},
            {h["path"] for h in multi["hits"]},
        )

    def test_project_filter_honors_custom_projects_folder(self):
        (self.vault / ".coldvault").mkdir()
        (self.vault / ".coldvault" / "folders.json").write_text(
            json.dumps({"projects": "Repos", "sessions": "Chats", "imported": "Docs"}),
            encoding="utf-8",
        )
        (self.vault / "Repos").mkdir()
        (self.vault / "Repos" / "comet.md").write_text("# Comet\nStorage note for comet.\n", encoding="utf-8")
        found = self.search_json("storage", "--project", "comet")
        self.assertEqual(["Repos/comet.md"], [h["path"] for h in found["hits"]])

    def test_since_and_until_inclusive_dates_timestamps_and_mtime_fallback(self):
        self._populate_fixture_vault()

        # Sessions/2026-01-10-garden-a.md has date 2026-01-10 (precedence over imported-at 2026-01-20)
        window = self.search_json("storage", "--since", "2026-01-12", "--until", "2026-01-18")
        self.assertEqual(
            {
                "Projects/my-garden.md",
                "Sessions/2026-01-15-rocket-b.md",
                "Imported/atlas/guide.md",
            },
            {h["path"] for h in window["hits"]},
        )

        # Exact timestamp bounds with offset and fractional seconds (Python 3.9+ safe)
        exact_repo = self.search_json(
            "storage",
            "--since", "2026-01-12T10:30:00.0-05:00",
            "--until", "2026-01-12T15:30:00.5Z",
        )
        self.assertEqual(["Projects/my-garden.md"], [h["path"] for h in exact_repo["hits"]])

        # mtime fallback on Writing/plan.md (2026-01-21T00:00:00Z)
        mtime_hit = self.search_json("storage", "--since", "2026-01-21", "--until", "2026-01-21")
        self.assertEqual(["Writing/plan.md"], [h["path"] for h in mtime_hit["hits"]])

        # Boundary exclusion
        empty = self.search_json("storage", "--since", "2026-02-01", code=1)
        self.assertEqual({"schema_version": 1, "hits": []}, empty)

    def test_any_bm25_or_ranking_and_limit_and_no_fts5_fallback(self):
        (self.vault / "both.md").write_text(
            "nvme thermal alert event logged today\n",
            encoding="utf-8",
        )
        (self.vault / "only-rare.md").write_text(
            "thermal alert event logged today once\n",
            encoding="utf-8",
        )
        for index in range(6):
            (self.vault / f"common-{index}.md").write_text(
                f"nvme status check event logged {index}\n",
                encoding="utf-8",
            )

        # Default AND misses partial matches when a query word is absent everywhere
        self.assertEqual(
            {"schema_version": 1, "hits": []},
            self.search_json("nvme thermal nonexistent", code=1),
        )

        # --any returns BM25-ranked OR hits: note with both terms ranks #1, rarer term beats common term
        any_hits = self.search_json("nvme thermal nonexistent", "--any")
        paths = [h["path"] for h in any_hits["hits"]]
        self.assertEqual("both.md", paths[0])
        self.assertEqual("only-rare.md", paths[1])
        self.assertEqual(8, len(paths))

        # --limit caps lines cleanly in both JSON and plain text
        limited = self.search_json("nvme thermal nonexistent", "--any", "--limit", "2")
        self.assertEqual(["both.md", "only-rare.md"], [h["path"] for h in limited["hits"]])

        plain = self.run_cli("search", "nvme thermal nonexistent", "--vault", str(self.vault), "--any", "--limit", "2")
        self.assertEqual(0, plain.returncode, plain.stderr)
        plain_lines = plain.stdout.splitlines()
        self.assertEqual(2, len(plain_lines))
        self.assertTrue(plain_lines[0].startswith("both.md:1:"))
        self.assertTrue(plain_lines[1].startswith("only-rare.md:1:"))

        # Fallback without FTS5 also honors --any ranking and --limit
        script = """import sqlite3, sys
connect = sqlite3.connect
class WithoutFts5(sqlite3.Connection):
    def execute(self, sql, parameters=()):
        if "USING fts5" in sql:
            raise sqlite3.OperationalError("no such module: fts5")
        return super().execute(sql, parameters)
sqlite3.connect = lambda *args, **kwargs: connect(*args, factory=WithoutFts5, **kwargs)
import coldvault
sys.argv = [sys.argv[0], 'search', 'nvme thermal nonexistent', '--vault', sys.argv[1], '--any', '--limit', '2', '--json']
coldvault.main()
"""
        fallback = subprocess.run(
            [sys.executable, "-c", script, str(self.vault)],
            cwd=CLI.parent,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(0, fallback.returncode, fallback.stdout + fallback.stderr)
        fb_payload = json.loads(fallback.stdout)
        self.assertEqual(2, len(fb_payload["hits"]))
        self.assertEqual("both.md", fb_payload["hits"][0]["path"])

    def test_invalid_filter_arguments_exit_2_with_json_error(self):
        (self.vault / "note.md").write_text("hello world\n", encoding="utf-8")
        bad_cases = (
            ("--limit", "0"),
            ("--limit", "-3"),
            ("--limit", "abc"),
            ("--since", "2026-02-30"),
            ("--since", "2026-1-5"),
            ("--since", "yesterday"),
            ("--since", "2026-01-15T12:00:00"),
            ("--since", "0001-01-01T00:00:00+01:00"),
            ("--until", "9999-12-31T23:59:59-01:00"),
            ("--since", "2026-01-15T12:00:00+00:60"),
            ("--until", "2026-01-15T12:00:00+24:00"),
            ("--since", "2026-01-15T12:00:00-00:60"),
            ("--until", "not-a-date"),
            ("--since", "2026-02-01", "--until", "2026-01-31"),
            ("--since", "2026-01-15T12:00:00Z", "--until", "2026-01-15T11:59:59Z"),
            ("--source", ""),
            ("--project", "   "),
        )
        for flags in bad_cases:
            with self.subTest(flags=flags):
                payload = self.search_json("hello", *flags, code=2)
                self.assertEqual(1, payload["schema_version"])
                self.assertTrue(payload["error"])
                plain = self.run_cli("search", "hello", "--vault", str(self.vault), *flags)
                self.assertEqual(2, plain.returncode)


class MCPFtsSearchTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.vault = self.base / "vault"
        self.vault.mkdir()
        self.cache = self.base / "cache"
        self.env = {
            **os.environ,
            "HOME": str(self.base),
            "XDG_CACHE_HOME": str(self.cache),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        self.env.pop("GITHUB_TOKEN", None)

    def serve(self, *messages, argv=(), env=None):
        stdin = "".join(message if isinstance(message, str) else json.dumps(message) + "\n" for message in messages)
        result = subprocess.run(
            [sys.executable, str(CLI), "mcp", "--vault", str(self.vault), *argv],
            input=stdin,
            env=env or self.env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(0, result.returncode, result.stderr)
        return [json.loads(line) for line in result.stdout.splitlines()]

    def call(self, name, arguments, argv=(), env=None):
        reply, = self.serve(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}},
            argv=argv,
            env=env,
        )
        result = reply["result"]
        return result["isError"], json.loads(result["content"][0]["text"])

    def test_mcp_schema_filters_and_bm25_any_ranking(self):
        (self.vault / "Sessions").mkdir()
        (self.vault / "Projects").mkdir()
        (self.vault / "Sessions" / "a.md").write_text(
            '---\nsource: claude-code\ndate: 2026-01-10\nproject: "vault-ops"\n---\n'
            "alpha rareterm matched together\n",
            encoding="utf-8",
        )
        (self.vault / "Sessions" / "b.md").write_text(
            '---\nsource: codex\ndate: 2026-01-20\nproject: "other"\n---\n'
            "rareterm only here with extra context words\n",
            encoding="utf-8",
        )
        for index in range(5):
            (self.vault / "Projects" / f"c{index}.md").write_text(
                f"---\nrepo: example/c{index}\npushed-at: 2026-01-12T00:00:00Z\nuntrusted: true\n---\n"
                f"alpha filler {index}\n",
                encoding="utf-8",
            )
        for index in range(6):
            (self.vault / "Projects" / f"bg{index}.md").write_text(
                f"# Background {index}\nUnrelated maintenance note {index}.\n",
                encoding="utf-8",
            )

        listed, = self.serve({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        search_tool = next(t for t in listed["result"]["tools"] if t["name"] == "search_vault")
        props = set(search_tool["inputSchema"]["properties"])
        self.assertEqual({"query", "limit", "source", "project", "since", "until", "any"}, props)

        # Default AND misses when one word is absent
        failed, no_hits = self.call("search_vault", {"query": "alpha rareterm missing"})
        self.assertFalse(failed)
        self.assertEqual([], no_hits["hits"])
        self.assertFalse(no_hits["truncated"])

        # any=True uses FTS5 BM25: note matching both ranks first, rareterm beats common alpha
        failed, any_hits = self.call("search_vault", {"query": "alpha rareterm missing", "any": True})
        self.assertFalse(failed)
        paths = [h["path"] for h in any_hits["hits"]]
        self.assertEqual("Sessions/a.md", paths[0])
        self.assertEqual("Sessions/b.md", paths[1])

        # Filter by project, source, since/until
        failed, by_proj = self.call("search_vault", {"query": "alpha", "project": "vault-ops"})
        self.assertFalse(failed)
        self.assertEqual(["Sessions/a.md"], [h["path"] for h in by_proj["hits"]])

        failed, by_date = self.call(
            "search_vault",
            {"query": "alpha rareterm", "any": True, "since": "2026-01-15", "until": "2026-01-25"},
        )
        self.assertFalse(failed)
        self.assertEqual(["Sessions/b.md"], [h["path"] for h in by_date["hits"]])

        # Strict validation errors in MCP
        for bad_args in (
            {"query": "alpha", "any": "true"},
            {"query": "alpha", "any": 1},
            {"query": "alpha", "since": "2026-02-30"},
            {"query": "alpha", "since": "2026-01-20", "until": "2026-01-10"},
            {"query": "alpha", "source": ""},
            {"query": "alpha", "project": "   "},
        ):
            with self.subTest(bad_args=bad_args):
                failed, payload = self.call("search_vault", bad_args)
                self.assertTrue(failed)
                self.assertIn("error", payload)

    def test_mcp_never_writes_to_vault_redacts_cache_and_tracks_live_edits(self):
        (self.vault / "Notes").mkdir()
        secret_note = self.vault / "Notes" / "secret.md"
        secret_note.write_text(
            f"---\nproject: {SECRET}\n---\n"
            f"token {SECRET}\n-----BEGIN RSA {KEY}-----\nhiddenpayloadXYZ\n-----END RSA {KEY}-----\n"
            "visible cedar line\n",
            encoding="utf-8",
        )
        os.mkfifo(self.vault / "Notes" / "pipe.md")
        outside = self.base / "outside"
        outside.mkdir()
        (outside / "leak.md").write_text("visible cedar outside\n", encoding="utf-8")
        (self.vault / "Notes" / "link.md").symlink_to(outside / "leak.md")

        # Make vault strictly read-only before running MCP
        os.chmod(self.vault / "Notes", 0o555)
        os.chmod(self.vault, 0o555)
        try:
            failed, found = self.call("search_vault", {"query": "cedar"})
            self.assertFalse(failed)
            self.assertEqual(["Notes/secret.md"], [h["path"] for h in found["hits"]])
            self.assertFalse((self.vault / ".coldvault").exists())

            # Secret and private key interior must not leak into output OR into MCP cache DB OR filter oracle
            cache_db = self.cache / "coldvault" / "mcp-v1" / "search.sqlite"
            self.assertTrue(cache_db.is_file())
            raw_db = cache_db.read_bytes()
            self.assertNotIn(SECRET.encode("ascii"), raw_db)
            self.assertNotIn(b"hiddenpayloadXYZ", raw_db)

            failed, secret_query = self.call("search_vault", {"query": "hiddenpayloadXYZ"})
            self.assertFalse(failed)
            self.assertEqual([], secret_query["hits"])

            failed, secret_proj = self.call("search_vault", {"query": "cedar", "project": SECRET})
            self.assertFalse(failed)
            self.assertEqual([], secret_proj["hits"])
        finally:
            os.chmod(self.vault, 0o755)
            os.chmod(self.vault / "Notes", 0o755)

        # Incremental index refresh on add / edit / delete
        added = self.vault / "Notes" / "fresh.md"
        added.write_text("freshly added cedar sprout\n", encoding="utf-8")
        failed, after_add = self.call("search_vault", {"query": "sprout"})
        self.assertFalse(failed)
        self.assertEqual(["Notes/fresh.md"], [h["path"] for h in after_add["hits"]])

        added.write_text("edited willow branch\n", encoding="utf-8")
        failed, after_edit = self.call("search_vault", {"query": "sprout"})
        self.assertFalse(failed)
        self.assertEqual([], after_edit["hits"])
        failed, after_edit_new = self.call("search_vault", {"query": "willow"})
        self.assertFalse(failed)
        self.assertEqual(["Notes/fresh.md"], [h["path"] for h in after_edit_new["hits"]])

        added.unlink()
        failed, after_delete = self.call("search_vault", {"query": "willow"})
        self.assertFalse(failed)
        self.assertEqual([], after_delete["hits"])

    def test_mcp_refuses_symlinked_cache_and_foreign_db_and_falls_back_to_memory_and_scan(self):
        (self.vault / "a.md").write_text("alpha needle one\n", encoding="utf-8")
        (self.vault / "b.md").write_text("beta needle two\n", encoding="utf-8")

        # 1. Symlinked XDG cache -> refuses to follow symlink, uses in-memory FTS5 across calls
        outside = self.base / "outside-cache"
        outside.mkdir()
        self.cache.mkdir()
        (self.cache / "coldvault").symlink_to(outside, target_is_directory=True)
        replies = self.serve(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "search_vault", "arguments": {"query": "alpha"}}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "search_vault", "arguments": {"query": "beta"}}},
        )
        self.assertEqual(["a.md"], [h["path"] for h in json.loads(replies[0]["result"]["content"][0]["text"])["hits"]])
        self.assertEqual(["b.md"], [h["path"] for h in json.loads(replies[1]["result"]["content"][0]["text"])["hits"]])
        self.assertEqual([], list(outside.rglob("*")))

        # 2. Foreign SQLite DB at mcp-v1/search.sqlite -> untouched, falls back to memory FTS5
        (self.cache / "coldvault").unlink()
        mcp_dir = self.cache / "coldvault" / "mcp-v1"
        mcp_dir.mkdir(parents=True)
        foreign = mcp_dir / "search.sqlite"
        with contextlib.closing(sqlite3.connect(str(foreign))) as db:
            db.execute("CREATE TABLE notes(body TEXT)")
            db.execute("INSERT INTO notes VALUES ('keep-me-intact')")
            db.commit()
        before = foreign.read_bytes()
        failed, found = self.call("search_vault", {"query": "alpha beta", "any": True})
        self.assertFalse(failed)
        self.assertEqual({"a.md", "b.md"}, {h["path"] for h in found["hits"]})
        self.assertEqual(before, foreign.read_bytes())

        # 3. No FTS5 -> falls back cleanly to jailed full scan with filters & any=True
        script = """import json, sqlite3, sys
connect = sqlite3.connect
class WithoutFts5(sqlite3.Connection):
    def execute(self, sql, parameters=()):
        if "USING fts5" in sql:
            raise sqlite3.OperationalError("no such module: fts5")
        return super().execute(sql, parameters)
sqlite3.connect = lambda *args, **kwargs: connect(*args, factory=WithoutFts5, **kwargs)
import coldvault
sys.argv = [sys.argv[0], "mcp", "--vault", sys.argv[1]]
coldvault.main()
"""
        req = json.dumps({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "search_vault", "arguments": {"query": "alpha beta", "any": True, "limit": 1}},
        }) + "\n"
        result = subprocess.run(
            [sys.executable, "-c", script, str(self.vault)],
            cwd=CLI.parent,
            input=req,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        payload = json.loads(json.loads(result.stdout)["result"]["content"][0]["text"])
        self.assertEqual(1, len(payload["hits"]))
        self.assertTrue(payload["truncated"])

    def test_mcp_warm_fts5_search_latency_on_300_note_vault(self):
        for index in range(299):
            (self.vault / f"note-{index:03d}.md").write_text(
                f"---\ndate: 2026-01-10\nproject: bulk\n---\nRoutine entry {index} about mundane operations.\n",
                encoding="utf-8",
            )
        (self.vault / "target.md").write_text(
            "---\ndate: 2026-01-15\nproject: target\n---\nUnique quartz beacon line.\n",
            encoding="utf-8",
        )
        # Warm cache with initial call
        failed, warm = self.call("search_vault", {"query": "quartz"})
        self.assertFalse(failed)
        self.assertEqual(["target.md"], [h["path"] for h in warm["hits"]])

        # Run 10 warm queries per MCP session and measure the fastest session's average per-query time
        requests = [
            {"jsonrpc": "2.0", "id": i, "method": "tools/call",
             "params": {"name": "search_vault", "arguments": {"query": "quartz", "project": "target"}}}
            for i in range(1, 11)
        ]
        elapsed_ms = float("inf")
        for _ in range(5):
            started = time.perf_counter()
            replies = self.serve(*requests)
            elapsed_ms = min(elapsed_ms, (time.perf_counter() - started) * 1000)
            self.assertEqual(10, len(replies))
            for reply in replies:
                payload = json.loads(reply["result"]["content"][0]["text"])
                self.assertEqual(["target.md"], [h["path"] for h in payload["hits"]])
        self.assertLess(elapsed_ms / 10, 100.0, f"warm MCP search averaged {elapsed_ms / 10:.1f} ms")

    def test_mcp_rejects_xdg_cache_inside_or_equal_to_vault_and_uses_memory(self):
        (self.vault / "note.md").write_text("amber beacon inside writable vault\n", encoding="utf-8")
        outside = self.base / "alias"
        outside.mkdir()
        link_to_vault = outside / "vault-link"
        link_to_vault.symlink_to(self.vault, target_is_directory=True)
        before = sorted(p.relative_to(self.vault).as_posix() for p in self.vault.rglob("*"))
        for label, cache_home in (
            ("equal-to-vault", self.vault),
            ("subdir-of-vault", self.vault / "nested" / "cache"),
            ("symlink-into-vault", link_to_vault / "subcache"),
        ):
            with self.subTest(label=label):
                env = {**self.env, "XDG_CACHE_HOME": str(cache_home)}
                replies = self.serve(
                    {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                     "params": {"name": "search_vault", "arguments": {"query": "amber"}}},
                    {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                     "params": {"name": "search_vault", "arguments": {"query": "beacon"}}},
                    env=env,
                )
                self.assertEqual(2, len(replies))
                for reply in replies:
                    self.assertFalse(reply["result"]["isError"])
                    payload = json.loads(reply["result"]["content"][0]["text"])
                    self.assertEqual(["note.md"], [h["path"] for h in payload["hits"]])
                after = sorted(p.relative_to(self.vault).as_posix() for p in self.vault.rglob("*"))
                self.assertEqual(before, after, f"MCP wrote into vault for {label}")

    def test_mcp_timezone_overflow_and_malformed_offsets_preserve_session(self):
        (self.vault / "note.md").write_text(
            "---\ndate: 2026-01-15\n---\nquartz session continuity check\n",
            encoding="utf-8",
        )
        bad_requests = (
            {"query": "quartz", "since": "0001-01-01T00:00:00+01:00"},
            {"query": "quartz", "until": "9999-12-31T23:59:59-01:00"},
            {"query": "quartz", "since": "2026-01-15T12:00:00+00:60"},
            {"query": "quartz", "until": "2026-01-15T12:00:00+24:00"},
        )
        messages = [
            {"jsonrpc": "2.0", "id": index, "method": "tools/call",
             "params": {"name": "search_vault", "arguments": args}}
            for index, args in enumerate(bad_requests, 1)
        ]
        messages.append({
            "jsonrpc": "2.0", "id": 99, "method": "tools/call",
            "params": {"name": "search_vault", "arguments": {"query": "quartz", "since": "2026-01-01"}},
        })
        replies = self.serve(*messages)
        self.assertEqual(len(messages), len(replies))
        for reply in replies[:-1]:
            self.assertTrue(reply["result"]["isError"], reply)
            payload = json.loads(reply["result"]["content"][0]["text"])
            self.assertIn("invalid", payload["error"])
        final_reply = replies[-1]
        self.assertEqual(99, final_reply["id"])
        self.assertFalse(final_reply["result"]["isError"], final_reply)
        final_payload = json.loads(final_reply["result"]["content"][0]["text"])
        self.assertEqual(["note.md"], [h["path"] for h in final_payload["hits"]])

    def test_mcp_cache_symlink_loop_falls_back_to_memory_without_crashing(self):
        (self.vault / "note.md").write_text("cobalt loop resilience check\n", encoding="utf-8")
        loop_a = self.base / "loop-a"
        loop_b = self.base / "loop-b"
        loop_a.symlink_to(loop_b)
        loop_b.symlink_to(loop_a)

        env = {**self.env, "XDG_CACHE_HOME": str(loop_a)}
        replies = self.serve(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": "search_vault", "arguments": {"query": "cobalt"}}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
             "params": {"name": "search_vault", "arguments": {"query": "resilience"}}},
            env=env,
        )
        self.assertEqual(2, len(replies))
        for reply in replies:
            self.assertFalse(reply["result"]["isError"], reply)
            payload = json.loads(reply["result"]["content"][0]["text"])
            self.assertEqual(["note.md"], [h["path"] for h in payload["hits"]])

        # Explicitly exercise Python 3.12 RuntimeError from Path.resolve() on symlink loops
        spec = importlib.util.spec_from_file_location("coldvault_r2_loop", CLI)
        coldvault = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(coldvault)
        vault_fd = os.open(self.vault, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            vstat = os.fstat(vault_fd)
            with patch.object(Path, "resolve", side_effect=RuntimeError("Symlink loop")):
                self.assertIsNone(coldvault._mcp_cache_location(vault_fd, self.vault, vstat))
        finally:
            os.close(vault_fd)

    def test_mcp_rejects_bind_mount_alias_of_vault_subdirectory(self):
        sub = self.vault / "Projects" / "sub"
        sub.mkdir(parents=True)
        hidden = self.vault / ".hidden" / "deep"
        hidden.mkdir(parents=True)
        (sub / "note.md").write_text("emerald bind mount guard\n", encoding="utf-8")

        external_alias = self.base / "external-bind"
        external_alias.mkdir()

        spec = importlib.util.spec_from_file_location("coldvault_r2_bind", CLI)
        coldvault = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(coldvault)

        vault_fd = os.open(self.vault, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            vstat = os.fstat(vault_fd)
            dir_ids = coldvault._jailed_dir_ids(vault_fd, vstat)
            sub_stat = sub.stat()
            hidden_stat = hidden.stat()
            self.assertIn((sub_stat.st_dev, sub_stat.st_ino), dir_ids)
            self.assertIn((hidden_stat.st_dev, hidden_stat.st_ino), dir_ids)

            real_stat = Path.stat
            for label, target_stat in (("visible-subdir", sub_stat), ("hidden-subdir", hidden_stat)):
                with self.subTest(label=label):
                    alias_resolved = external_alias.resolve()

                    def fake_stat(path_self, *args, **kwargs):
                        if path_self == alias_resolved:
                            return target_stat
                        return real_stat(path_self, *args, **kwargs)

                    state = {"mem_db": None}
                    try:
                        with patch.dict(os.environ, {"XDG_CACHE_HOME": str(external_alias / "cache-sub")}), \
                             patch.object(Path, "stat", fake_stat):
                            self.assertIsNone(coldvault._mcp_cache_location(vault_fd, self.vault, vstat))
                            result = coldvault._mcp_search(
                                vault_fd, {"query": "emerald"}, 24000, root=self.vault, state=state
                            )
                            self.assertEqual(["Projects/sub/note.md"], [h["path"] for h in result["hits"]])
                            self.assertIsNotNone(state["mem_db"])
                    finally:
                        if state["mem_db"] is not None:
                            state["mem_db"].close()
                    self.assertEqual([], list(external_alias.rglob("*")))
        finally:
            os.close(vault_fd)

    def test_mcp_jailed_dir_ids_handles_wide_vault_with_bounded_fds(self):
        expected_ids = set()
        for index in range(1200):
            subdir = self.vault / f"dir-{index:04d}"
            subdir.mkdir()
            st = subdir.stat()
            expected_ids.add((st.st_dev, st.st_ino))

        spec = importlib.util.spec_from_file_location("coldvault_r3_wide", CLI)
        coldvault = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(coldvault)

        vault_fd = os.open(self.vault, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        real_open, real_close = os.open, os.close
        active, peak = set(), 0

        def tracked_open(*args, **kwargs):
            nonlocal peak
            fd = real_open(*args, **kwargs)
            active.add(fd)
            peak = max(peak, len(active))
            return fd

        def tracked_close(fd):
            active.discard(fd)
            return real_close(fd)

        try:
            vstat = os.fstat(vault_fd)
            expected_ids.add((vstat.st_dev, vstat.st_ino))
            with patch.object(coldvault.os, "open", tracked_open), \
                 patch.object(coldvault.os, "close", tracked_close):
                dir_ids = coldvault._jailed_dir_ids(vault_fd, vstat)
            self.assertEqual(expected_ids, dir_ids)
            self.assertEqual(set(), active)
            self.assertLessEqual(peak, 2, f"expected O(depth) fds, saw peak={peak}")
        finally:
            real_close(vault_fd)

    def test_mcp_jailed_dir_ids_fails_closed_on_emfile_and_permission_error(self):
        sub = self.vault / "Projects" / "sub"
        sub.mkdir(parents=True)
        (sub / "note.md").write_text("topaz fail closed check\n", encoding="utf-8")
        locked = self.vault / ".locked"
        locked.mkdir()
        locked_id = (locked.stat().st_dev, locked.stat().st_ino)

        spec = importlib.util.spec_from_file_location("coldvault_r3_failclosed", CLI)
        coldvault = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(coldvault)

        vault_fd = os.open(self.vault, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            vstat = os.fstat(vault_fd)
            real_open = os.open
            real_scandir = os.scandir

            def emfile_open(path, *args, **kwargs):
                if path == ".locked":
                    raise OSError(errno.EMFILE, "Too many open files")
                return real_open(path, *args, **kwargs)

            def eacces_scandir(target):
                if isinstance(target, int):
                    st = os.fstat(target)
                    if (st.st_dev, st.st_ino) == locked_id:
                        raise PermissionError(errno.EACCES, "Permission denied")
                return real_scandir(target)

            for label, target_attr, side_effect in (
                ("emfile-open", "open", emfile_open),
                ("eacces-scandir", "scandir", eacces_scandir),
            ):
                with self.subTest(label=label):
                    cache_dir = self.base / f"cache-{label}"
                    state = {"mem_db": None}
                    try:
                        with patch.dict(os.environ, {"XDG_CACHE_HOME": str(cache_dir)}), \
                             patch.object(coldvault.os, target_attr, side_effect):
                            self.assertIsNone(coldvault._jailed_dir_ids(vault_fd, vstat))
                            self.assertIsNone(coldvault._mcp_cache_location(vault_fd, self.vault, vstat))
                            result = coldvault._mcp_search(
                                vault_fd, {"query": "topaz"}, 24000, root=self.vault, state=state
                            )
                            self.assertEqual(["Projects/sub/note.md"], [h["path"] for h in result["hits"]])
                            self.assertIsNotNone(state["mem_db"])
                    finally:
                        if state["mem_db"] is not None:
                            state["mem_db"].close()
                    self.assertFalse(cache_dir.exists(), f"disk cache should not be created on {label}")
        finally:
            os.close(vault_fd)

    def test_mcp_jailed_dir_ids_unwind_survives_close_eio_and_closes_all_fds(self):
        # Nested hidden directory chain so unwinding holds multiple child fds on stack
        deep = self.vault / ".lvl1" / "lvl2" / "lvl3"
        deep.mkdir(parents=True)
        (self.vault / "note.md").write_text("opal unwind resilience check\n", encoding="utf-8")
        lvl2_id = ((self.vault / ".lvl1" / "lvl2").stat().st_dev, (self.vault / ".lvl1" / "lvl2").stat().st_ino)
        lvl3_id = (deep.stat().st_dev, deep.stat().st_ino)

        spec = importlib.util.spec_from_file_location("coldvault_r4_close_eio", CLI)
        coldvault = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(coldvault)

        vault_fd = os.open(self.vault, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        real_open, real_close, real_scandir = os.open, os.close, os.scandir
        opened, closed = set(), set()

        def tracked_open(*args, **kwargs):
            fd = real_open(*args, **kwargs)
            opened.add(fd)
            return fd

        def eio_close(fd):
            st_id = None
            with contextlib.suppress(OSError):
                st = os.fstat(fd)
                st_id = (st.st_dev, st.st_ino)
            closed.add(fd)
            real_close(fd)
            if st_id == lvl2_id:
                raise OSError(errno.EIO, "I/O error on close")

        def fail_on_lvl3(target):
            if isinstance(target, int):
                st = os.fstat(target)
                if (st.st_dev, st.st_ino) == lvl3_id:
                    raise OSError(errno.EIO, "I/O error on scandir")
            return real_scandir(target)

        try:
            vstat = os.fstat(vault_fd)
            cache_dir = self.base / "cache-close-eio"
            state = {"mem_db": None}
            try:
                with patch.dict(os.environ, {"XDG_CACHE_HOME": str(cache_dir)}), \
                     patch.object(coldvault.os, "open", tracked_open), \
                     patch.object(coldvault.os, "close", eio_close):
                    # Case 1: close EIO on normal pop still closes ancestor fds and fails closed
                    self.assertIsNone(coldvault._jailed_dir_ids(vault_fd, vstat))
                    self.assertTrue(opened)
                    self.assertEqual(opened, closed)

                    # Case 2: close EIO while unwinding a scandir failure still closes all remaining fds
                    opened.clear()
                    closed.clear()
                    with patch.object(coldvault.os, "scandir", fail_on_lvl3):
                        self.assertIsNone(coldvault._jailed_dir_ids(vault_fd, vstat))
                        self.assertTrue(opened, "expected child fds to have been opened")
                        self.assertEqual(opened, closed, "every opened child fd must be closed despite EIO on one close")

                        self.assertIsNone(coldvault._mcp_cache_location(vault_fd, self.vault, vstat))
                        result = coldvault._mcp_search(
                            vault_fd, {"query": "opal"}, 24000, root=self.vault, state=state
                        )
                        self.assertEqual(["note.md"], [h["path"] for h in result["hits"]])
                        self.assertIsNotNone(state["mem_db"])
            finally:
                if state["mem_db"] is not None:
                    state["mem_db"].close()
            self.assertFalse(cache_dir.exists())
        finally:
            real_close(vault_fd)


if __name__ == "__main__":
    unittest.main()
