"""Open a local OS file chooser from the authenticated settings panel."""
from __future__ import annotations

import os
import subprocess
import sys


def pick(kind: str) -> str:
    if kind not in ("file", "folder"):
        raise ValueError("Ожидается file или folder.")
    if sys.platform == "darwin":
        choice = "choose file" if kind == "file" else "choose folder"
        script = f'on run\ntry\nreturn POSIX path of ({choice})\non error number -128\nreturn ""\nend try\nend run'
        command = ["/usr/bin/osascript", "-e", script]
    elif os.name == "nt":
        control = ("OpenFileDialog", "FileName") if kind == "file" else ("FolderBrowserDialog", "SelectedPath")
        script = ("Add-Type -AssemblyName System.Windows.Forms; "
                  "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
                  f"$dialog = New-Object System.Windows.Forms.{control[0]}; "
                  f"try {{if ($dialog.ShowDialog() -eq 'OK') {{[Console]::WriteLine($dialog.{control[1]})}}}} "
                  "finally {$dialog.Dispose()}")
        command = ["powershell.exe", "-NoProfile", "-NonInteractive", "-STA", "-Command", script]
    else:
        raise RuntimeError("Введите абсолютный путь в поле.")
    try:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True,
                                encoding="utf-8", timeout=180, check=True)
    except (OSError, subprocess.SubprocessError, UnicodeError):
        raise RuntimeError("Окно выбора недоступно. Введите абсолютный путь в поле.") from None
    return result.stdout.rstrip("\r\n")
