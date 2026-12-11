"""Task Scheduler definition and an opt-in real Windows register/run/delete test."""
from datetime import datetime
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from xml.etree import ElementTree as ET

from brain import vault_schedule


class TaskScheduleTests(unittest.TestCase):
    def test_xml_repeats_on_next_local_half_hour_as_current_user(self):
        args = [r"C:\Program Files\Python\python.exe", r"C:\Тест & demo\portable.py", "sync"]
        user_sid = "S-1-5-21-100-200-300-1001"
        ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
        for minute, expected in ((16, "2026-01-02T23:30:00"), (59, "2026-01-03T00:00:00")):
            with self.subTest(minute=minute):
                xml = vault_schedule._win_xml(args, user_sid, datetime(2026, 1, 2, 23, minute, 42))
                task = ET.fromstring(xml)
                def field(name):
                    return task.findtext(".//" + name, namespaces=ns)
                self.assertEqual(field("t:CalendarTrigger/t:StartBoundary"), expected)
                self.assertEqual(field("t:Repetition/t:Interval"), "PT30M")
                self.assertEqual(field("t:Repetition/t:Duration"), "P1D")
                self.assertEqual(field("t:ScheduleByDay/t:DaysInterval"), "1")
                self.assertEqual(field("t:LogonTrigger/t:UserId"), user_sid)
                self.assertEqual(field("t:Principal/t:UserId"), user_sid)
                self.assertEqual(field("t:LogonType"), "InteractiveToken")
                self.assertEqual(field("t:RunLevel"), "LeastPrivilege")
                self.assertEqual(field("t:MultipleInstancesPolicy"), "IgnoreNew")
                self.assertEqual(field("t:StartWhenAvailable"), "true")
                self.assertEqual(field("t:Exec/t:Command"), args[0])
                self.assertEqual(field("t:Exec/t:Arguments"), subprocess.list2cmdline(args[1:]))

    @unittest.skipUnless(sys.platform == "win32" and os.environ.get("BRAIN_SCHEDULER_CI") == "1",
                         "requires a Windows runner and explicit opt-in for temporary task registration")
    def test_windows_service_register_run_remove(self):
        with tempfile.TemporaryDirectory(prefix="vault schedule CI ") as folder:
            root = Path(folder)
            script = root / "synthetic task.py"
            marker = root / "готово.json"
            value = 'проверка & "аргументы"'
            script.write_text(
                "import json, sys\nfrom pathlib import Path\n"
                "p = Path(sys.argv[1])\n"
                "temporary = p.with_suffix('.tmp')\n"
                "temporary.write_text(json.dumps(sys.argv[2:]), encoding='utf-8')\n"
                "temporary.replace(p)\n", encoding="utf-8")
            args = [sys.executable, str(script), str(marker), value]
            with patch.dict(os.environ, {"BRAIN_CONFIG": str(root / "config.json")}), \
                    patch.object(vault_schedule, "command", return_value=args):
                self.assertFalse(vault_schedule.enabled(), "temporary task name already exists")
                try:
                    vault_schedule.enable()
                    self.assertTrue(vault_schedule.enabled())
                    vault_schedule.kick()
                    deadline = time.monotonic() + 60
                    while not marker.exists() and time.monotonic() < deadline:
                        time.sleep(0.25)
                    self.assertTrue(marker.exists(), "the Windows service did not run the synthetic command")
                    self.assertEqual(json.loads(marker.read_text(encoding="utf-8")), [value])
                finally:
                    vault_schedule.disable()
                self.assertFalse(vault_schedule.enabled(), "synthetic task is still registered")
