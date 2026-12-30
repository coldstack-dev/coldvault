import errno
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape as xml_escape
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
try:
    import coldvault
finally:
    sys.path.pop(0)


class FakeMsvcrt:
    LK_UNLCK = 0
    LK_LOCK = 1
    LK_NBLCK = 2

    def __init__(self, fail_lock=False, busy_errno=None):
        self.fail_lock = fail_lock
        self.busy_errno = busy_errno
        self.calls = []
        self.locked = set()

    def locking(self, fd, mode, nbytes):
        self.calls.append((fd, mode, nbytes))
        if mode in (self.LK_LOCK, self.LK_NBLCK):
            if self.busy_errno is not None:
                raise OSError(self.busy_errno, "Lock conflict")
            if self.fail_lock:
                raise OSError(errno.EDEADLK, "Resource deadlock avoided")
            self.locked.add(fd)
        elif mode == self.LK_UNLCK:
            self.locked.discard(fd)
        else:
            raise ValueError(f"unexpected lock mode: {mode}")


class FakeSchtasks:
    def __init__(self):
        self.tasks = {}
        self.calls = []
        self.seen_xml_paths = []
        self.seen_xml_modes = []
        self.fail_create = None
        self.fail_query = None
        self.fail_tn_query = None
        self.fail_list = None
        self.fail_delete = None
        self.missing_stderr = b"ERROR: The system cannot find the file specified.\r\n"

    def _error_or_raise(self, command, failure):
        if isinstance(failure, BaseException):
            raise failure
        return subprocess.CompletedProcess(command, 1, b"", failure)

    def __call__(self, command, capture_output=True, timeout=None, **_kwargs):
        self.calls.append((list(command), timeout))
        if not command or command[0].lower() not in ("schtasks", "schtasks.exe"):
            raise AssertionError(f"unexpected command: {command}")
        verb = command[1]
        if verb == "/Query":
            if "/TN" not in command:
                if self.fail_list is not None:
                    return self._error_or_raise(command, self.fail_list)
                if self.fail_query is not None:
                    return self._error_or_raise(command, self.fail_query)
                rows = ['"\\Microsoft\\Windows\\Update","N/A","Ready"']
                rows.extend(f'"\\{name}","N/A","Ready"' for name in sorted(self.tasks))
                return subprocess.CompletedProcess(command, 0, ("\r\n".join(rows) + "\r\n").encode("utf-8"), b"")
            name = command[command.index("/TN") + 1]
            if self.fail_tn_query is not None:
                return self._error_or_raise(command, self.fail_tn_query)
            if self.fail_query is not None:
                return self._error_or_raise(command, self.fail_query)
            if name not in self.tasks:
                return subprocess.CompletedProcess(command, 1, b"", self.missing_stderr)
            return subprocess.CompletedProcess(command, 0, self.tasks[name].encode("utf-16"), b"")
        if verb == "/Create":
            name = command[command.index("/TN") + 1]
            xml_path = Path(command[command.index("/XML") + 1])
            self.seen_xml_paths.append(xml_path)
            self.seen_xml_modes.append(stat.S_IMODE(xml_path.stat().st_mode))
            raw = xml_path.read_bytes()
            if self.fail_create is not None:
                err = self.fail_create
                self.fail_create = None
                return self._error_or_raise(command, err)
            self.tasks[name] = raw.decode("utf-16")
            return subprocess.CompletedProcess(
                command, 0, f'SUCCESS: The scheduled task "{name}" has successfully been created.\r\n'.encode("utf-8"), b""
            )
        if verb == "/Delete":
            name = command[command.index("/TN") + 1]
            if self.fail_delete is not None:
                err = self.fail_delete
                self.fail_delete = None
                return self._error_or_raise(command, err)
            if name not in self.tasks:
                return subprocess.CompletedProcess(command, 1, b"", self.missing_stderr)
            del self.tasks[name]
            return subprocess.CompletedProcess(
                command, 0, f'SUCCESS: The scheduled task "{name}" was successfully deleted.\r\n'.encode("utf-8"), b""
            )
        raise AssertionError(f"unexpected schtasks verb: {command}")


class WindowsScheduleTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()
        self.local_app_data = self.home / "AppData" / "Local"
        self.vault = self.setup_vault("vault & notes")
        self.schtasks = FakeSchtasks()
        self.msvcrt = FakeMsvcrt()
        self.env = {
            "HOME": str(self.home),
            "USERPROFILE": str(self.home),
            "LOCALAPPDATA": str(self.local_app_data),
        }

    def setup_vault(self, name):
        vault = self.home / name
        config = vault / ".coldvault" / "config.json"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(json.dumps({
            "version": 1, "transcripts": [], "notes": [], "notion_exports": [], "username": "",
        }), encoding="utf-8")
        return vault

    def read_config(self, vault=None):
        return json.loads(((vault or self.vault) / ".coldvault" / "config.json").read_text(encoding="utf-8"))

    def write_fresh_receipt(self, vault=None, now=None):
        root = vault or self.vault
        when = (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")
        receipt = {
            "version": 1,
            "started": when,
            "finished": when,
            "ok": True,
            "last_success": when,
            "sources": {"notes": {"state": "ok", "count": 1}},
        }
        line = json.dumps(receipt) + "\n"
        (root / ".coldvault" / "last-run.json").write_text(line, encoding="utf-8")
        (root / ".coldvault" / "runs.jsonl").write_text(line, encoding="utf-8")

    def cli(self, entry, *args, vault=None, env=None, msvcrt=None, **kwargs):
        out, err = io.StringIO(), io.StringIO()
        target_vault = self.vault if vault is None else vault
        argv = [*args, "--vault", str(target_vault)]
        active_env = self.env if env is None else env
        active_msvcrt = self.msvcrt if msvcrt is None else msvcrt
        with patch.dict(os.environ, active_env, clear=True), \
                patch.dict(sys.modules, msvcrt=active_msvcrt), \
                patch.object(sys, "platform", "win32"), \
                patch.object(subprocess, "run", self.schtasks), \
                redirect_stdout(out), redirect_stderr(err):
            try:
                code = entry(argv, **kwargs)
            except SystemExit as exit_err:
                code = exit_err.code
        return code, out.getvalue(), err.getvalue()

    def status(self, *args, vault=None, zone=timezone.utc):
        now = datetime(2026, 11, 20, 13, 0, tzinfo=timezone.utc)
        with patch.object(coldvault, "_cron_zone", return_value=zone):
            return self.cli(coldvault.status_main, *args, vault=vault, now=now)

    def test_install_replace_and_remove_idempotency_and_cli_output(self):
        note = self.vault / "Keep.md"
        note.write_text("Keep this note.\n", encoding="utf-8")

        code, out, err = self.cli(coldvault.schedule_main, "install")
        self.assertEqual(0, code, err)
        self.assertEqual(f"Installed Scheduled Task for {self.vault}\n", out)
        self.assertEqual("", err)
        name = coldvault._windows_task_name(self.vault)
        self.assertTrue(name.startswith("Coldvault-"))
        self.assertIn(name, self.schtasks.tasks)
        self.assertEqual(1, self.read_config()["schedule_hours"])
        # Temp XML cleaned up and created with restrictive permissions on POSIX.
        self.assertEqual(1, len(self.schtasks.seen_xml_paths))
        self.assertFalse(self.schtasks.seen_xml_paths[0].exists())
        if os.name == "posix":
            self.assertEqual(0o600, self.schtasks.seen_xml_modes[0])

        _, status_out, status_err = self.status()
        self.assertEqual("", status_err)
        self.assertIn("schedule: installed, next run due 2026-11-20T14:00:00Z (every 1h)", status_out)

        # Replace with a 6-hour interval.
        code, out, err = self.cli(coldvault.schedule_main, "install", "--hours", "6")
        self.assertEqual(0, code, err)
        self.assertEqual(f"Replaced Scheduled Task for {self.vault}\n", out)
        self.assertEqual([name], list(self.schtasks.tasks))
        self.assertEqual(6, self.read_config()["schedule_hours"])
        self.assertIn("schedule: installed, next run due 2026-11-20T18:00:00Z (every 6h)", self.status()[1])

        # Replace with a 24-hour (daily) interval.
        code, out, err = self.cli(coldvault.schedule_main, "install", "--hours", "24")
        self.assertEqual(0, code, err)
        self.assertEqual(f"Replaced Scheduled Task for {self.vault}\n", out)
        self.assertEqual(24, self.read_config()["schedule_hours"])
        self.assertNotIn("<Repetition>", self.schtasks.tasks[name])
        self.assertIn("schedule: installed, next run due 2026-11-21T00:00:00Z (every 24h)", self.status()[1])

        # First remove removes the task and clears schedule_hours.
        code, out, err = self.cli(coldvault.schedule_main, "remove")
        self.assertEqual(0, code, err)
        self.assertEqual(f"Removed Scheduled Task for {self.vault}\n", out)
        self.assertEqual({}, self.schtasks.tasks)
        self.assertNotIn("schedule_hours", self.read_config())
        self.assertIn("schedule: not installed", self.status()[1])

        # Second remove is idempotent and reports nothing found.
        code, out, err = self.cli(coldvault.schedule_main, "remove")
        self.assertEqual(0, code, err)
        self.assertEqual(f"No Coldvault schedule found for {self.vault}\n", out)
        self.assertEqual("Keep this note.\n", note.read_text(encoding="utf-8"))

    def test_json_output_uses_task_scheduler_backend(self):
        code, out, err = self.cli(coldvault.schedule_main, "install", "--hours", "4", "--json")
        self.assertEqual(0, code, err)
        self.assertEqual(
            {"version": 1, "action": "install", "vault": str(self.vault), "backend": "task-scheduler", "hours": 4},
            json.loads(out),
        )

        self.write_fresh_receipt(now=datetime(2026, 11, 20, 13, 0, tzinfo=timezone.utc))
        code, out, err = self.status("--json")
        self.assertEqual(0, code, err)
        payload = json.loads(out)
        self.assertTrue(payload["ok"])
        self.assertEqual("installed, next run due 2026-11-20T16:00:00Z (every 4h)", payload["schedule"])

        code, out, err = self.cli(coldvault.schedule_main, "remove", "--json")
        self.assertEqual(0, code, err)
        self.assertEqual(
            {"version": 1, "action": "remove", "vault": str(self.vault), "backend": "task-scheduler", "hours": None},
            json.loads(out),
        )

    def test_xml_generation_escapes_special_chars_and_round_trips_all_intervals(self):
        tricky = self.home / 'Vault <1> & "quoted" café | ^ 日本語'
        tricky.mkdir()
        ns = f"{{{coldvault._WINDOWS_TASK_NS}}}"
        for hours in coldvault._SCHEDULE_HOURS:
            with self.subTest(hours=hours):
                xml_text = coldvault._windows_task_xml(tricky, hours)
                self.assertTrue(xml_text.startswith('<?xml version="1.0" encoding="UTF-16"?>\n'))
                self.assertIn("<MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>", xml_text)
                self.assertIn("<DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>", xml_text)
                self.assertIn("<StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>", xml_text)
                self.assertIn("<StartWhenAvailable>true</StartWhenAvailable>", xml_text)
                self.assertNotIn("cmd.exe", xml_text.lower())

                # Encodes cleanly to UTF-16 and decodes back through _decode_windows_output.
                decoded = coldvault._decode_windows_output(xml_text.encode("utf-16"))
                parsed = coldvault._parse_windows_task_xml(decoded)
                self.assertIsNotNone(parsed)
                self.assertTrue(parsed["enabled"])
                self.assertFalse(parsed["has_percent"])
                self.assertEqual(hours, parsed["hours"])
                self.assertEqual(coldvault._sync_command(tricky), parsed["arguments"])

                # Verify valid Task Scheduler 1.2 section order and <Actions Context> principal resolution.
                root_el = ET.fromstring(decoded)
                self.assertEqual(
                    ["RegistrationInfo", "Triggers", "Principals", "Settings", "Actions"],
                    [child.tag.removeprefix(ns) for child in root_el],
                )
                principal_ids = {p.attrib.get("id") for p in root_el.findall(f"./{ns}Principals/{ns}Principal")}
                actions_el = root_el.find(f"./{ns}Actions")
                self.assertIn(actions_el.attrib.get("Context"), principal_ids)
                wd = root_el.find(f".//{ns}WorkingDirectory")
                self.assertIsNotNone(wd)
                self.assertEqual(str(tricky), wd.text)

    def test_windows_cmdline_split_round_trips_quotes_spaces_and_backslashes(self):
        samples = [
            [r"C:\Program Files\Coldvault\coldvault.py", "sync", "--vault", r'C:\Vaults\Notes & Drafts\My "Vault"\\'],
            [r"C:\coldvault\coldvault.py", "sync", "--vault", r"C:\café <1> & 2 | %PATH% ^ ; $(id)"],
            ["", "a", r"b\c\\", r'd\\"e', r'f\"g', "tab\there", '""'],
        ]
        for args in samples:
            with self.subTest(args=args):
                cmdline = subprocess.list2cmdline(args)
                self.assertEqual(args, coldvault._split_windows_cmdline(cmdline))

    def test_rejects_paths_with_cr_lf_or_nul(self):
        for bad, expected in (
            ("vault\nline", "line break"),
            ("vault\rline", "line break"),
            ("vault\0nul", "NUL byte"),
        ):
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(ValueError, expected):
                    coldvault._windows_task_xml(Path(f"/tmp/{bad}"), 1)
                code, _, err = self.cli(coldvault.schedule_main, "install", vault=f"{self.home}/{bad}")
                self.assertEqual(2, code)
                self.assertIn(expected, err)
                self.assertEqual({}, self.schtasks.tasks)

    def test_create_failure_and_timeout_roll_back_config_and_remove_temp_xml(self):
        # Initial install failure leaves schedule_hours unset.
        self.schtasks.fail_create = b"ERROR: Access is denied.\r\n"
        code, _, err = self.cli(coldvault.schedule_main, "install", "--hours", "3")
        self.assertEqual(2, code)
        self.assertIn("Access is denied", err)
        self.assertNotIn("schedule_hours", self.read_config())
        self.assertEqual({}, self.schtasks.tasks)
        self.assertFalse(self.schtasks.seen_xml_paths[-1].exists())

        # Successful install, then failed replace restores previous schedule_hours=1.
        code, _, err = self.cli(coldvault.schedule_main, "install", "--hours", "1")
        self.assertEqual(0, code, err)
        self.schtasks.fail_create = subprocess.TimeoutExpired(["schtasks.exe", "/Create"], 15)
        code, _, err = self.cli(coldvault.schedule_main, "install", "--hours", "6")
        self.assertEqual(2, code)
        self.assertIn("cannot run schtasks.exe", err)
        self.assertEqual(1, self.read_config()["schedule_hours"])
        self.assertFalse(self.schtasks.seen_xml_paths[-1].exists())
        self.assertIn("(every 1h)", self.status()[1])

    def test_msvcrt_lock_uses_localappdata_and_always_unlocks(self):
        code, _, err = self.cli(coldvault.schedule_main, "install")
        self.assertEqual(0, code, err)
        lock_file = self.local_app_data / "coldvault" / "schedule.lock"
        self.assertTrue(lock_file.is_file())
        self.assertEqual([FakeMsvcrt.LK_LOCK, FakeMsvcrt.LK_UNLCK], [mode for _, mode, _ in self.msvcrt.calls])
        self.assertEqual(set(), self.msvcrt.locked)

        # Unlock still happens when schtasks fails.
        self.msvcrt.calls.clear()
        self.schtasks.fail_create = b"ERROR: Disk full.\r\n"
        code, _, _ = self.cli(coldvault.schedule_main, "install", "--hours", "2")
        self.assertEqual(2, code)
        self.assertEqual([FakeMsvcrt.LK_LOCK, FakeMsvcrt.LK_UNLCK], [mode for _, mode, _ in self.msvcrt.calls])
        self.assertEqual(set(), self.msvcrt.locked)

        # Fallback lock path when LOCALAPPDATA is unset.
        fallback_msvcrt = FakeMsvcrt()
        env_no_local = {"HOME": str(self.home), "USERPROFILE": str(self.home)}
        code, _, err = self.cli(coldvault.schedule_main, "remove", env=env_no_local, msvcrt=fallback_msvcrt)
        self.assertEqual(0, code, err)
        self.assertTrue((self.home / ".cache" / "coldvault-schedule.lock").is_file())
        self.assertEqual([FakeMsvcrt.LK_LOCK, FakeMsvcrt.LK_UNLCK], [mode for _, mode, _ in fallback_msvcrt.calls])

        # Lock acquisition failure exits 2 without calling LK_UNLCK.
        failing_msvcrt = FakeMsvcrt(fail_lock=True)
        code, _, err = self.cli(coldvault.schedule_main, "install", msvcrt=failing_msvcrt)
        self.assertEqual(2, code)
        self.assertIn("cannot lock", err)
        self.assertEqual([FakeMsvcrt.LK_LOCK], [mode for _, mode, _ in failing_msvcrt.calls])

    def test_status_and_doctor_handle_mismatch_missing_failure_corrupt_disabled_and_wrong_vault(self):
        self.write_fresh_receipt()
        code, _, err = self.cli(coldvault.schedule_main, "install", "--hours", "1")
        self.assertEqual(0, code, err)
        name = coldvault._windows_task_name(self.vault)

        # Matching task -> doctor passes with installed.
        with patch.object(coldvault, "_cron_zone", return_value=timezone.utc):
            code, out, err = self.cli(coldvault.doctor_main, "--json")
        self.assertEqual(0, code, err)
        self.assertEqual({"expected_hours": 1, "state": "installed"}, json.loads(out)["schedule"])

        # Mismatched interval: task is 6h while config expects 1h.
        self.schtasks.tasks[name] = coldvault._windows_task_xml(self.vault, 6)
        self.assertIn("schedule: installed, next run due 2026-11-20T18:00:00Z (every 6h)", self.status()[1])
        code, out, _ = self.cli(coldvault.doctor_main, "--json")
        self.assertEqual(1, code)
        self.assertEqual({"expected_hours": 1, "state": "unverified"}, json.loads(out)["schedule"])

        # Mismatched vault path -> unverified.
        other = self.setup_vault("other-vault")
        self.schtasks.tasks[name] = coldvault._windows_task_xml(other, 1)
        self.assertIn("schedule: installed, next run due unknown", self.status()[1])
        code, out, _ = self.cli(coldvault.doctor_main, "--json")
        self.assertEqual(1, code)
        self.assertEqual({"expected_hours": 1, "state": "unverified"}, json.loads(out)["schedule"])

        # Disabled task in Settings -> unverified.
        self.schtasks.tasks[name] = coldvault._windows_task_xml(self.vault, 1).replace(
            "<AllowStartOnDemand>true</AllowStartOnDemand>\n    <Enabled>true</Enabled>",
            "<AllowStartOnDemand>true</AllowStartOnDemand>\n    <Enabled>false</Enabled>",
        )
        self.assertIn("schedule: installed, next run due unknown", self.status()[1])
        self.assertEqual("unverified", json.loads(self.cli(coldvault.doctor_main, "--json")[1])["schedule"]["state"])

        # Disabled trigger -> unverified.
        self.schtasks.tasks[name] = coldvault._windows_task_xml(self.vault, 1).replace(
            "<StartBoundary>2000-01-01T00:00:00</StartBoundary>\n      <Enabled>true</Enabled>",
            "<StartBoundary>2000-01-01T00:00:00</StartBoundary>\n      <Enabled>false</Enabled>",
        )
        self.assertIn("schedule: installed, next run due unknown", self.status()[1])

        # Corrupt XML -> unverified.
        self.schtasks.tasks[name] = "<Task><Broken"
        self.assertIn("schedule: installed, next run due unknown", self.status()[1])
        self.assertEqual("unverified", json.loads(self.cli(coldvault.doctor_main, "--json")[1])["schedule"]["state"])

        # Missing task while config expects 1h -> missing / installation unverified.
        del self.schtasks.tasks[name]
        self.assertIn("schedule: installation unverified (expected every 1h)", self.status()[1])
        self.assertEqual({"expected_hours": 1, "state": "missing"}, json.loads(self.cli(coldvault.doctor_main, "--json")[1])["schedule"])

        # Failing or missing schtasks.exe -> unknown.
        for failure in (
            FileNotFoundError("schtasks.exe"),
            subprocess.TimeoutExpired(["schtasks.exe", "/Query"], 15),
            b"ERROR: Access is denied.\r\n",
        ):
            with self.subTest(failure=failure):
                self.schtasks.fail_query = failure
                self.assertIn("schedule: unknown (expected every 1h)", self.status()[1])
                self.assertEqual({"expected_hours": 1, "state": "unknown"}, json.loads(self.cli(coldvault.doctor_main, "--json")[1])["schedule"])
        self.schtasks.fail_query = None

    def test_status_uses_local_tzinfo_on_windows_without_etc_localtime(self):
        code, _, err = self.cli(coldvault.schedule_main, "install", "--hours", "2")
        self.assertEqual(0, code, err)
        now = datetime(2026, 11, 20, 13, 0, tzinfo=timezone.utc)
        _, out, err = self.cli(coldvault.status_main, now=now)
        self.assertEqual("", err)
        self.assertIn("schedule: installed, next run due 2026-11-", out)
        self.assertIn("(every 2h)", out)

    def test_time_trigger_and_nonstandard_triggers_parsing(self):
        cmd = coldvault._sync_command(self.vault)
        args = subprocess.list2cmdline(cmd[1:])
        time_trigger_xml = f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <Triggers>
    <TimeTrigger>
      <Repetition>
        <Interval>PT6H</Interval>
        <StopAtDurationEnd>false</StopAtDurationEnd>
      </Repetition>
      <StartBoundary>2000-01-01T00:00:00</StartBoundary>
      <Enabled>true</Enabled>
    </TimeTrigger>
  </Triggers>
  <Settings><Enabled>true</Enabled></Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{xml_escape(cmd[0])}</Command>
      <Arguments>{xml_escape(args)}</Arguments>
    </Exec>
  </Actions>
</Task>"""
        parsed = coldvault._parse_windows_task_xml(time_trigger_xml)
        self.assertIsNotNone(parsed)
        self.assertTrue(parsed["enabled"])
        self.assertEqual(6, parsed["hours"])
        self.assertEqual(cmd, parsed["arguments"])

        # Invalid interval (PT5H not in _SCHEDULE_HOURS) -> hours=None.
        bad_interval = coldvault._parse_windows_task_xml(time_trigger_xml.replace("PT6H", "PT5H"))
        self.assertIsNone(bad_interval["hours"])

        # Non-midnight start boundary -> hours=None.
        non_midnight = coldvault._parse_windows_task_xml(time_trigger_xml.replace("T00:00:00", "T00:15:00"))
        self.assertIsNone(non_midnight["hours"])

        # Expiring trigger (EndBoundary set) -> hours=None.
        expiring = coldvault._parse_windows_task_xml(
            time_trigger_xml.replace("<Enabled>true</Enabled>", "<EndBoundary>2027-01-01T00:00:00</EndBoundary><Enabled>true</Enabled>", 1)
        )
        self.assertIsNone(expiring["hours"])

    def test_multi_vault_isolation_and_remove_ownership_checks(self):
        other = self.setup_vault("second-vault")
        name_a = coldvault._windows_task_name(self.vault)
        name_b = coldvault._windows_task_name(other)
        self.assertNotEqual(name_a, name_b)

        self.assertEqual(0, self.cli(coldvault.schedule_main, "install", "--hours", "2")[0])
        self.assertEqual(0, self.cli(coldvault.schedule_main, "install", "--hours", "8", vault=other)[0])
        self.assertEqual({name_a, name_b}, set(self.schtasks.tasks))

        # Removing vault A leaves vault B untouched.
        self.assertEqual(0, self.cli(coldvault.schedule_main, "remove")[0])
        self.assertEqual({name_b}, set(self.schtasks.tasks))
        self.assertEqual(8, self.read_config(other)["schedule_hours"])
        self.assertIn("(every 8h)", self.status(vault=other)[1])

        # Corrupt config still allows removing an owned task (including after a Python upgrade).
        config_b = other / ".coldvault" / "config.json"
        config_b.write_bytes(b"{")
        self.schtasks.tasks[name_b] = self.schtasks.tasks[name_b].replace(
            f"<Command>{sys.executable}</Command>",
            f"<Command>{self.home / 'old-venv' / 'python3.12.exe'}</Command>",
        )
        code, out, err = self.cli(coldvault.schedule_main, "remove", vault=other)
        self.assertEqual(0, code, err)
        self.assertIn(f"Removed Scheduled Task for {other}", out)
        self.assertEqual({}, self.schtasks.tasks)
        self.assertEqual(b"{", config_b.read_bytes())

        # Foreign task sharing the task name is refused on remove and left intact.
        self.schtasks.tasks[name_a] = coldvault._windows_task_xml(other, 1)
        code, _, err = self.cli(coldvault.schedule_main, "remove")
        self.assertEqual(2, code)
        self.assertIn("cannot verify Scheduled Task", err)
        self.assertIn(name_a, self.schtasks.tasks)

    def test_sync_main_works_on_win32_without_fcntl_and_rejects_busy_lock(self):
        notes = self.home / "notes"
        notes.mkdir()
        (notes / "WinNote.md").write_text("Windows sync regression note.\n", encoding="utf-8")
        sync_msvcrt = FakeMsvcrt()
        out, err = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, self.env, clear=True), \
                patch.dict(sys.modules, fcntl=None, msvcrt=sync_msvcrt), \
                patch.object(sys, "platform", "win32"), \
                redirect_stdout(out), redirect_stderr(err):
            try:
                code = coldvault.sync_main(["--vault", str(self.vault), "--notes", str(notes), "--json"])
            except SystemExit as exit_err:
                code = exit_err.code
        self.assertEqual(0, code, err.getvalue() or out.getvalue())
        receipt = json.loads(out.getvalue())
        self.assertTrue(receipt["ok"])
        self.assertEqual({"state": "ok", "count": 1}, receipt["sources"]["notes"])
        self.assertEqual([FakeMsvcrt.LK_NBLCK, FakeMsvcrt.LK_UNLCK], [mode for _, mode, _ in sync_msvcrt.calls])
        self.assertEqual(set(), sync_msvcrt.locked)
        self.assertFalse(coldvault._attempt_path(self.vault).exists())

        # Busy lock on Windows fails cleanly without importing fcntl.
        busy_msvcrt = FakeMsvcrt(busy_errno=errno.EACCES)
        out, err = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, self.env, clear=True), \
                patch.dict(sys.modules, fcntl=None, msvcrt=busy_msvcrt), \
                patch.object(sys, "platform", "win32"), \
                redirect_stdout(out), redirect_stderr(err):
            try:
                code = coldvault.sync_main(["--vault", str(self.vault), "--notes", str(notes)])
            except SystemExit as exit_err:
                code = exit_err.code
        self.assertEqual(2, code)
        self.assertIn("another sync is already running", err.getvalue())
        self.assertEqual([FakeMsvcrt.LK_NBLCK], [mode for _, mode, _ in busy_msvcrt.calls])

    def test_sync_finish_tolerates_permission_error_on_win32_unlink(self):
        notes = self.home / "notes-concurrent"
        notes.mkdir()
        (notes / "Concurrent.md").write_text("Concurrent sync unlink note.\n", encoding="utf-8")
        sync_msvcrt = FakeMsvcrt()
        attempt_path = None
        real_unlink = Path.unlink
        unlink_hits = []

        def sharing_violation(path_obj, *args, **kwargs):
            if attempt_path is not None and path_obj == attempt_path:
                unlink_hits.append(path_obj)
                raise PermissionError(errno.EACCES, "The process cannot access the file because it is being used by another process")
            return real_unlink(path_obj, *args, **kwargs)

        out, err = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, self.env, clear=True), \
                patch.dict(sys.modules, fcntl=None, msvcrt=sync_msvcrt), \
                patch.object(sys, "platform", "win32"), \
                redirect_stdout(out), redirect_stderr(err):
            attempt_path = coldvault._attempt_path(self.vault)
            with patch.object(Path, "unlink", sharing_violation):
                try:
                    code = coldvault.sync_main(["--vault", str(self.vault), "--notes", str(notes), "--json"])
                except SystemExit as exit_err:
                    code = exit_err.code
        self.assertEqual(0, code, err.getvalue() or out.getvalue())
        self.assertEqual([attempt_path], unlink_hits)
        receipt = json.loads(out.getvalue())
        self.assertTrue(receipt["ok"])
        self.assertEqual({"state": "ok", "count": 1}, receipt["sources"]["notes"])
        self.assertEqual([FakeMsvcrt.LK_NBLCK, FakeMsvcrt.LK_UNLCK], [mode for _, mode, _ in sync_msvcrt.calls])
        self.assertEqual(set(), sync_msvcrt.locked)
        # Attempt file was truncated to 0 bytes before unlock, so status sees no interrupted run.
        self.assertTrue(attempt_path.exists())
        self.assertEqual(0, attempt_path.stat().st_size)
        status_code, status_out, _ = self.cli(coldvault.status_main)
        self.assertEqual(0, status_code, status_out)
        self.assertNotIn("sync attempt did not finish", status_out)

    def test_xml_declares_author_principal_in_valid_schema_order(self):
        xml_text = coldvault._windows_task_xml(self.vault, 2)
        ns = f"{{{coldvault._WINDOWS_TASK_NS}}}"
        root_el = ET.fromstring(xml_text)
        self.assertEqual(
            ["RegistrationInfo", "Triggers", "Principals", "Settings", "Actions"],
            [child.tag.removeprefix(ns) for child in root_el],
        )
        principals = root_el.findall(f"./{ns}Principals/{ns}Principal")
        self.assertEqual(1, len(principals))
        principal = principals[0]
        self.assertEqual("Author", principal.attrib.get("id"))
        self.assertEqual("InteractiveToken", principal.findtext(f"./{ns}LogonType"))
        self.assertEqual("LeastPrivilege", principal.findtext(f"./{ns}RunLevel"))
        actions = root_el.find(f"./{ns}Actions")
        self.assertEqual("Author", actions.attrib.get("Context"))

    def test_localized_german_missing_task_stderr_works_for_install_remove_status_and_doctor(self):
        german_errors = {
            2: "Das System kann die angegebene Datei nicht finden.",
            3: "Das System kann den angegebenen Pfad nicht finden.",
            5: "Zugriff verweigert",
        }
        self.schtasks.missing_stderr = "FEHLER: Das System kann die angegebene Datei nicht finden.\r\n".encode("utf-8")

        with patch.object(coldvault, "_windows_error_message", side_effect=lambda code: german_errors.get(code, "")):
            # Status on unconfigured, absent task reports not installed (not unknown).
            _, status_out, status_err = self.status()
            self.assertEqual("", status_err)
            self.assertIn("schedule: not installed", status_out)

            # Remove on absent task succeeds cleanly.
            code, out, err = self.cli(coldvault.schedule_main, "remove")
            self.assertEqual(0, code, err)
            self.assertEqual(f"No Coldvault schedule found for {self.vault}\n", out)

            # First install succeeds cleanly despite German missing-task stderr on pre-query.
            code, out, err = self.cli(coldvault.schedule_main, "install", "--hours", "2")
            self.assertEqual(0, code, err)
            self.assertEqual(f"Installed Scheduled Task for {self.vault}\n", out)

            # Delete task externally; status and doctor report missing (not unknown) with German stderr.
            name = coldvault._windows_task_name(self.vault)
            del self.schtasks.tasks[name]
            self.write_fresh_receipt()
            self.assertIn("schedule: installation unverified (expected every 2h)", self.status()[1])
            code, doc_out, _ = self.cli(coldvault.doctor_main, "--json")
            self.assertEqual(1, code)
            self.assertEqual({"expected_hours": 2, "state": "missing"}, json.loads(doc_out)["schedule"])

            # German ERROR_ACCESS_DENIED fails closed even though the task is absent from CSV listing.
            self.schtasks.fail_tn_query = "FEHLER: Zugriff verweigert.\r\n".encode("utf-8")
            self.schtasks.calls.clear()
            self.assertIn("schedule: unknown (expected every 2h)", self.status()[1])
            self.assertEqual({"expected_hours": 2, "state": "unknown"}, json.loads(self.cli(coldvault.doctor_main, "--json")[1])["schedule"])
            code, _, err = self.cli(coldvault.schedule_main, "remove")
            self.assertEqual(2, code)
            self.assertIn("Zugriff verweigert", err)
            code, _, err = self.cli(coldvault.schedule_main, "install")
            self.assertEqual(2, code)
            self.assertIn("Zugriff verweigert", err)
            self.assertFalse(any("/Create" in cmd for cmd, _ in self.schtasks.calls))
            self.assertEqual({}, self.schtasks.tasks)

            # Any other unrecognized localized error also fails closed (never treated as missing).
            self.schtasks.fail_tn_query = "FEHLER: Der Aufgabenplanungsdienst wird nicht ausgeführt.\r\n".encode("utf-8")
            self.assertIn("schedule: unknown (expected every 2h)", self.status()[1])
            code, _, err = self.cli(coldvault.schedule_main, "remove")
            self.assertEqual(2, code)
            self.assertIn("Aufgabenplanungsdienst", err)

    def test_rejects_percent_env_expansion_on_install_and_status(self):
        pct_vault = self.setup_vault("vault-%USERNAME%")
        with self.assertRaisesRegex(ValueError, "%"):
            coldvault._windows_task_xml(pct_vault, 1)

        code, _, err = self.cli(coldvault.schedule_main, "install", vault=pct_vault)
        self.assertEqual(2, code)
        self.assertIn("%", err)
        self.assertEqual({}, self.schtasks.tasks)
        self.assertNotIn("schedule_hours", self.read_config(pct_vault))

        # Executable path containing %TEMP% is also refused at install.
        with patch.object(sys, "executable", str(self.home / "%TEMP%" / "python.exe")):
            code, _, err = self.cli(coldvault.schedule_main, "install")
        self.assertEqual(2, code)
        self.assertIn("%", err)
        self.assertEqual({}, self.schtasks.tasks)

        # Queried XML containing % in WorkingDirectory, Arguments, or Command is treated as unverified.
        self.write_fresh_receipt()
        self.assertEqual(0, self.cli(coldvault.schedule_main, "install", "--hours", "1")[0])
        name = coldvault._windows_task_name(self.vault)
        valid_xml = self.schtasks.tasks[name]
        for label, tampered in (
            ("WorkingDirectory", valid_xml.replace(f"<WorkingDirectory>{xml_escape(str(self.vault))}</WorkingDirectory>", "<WorkingDirectory>%USERPROFILE%\\Vault</WorkingDirectory>")),
            ("Arguments", valid_xml.replace("--vault", "--vault %USERNAME%")),
            ("Command", valid_xml.replace(f"<Command>{xml_escape(sys.executable)}</Command>", "<Command>%LOCALAPPDATA%\\python.exe</Command>")),
        ):
            with self.subTest(field=label):
                self.schtasks.tasks[name] = tampered
                self.assertIn("schedule: installed, next run due unknown", self.status()[1])
                code, doc_out, _ = self.cli(coldvault.doctor_main, "--json")
                self.assertEqual(1, code)
                self.assertEqual({"expected_hours": 1, "state": "unverified"}, json.loads(doc_out)["schedule"])


if __name__ == "__main__":
    unittest.main()
