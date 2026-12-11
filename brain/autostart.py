"""Фоновая синхронизация: brain sync каждые 15 минут.

macOS — агент launchd. Plist собирается здесь с путями этой установки, поэтому в репозитории нет файла
с чужими путями. Для другой ОС нужны те же enable / disable / enabled / status.
"""
from __future__ import annotations

import os
import plistlib
import subprocess
import time
from pathlib import Path
from typing import Optional

from . import config

LABEL = "local.brain.sync"
LEGACY_LABELS = ("com.vladilen.brain-sync",)  # метка ранних версий: снимаем при включении
LAUNCHCTL = "/bin/launchctl"
AGENTS = Path.home() / "Library" / "LaunchAgents"
BOOTSTRAP_TRIES = 3
RETRY_DELAY = 1.0  # секунд между попытками; тесты ставят 0
LOG = Path.home() / "Library" / "Logs" / "brain-sync.log"


def plist_path(label: str = LABEL) -> Path:
    return Path(AGENTS) / f"{label}.plist"


def render(root: Path = config.ROOT, log: Optional[Path] = None) -> bytes:
    """По часам (:00, :15, :30, :45): StartInterval с ProcessType Background macOS откладывала на десятки
    минут. Если Mac спал, пропущенный запуск выполнится при пробуждении."""
    log = str(log or LOG)
    return plistlib.dumps({
        "Label": LABEL,
        "ProgramArguments": [str(Path(root) / "bin" / "brain"), "sync"],
        "EnvironmentVariables": {"PYTHONUNBUFFERED": "1"},  # иначе журнал пуст до конца прогона
        "StartCalendarInterval": [{"Minute": minute} for minute in (0, 15, 30, 45)],
        "LowPriorityIO": True,
        "Nice": 10,
        "StandardOutPath": log,
        "StandardErrorPath": log,
    })


def _launchctl(*args: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run([LAUNCHCTL, *args], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"launchctl недоступен ({exc})") from None


def _domain() -> str:
    return f"gui/{os.getuid()}"


def _unload(label: str) -> None:
    _launchctl("bootout", f"{_domain()}/{label}")  # не загружен — тоже нормально
    if plist_path(label).exists():
        plist_path(label).unlink()


def _log_text() -> str:
    home = str(Path.home())
    path = str(LOG)
    return "~" + path[len(home):] if path.startswith(home) else path


def enable(root: Path = config.ROOT) -> str:
    if config.read_raw().get("vault"):
        from . import vault_schedule
        return vault_schedule.enable()
    path = plist_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    Path(LOG).parent.mkdir(parents=True, exist_ok=True)
    _launchctl("bootout", f"{_domain()}/{LABEL}")  # перезапуск с новым plist
    path.write_bytes(render(root))
    # bootstrap сразу после bootout иногда отвечает «Bootstrap failed: 5» — launchd ещё выгружает задачу.
    for attempt in range(BOOTSTRAP_TRIES):
        out = _launchctl("bootstrap", _domain(), str(path))
        if out.returncode == 0:
            break
        if attempt + 1 < BOOTSTRAP_TRIES:
            time.sleep(RETRY_DELAY)
    else:
        path.unlink(missing_ok=True)  # иначе при следующем входе загрузится вместе с прежним агентом: две синхронизации
        reason = out.stderr.strip() or f"код {out.returncode}"
        raise RuntimeError(f"{reason}; попробуй позже: brain autostart on")
    for label in LEGACY_LABELS:  # прежнюю метку снимаем, только когда новая встала
        _unload(label)
    return f"синхронизация каждые 15 минут, журнал: {_log_text()}"


def disable() -> str:
    if config.read_raw().get("vault"):
        from . import vault_schedule
        return vault_schedule.disable()
    _unload(LABEL)
    return "автозапуск выключен"


def enabled() -> bool:
    if config.read_raw().get("vault"):
        from . import vault_schedule
        return vault_schedule.enabled()
    return _launchctl("print", f"{_domain()}/{LABEL}").returncode == 0


def status() -> str:
    if config.read_raw().get("vault"):
        return "обмен каждые 30 минут включён" if enabled() else "автоматический обмен выключен"
    if enabled():
        return f"автозапуск включён: каждые 15 минут, журнал: {_log_text()}"
    return "автозапуск выключен"
