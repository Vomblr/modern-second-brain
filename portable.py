#!/usr/bin/env python3
"""Portable entry point for the encrypted second brain; requires Python 3.14+."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys


def profile_dir():
    if os.name == "nt":
        return Path(os.environ["LOCALAPPDATA"]) / "ModernSecondBrain"
    return Path.home() / "Library" / "Application Support" / "ModernSecondBrain"


def main(argv=None):
    if sys.version_info < (3, 14):
        raise SystemExit("Portable vault requires Python 3.14 or newer (compression.zstd).")
    from brain import config, vault, vault_schedule

    parser = argparse.ArgumentParser(description="Portable encrypted Codex context")
    parser.add_argument("--profile", type=Path, default=profile_dir())
    parser.add_argument("action", choices=["install", "init", "sync", "restore", "status", "schedule", "mcp", "ui", "register-mcp"])
    parser.add_argument("--repo", help="Private GitHub repository owner/name")
    key = parser.add_mutually_exclusive_group()
    key.add_argument("--new-key", type=Path)
    key.add_argument("--key-file", type=Path)
    parser.add_argument("--age", default="age")
    parser.add_argument("--keygen", default="age-keygen")
    parser.add_argument("--gh", default="gh")
    parser.add_argument("--ca-bundle", type=Path)
    parser.add_argument("--rescan", action="store_true", help="Re-read all configured sources during sync")
    parser.add_argument("--previous-device", help="Restore previous generation for this device ID")
    parser.add_argument("--mode", choices=["on", "off", "status"], default="status")
    parser.add_argument("--codex", default="codex")
    parser.add_argument("--mcp-name", default="second-brain")
    parser.add_argument("--open", action="store_true", help="Open the local settings UI")
    args = parser.parse_args(argv)
    root = args.profile.expanduser().resolve()
    if root.is_relative_to(config.ROOT.resolve()):
        parser.error("Профиль персональных данных должен быть вне каталога программы.")
    os.umask(0o077)
    os.environ["BRAIN_CONFIG"] = str(root / "config.json")
    # A portable profile always selects its own aggregate even if a parent shell sets BRAIN_DB.
    os.environ.pop("BRAIN_DB", None)
    raw = config.read_raw()
    ca = args.ca_bundle or raw.get("vault", {}).get("ca_bundle")
    if ca:
        cert = Path(ca).expanduser().resolve(strict=True)
        os.environ["SSL_CERT_FILE"] = str(cert)
    if args.action in ("install", "init"):
        if not args.repo or not (args.new_key or args.key_file):
            parser.error("init requires --repo and either --new-key or --key-file")
        vault.initialize(args)
        if ca:
            settings = config.read_raw()
            settings["vault"]["ca_bundle"] = str(cert)
            config.write_raw(settings)
        print("Профиль готов. Общая база восстановлена из доступных снимков.")
        if args.action == "install":
            register_mcp(args.codex, args.mcp_name, vault_schedule.command("mcp"))
            print(vault_schedule.enable())
        return 0
    cfg = config.load()
    if not cfg.get("vault"):
        parser.error("Сначала настройте профиль командой init.")
    if args.action == "mcp":
        from brain import mcp_server
        mcp_server.main()
    elif args.action == "register-mcp":
        register_mcp(args.codex, args.mcp_name, vault_schedule.command("mcp"))
    elif args.action == "ui":
        from brain.server import serve
        return serve(cfg, open_browser=args.open)
    elif args.action == "schedule":
        if args.mode == "on":
            print(vault_schedule.enable())
        elif args.mode == "off":
            print(vault_schedule.disable())
        else:
            print("on" if vault_schedule.enabled() else "off")
    elif args.action == "status":
        status = vault._json(Path(cfg["vault"]["state_dir"]) / "status.json", {})
        print(json.dumps({"repository": cfg["vault"]["repository"], "device": cfg["vault"]["device_id"],
                          "schedule": vault_schedule.enabled(), **status}, indent=2, ensure_ascii=False))
    else:
        if args.previous_device and args.action != "restore":
            parser.error("--previous-device is only available for restore")
        status = vault.run(cfg, receive_only=args.action == "restore", previous_device=args.previous_device, rescan=args.rescan)
        print(json.dumps(status, ensure_ascii=False))
    return 0


def register_mcp(codex, name, args):
    exe = shutil.which(codex)
    if not exe:
        raise RuntimeError("Codex CLI не найден.")
    subprocess.run([exe, "mcp", "add", name, "--", *args], check=True)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"Ошибка: {exc}", file=sys.stderr)
        raise SystemExit(1)
