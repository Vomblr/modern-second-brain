"""User-session scheduling for the portable profile on macOS and Windows."""
from __future__ import annotations

from datetime import datetime, timedelta
import hashlib
import os
from pathlib import Path
import plistlib
import re
import subprocess
import sys
import tempfile
from xml.etree import ElementTree as ET

from . import config


def command(*args):
    profile = config.config_path().expanduser().resolve().parent
    return [sys.executable, str(config.ROOT / "portable.py"), "--profile", str(profile), *args]


def label():
    profile = os.path.normcase(str(config.config_path().expanduser().resolve()))
    return "org.modernsecondbrain.vault." + hashlib.sha256(profile.encode()).hexdigest()[:16]


def _user_sid():
    output = subprocess.check_output(["whoami.exe", "/USER", "/FO", "CSV", "/NH"], timeout=15)
    match = re.search(rb'"(S-1-[0-9-]+)"\s*$', output)
    if not match:
        raise RuntimeError("Не удалось определить SID текущего пользователя Windows.")
    return match.group(1).decode("ascii")


def _win_xml(args, user_sid, now):
    namespace = "http://schemas.microsoft.com/windows/2004/02/mit/task"
    root = ET.Element("Task", xmlns=namespace, version="1.2")
    triggers = ET.SubElement(root, "Triggers")
    calendar = ET.SubElement(triggers, "CalendarTrigger")
    repetition = ET.SubElement(calendar, "Repetition")
    ET.SubElement(repetition, "Interval").text = "PT30M"
    ET.SubElement(repetition, "Duration").text = "P1D"
    # Start at the next local half hour so newly registered tasks have a future trigger.
    first_run = now.replace(second=0, microsecond=0) + timedelta(minutes=30 - now.minute % 30)
    ET.SubElement(calendar, "StartBoundary").text = first_run.isoformat(timespec="seconds")
    ET.SubElement(ET.SubElement(calendar, "ScheduleByDay"), "DaysInterval").text = "1"
    logon = ET.SubElement(triggers, "LogonTrigger")
    ET.SubElement(logon, "UserId").text = user_sid
    principal = ET.SubElement(ET.SubElement(root, "Principals"), "Principal", id="User")
    ET.SubElement(principal, "UserId").text = user_sid
    ET.SubElement(principal, "LogonType").text = "InteractiveToken"
    ET.SubElement(principal, "RunLevel").text = "LeastPrivilege"
    settings = ET.SubElement(root, "Settings")
    for tag, value in (("MultipleInstancesPolicy","IgnoreNew"), ("DisallowStartIfOnBatteries","false"),
                       ("StopIfGoingOnBatteries","false"), ("StartWhenAvailable","true")):
        ET.SubElement(settings, tag).text = value
    action = ET.SubElement(ET.SubElement(root, "Actions", Context="User"), "Exec")
    ET.SubElement(action, "Command").text = args[0]
    ET.SubElement(action, "Arguments").text = subprocess.list2cmdline(args[1:])
    return ET.tostring(root, encoding="utf-16", xml_declaration=True)


def _run(args, check=True):
    return subprocess.run(args, capture_output=True, check=check, timeout=45)


def _plist():
    return Path.home() / "Library" / "LaunchAgents" / (label() + ".plist")


def enable():
    args = command("sync")
    if sys.platform == "win32":
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "task.xml"
            path.write_bytes(_win_xml(args, _user_sid(), datetime.now()))
            _run(["schtasks", "/Create", "/TN", label(), "/XML", str(path), "/F"])
    elif sys.platform == "darwin":
        path = _plist()
        path.parent.mkdir(parents=True, exist_ok=True)
        log = config.config_path().resolve().parent / "schedule.log"
        spec = {"Label": label(), "ProgramArguments": args, "RunAtLoad": True,
                "StartCalendarInterval": [{"Minute": 0}, {"Minute": 30}],
                "StandardOutPath": str(log), "StandardErrorPath": str(log), "Umask": 0o077}
        _run(["/bin/launchctl", "bootout", f"gui/{os.getuid()}/{label()}"], False)
        path.write_bytes(plistlib.dumps(spec))
        path.chmod(0o600)
        _run(["/bin/launchctl", "bootstrap", f"gui/{os.getuid()}", str(path)])
    else:
        raise RuntimeError("Планировщик поддерживает macOS и Windows.")
    return "Синхронизация приватного хранилища включена каждые 30 минут."


def enabled():
    if sys.platform == "win32":
        return _run(["schtasks", "/Query", "/TN", label()], False).returncode == 0
    if sys.platform == "darwin":
        return _run(["/bin/launchctl", "print", f"gui/{os.getuid()}/{label()}"], False).returncode == 0
    return False


def disable():
    if enabled():
        if sys.platform == "win32":
            _run(["schtasks", "/Delete", "/TN", label(), "/F"])
        else:
            _run(["/bin/launchctl", "bootout", f"gui/{os.getuid()}/{label()}"])
    if sys.platform == "darwin":
        _plist().unlink(missing_ok=True)
    return "Автоматический обмен выключен."


def kick():
    if sys.platform == "win32":
        _run(["schtasks", "/Run", "/TN", label()])
    else:
        _run(["/bin/launchctl", "kickstart", f"gui/{os.getuid()}/{label()}"])
