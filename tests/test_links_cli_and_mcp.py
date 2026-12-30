import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

KIT = Path(__file__).resolve().parents[1] / "coldvault.py"
SECRET = "ghp_" + "c" * 36
CPU_ROUNDS = 5
CPU_ATTEMPTS = 3
CPU_SCALE = 8
CPU_MAX_GROWTH = 2 * CPU_SCALE


def _load_coldvault():
    spec = importlib.util.spec_from_file_location("coldvault_links_mod", KIT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _min_cpu_seconds(*workloads):
    best = [float("inf")] * len(workloads)
    for _ in range(CPU_ROUNDS):
        for index, workload in enumerate(workloads):
            started = time.process_time()
            workload()
            best[index] = min(best[index], time.process_time() - started)
    return best


def _adversarial_links(n):
    return "\n".join((
        "[[a]]" + "[[a" * n,
        "[[a" * n + "]]",
        "[a](b)" + "[x](" * n,
        "[x](" * n + "b)",
        "`" * n,
        "",
    ))


def _encode_cl(obj):
    body = json.dumps(obj, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body


def _parse_cl_frames(raw):
    buf = raw
    replies = []
    frame_sizes = []
    while buf:
        header_end = buf.index(b"\r\n\r\n")
        header = buf[:header_end].decode("ascii")
        length = int(header.split(":", 1)[1].strip())
        body_start = header_end + 4
        frame_end = body_start + length
        frame_sizes.append(frame_end)
        replies.append(json.loads(buf[body_start:frame_end].decode("utf-8")))
        buf = buf[frame_end:]
    return replies, frame_sizes


def _tree_snapshot(root):
    snap = {}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        filenames.sort()
        rel_dir = Path(dirpath).relative_to(root).as_posix()
        for name in filenames:
            full = Path(dirpath) / name
            st = full.lstat()
            rel = name if rel_dir == "." else f"{rel_dir}/{name}"
            snap[rel] = (st.st_mode, st.st_size, st.st_mtime_ns)
    return snap


class LinksCliAndMcpTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)
        self.vault = self.base / "vault"
        self.vault.mkdir()
        self.env = {
            **os.environ,
            "HOME": str(self.base),
            "XDG_CACHE_HOME": str(self.base / "cache"),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        self.env.pop("GITHUB_TOKEN", None)

    def _populate_graph_vault(self):
        (self.vault / "Projects").mkdir(exist_ok=True)
        (self.vault / "Writing").mkdir(exist_ok=True)
        (self.vault / "Attachments").mkdir(exist_ok=True)
        (self.vault / "Attachments" / "diagram.png").write_bytes(b"\x89PNG\r\n\x1a\n")

        (self.vault / "Home.md").write_text(
            "---\n"
            "title: Home\n"
            "related: [[IgnoredFrontmatterLink]]\n"
            "---\n"
            "# Home\n"
            "Start with [[Projects/Garden plan|Garden Plan]] and [[Alpha#Goals]].\n"
            "Also see [Diagram](Attachments/diagram.png \"Architecture\").\n"
            "```markdown\n"
            "[[IgnoredCodeFence]]\n"
            "[ignored](does-not-exist-in-fence.md)\n"
            "```\n"
            "Inline `[[IgnoredInline]]` and `[no](missing-inline.md)` stay ignored.\n"
            "Broken one: [[MissingTarget]]\n",
            encoding="utf-8",
        )
        (self.vault / "Projects" / "Garden plan.md").write_text(
            "# Garden Plan\n"
            "Links to [Alpha](Alpha.md) and [Home](../Home.md#section).\n"
            "Broken relative: [Oops](missing-rel.md)\n",
            encoding="utf-8",
        )
        (self.vault / "Projects" / "Alpha.md").write_text(
            "# Alpha\n"
            "Back to [[Home]] and <a href=\"https://example.com\">ext</a>.\n"
            "External link ignored: [web](https://example.com/page) and [mail](mailto:test"
            "@example.com).\n"
            "Angle bracket link: [Garden](<Garden plan.md>).\n",
            encoding="utf-8",
        )
        (self.vault / "Writing" / "Orphan.md").write_text(
            "# Lonely Note\nNo links here.\n",
            encoding="utf-8",
        )
        (self.vault / "Writing" / "BrokenOnlyOrphan.md").write_text(
            "# Broken Only\nOnly a broken link: [[GhostNote]]\n",
            encoding="utf-8",
        )

    def run_kit(self, *argv, stdin="", env=None):
        return subprocess.run(
            [sys.executable, str(KIT), *argv],
            input=stdin,
            env=env or self.env,
            capture_output=True,
            text=True,
            timeout=60,
        )

    def call_mcp(self, name, arguments, *, argv=(), env=None, req_id=7):
        msg = {"jsonrpc": "2.0", "id": req_id, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
        res = self.run_kit("mcp", "--vault", str(self.vault), *argv, stdin=json.dumps(msg) + "\n", env=env)
        self.assertEqual(0, res.returncode, res.stderr)
        replies = [json.loads(line) for line in res.stdout.splitlines() if line.strip()]
        self.assertEqual(1, len(replies), replies)
        return replies[0]

    # --- Link graph accuracy & agreement with verify --deep ---

    def test_cli_links_summary_orphans_broken_single_note_and_verify_agreement(self):
        self._populate_graph_vault()

        # 1. Vault-wide summary JSON
        res = self.run_kit("links", "--vault", str(self.vault), "--json")
        self.assertEqual(0, res.returncode, res.stdout + res.stderr)
        self.assertEqual("", res.stderr)
        summary = json.loads(res.stdout)
        self.assertEqual(1, summary["schema_version"])
        self.assertEqual("summary", summary["mode"])
        self.assertEqual(5, summary["notes_scanned"])
        self.assertEqual(0, summary["skipped_notes"])
        # Resolved links:
        # Home.md -> Projects/Garden plan.md, Projects/Alpha.md, Attachments/diagram.png (3)
        # Projects/Garden plan.md -> Projects/Alpha.md, Home.md (2)
        # Projects/Alpha.md -> Home.md, Projects/Garden plan.md (2)
        # Total resolved = 7; broken = 3 (MissingTarget, missing-rel.md, GhostNote)
        self.assertEqual(7, summary["resolved_links"])
        self.assertEqual(3, summary["broken_links_count"])
        self.assertEqual(10, summary["total_links"])
        self.assertEqual(2, summary["orphan_notes_count"])
        self.assertEqual(["Writing/BrokenOnlyOrphan.md", "Writing/Orphan.md"], summary["orphan_notes"])
        self.assertFalse(summary["truncated"])

        # Top linked notes: Home.md (2 backlinks, 3 outgoing), Projects/Alpha.md (2 backlinks, 2 outgoing),
        # Projects/Garden plan.md (2 backlinks, 2 outgoing)
        self.assertEqual(
            [
                {"path": "Home.md", "backlinks": 2, "outgoing": 3},
                {"path": "Projects/Alpha.md", "backlinks": 2, "outgoing": 2},
                {"path": "Projects/Garden plan.md", "backlinks": 2, "outgoing": 2},
            ],
            summary["top_linked"],
        )

        # Verify exact 1-based line numbers across frontmatter and fenced code block!
        # Home.md lines:
        # 1:--- 2:title 3:related 4:--- 5:# Home 6:Start 7:Also 8:``` 9:[[Ignored]] 10:[ignored] 11:``` 12:Inline 13:Broken one
        self.assertEqual(
            [
                {"source": "Home.md", "target": "MissingTarget", "kind": "wikilink", "line": 13},
                {"source": "Projects/Garden plan.md", "target": "missing-rel.md", "kind": "markdown", "line": 3},
                {"source": "Writing/BrokenOnlyOrphan.md", "target": "GhostNote", "kind": "wikilink", "line": 2},
            ],
            summary["broken_links"],
        )

        # 2. Agreement with `verify --deep`
        verify_res = self.run_kit("verify", "--vault", str(self.vault), "--deep", "--json")
        self.assertEqual(0, verify_res.returncode, verify_res.stdout + verify_res.stderr)
        verify_payload = json.loads(verify_res.stdout)
        verify_broken = [i for i in verify_payload["issues"] if i["code"] == "broken_link"]
        self.assertEqual(summary["broken_links_count"], len(verify_broken))
        self.assertEqual(
            sorted(b["source"] for b in summary["broken_links"]),
            sorted(i["path"] for i in verify_broken),
        )

        # 3. Text output preserves vault-relative spaced path `Projects/Garden plan.md`
        res_text = self.run_kit("links", "--vault", str(self.vault))
        self.assertEqual(0, res_text.returncode, res_text.stderr)
        self.assertIn("Projects/Garden plan.md", res_text.stdout)
        self.assertIn("Home.md:13 [wikilink] -> MissingTarget", res_text.stdout)
        self.assertIn("Writing/Orphan.md", res_text.stdout)

        # 4. --orphans and --broken focus modes
        res_orphans = self.run_kit("links", "--vault", str(self.vault), "--orphans", "--json")
        self.assertEqual(0, res_orphans.returncode, res_orphans.stderr)
        orphans_payload = json.loads(res_orphans.stdout)
        self.assertEqual("orphans", orphans_payload["mode"])
        self.assertEqual(["Writing/BrokenOnlyOrphan.md", "Writing/Orphan.md"], orphans_payload["orphan_notes"])
        self.assertNotIn("broken_links", orphans_payload)
        self.assertNotIn("top_linked", orphans_payload)

        res_broken = self.run_kit("links", "--vault", str(self.vault), "--broken", "--json")
        self.assertEqual(0, res_broken.returncode, res_broken.stderr)
        broken_payload = json.loads(res_broken.stdout)
        self.assertEqual("broken", broken_payload["mode"])
        self.assertEqual(summary["broken_links"], broken_payload["broken_links"])
        self.assertNotIn("orphan_notes", broken_payload)

        res_both = self.run_kit("links", "--vault", str(self.vault), "--orphans", "--broken", "--json")
        self.assertEqual(0, res_both.returncode, res_both.stderr)
        both_payload = json.loads(res_both.stdout)
        self.assertEqual("orphans_and_broken", both_payload["mode"])
        self.assertEqual(summary["broken_links"], both_payload["broken_links"])
        self.assertEqual(summary["orphan_notes"], both_payload["orphan_notes"])

        # 5. Single-note view via --note and positional NOTE (identical output)
        res_note_flag = self.run_kit("links", "--vault", str(self.vault), "--note", "Projects/Garden plan.md", "--json")
        res_note_pos = self.run_kit("links", "Projects/Garden plan.md", "--vault", str(self.vault), "--json")
        self.assertEqual(0, res_note_flag.returncode, res_note_flag.stderr)
        self.assertEqual(0, res_note_pos.returncode, res_note_pos.stderr)
        note_payload = json.loads(res_note_flag.stdout)
        self.assertEqual(note_payload, json.loads(res_note_pos.stdout))
        self.assertEqual("note", note_payload["mode"])
        self.assertEqual("Projects/Garden plan.md", note_payload["path"])
        self.assertEqual(["Home.md", "Projects/Alpha.md"], note_payload["outgoing"])
        self.assertEqual(["Home.md", "Projects/Alpha.md"], note_payload["backlinks"])
        self.assertEqual(2, note_payload["outgoing_count"])
        self.assertEqual(2, note_payload["backlinks_count"])
        self.assertEqual(1, note_payload["broken_links_count"])
        self.assertFalse(note_payload["is_orphan"])
        self.assertEqual(
            [{"source": "Projects/Garden plan.md", "target": "missing-rel.md", "kind": "markdown", "line": 3}],
            note_payload["broken_links"],
        )

        # Single-note --broken mode
        res_note_broken = self.run_kit(
            "links", "--vault", str(self.vault), "--note", "Projects/Garden plan.md", "--broken", "--json"
        )
        self.assertEqual(0, res_note_broken.returncode, res_note_broken.stderr)
        nb = json.loads(res_note_broken.stdout)
        self.assertEqual("note", nb["mode"])
        self.assertNotIn("outgoing", nb)
        self.assertNotIn("backlinks", nb)
        self.assertEqual(1, len(nb["broken_links"]))

        # Single-note text output
        res_note_text = self.run_kit("links", "--vault", str(self.vault), "--note", "Projects/Garden plan.md")
        self.assertEqual(0, res_note_text.returncode, res_note_text.stderr)
        self.assertIn("Note links: Projects/Garden plan.md", res_note_text.stdout)
        self.assertIn("Outgoing: 2 | Backlinks: 2 | Broken: 1 | Orphan: no", res_note_text.stdout)

        # 6. --limit bounds lists while preserving exact total counts and truncated=True
        res_lim = self.run_kit("links", "--vault", str(self.vault), "--limit", "1", "--json")
        self.assertEqual(0, res_lim.returncode, res_lim.stderr)
        lim = json.loads(res_lim.stdout)
        self.assertEqual(1, len(lim["top_linked"]))
        self.assertEqual(1, len(lim["broken_links"]))
        self.assertEqual(1, len(lim["orphan_notes"]))
        self.assertEqual(3, lim["broken_links_count"])
        self.assertEqual(2, lim["orphan_notes_count"])
        self.assertTrue(lim["truncated"])

    def test_empty_vault_returns_zero_counts(self):
        res = self.run_kit("links", "--vault", str(self.vault), "--json")
        self.assertEqual(0, res.returncode, res.stderr)
        payload = json.loads(res.stdout)
        self.assertEqual(0, payload["notes_scanned"])
        self.assertEqual(0, payload["total_links"])
        self.assertEqual(0, payload["resolved_links"])
        self.assertEqual(0, payload["broken_links_count"])
        self.assertEqual(0, payload["orphan_notes_count"])
        self.assertEqual([], payload["top_linked"])
        self.assertEqual([], payload["broken_links"])
        self.assertEqual([], payload["orphan_notes"])
        self.assertFalse(payload["truncated"])

    def test_cli_validation_errors_and_unknown_tilde_user_guard(self):
        self._populate_graph_vault()

        # Unknown ~user in --vault must fail cleanly (exit 2), no RuntimeError traceback, no username leaked
        res_tilde = self.run_kit("links", "--vault", "~nonexistent_coldvault_user_999/vault", "--json")
        self.assertEqual(2, res_tilde.returncode)
        self.assertEqual("", res_tilde.stderr)
        err_tilde = json.loads(res_tilde.stdout)
        self.assertEqual(1, err_tilde["schema_version"])
        self.assertIn("vault folder not found", err_tilde["error"])
        self.assertNotIn("nonexistent_coldvault_user_999", res_tilde.stdout)

        # Also check plain stderr for unknown ~user
        res_tilde_txt = self.run_kit("links", "--vault", "~nonexistent_coldvault_user_999/vault")
        self.assertEqual(2, res_tilde_txt.returncode)
        self.assertNotIn("Traceback", res_tilde_txt.stderr)
        self.assertNotIn("nonexistent_coldvault_user_999", res_tilde_txt.stderr)

        # Invalid --limit values
        for bad_lim in ("0", "-5", "501", "999999", "notanint"):
            with self.subTest(limit=bad_lim):
                r = self.run_kit("links", "--vault", str(self.vault), "--limit", bad_lim, "--json")
                self.assertEqual(2, r.returncode)
                payload = json.loads(r.stdout)
                self.assertEqual(1, payload["schema_version"])
                self.assertIn("error", payload)

        # Conflicting or duplicate note selectors rejected with exit 2 (text + JSON)
        conflict_cases = [
            ["Home.md", "--note", "Home.md"],
            ["Home.md", "--path", "Projects/Alpha.md"],
            ["--note", "Home.md", "--path", "Projects/Alpha.md"],
            ["--note", "Home.md", "--note", "Projects/Alpha.md"],
            ["--path", "Home.md", "--path", "Projects/Alpha.md"],
        ]
        for extra in conflict_cases:
            with self.subTest(conflict=extra):
                r_dup_json = self.run_kit("links", *extra, "--vault", str(self.vault), "--json")
                self.assertEqual(2, r_dup_json.returncode, r_dup_json.stdout + r_dup_json.stderr)
                self.assertIn("at most one note", json.loads(r_dup_json.stdout)["error"])
                r_dup_txt = self.run_kit("links", *extra, "--vault", str(self.vault))
                self.assertEqual(2, r_dup_txt.returncode, r_dup_txt.stdout + r_dup_txt.stderr)
                self.assertIn("at most one note", r_dup_txt.stderr)

        # --note + --orphans rejected
        r_comb = self.run_kit("links", "--vault", str(self.vault), "--note", "Home.md", "--orphans", "--json")
        self.assertEqual(2, r_comb.returncode)
        self.assertIn("cannot be combined", json.loads(r_comb.stdout)["error"])

    # --- Host-path redaction across CLI text, CLI JSON, MCP JSON, and CLI arg/usage stderr ---

    def test_host_path_redaction_in_links_and_cli_stderr_errors(self):
        posix_abs = "/ho" + "me/review-fixture/private.md"
        posix_spaced = "/ho" + "me/review-fixture/My Secret Vault/plan note.md"
        win_abs = "C:\\Us" + "ers\\review-fixture\\private.md"
        win_spaced = "C:\\Us" + "ers\\review-fixture\\My Docs\\secret file.md"
        win_vol_root = "\\Us" + "ers\\alice-fixture\\secret.md"
        win_drive_rel = "D:drive-secret.md"
        unc_abs = "\\\\fileserver\\private-share\\note.md"
        unc_spaced = "\\\\fileserver\\My Private Share\\secret note.md"
        tilde_path = "~/review-fixture/private.md"
        tilde_user_posix = "~username-fixture/secret.md"
        tilde_user_win = "~username-fixture\\secret.md"
        file_uri = "file:///etc/passwd"
        flag_attached = "-I/ho" + "me/review-fixture/My Include Dir"
        flag_extless = "-I/ho" + "me/op-fixture/my fixture-suffix"
        posix_extless = "/var/private space/no_ext_suffix"
        win_extless = "C:\\Us" + "ers\\Alice Smith\\noext"
        long_flag_attached = "--extra=/ho" + "me/review-fixture/My Folder/file.md"
        vault_escape = "../../outside-fixture/secret.md"

        (self.vault / "Projects").mkdir()
        (self.vault / "team-a").mkdir()
        (self.vault / "v1.").mkdir()
        (self.vault / "team-a" / "x.md").write_text("# Team A\n", encoding="utf-8")
        (self.vault / "v1." / "x.md").write_text("# V1\n", encoding="utf-8")
        (self.vault / "Projects" / "Garden plan.md").write_text(
            f"# Host Links\n"
            f"- [team](../team-a/x.md) and [v1](../v1./x.md)\n"
            f"- [posix]({posix_abs})\n"
            f"- [posix_sp](<{posix_spaced}>)\n"
            f"- [posix_extless](<{posix_extless}>)\n"
            f"- [win]({win_abs})\n"
            f"- [win_sp](<{win_spaced}>)\n"
            f"- [win_extless](<{win_extless}>)\n"
            f"- [vol]({win_vol_root})\n"
            f"- [drive]({win_drive_rel})\n"
            f"- [unc]({unc_abs})\n"
            f"- [unc_sp](<{unc_spaced}>)\n"
            f"- [tilde]({tilde_path})\n"
            f"- [tilde_u1]({tilde_user_posix})\n"
            f"- [tilde_u2]({tilde_user_win})\n"
            f"- [file]({file_uri})\n"
            f"- [esc]({vault_escape})\n"
            f"- [flag_extless](<{flag_extless}>)\n"
            f"- [[{posix_abs}]]\n"
            f"- [[{posix_extless}]]\n"
            f"- [[{win_extless}]]\n"
            f"- [[{win_vol_root}]]\n"
            f"- [[{tilde_user_posix}]]\n"
            f"- [[{flag_attached}]]\n"
            f"- [[{flag_extless}]]\n"
            f"- [[Secret-{SECRET}]]\n",
            encoding="utf-8",
        )

        leaks = (
            posix_abs,
            posix_spaced,
            posix_extless,
            win_abs,
            win_spaced,
            win_extless,
            win_vol_root,
            win_drive_rel,
            unc_abs,
            unc_spaced,
            tilde_path,
            tilde_user_posix,
            tilde_user_win,
            file_uri,
            flag_extless,
            "review-fixture",
            "op-fixture",
            "fixture-suffix",
            "private space",
            "no_ext_suffix",
            "Alice Smith",
            "noext",
            "alice-fixture",
            "username-fixture",
            "outside-fixture",
            "private-share",
            "My Private Share",
            "My Secret Vault",
            "My Include Dir",
            "drive-secret",
            "passwd",
            SECRET,
        )

        # 1. CLI JSON
        res_json = self.run_kit("links", "--vault", str(self.vault), "--broken", "--json")
        self.assertEqual(0, res_json.returncode, res_json.stderr)
        payload = json.loads(res_json.stdout)
        self.assertGreaterEqual(payload["broken_links_count"], 23)
        self.assertIn("Projects/Garden plan.md", res_json.stdout)
        for leak in leaks:
            self.assertNotIn(leak, res_json.stdout)

        # 2. CLI Text
        res_txt = self.run_kit("links", "--vault", str(self.vault), "--broken")
        self.assertEqual(0, res_txt.returncode, res_txt.stderr)
        self.assertIn("Projects/Garden plan.md", res_txt.stdout)
        for leak in leaks:
            self.assertNotIn(leak, res_txt.stdout)

        # 3. MCP JSON
        rep = self.call_mcp("vault_links", {"broken": True})
        self.assertFalse(rep["result"]["isError"])
        mcp_raw = rep["result"]["content"][0]["text"]
        self.assertIn("Projects/Garden plan.md", mcp_raw)
        for leak in leaks:
            self.assertNotIn(leak, mcp_raw)

        # Verify ordinary vault-relative paths (Garden plan.md, team-a/x.md, v1./x.md) stayed intact
        rep_note = self.call_mcp("vault_links", {"path": "Projects/Garden plan.md"})
        self.assertFalse(rep_note["result"]["isError"])
        note_obj = json.loads(rep_note["result"]["content"][0]["text"])
        self.assertEqual(["team-a/x.md", "v1./x.md"], note_obj["outgoing"])

        # 4. CLI argument/usage stderr AND JSON errors redact ALL host-path shapes
        bad_arg_cases = [
            ("--limit", posix_abs, ("review-fixture", "private.md")),
            ("--limit", posix_spaced, ("review-fixture", "My Secret Vault", "plan note.md")),
            ("--limit", win_abs, ("review-fixture", "private.md")),
            ("--limit", win_spaced, ("review-fixture", "My Docs", "secret file.md")),
            ("--limit", win_vol_root, ("alice-fixture", "secret.md")),
            ("--limit", win_drive_rel, ("drive-secret",)),
            ("--limit", unc_abs, ("fileserver", "private-share")),
            ("--limit", unc_spaced, ("fileserver", "My Private Share")),
            ("--limit", tilde_path, ("review-fixture", "private.md")),
            ("--limit", tilde_user_posix, ("username-fixture", "secret.md")),
            ("--limit", tilde_user_win, ("username-fixture", "secret.md")),
            ("--limit", "~", ()),
            ("--limit", file_uri, ("passwd",)),
            ("--limit", flag_attached, ("review-fixture", "My Include Dir")),
            ("--limit=inline /ho" + "me/op-fixture/my fixture-suffix", None, ("op-fixture", "fixture-suffix")),
            ("--limit", "inline /ho" + "me/op-fixture/my fixture-suffix", ("op-fixture", "fixture-suffix")),
            ("Home.md", "inline /ho" + "me/op-fixture/my fixture-suffix", ("op-fixture", "fixture-suffix")),
            ("-I/ho" + "me/review-fixture/inc", None, ("review-fixture", "inc")),
            ("Home.md", flag_attached, ("review-fixture", "My Include Dir")),
            ("Home.md", long_flag_attached, ("review-fixture", "My Folder")),
            ("Home.md", posix_spaced, ("review-fixture", "My Secret Vault")),
            ("Home.md", "/ho" + "me/review-fixture/No Ext Spaced Dir", ("review-fixture", "No Ext Spaced Dir")),
        ]
        for arg1, arg2, forbidden in bad_arg_cases:
            extra = [arg1] + ([arg2] if arg2 is not None else [])
            with self.subTest(extra=extra):
                r_err = self.run_kit("links", "--vault", str(self.vault), *extra)
                self.assertEqual(2, r_err.returncode, r_err.stdout + r_err.stderr)
                self.assertEqual("", r_err.stdout)
                self.assertIn("[REDACTED_PATH]", r_err.stderr)
                for item in forbidden:
                    self.assertNotIn(item, r_err.stderr)

                r_jerr = self.run_kit("links", "--vault", str(self.vault), "--json", *extra)
                self.assertEqual(2, r_jerr.returncode, r_jerr.stdout + r_jerr.stderr)
                self.assertEqual("", r_jerr.stderr)
                parsed_err = json.loads(r_jerr.stdout)
                self.assertEqual(1, parsed_err["schema_version"])
                self.assertIn("[REDACTED_PATH]", parsed_err["error"])
                for item in forbidden:
                    self.assertNotIn(item, r_jerr.stdout)

        # 5. Direct unit test of _redact_host_paths keeps ordinary vault-relative spaced paths intact
        cv = _load_coldvault()
        safe_msg = "Note links: Projects/Garden plan.md:12 [wikilink] -> Writing/My notes/2026 plan.md"
        self.assertEqual(safe_msg, cv._redact_host_paths(safe_msg))
        self.assertEqual("error: [REDACTED_PATH] missing", cv._redact_host_paths(f"error: {posix_spaced} missing"))
        self.assertEqual("arg -I[REDACTED_PATH] bad", cv._redact_host_paths(f"arg -I{posix_abs} bad"))

    # --- Zero-write guarantee (TMPDIR inside vault + sys.addaudithook) ---

    def test_zero_writes_even_with_tmpdir_and_tempfile_tempdir_inside_vault(self):
        self._populate_graph_vault()
        sub_dir = self.vault / "Writing"
        sym_tmp = self.base / "tmp-link-into-vault"
        sym_tmp.symlink_to(self.vault, target_is_directory=True)

        # 1. Subprocess checks (CLI + MCP) with TMPDIR pointing to vault root, subdir, and symlink
        for tmp_target in (self.vault, sub_dir, sym_tmp):
            with self.subTest(tmpdir=str(tmp_target)):
                before_snap = _tree_snapshot(self.vault)
                before_root_mtime = self.vault.stat().st_mtime_ns
                before_sub_mtime = sub_dir.stat().st_mtime_ns
                env = {**self.env, "TMPDIR": str(tmp_target), "TEMP": str(tmp_target), "TMP": str(tmp_target)}

                res_cli = self.run_kit("links", "--vault", str(self.vault), "--json", env=env)
                self.assertEqual(0, res_cli.returncode, res_cli.stderr)
                self.assertEqual(5, json.loads(res_cli.stdout)["notes_scanned"])

                rep_mcp = self.call_mcp("vault_links", {}, env=env)
                self.assertFalse(rep_mcp["result"]["isError"])
                self.assertEqual(5, json.loads(rep_mcp["result"]["content"][0]["text"])["notes_scanned"])

                self.assertEqual(before_snap, _tree_snapshot(self.vault))
                self.assertEqual(before_root_mtime, self.vault.stat().st_mtime_ns)
                self.assertEqual(before_sub_mtime, sub_dir.stat().st_mtime_ns)

        # 2. In-process audit hook proves ZERO mkdir/write syscalls anywhere when TMPDIR & tempfile.tempdir = vault
        cv = _load_coldvault()
        any_writes = []
        active = {"on": False}

        def audit_hook(event, args):
            if not active["on"]:
                return
            if event in ("os.mkdir", "os.makedirs", "os.unlink", "os.rename", "os.replace"):
                any_writes.append((event, args))
            elif event == "open" and len(args) >= 2:
                mode_arg = args[1]
                flags_arg = args[2] if len(args) >= 3 else 0
                is_write = (isinstance(mode_arg, str) and any(c in mode_arg for c in "wax+")) or (
                    isinstance(flags_arg, int) and bool(flags_arg & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC))
                )
                if is_write:
                    any_writes.append((event, args))

        sys.addaudithook(audit_hook)
        old_env = {k: os.environ.get(k) for k in ("TMPDIR", "TEMP", "TMP")}
        old_tempdir = tempfile.tempdir
        vfd = os.open(self.vault, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            for k in ("TMPDIR", "TEMP", "TMP"):
                os.environ[k] = str(self.vault)
            tempfile.tempdir = str(self.vault)
            active["on"] = True
            rep1 = cv._links_report(vfd)
            rep2 = cv._links_report(vfd, note_path="Home.md")
            rep3 = cv._mcp_links(vfd, {}, 24000)
            rep4 = cv._mcp_links(vfd, {"path": "Projects/Garden plan.md"}, 24000)
            active["on"] = False
            self.assertEqual(5, rep1["notes_scanned"])
            self.assertEqual("Home.md", rep2["path"])
            self.assertEqual(5, rep3["notes_scanned"])
            self.assertEqual("Projects/Garden plan.md", rep4["path"])
            self.assertEqual([], any_writes)
        finally:
            active["on"] = False
            os.close(vfd)
            tempfile.tempdir = old_tempdir
            for k, val in old_env.items():
                if val is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = val

    # --- Symlink, FIFO, hidden, traversal, binary, oversized, and FD-leak safety ---

    def test_symlinks_fifos_hidden_oversized_binary_and_fd_cleanup(self):
        self._populate_graph_vault()
        outside = self.base / "outside"
        outside.mkdir()
        (outside / "secret.md").write_text("# Secret\n[[Home]]\n", encoding="utf-8")

        # Symlink file, symlink dir, FIFO, hidden folder, invalid UTF-8, NUL-byte note, oversized note
        (self.vault / "SymlinkNote.md").symlink_to(outside / "secret.md")
        (self.vault / "SymlinkDir").symlink_to(outside, target_is_directory=True)
        os.mkfifo(self.vault / "FifoNote.md")
        (self.vault / ".hidden").mkdir()
        (self.vault / ".hidden" / "Secret.md").write_text("[[Home]]\n", encoding="utf-8")
        (self.vault / ".coldvault").mkdir()
        (self.vault / ".coldvault" / "Internal.md").write_text("[[Home]]\n", encoding="utf-8")
        (self.vault / "BadUtf8.md").write_bytes(b"\xff\xfe\x00invalid")
        (self.vault / "NulNote.md").write_bytes(b"# Title\x00[[Home]]\n")
        (self.vault / "DirNamed.md").mkdir()

        # Vault-wide scan completes without hanging, skips unsafe/invalid entries, never reads outside/hidden
        res = self.run_kit("links", "--vault", str(self.vault), "--json")
        self.assertEqual(0, res.returncode, res.stderr)
        payload = json.loads(res.stdout)
        self.assertEqual(5, payload["notes_scanned"])
        self.assertEqual(2, payload["skipped_notes"])  # BadUtf8.md + NulNote.md
        raw = res.stdout
        for forbidden in ("SymlinkNote.md", "SymlinkDir", "FifoNote.md", ".hidden", ".coldvault", "secret.md"):
            self.assertNotIn(forbidden, raw)

        # Single-note mode refuses traversal, absolute, NUL, hidden, backslash, non-.md with CLI exit 2
        # and MCP JSON-RPC -32602 (INVALID_PARAMS)
        invalid_param_paths = [
            "../outside/secret.md",
            "Projects/../../outside/secret.md",
            "/etc/passwd",
            "a\x00b.md",
            ".hidden/Secret.md",
            ".coldvault/Internal.md",
            "Attachments/diagram.png",
            "Projects\\Alpha.md",
        ]
        for bad in invalid_param_paths:
            with self.subTest(invalid_param_path=bad):
                if "\x00" not in bad:
                    r = self.run_kit("links", "--vault", str(self.vault), "--note", bad, "--json")
                    self.assertEqual(2, r.returncode, r.stdout + r.stderr)
                    err = json.loads(r.stdout)
                    self.assertEqual(1, err["schema_version"])
                    self.assertNotIn(str(self.vault), r.stdout)
                    self.assertNotIn(str(outside), r.stdout)
                    self.assertNotIn("/etc/passwd", r.stdout)

                rep = self.call_mcp("vault_links", {"path": bad})
                self.assertIn("error", rep, rep)
                self.assertEqual(-32602, rep["error"]["code"], rep)
                err_msg = rep["error"]["message"]
                self.assertNotIn(str(self.vault), err_msg)
                self.assertNotIn(str(outside), err_msg)
                self.assertNotIn("/etc/passwd", err_msg)

        # Syntactically valid vault-relative .md paths that fail disk checks return CLI exit 2 and MCP isError=True
        runtime_refused_paths = [
            "SymlinkNote.md",
            "SymlinkDir/secret.md",
            "FifoNote.md",
            "DirNamed.md",
            "BadUtf8.md",
            "NulNote.md",
            "DoesNotExist.md",
        ]
        for bad in runtime_refused_paths:
            with self.subTest(runtime_refused_path=bad):
                r = self.run_kit("links", "--vault", str(self.vault), "--note", bad, "--json")
                self.assertEqual(2, r.returncode, r.stdout + r.stderr)
                err = json.loads(r.stdout)
                self.assertEqual(1, err["schema_version"])
                self.assertNotIn(str(self.vault), r.stdout)
                self.assertNotIn(str(outside), r.stdout)

                rep = self.call_mcp("vault_links", {"path": bad})
                self.assertTrue(rep["result"]["isError"], rep)
                mcp_txt = rep["result"]["content"][0]["text"]
                self.assertNotIn(str(self.vault), mcp_txt)
                self.assertNotIn(str(outside), mcp_txt)

        # Oversized note is skipped cleanly during scan (while still a valid link target)
        # and refused in single-note mode without crashing or leaking paths
        (self.vault / "Big.md").write_text("# Big\n" + ("x" * 700) + "\n", encoding="utf-8")
        (self.vault / "RefBig.md").write_text("# Ref\n[[Big]]\n", encoding="utf-8")
        cv = _load_coldvault()
        vfd = os.open(self.vault, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        orig_cap = cv._MCP_NOTE_BYTES
        try:
            cv._MCP_NOTE_BYTES = 512
            rep_big = cv._links_report(vfd)
            self.assertEqual(6, rep_big["notes_scanned"])  # 5 original + RefBig.md
            self.assertEqual(3, rep_big["skipped_notes"])  # BadUtf8 + NulNote + Big.md
            self.assertFalse(any(b["source"] == "RefBig.md" for b in rep_big["broken_links"]))
            with self.assertRaises(cv._ToolError) as ctx:
                cv._links_report(vfd, note_path="Big.md")
            self.assertIn("too large", str(ctx.exception))
        finally:
            cv._MCP_NOTE_BYTES = orig_cap
            os.close(vfd)

        # FD leak check
        if os.path.isdir("/proc/self/fd"):
            vfd = os.open(self.vault, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                before_fds = len(os.listdir("/proc/self/fd"))
                cv._links_report(vfd)
                cv._links_report(vfd, note_path="Home.md")
                after_fds = len(os.listdir("/proc/self/fd"))
                self.assertEqual(before_fds, after_fds)
            finally:
                os.close(vfd)

    # --- MCP vault_links schema validation, framing, and full-envelope wire budgeting ---

    def test_mcp_vault_links_schema_validation_and_framing(self):
        self._populate_graph_vault()

        # 1. tools/list has vault_links with _MCP_READ_ONLY annotations
        listed_res = self.run_kit(
            "mcp",
            "--vault",
            str(self.vault),
            stdin=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}) + "\n",
        )
        self.assertEqual(0, listed_res.returncode, listed_res.stderr)
        tools = {t["name"]: t for t in json.loads(listed_res.stdout)["result"]["tools"]}
        self.assertIn("vault_links", tools)
        ann = tools["vault_links"]["annotations"]
        self.assertTrue(ann["readOnlyHint"])
        self.assertFalse(ann["destructiveHint"])
        self.assertTrue(ann["idempotentHint"])
        self.assertFalse(ann["openWorldHint"])

        # 2. Invalid params return JSON-RPC -32602 (INVALID_PARAMS)
        bad_params = [
            {"unknown_key": 1},
            {"/ho" + "me/review-fixture/secret": 1},
            {"limit": True},
            {"limit": False},
            {"limit": "10"},
            {"limit": 1.5},
            {"limit": 0},
            {"limit": -3},
            {"limit": 501},
            {"limit": 10**9},
            {"orphans": "true"},
            {"orphans": 1},
            {"orphans": None},
            {"broken": "false"},
            {"broken": 0},
            {"path": ""},
            {"path": "   "},
            {"path": 123},
            {"path": "a" * 513},
            {"path": "Home.md", "orphans": True},
        ]
        stdin = "".join(
            json.dumps({
                "jsonrpc": "2.0",
                "id": idx,
                "method": "tools/call",
                "params": {"name": "vault_links", "arguments": args},
            }) + "\n"
            for idx, args in enumerate(bad_params, start=1)
        )
        res = self.run_kit("mcp", "--vault", str(self.vault), stdin=stdin)
        self.assertEqual(0, res.returncode, res.stderr)
        replies = [json.loads(line) for line in res.stdout.splitlines() if line.strip()]
        self.assertEqual(len(bad_params), len(replies))
        for args, reply in zip(bad_params, replies):
            with self.subTest(args=args):
                self.assertIn("error", reply, reply)
                self.assertEqual(-32602, reply["error"]["code"], reply)
                self.assertNotIn("review-fixture", reply["error"]["message"])

        # 3. Content-Length framing round-trip (summary + single-note)
        cl_in = (
            _encode_cl({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "vault_links", "arguments": {}}})
            + _encode_cl({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "vault_links", "arguments": {"path": "Home.md"}}})
        )
        proc = subprocess.run(
            [sys.executable, str(KIT), "mcp", "--vault", str(self.vault)],
            input=cl_in,
            env=self.env,
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(0, proc.returncode, proc.stderr.decode("utf-8", errors="replace"))
        self.assertTrue(proc.stdout.startswith(b"Content-Length: "))
        cl_replies, _ = _parse_cl_frames(proc.stdout)
        self.assertEqual(2, len(cl_replies))
        self.assertFalse(cl_replies[0]["result"]["isError"])
        self.assertEqual(5, json.loads(cl_replies[0]["result"]["content"][0]["text"])["notes_scanned"])
        self.assertFalse(cl_replies[1]["result"]["isError"])
        self.assertEqual("Home.md", json.loads(cl_replies[1]["result"]["content"][0]["text"])["path"])

    def test_mcp_vault_links_small_budget_and_unicode_path_budget(self):
        # Many notes + broken links with 512-byte budget
        (self.vault / "Hub.md").write_text(
            "\n".join(f"[[Note{i:03d}]] [[BrokenTarget{i:03d}]]" for i in range(60)) + "\n",
            encoding="utf-8",
        )
        for i in range(60):
            (self.vault / f"Note{i:03d}.md").write_text(f"# Note {i}\n[[Hub]]\n", encoding="utf-8")
        for i in range(30):
            (self.vault / f"Orphan{i:03d}.md").write_text(f"# Orphan {i}\n", encoding="utf-8")

        rep = self.call_mcp("vault_links", {"limit": 500}, argv=("--max-output-chars", "512"))
        self.assertFalse(rep["result"]["isError"], rep)
        raw_text = rep["result"]["content"][0]["text"]
        self.assertLessEqual(len(raw_text.encode("utf-8")), 512)
        payload = json.loads(raw_text)
        self.assertTrue(payload["truncated"])
        self.assertEqual(91, payload["notes_scanned"])
        self.assertEqual(60, payload["broken_links_count"])
        self.assertEqual(30, payload["orphan_notes_count"])

        # Long nested Unicode note path (>512 UTF-8 bytes) at 512-byte budget
        seg = "日本語ディレクトリ" * 3  # 27 chars, 81 UTF-8 bytes
        nested_parts = [seg for _ in range(7)]
        note_dir = self.vault.joinpath(*nested_parts)
        note_dir.mkdir(parents=True)
        note_file = note_dir / "ノート.md"
        note_file.write_text("# タイトル\n[[Hub]]\n[[MissingUni]]\n", encoding="utf-8")
        rel_path = note_file.relative_to(self.vault).as_posix()
        self.assertLessEqual(len(rel_path), 512)
        self.assertGreater(len(rel_path.encode("utf-8")), 512)

        rep_uni = self.call_mcp("vault_links", {"path": rel_path}, argv=("--max-output-chars", "512"))
        self.assertFalse(rep_uni["result"]["isError"], rep_uni)
        uni_text = rep_uni["result"]["content"][0]["text"]
        self.assertLessEqual(len(uni_text.encode("utf-8")), 512)
        uni_payload = json.loads(uni_text)
        self.assertTrue(uni_payload["truncated"])
        self.assertEqual(1, uni_payload["outgoing_count"])
        self.assertEqual(1, uni_payload["broken_links_count"])

    def test_mcp_vault_links_full_envelope_wire_cap_with_unicode_and_worst_case_id(self):
        # Create a vault with nested emoji directory + emoji broken link targets whose UTF-8 JSON
        # fits easily under --max-output-chars 2000000 (and even under 1 MiB in UTF-8), while the
        # double-encoded ASCII JSON-RPC wire envelope WOULD exceed 1 MiB (> 1.4 MiB) without full-
        # envelope wire budgeting!
        seg = "\U0001f33f" * 50  # 50 non-BMP chars -> 200 UTF-8 bytes (fits 255-byte fs name limit), 600 ASCII bytes
        deep_dir = self.vault / seg / seg / seg  # 150 emojis -> 1800 ASCII bytes in source path
        deep_dir.mkdir(parents=True)
        target_emoji = "\U0001f338" * 105  # 105 non-BMP chars -> 1260 ASCII bytes in target (<= 120 chars)
        (deep_dir / "Hub.md").write_text(
            "\n".join(f"[[{target_emoji}_{i:03d}]]" for i in range(420)) + "\n",
            encoding="utf-8",
        )

        # Prove untrimmed payload genuinely exceeds the 1 MiB wire cap while staying well under 2M UTF-8 budget
        cv = _load_coldvault()
        vfd = os.open(self.vault, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            untrimmed = cv._links_report(vfd, broken=True, limit=500)
        finally:
            os.close(vfd)
        self.assertEqual(420, len(untrimmed["broken_links"]))
        self.assertLess(cv._utf8_json_bytes(untrimmed), 1024 * 1024)
        self.assertGreater(cv._mcp_wire_envelope_bytes(untrimmed), 1024 * 1024)

        worst_id = "\U0001f600" * 128  # max valid 128-char non-BMP request id
        req = {
            "jsonrpc": "2.0",
            "id": worst_id,
            "method": "tools/call",
            "params": {"name": "vault_links", "arguments": {"broken": True, "limit": 500}},
        }
        proc = subprocess.run(
            [sys.executable, str(KIT), "mcp", "--vault", str(self.vault), "--max-output-chars", "2000000"],
            input=_encode_cl(req),
            env=self.env,
            capture_output=True,
            timeout=60,
        )
        self.assertEqual(0, proc.returncode, proc.stderr.decode("utf-8", errors="replace"))
        self.assertLessEqual(len(proc.stdout), 1024 * 1024)
        replies, frame_sizes = _parse_cl_frames(proc.stdout)
        self.assertEqual(1, len(replies))
        self.assertLessEqual(frame_sizes[0], 1024 * 1024)
        # Must NOT fail with -32603 "Response too large"!
        self.assertNotIn("error", replies[0], replies[0])
        self.assertFalse(replies[0]["result"]["isError"], replies[0])
        payload = json.loads(replies[0]["result"]["content"][0]["text"])
        self.assertEqual(1, payload["notes_scanned"])
        self.assertEqual(420, payload["broken_links_count"])
        self.assertLess(len(payload["broken_links"]), 420)
        self.assertGreater(len(payload["broken_links"]), 0)
        self.assertTrue(payload["truncated"])

    # --- Regex safety (Python 3.11 gh-106052 zero possessive group quantifiers + linear time) ---

    def assert_linear_cpu(self, label, work, build, base, ceiling):
        inputs = [build(base * CPU_SCALE ** step) for step in range(3)]
        for _ in range(CPU_ATTEMPTS):
            small, medium, large = _min_cpu_seconds(*(lambda value=value: work(value) for value in inputs))
            if large - medium < CPU_MAX_GROWTH * (medium - small):
                break
        self.assertLess(
            large - medium, CPU_MAX_GROWTH * (medium - small),
            f"{label}: superlinear CPU time, {small:.6f}s, {medium:.6f}s, {large:.6f}s for {CPU_SCALE}x input steps",
        )
        self.assertLess(large, ceiling, f"{label}: over the CPU ceiling")

    def test_linear_cpu_assertion_rejects_quadratic_regex_and_slow_linear_work(self):
        quadratic = re.compile(r"\[x\]\([^)\n]+\)")

        def build(n):
            return "[x](" * n

        def quadratic_after_fixed_setup(text):
            quadratic.findall(build(50))
            quadratic.findall(text)

        for label, work in (("quadratic", quadratic.findall), ("setup + quadratic", quadratic_after_fixed_setup)):
            with self.subTest(work=label), self.assertRaisesRegex(AssertionError, "superlinear CPU time"):
                self.assert_linear_cpu(label, work, build, 16, float("inf"))

        linear = re.compile(r"\[x\]\(")
        self.assert_linear_cpu("linear", linear.findall, build, 2048, float("inf"))
        with self.assertRaisesRegex(AssertionError, "over the CPU ceiling"):
            self.assert_linear_cpu("linear", linear.findall, build, 2048, 0.0)

    def test_adversarial_links_reach_both_matchers_and_expose_quadratic_ones(self):
        cv = _load_coldvault()
        expected = ([("a", 1), ("a", 2)], [("b", 3), ("b", 4)])
        for n in (512, 4096, 32768):
            self.assertEqual(expected, cv._extract_internal_links_with_lines(_adversarial_links(n)))

        for name, quadratic in (
            ("_VERIFY_WIKILINK_RE", re.compile(r"\[\[([^\]\n]+)\]\]")),
            ("_iter_mdlinks_in_line", cv._VERIFY_MDLINK_RE.findall),
        ):
            with self.subTest(matcher=name), mock.patch.object(cv, name, quadratic):
                with self.assertRaisesRegex(AssertionError, "superlinear CPU time"):
                    self.assert_linear_cpu(
                        name, cv._extract_internal_links_with_lines, _adversarial_links, 32, float("inf"),
                    )

    def test_regexes_linear_time_and_no_possessive_group_quantifiers(self):
        cv = _load_coldvault()
        patterns = [
            cv._VERIFY_WIKILINK_RE.pattern,
            cv._VERIFY_MDLINK_RE.pattern,
            cv._VERIFY_URL_SCHEME_RE.pattern,
            cv._VERIFY_DRIVE_PATH_RE.pattern,
            cv._VERIFY_FILE_URI_RE.pattern,
            cv._VERIFY_CODE_RE.pattern,
            cv._HOST_PATH_FLAG_PREFIX_RE.pattern,
            cv._HOST_PATH_QUOTED_RE.pattern,
            cv._HOST_PATH_TILDE_TOKEN_RE.pattern,
            cv._HOST_PATH_EXT_RE.pattern,
        ]
        for pat in patterns:
            self.assertNotRegex(pat, r"\)(?:\*\+|\+\+|\?\+|\{\d+,?\d*\}\+)", f"possessive group quantifier in {pat!r}")

        adversarial_md = _adversarial_links(5000)
        adversarial_paths = ("/a " * 8000) + ("C:\\a " * 4000) + ("~u " * 4000) + ("'x" * 4000)

        def parse_and_redact():
            cv._extract_internal_links_with_lines(adversarial_md)
            cv._redact_host_paths(adversarial_paths)

        [elapsed] = _min_cpu_seconds(parse_and_redact)
        self.assertLess(elapsed, 2.0, f"adversarial parsing/redaction took {elapsed:.2f}s CPU")
        self.assert_linear_cpu(
            "link extraction", cv._extract_internal_links_with_lines, _adversarial_links, 512, 2.0,
        )
        for label, build in (
            ("[[a]][[a...", lambda n: "[[a]]" + "[[a" * n),
            ("[[a...]]", lambda n: "[[a" * n + "]]"),
        ):
            with self.subTest(wikilink=label):
                self.assertEqual(["a"], cv._VERIFY_WIKILINK_RE.findall(build(4096)))
                self.assert_linear_cpu(label, cv._VERIFY_WIKILINK_RE.findall, build, 4096, 0.5)
        self.assert_linear_cpu(
            "path redaction", cv._redact_host_paths,
            lambda n: ("/a " * (2 * n)) + ("C:\\a " * n) + ("~u " * n) + ("'x" * n),
            64, 2.0,
        )

        # P1-2 / R3 / R4 regression: unmatched and partially closed '](' groups must stay strictly O(N) (< 100 ms)
        for count in (1024, 2048, 4096):
            for line, expect_empty in (
                (("](" * count) + ")", True),
                (("]( " * count) + ")", True),
                (("[a](" * count) + ")", True),
                (("](" * count) + (")" * (count // 2)), True),
                (("[a](" * count) + (")" * (count // 2)), False),
            ):
                found = list(cv._iter_mdlinks_in_line(line))
                [elapsed_case] = _min_cpu_seconds(lambda: list(cv._iter_mdlinks_in_line(line)))
                if expect_empty:
                    self.assertEqual([], found)
                else:
                    self.assertLessEqual(len(found), 1)
                self.assertLess(elapsed_case, 0.1, f"_iter_mdlinks_in_line({count}) took {elapsed_case:.4f}s CPU")

        def unmatched_groups():
            self.assertEqual([], list(cv._iter_mdlinks_in_line(("](" * 32768) + ")")))
            self.assertEqual([], list(cv._iter_mdlinks_in_line(("]( " * 32768) + ")")))
            self.assertEqual([], list(cv._iter_mdlinks_in_line(("[a](" * 32768) + ")")))

        def partially_closed_groups():
            self.assertEqual([], list(cv._iter_mdlinks_in_line(("](" * 32768) + (")" * 16384))))
            self.assertEqual(1, len(list(cv._iter_mdlinks_in_line(("[a](" * 32768) + (")" * 16384)))))

        unmatched_cpu, partial_cpu = _min_cpu_seconds(unmatched_groups, partially_closed_groups)
        self.assertLess(unmatched_cpu, 0.5)
        self.assertLess(partial_cpu, 0.5)

        for label, build in (
            ("](...)", lambda n: ("](" * n) + ")"),
            ("]( ...)", lambda n: ("]( " * n) + ")"),
            ("[a](...)", lambda n: ("[a](" * n) + ")"),
            ("](...))", lambda n: ("](" * n) + (")" * (n // 2))),
            ("[a](...))", lambda n: ("[a](" * n) + (")" * (n // 2))),
            ("[a](<...)", lambda n: ("[a](<" * n) + ")"),
            ('[a](x "...)', lambda n: ('[a](x "' * n) + ")"),
            ("[a](b)[x](...", lambda n: "[a](b)" + ("[x](" * n)),
        ):
            with self.subTest(shape=label):
                self.assert_linear_cpu(label, lambda line: list(cv._iter_mdlinks_in_line(line)), build, 512, 0.5)

    def test_balanced_parentheses_in_markdown_links_and_unmatched_parens_parity(self):
        cv = _load_coldvault()
        self.assertEqual(["foo_(bar).md"], list(cv._iter_mdlinks_in_line("[a](foo_(bar).md)")))
        self.assertEqual(["x.md"], list(cv._iter_mdlinks_in_line('[a](x.md "phase (draft")')))
        self.assertEqual(["x.md"], list(cv._iter_mdlinks_in_line("[a](x.md 'phase (draft')")))
        self.assertEqual(["paren(.md"], list(cv._iter_mdlinks_in_line("[a](<paren(.md>)")))
        self.assertEqual(["valid.md"], list(cv._iter_mdlinks_in_line("[a](missing (paren) [b](valid.md)")))
        self.assertEqual(["x.md", "y.md"], list(cv._iter_mdlinks_in_line("[a](x.md) [b](y.md)")))

        # 1. All targets exist: 0 broken links, 0 orphans, exact parity with verify --deep
        (self.vault / "foo_(bar).md").write_text("# Paren Note\n", encoding="utf-8")
        (self.vault / "paren(.md").write_text("# Unbalanced Paren Name\n", encoding="utf-8")
        (self.vault / "valid.md").write_text("# Valid\n", encoding="utf-8")
        (self.vault / "x.md").write_text("# X\n", encoding="utf-8")
        (self.vault / "y.md").write_text("# Y\n", encoding="utf-8")
        (self.vault / "Index.md").write_text(
            "# Index\n"
            "- [a](foo_(bar).md)\n"
            '- [t1](x.md "phase (draft")\n'
            "- [t2](x.md 'phase (draft')\n"
            "- [ang](<paren(.md>)\n"
            "- [a](missing (paren) [b](valid.md)\n"
            "- [a](x.md) [b](y.md)\n",
            encoding="utf-8",
        )

        res_links = self.run_kit("links", "--vault", str(self.vault), "--json")
        self.assertEqual(0, res_links.returncode, res_links.stdout + res_links.stderr)
        summary = json.loads(res_links.stdout)
        self.assertEqual(6, summary["notes_scanned"])
        self.assertEqual(7, summary["resolved_links"])
        self.assertEqual(0, summary["broken_links_count"])
        self.assertEqual(0, summary["orphan_notes_count"])
        self.assertEqual([], summary["broken_links"])
        self.assertEqual([], summary["orphan_notes"])

        res_idx = self.run_kit("links", "--vault", str(self.vault), "--note", "Index.md", "--json")
        self.assertEqual(0, res_idx.returncode, res_idx.stderr)
        idx_payload = json.loads(res_idx.stdout)
        self.assertEqual(["foo_(bar).md", "paren(.md", "valid.md", "x.md", "y.md"], idx_payload["outgoing"])
        self.assertEqual(0, idx_payload["broken_links_count"])

        res_paren = self.run_kit("links", "--vault", str(self.vault), "--note", "foo_(bar).md", "--json")
        self.assertEqual(0, res_paren.returncode, res_paren.stderr)
        paren_payload = json.loads(res_paren.stdout)
        self.assertEqual(["Index.md"], paren_payload["backlinks"])
        self.assertFalse(paren_payload["is_orphan"])

        res_ang = self.run_kit("links", "--vault", str(self.vault), "--note", "paren(.md", "--json")
        self.assertEqual(0, res_ang.returncode, res_ang.stderr)
        ang_payload = json.loads(res_ang.stdout)
        self.assertEqual(["Index.md"], ang_payload["backlinks"])
        self.assertFalse(ang_payload["is_orphan"])

        res_verify = self.run_kit("verify", "--vault", str(self.vault), "--deep", "--json")
        self.assertEqual(0, res_verify.returncode, res_verify.stdout + res_verify.stderr)
        verify_payload = json.loads(res_verify.stdout)
        verify_broken = [i for i in verify_payload["issues"] if i["code"] == "broken_link"]
        self.assertEqual(0, len(verify_broken))

        # 2. Missing targets with '(' in quoted titles and angle-bracket destinations are reported by BOTH links and verify --deep
        (self.vault / "MissingCases.md").write_text(
            "# Missing\n"
            '- [m1](missing_titled.md "phase (draft")\n'
            "- [m2](missing_single.md 'phase (draft')\n"
            "- [m3](<missing_paren(.md>)\n",
            encoding="utf-8",
        )
        res_links_m = self.run_kit("links", "--vault", str(self.vault), "--broken", "--json")
        self.assertEqual(0, res_links_m.returncode, res_links_m.stderr)
        broken_m = json.loads(res_links_m.stdout)
        self.assertEqual(3, broken_m["broken_links_count"])
        self.assertEqual(
            ["missing_titled.md", "missing_single.md", "missing_paren(.md"],
            [b["target"] for b in broken_m["broken_links"]],
        )
        res_verify_m = self.run_kit("verify", "--vault", str(self.vault), "--deep", "--json")
        self.assertEqual(0, res_verify_m.returncode, res_verify_m.stderr)
        verify_broken_m = [i for i in json.loads(res_verify_m.stdout)["issues"] if i["code"] == "broken_link"]
        self.assertEqual(3, len(verify_broken_m))

    def test_backslash_escaped_destinations_resolve_and_preserve_unc_redaction(self):
        # 1. Existing files referenced with interior AND leading CommonMark §2.4 backslash escapes
        # resolve in BOTH links & verify --deep
        (self.vault / "paren(1).md").write_text("# Paren 1\n", encoding="utf-8")
        (self.vault / "(leading.md").write_text("# Leading Open Paren\n", encoding="utf-8")
        (self.vault / ")leading.md").write_text("# Leading Close Paren\n", encoding="utf-8")
        (self.vault / "(rock&roll).md").write_text("# Rock & Roll\n", encoding="utf-8")
        (self.vault / "!Important.md").write_text("# Important\n", encoding="utf-8")
        ok_lines = [
            "# Escaped OK",
            "- [p](paren\\(1\\).md)",
            "- [lp](\\(leading.md)",
            "- [rp](\\)leading.md)",
            "- [rr](\\(rock\\&roll\\).md)",
            "- [imp](\\!Important.md)",
        ]
        expected_notes = 6
        expected_links = 5
        if sys.platform != "win32":
            (self.vault / 'quote"1.md').write_text("# Quote 1\n", encoding="utf-8")
            (self.vault / "angle>1.md").write_text("# Angle 1\n", encoding="utf-8")
            (self.vault / '"leading.md').write_text("# Leading Quote\n", encoding="utf-8")
            (self.vault / ">leading.md").write_text("# Leading Angle\n", encoding="utf-8")
            (self.vault / "(road*map).md").write_text("# Road Map\n", encoding="utf-8")
            ok_lines.extend([
                '- [q](quote\\"1.md)',
                "- [a](<angle\\>1.md>)",
                '- [lq](\\"leading.md)',
                "- [la](<\\>leading.md>)",
                "- [rm](\\(road\\*map\\).md)",
            ])
            expected_notes = 11
            expected_links = 10
        (self.vault / "EscapedOk.md").write_text("\n".join(ok_lines) + "\n", encoding="utf-8")
        res_ok = self.run_kit("links", "--vault", str(self.vault), "--json")
        self.assertEqual(0, res_ok.returncode, res_ok.stdout + res_ok.stderr)
        ok_summary = json.loads(res_ok.stdout)
        self.assertEqual(expected_notes, ok_summary["notes_scanned"])
        self.assertEqual(expected_links, ok_summary["resolved_links"])
        self.assertEqual(0, ok_summary["broken_links_count"])
        self.assertEqual(0, ok_summary["orphan_notes_count"])

        res_ok_v = self.run_kit("verify", "--vault", str(self.vault), "--deep", "--json")
        self.assertEqual(0, res_ok_v.returncode, res_ok_v.stdout + res_ok_v.stderr)
        ok_v_broken = [i for i in json.loads(res_ok_v.stdout)["issues"] if i["code"] == "broken_link"]
        self.assertEqual(0, len(ok_v_broken))

        # 2. Absent interior & leading CommonMark §2.4 escaped destinations report unescaped targets,
        # while escaped POSIX (\/etc/passwd), UNC (\\fileserver\...), backslash-rooted (\Users\...),
        # and Windows root-relative paths (\!Archive\sample.md, \!Archive\!Sub, \(Archive\sample.md)
        # still redact cleanly!
        unc_secret = "\\\\fileserver\\private-share\\secret.md"
        vol_secret = "\\Us" + "ers\\op-fixture\\secret.md"
        escaped_posix = "\\/etc/passwd"
        win_punct_1 = "\\!Archive\\sample.md"
        win_punct_2 = "\\!Archive\\!Sub"
        win_punct_3 = "\\(Archive\\sample.md"
        (self.vault / "EscapedMissing.md").write_text(
            "# Escaped Missing\n"
            "- [mp](missing\\(2\\).md)\n"
            '- [mq](missing\\"2.md)\n'
            "- [ma](<missing\\>2.md>)\n"
            "- [mlp](\\(missing_lead.md)\n"
            "- [mrp](\\)missing_lead.md)\n"
            '- [mlq](\\"missing_lead.md)\n'
            "- [mla](<\\>missing_lead.md>)\n"
            "- [mrm](\\(missing\\*map\\).md)\n"
            "- [mrr](\\(missing\\&roll\\).md)\n"
            "- [mimp](\\!MissingImportant.md)\n"
            f"- [eposix]({escaped_posix})\n"
            f"- [unc]({unc_secret})\n"
            f"- [vol]({vol_secret})\n"
            f"- [wp1]({win_punct_1})\n"
            f"- [wp2]({win_punct_2})\n"
            f"- [wp3]({win_punct_3})\n",
            encoding="utf-8",
        )
        res_miss = self.run_kit("links", "--vault", str(self.vault), "--broken", "--json")
        self.assertEqual(0, res_miss.returncode, res_miss.stdout + res_miss.stderr)
        miss_payload = json.loads(res_miss.stdout)
        self.assertEqual(16, miss_payload["broken_links_count"])
        self.assertEqual(
            [
                "missing(2).md",
                'missing"2.md',
                "missing>2.md",
                "(missing_lead.md",
                ")missing_lead.md",
                '"missing_lead.md',
                ">missing_lead.md",
                "(missing*map).md",
                "(missing&roll).md",
                "!MissingImportant.md",
                "[REDACTED_PATH]",
                "[REDACTED_PATH]",
                "[REDACTED_PATH]",
                "[REDACTED_PATH]",
                "[REDACTED_PATH]",
                "[REDACTED_PATH]",
            ],
            [b["target"] for b in miss_payload["broken_links"]],
        )
        for forbidden in ("fileserver", "private-share", "op-fixture", "passwd", "Archive", "sample.md", "!Sub"):
            self.assertNotIn(forbidden, res_miss.stdout)

        res_miss_v = self.run_kit("verify", "--vault", str(self.vault), "--deep", "--json")
        self.assertEqual(0, res_miss_v.returncode, res_miss_v.stdout + res_miss_v.stderr)
        miss_v_broken = [i for i in json.loads(res_miss_v.stdout)["issues"] if i["code"] == "broken_link"]
        # verify deduplicates identical messages ("broken link to external path: [REDACTED_PATH]" collapses 6 -> 1)
        self.assertEqual(11, len(miss_v_broken))
        for forbidden in ("fileserver", "private-share", "op-fixture", "passwd", "Archive", "sample.md", "!Sub"):
            self.assertNotIn(forbidden, res_miss_v.stdout)
        msgs = " ".join(i["message"] for i in miss_v_broken)
        for expected in (
            "missing(2).md",
            'missing"2.md',
            "missing>2.md",
            "(missing_lead.md",
            ")missing_lead.md",
            '"missing_lead.md',
            ">missing_lead.md",
            "(missing*map).md",
            "(missing&roll).md",
            "!MissingImportant.md",
            "[REDACTED_PATH]",
        ):
            self.assertIn(expected, msgs)

    def test_case_sensitive_exact_match_takes_precedence_over_casefold_fallback(self):
        upper = self.vault / "Name.md"
        lower = self.vault / "name.md"
        upper.write_text("# Upper\n", encoding="utf-8")
        lower.write_text("# Lower\n", encoding="utf-8")
        if upper.stat().st_ino == lower.stat().st_ino:
            self.skipTest("filesystem is case-insensitive")

        (self.vault / "FromWiki.md").write_text("# Wiki\n[[name]] and [[name.md]]\n", encoding="utf-8")
        (self.vault / "FromMd.md").write_text("# Md\n[lower](name.md) and [upper](Name.md)\n", encoding="utf-8")
        (self.vault / "Fallback.md").write_text("# Fallback\n[[nAmE]]\n", encoding="utf-8")

        res_lower = self.run_kit("links", "--vault", str(self.vault), "--note", "name.md", "--json")
        self.assertEqual(0, res_lower.returncode, res_lower.stderr)
        lower_payload = json.loads(res_lower.stdout)
        self.assertEqual("name.md", lower_payload["path"])
        self.assertEqual(["FromMd.md", "FromWiki.md"], lower_payload["backlinks"])
        self.assertEqual(2, lower_payload["backlinks_count"])
        self.assertFalse(lower_payload["is_orphan"])

        res_upper = self.run_kit("links", "--vault", str(self.vault), "--note", "Name.md", "--json")
        self.assertEqual(0, res_upper.returncode, res_upper.stderr)
        upper_payload = json.loads(res_upper.stdout)
        self.assertEqual("Name.md", upper_payload["path"])
        self.assertIn("FromMd.md", upper_payload["backlinks"])
        self.assertNotIn("FromWiki.md", upper_payload["backlinks"])
        self.assertFalse(upper_payload["is_orphan"])

        res_summary = self.run_kit("links", "--vault", str(self.vault), "--json")
        self.assertEqual(0, res_summary.returncode, res_summary.stderr)
        summary = json.loads(res_summary.stdout)
        self.assertEqual(0, summary["broken_links_count"])
        self.assertNotIn("name.md", summary["orphan_notes"])
        self.assertNotIn("Name.md", summary["orphan_notes"])

    @unittest.skipIf(sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                     "requires non-root POSIX chmod 000")
    def test_unreadable_chmod_000_target_matches_verify_deep_zero_broken_links(self):
        locked = self.vault / "Locked.md"
        locked.write_text("# Locked\n", encoding="utf-8")
        (self.vault / "Linker.md").write_text("# Linker\n[[Locked]] and [locked](Locked.md)\n", encoding="utf-8")
        locked.chmod(0o000)
        self.addCleanup(lambda: locked.exists() and locked.chmod(0o644))

        res_links = self.run_kit("links", "--vault", str(self.vault), "--json")
        self.assertEqual(0, res_links.returncode, res_links.stdout + res_links.stderr)
        links_payload = json.loads(res_links.stdout)
        self.assertEqual(1, links_payload["notes_scanned"])
        self.assertEqual(1, links_payload["skipped_notes"])
        self.assertEqual(2, links_payload["resolved_links"])
        self.assertEqual(0, links_payload["broken_links_count"])
        self.assertEqual([], links_payload["broken_links"])

        res_verify = self.run_kit("verify", "--vault", str(self.vault), "--deep", "--json")
        self.assertEqual(1, res_verify.returncode, res_verify.stdout + res_verify.stderr)
        verify_payload = json.loads(res_verify.stdout)
        verify_broken = [i for i in verify_payload["issues"] if i["code"] == "broken_link"]
        verify_unreadable = [i for i in verify_payload["issues"] if i["code"] == "unreadable_note"]
        self.assertEqual(0, len(verify_broken))
        self.assertEqual(1, len(verify_unreadable))


if __name__ == "__main__":
    unittest.main()
