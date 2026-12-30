import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import itertools
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

KIT = Path(__file__).resolve().parents[1] / "coldvault.py"
SECRET = "sk-" + "a" * 30


def database(path, *statements):
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db, db:
        for statement, *rows in statements:
            if rows:
                db.executemany(statement, rows)
            else:
                db.execute(statement)


def write_cursor(home):
    inline = {"composerId": "c-inline", "name": "Cursor inline chat", "createdAt": 1767225600000,
              "conversation": [{"type": 1, "text": "Cursor user asks about tulips"},
                               {"type": 2, "text": "Cursor assistant answers tulips"}]}
    headers = {"composerId": "c-split", "createdAt": 1767312000000,
               "fullConversationHeadersOnly": [{"bubbleId": "b1", "type": 1}, {"bubbleId": "b2", "type": 2}]}
    database(home / ".config/Cursor/User/globalStorage/state.vscdb",
             ("CREATE TABLE cursorDiskKV (key TEXT UNIQUE ON CONFLICT REPLACE, value BLOB)",),
             ("INSERT INTO cursorDiskKV VALUES (?, ?)",
              ("composerData:c-inline", json.dumps(inline)),
              ("composerData:c-split", json.dumps(headers)),
              ("bubbleId:c-split:b1", json.dumps({"type": 1, "text": "Cursor split question"})),
              ("bubbleId:c-split:b2", json.dumps({"type": 2, "text": "Cursor split answer"})),
              ("composerData:c-broken", "not json")))


def write_opencode(home, extra=()):
    parts = [("p1", "m1", "s1", 1, {"type": "text", "text": "OpenCode user asks about roses"}),
             ("p2", "m1", "s1", 2, {"type": "text", "text": "OpenCode hidden reminder", "synthetic": True}),
             ("p3", "m2", "s1", 3, {"type": "tool", "tool": "bash"}),
             ("p4", "m2", "s1", 4, {"type": "text", "text": f"OpenCode assistant key {SECRET}"}), *extra]
    path = home / ".local/share/opencode/opencode.db"
    path.unlink(missing_ok=True)
    database(path,
             ("CREATE TABLE session (id TEXT, title TEXT, directory TEXT, time_created INTEGER)",),
             ("CREATE TABLE message (id TEXT, session_id TEXT, time_created INTEGER, data TEXT)",),
             ("CREATE TABLE part (id TEXT, message_id TEXT, session_id TEXT, time_created INTEGER, data TEXT)",),
             ("INSERT INTO session VALUES (?, ?, ?, ?)", ("s1", "Rose bed", "/work/garden-app", 1767398400000)),
             ("INSERT INTO message VALUES (?, ?, ?, ?)",
              ("m1", "s1", 1, json.dumps({"role": "user"})), ("m2", "s1", 2, json.dumps({"role": "assistant"}))),
             ("INSERT INTO part VALUES (?, ?, ?, ?, ?)", *[(*row[:4], json.dumps(row[4])) for row in parts]))


def write_t3code(home):
    database(home / ".t3/userdata/statev2.sqlite",
             ("CREATE TABLE projection_projects (project_id TEXT, workspace_root TEXT)",),
             ("CREATE TABLE orchestration_v2_projection_threads (thread_id TEXT, project_id TEXT, title TEXT, "
              "default_provider TEXT, created_at TEXT, deleted_at TEXT)",),
             ("CREATE TABLE orchestration_v2_projection_messages (message_id TEXT, thread_id TEXT, role TEXT, "
              "created_at TEXT, payload_json TEXT)",),
             ("INSERT INTO projection_projects VALUES (?, ?)", ("proj", "/work/orchard")),
             ("INSERT INTO orchestration_v2_projection_threads VALUES (?, ?, ?, ?, ?, ?)",
              ("t-grok", "proj", "Apple trees", "grok", "2026-01-04T09:00:00.000Z", None),
              ("t-claude", "proj", "Mirrored", "claudeAgent", "2026-01-04T09:00:00.000Z", None),
              ("t-gone", "proj", "Deleted", "grok", "2026-01-04T09:00:00.000Z", "2026-01-05T09:00:00.000Z")),
             ("INSERT INTO orchestration_v2_projection_messages VALUES (?, ?, ?, ?, ?)",
              ("m1", "t-grok", "user", "2026-01-04T09:00:01.000Z", json.dumps({"text": "T3 user asks about apples"})),
              ("m2", "t-grok", "assistant", "2026-01-04T09:00:02.000Z", json.dumps({"text": "T3 assistant answers apples"})),
              ("m3", "t-claude", "user", "2026-01-04T09:00:01.000Z", json.dumps({"text": "Mirrored Claude thread"})),
              ("m4", "t-gone", "user", "2026-01-04T09:00:01.000Z", json.dumps({"text": "Deleted thread text"}))))


def write_antigravity(home):
    brain = home / ".gemini/antigravity/brain/ag-1"
    brain.mkdir(parents=True)
    (brain / "task.md").write_text("Antigravity task: prune the hedge\n", encoding="utf-8")
    (brain / "task.md.resolved").write_text("not a markdown note\n", encoding="utf-8")


def write_claude(home):
    folder = home / ".claude/projects/demo"
    folder.mkdir(parents=True)
    (folder / "s.jsonl").write_text(json.dumps({"type": "user", "sessionId": "claude-1", "timestamp": "2026-01-01T00:00:00Z",
                                                "message": {"role": "user", "content": "Claude session still imported"}}) + "\n",
                                    encoding="utf-8")


class HarnessDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.home = Path(self.temporary.name)
        self.vault = self.home / "vault"

    def tearDown(self):
        self.temporary.cleanup()

    def kit(self, *argv, answers=""):
        env = {**os.environ, "HOME": str(self.home), "XDG_CACHE_HOME": str(self.home / "cache"), "PYTHONDONTWRITEBYTECODE": "1"}
        env.pop("GITHUB_TOKEN", None)
        return subprocess.run([sys.executable, str(KIT), *argv], input=answers, env=env, capture_output=True, text=True, timeout=60)

    def write_all(self):
        write_cursor(self.home)
        write_opencode(self.home)
        write_t3code(self.home)
        write_antigravity(self.home)
        write_claude(self.home)

    def notes(self):
        return {path.name: path.read_text(encoding="utf-8") for path in (self.vault / "Sessions").glob("*.md")}

    def note(self, source):
        found = [text for text in self.notes().values() if f"\nsource: {source}\n" in text]
        self.assertEqual(1, len(found), f"{source}: {found}")
        return found[0]

    def receipt(self):
        return json.loads((self.vault / ".coldvault" / "last-run.json").read_text(encoding="utf-8"))

    def test_auto_discovery_imports_every_harness_beside_claude(self):
        self.write_all()
        result = self.kit("sync", "--vault", str(self.vault), "--username", "")
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual({"state": "ok", "count": 5}, self.receipt()["sources"]["harnesses"])
        self.assertEqual({"state": "ok", "count": 1}, self.receipt()["sources"]["transcripts"])
        self.assertIn("Claude session still imported", self.note("claude-code"))
        cursor = [text for text in self.notes().values() if "\nsource: cursor\n" in text]
        self.assertEqual(2, len(cursor))
        inline = next(text for text in cursor if "tulips" in text)
        self.assertNotIn("Cursor inline chat", inline)
        self.assertIn("Cursor assistant answers tulips", inline)
        self.assertIn("date: 2026-01-01", inline)
        split = next(text for text in cursor if "split" in text)
        self.assertLess(split.index("Cursor split question"), split.index("Cursor split answer"))
        opencode = self.note("opencode")
        self.assertIn('project: "garden-app"', opencode)
        self.assertIn("date: 2026-01-03", opencode)
        self.assertIn("OpenCode user asks about roses", opencode)
        self.assertNotIn("hidden reminder", opencode)
        self.assertNotIn(SECRET, opencode)
        t3code = self.note("t3code")
        self.assertIn('project: "orchard"', t3code)
        self.assertIn("T3 assistant answers apples", t3code)
        self.assertNotIn("Mirrored Claude thread", "".join(self.notes().values()))
        self.assertNotIn("Deleted thread text", "".join(self.notes().values()))
        antigravity = self.note("antigravity")
        self.assertIn("prune the hedge", antigravity)
        self.assertNotIn("not a markdown note", antigravity)

        before = set(self.notes())
        write_opencode(self.home, [("p5", "m2", "s1", 5, {"type": "text", "text": "OpenCode follow-up about mulch"})])
        again = self.kit("sync", "--vault", str(self.vault), "--username", "")
        self.assertEqual(0, again.returncode, again.stderr)
        self.assertEqual(before, set(self.notes()))
        self.assertIn("OpenCode follow-up about mulch", self.note("opencode"))

    def test_missing_stores_and_explicit_transcripts_skip_harnesses(self):
        write_claude(self.home)
        result = self.kit("sync", "--vault", str(self.vault), "--username", "")
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual({"state": "skipped"}, self.receipt()["sources"]["harnesses"])
        write_opencode(self.home)
        explicit = self.kit("sync", "--vault", str(self.vault), "--username", "", "--transcripts", str(self.home / ".claude/projects"))
        self.assertEqual(0, explicit.returncode, explicit.stderr)
        self.assertEqual({"state": "skipped"}, self.receipt()["sources"]["harnesses"])

    def test_only_a_harness_store_is_enough_to_sync(self):
        write_antigravity(self.home)
        result = self.kit("sync", "--vault", str(self.vault), "--username", "")
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual({"state": "skipped"}, self.receipt()["sources"]["transcripts"])
        self.assertIn("prune the hedge", self.note("antigravity"))

    def test_setup_saves_detected_harnesses_and_older_configs_stay_unchanged(self):
        self.write_all()
        setup = self.kit("setup", "--yes", "--vault", str(self.vault))
        self.assertEqual(0, setup.returncode, setup.stderr)
        self.assertIn("OpenCode: ", setup.stdout)
        config_path = self.vault / ".coldvault" / "config.json"
        config = json.loads(config_path.read_text(encoding="utf-8"))
        self.assertEqual(["cursor", "opencode", "t3code", "antigravity"], config["harnesses"])
        self.assertEqual({"state": "ok", "count": 5}, self.receipt()["sources"]["harnesses"])

        del config["harnesses"]
        config_path.write_text(json.dumps(config), encoding="utf-8")
        older = self.kit("sync", "--vault", str(self.vault))
        self.assertEqual(0, older.returncode, older.stderr)
        self.assertEqual({"state": "skipped"}, self.receipt()["sources"]["harnesses"])
        self.assertIn("T3 assistant answers apples", self.note("t3code"))

        config["harnesses"] = ["windsurf"]
        config_path.write_text(json.dumps(config), encoding="utf-8")
        rejected = self.kit("sync", "--vault", str(self.vault))
        self.assertEqual(2, rejected.returncode)
        self.assertIn("is not a Coldvault config", rejected.stderr)

    def test_unreadable_store_fails_the_source_and_keeps_existing_notes(self):
        write_opencode(self.home)
        write_claude(self.home)
        first = self.kit("sync", "--vault", str(self.vault), "--username", "")
        self.assertEqual(0, first.returncode, first.stderr)
        (self.home / ".local/share/opencode/opencode.db").write_bytes(b"not a database" * 100)
        broken = self.kit("sync", "--vault", str(self.vault), "--username", "")
        self.assertEqual(1, broken.returncode, broken.stderr)
        self.assertIn("harnesses: failed", broken.stderr)
        self.assertEqual("failed", self.receipt()["sources"]["harnesses"]["state"])
        self.assertEqual("ok", self.receipt()["sources"]["transcripts"]["state"])
        self.assertIn("OpenCode user asks about roses", self.note("opencode"))

    def test_one_unreadable_store_keeps_the_other_stores_sessions(self):
        write_cursor(self.home)
        write_antigravity(self.home)
        broken_store = self.home / ".local/share/opencode/opencode.db"
        broken_store.parent.mkdir(parents=True)
        broken_store.write_bytes(b"not a database" * 100)
        broken = self.kit("sync", "--vault", str(self.vault), "--username", "")
        self.assertEqual(1, broken.returncode, broken.stderr)
        receipt = self.receipt()["sources"]["harnesses"]
        self.assertEqual("failed", receipt["state"])
        self.assertIn("OpenCode", receipt["reason"])
        self.assertNotIn("Cursor", receipt["reason"])
        self.assertEqual(2, sum("\nsource: cursor\n" in text for text in self.notes().values()))
        self.assertIn("prune the hedge", self.note("antigravity"))

    def test_stores_are_read_from_a_snapshot_so_live_writers_are_not_blocked(self):
        spec = importlib.util.spec_from_file_location("coldvault_harness_snapshot", KIT)
        coldvault = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(coldvault)
        write_opencode(self.home)
        store = self.home / ".local/share/opencode/opencode.db"
        parse, writes = coldvault._json_object, []

        def write_while_reading(value):
            if not writes:
                with closing(sqlite3.connect(store, timeout=0)) as live, live:
                    live.execute("INSERT INTO session VALUES ('s2', 'Written meanwhile', '/work/other', 1)")
                writes.append("written")
            return parse(value)

        coldvault._json_object = write_while_reading
        sessions = list(coldvault._opencode_sessions(store))
        self.assertEqual(["written"], writes)
        self.assertEqual(["s1"], [session[0] for session in sessions])
        with closing(sqlite3.connect(store)) as live:
            self.assertEqual(2, live.execute("SELECT count(*) FROM session").fetchone()[0])

    def test_a_store_that_stays_locked_fails_cleanly(self):
        spec = importlib.util.spec_from_file_location("coldvault_harness_lock", KIT)
        coldvault = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(coldvault)
        coldvault._HARNESS_LOCK_SECONDS = 0.2
        write_opencode(self.home)
        store = self.home / ".local/share/opencode/opencode.db"
        outcome = []

        def scan():
            try:
                outcome.append(list(coldvault._opencode_sessions(store)))
            except coldvault.SourceError as error:
                outcome.append(error)

        locker = sqlite3.connect(store, isolation_level=None)
        try:
            locker.execute("BEGIN EXCLUSIVE")
            reader = threading.Thread(target=scan, daemon=True)
            reader.start()
            reader.join(5)
            stalled = reader.is_alive()
        finally:
            locker.close()
            reader.join(10)
        self.assertFalse(stalled)
        self.assertIsInstance(outcome[0], coldvault.SourceError)
        self.assertIn("locked", str(outcome[0]))

    def test_a_slow_healthy_copy_is_not_mistaken_for_a_lock(self):
        spec = importlib.util.spec_from_file_location("coldvault_harness_slow", KIT)
        coldvault = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(coldvault)
        coldvault._HARNESS_LOCK_SECONDS = 0.2
        write_opencode(self.home)
        with mock.patch.object(coldvault.time, "monotonic", side_effect=itertools.count(0, 60)):
            sessions = list(coldvault._opencode_sessions(self.home / ".local/share/opencode/opencode.db"))
        self.assertEqual(["s1"], [session[0] for session in sessions])

    def test_a_renamed_session_updates_its_note_in_place(self):
        write_opencode(self.home)
        self.assertEqual(0, self.kit("sync", "--vault", str(self.vault), "--username", "").returncode)
        before = set(self.notes())
        database(self.home / ".local/share/opencode/opencode.db", ("UPDATE session SET title = 'Renamed rose bed'",))
        again = self.kit("sync", "--vault", str(self.vault), "--username", "")
        self.assertEqual(0, again.returncode, again.stderr)
        self.assertEqual(before, set(self.notes()))
        self.assertIn("OpenCode user asks about roses", self.note("opencode"))

    def test_a_key_split_across_messages_is_redacted_as_one_note(self):
        header = "-----BEGIN RSA " + "PRIVATE KEY-----"
        footer = "-----END RSA " + "PRIVATE KEY-----"
        write_opencode(self.home, [("p5", "m2", "s1", 5, {"type": "text", "text": f"{header}\nMIIEfirsthalfofkey"}),
                                   ("p6", "m2", "s1", 6, {"type": "text", "text": f"secondhalfofkey\n{footer}"}),
                                   ("p7", "m2", "s1", 7, {"type": "text", "text": "OpenCode after the key"})])
        result = self.kit("sync", "--vault", str(self.vault), "--username", "")
        self.assertEqual(0, result.returncode, result.stderr)
        opencode = self.note("opencode")
        self.assertNotIn("firsthalfofkey", opencode)
        self.assertNotIn("secondhalfofkey", opencode)
        self.assertIn("OpenCode after the key", opencode)

    def test_doctor_counts_harness_notes_under_their_own_source(self):
        write_opencode(self.home)
        self.assertEqual(0, self.kit("sync", "--vault", str(self.vault), "--username", "").returncode)
        doctor = self.kit("doctor", "--vault", str(self.vault), "--json")
        rows = {row["source"]: row for row in json.loads(doctor.stdout)["sources"]}
        self.assertEqual({"source": "harnesses", "freshness": "fresh", "duplicates": 0}, rows["harnesses"])


if __name__ == "__main__":
    unittest.main()
