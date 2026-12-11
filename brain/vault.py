"""Device-local collection, private publication, and a shared search database."""
from __future__ import annotations

from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import shutil
import tempfile
import uuid

from . import config, db, secret_store, sync
from .timeutil import now_iso
from . import vault_crypto as crypto
from .vault_snapshot import export_snapshot, validate_snapshot, rebuild_database
from .vault_transport import GitHubVault, pin_repository

SERVICE = "ModernSecondBrain.age"


def _json(path, default=None):
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def _save(path, value):
    with crypto.temporary_file(path.parent) as tmp:
        with tmp.open("w", encoding="utf-8") as out:
            json.dump(value, out, ensure_ascii=False, indent=2)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)


@contextmanager
def locked(directory):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (directory / "sync.lock").open("a+b") as lock:
        if os.name == "nt":
            import msvcrt
            if lock.seek(0, os.SEEK_END) == 0:
                lock.write(b"0")
                lock.flush()
            lock.seek(0)
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise RuntimeError("Другой процесс уже выполняет синхронизацию.") from exc
        else:
            import fcntl
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RuntimeError("Другой процесс уже выполняет синхронизацию.") from exc
        yield


def _tool(command):
    path = shutil.which(command)
    if not path:
        raise RuntimeError(f"Не найдена программа {command}.")
    return str(Path(path).resolve())


def initialize(args):
    raw = config.read_raw()
    root = config.config_path().expanduser().resolve().parent
    directory = root / "vault"
    with locked(directory):
        gh, age, keygen = (_tool(getattr(args, name)) for name in ("gh", "age", "keygen"))
        repo_id = pin_repository(args.repo, gh)
        store = GitHubVault(args.repo, repo_id, gh, state_dir=directory)
        catalog = store.list_snapshots()
        existing = raw.get("vault") or {}
        if existing and (existing["repository_id"] != repo_id or existing["repository"].lower() != args.repo.lower()):
            raise ValueError("Этот профиль настроен на другое хранилище. Используйте отдельный профиль.")
        keyfile = Path(args.new_key or args.key_file).expanduser().resolve()
        in_checkout = any((parent / ".git").exists() for parent in keyfile.parents)
        local_sources = config.load()["sources"]
        input_roots = [Path(p).expanduser().resolve() for spec in local_sources.values()
                       for p in [*spec.get("roots", []), *spec.get("paths", [])]]
        if (in_checkout or keyfile.is_relative_to(config.ROOT.resolve()) or keyfile.is_relative_to(root)
                or any(keyfile.is_relative_to(base) for base in input_roots)):
            raise ValueError("Выберите путь для ключа за пределами репозиториев, профиля базы и каталогов сбора.")
        if args.new_key and not (existing and keyfile.is_file()):
            if existing or catalog:
                raise ValueError("Для существующего хранилища импортируйте его исходный ключ.")
            crypto.create_key(keyfile, keygen)
        identity = crypto.identity_from_file(keyfile)
        pub = crypto.recipient(keygen, identity)
        if existing and existing["recipient"] != pub:
            raise ValueError("Ключ отличается от ключа этого профиля.")
        account = str(repo_id) + "." + pub
        options = {**existing, "repository": args.repo, "repository_id": repo_id,
                   "device_id": existing.get("device_id") or uuid.uuid4().hex,
                   "recipient": pub, "account": account, "state_dir": str(directory),
                   "key_file": str(keyfile), "age": age, "age_keygen": keygen, "gh": gh}
        settings = {**raw, "vault": options, "db_path": str(directory / "search.db")}
        if not existing:
            # The additional sources are local opt-ins. Codex imports all local conversations.
            settings["sources"] = {name: {**spec, "enabled": name == "codex"}
                                   for name, spec in ((name, raw.get("sources", {}).get(name, {}))
                                                      for name in config.DEFAULTS["sources"])}
            settings["sources"]["codex"]["idle_minutes"] = 0
            if "roots" not in settings["sources"]["codex"] and os.environ.get("CODEX_HOME"):
                codex_dir = Path(os.environ["CODEX_HOME"]).expanduser().resolve()
                settings["sources"]["codex"]["roots"] = [str(codex_dir / name) for name in ("sessions", "archived_sessions")]
            settings["inbox"] = str(root / "inbox")
        _receive_all(options, store, identity, settings["db_path"], refresh=True)
        secret_store.put(SERVICE, account, identity)
        config.write_raw(settings)
    return options


def _verify(options, identity, device, plain):
    def verify(ciphertext):
        crypto.unseal(ciphertext, plain, options["age"], identity)
        validate_snapshot(plain, expected_device=device)
    return verify


def _receive_all(options, remote, identity, database, previous_device=None, *, refresh=False):
    directory = Path(options["state_dir"])
    cache = directory / "cache"
    cache.mkdir(mode=0o700, exist_ok=True)
    catalog = remote.list_snapshots()
    if previous_device and (previous_device not in catalog or len(catalog[previous_device]) < 2):
        raise ValueError("Предыдущая копия устройства недоступна.")
    versions, paths, fallback = {}, [], []
    for device, versions_available in sorted(catalog.items()):
        previous = previous_device == device
        wanted = versions_available[int(previous)]
        target = cache / f"{device}-{wanted.generation}.snapshot"
        cached = False
        if not refresh and target.is_file():
            try:
                validate_snapshot(target, expected_device=device)
                cached = True
            except (OSError, ValueError):
                pass
        if not cached:
            with crypto.temporary_file(cache) as plain, crypto.temporary_file(cache) as encrypted:
                found = remote.download(device, encrypted, _verify(options, identity, device, plain), previous=previous)
                if found.generation != wanted.generation:
                    fallback.append({"device": device, "requested": wanted.generation, "restored": found.generation})
                wanted = found
                target = cache / f"{device}-{wanted.generation}.snapshot"
                os.replace(plain, target)
        versions[device] = wanted.generation
        paths.append(target)
    marker = directory / "applied.json"
    if not Path(database).is_file() or versions != _json(marker):
        rebuild_database(paths, database, device_id=options["device_id"])
        _save(marker, versions)
    for path in cache.glob("*.snapshot"):
        if path not in paths:
            path.unlink(missing_ok=True)
    return {"versions": versions, "fallback": fallback}


def _publish_pending(options, remote, identity, directory):
    pending = directory / "pending"
    if not pending.exists():
        return
    state = _json(pending / "state.json")
    with crypto.temporary_file(directory) as plain:
        remote.publish(options["device_id"], state["generation"], pending / "snapshot.age",
                       _verify(options, identity, options["device_id"], plain))
    _save(directory / "published.json", state)
    shutil.rmtree(pending)


def _collect_and_publish(cfg, options, directory, remote, identity, *, source=None, rescan=False):
    _publish_pending(options, remote, identity, directory)
    collection = directory / "local.db"
    local_cfg = {**cfg, "db_path": str(collection)}
    with closing(db.connect(str(collection))) as conn:
        totals = sync.sync(local_cfg, conn, only=source, rescan=rescan, log=lambda line: None)
        if totals.get("codex", {}).get("errors"):
            raise RuntimeError("Сбор истории Codex завершился ошибкой. Подробности в локальной базе сбора.")
        # API batches commit their records and cursor together. An offline optional
        # source keeps its last data while this generation carries the other updates.
        local_runs = {
            row["source"]: {"last_success_at": row["last_success_at"],
                            "last_error": "Ошибка сбора. Подробности в локальном журнале источника."
                            if row["last_error"] else None}
            for row in conn.execute("SELECT source, last_success_at, last_error FROM sync_state ORDER BY source")
            if cfg["sources"].get(row["source"], {}).get("enabled")
        }
    accounts = {name: spec["address"] for name, spec in cfg["sources"].items() if spec.get("address")}
    with crypto.temporary_file(directory) as plain:
        digest = export_snapshot(collection, plain, options["device_id"], accounts, edit_db_path=cfg["db_path"])
        old = _json(directory / "published.json", {})
        remote_versions = remote.list_snapshots().get(options["device_id"], [])
        if old.get("digest") == digest and remote_versions and remote_versions[0].generation == old["generation"]:
            remote.prune(options["device_id"])
            return totals, local_runs
        with tempfile.TemporaryDirectory(dir=directory) as tmp:
            staged = Path(tmp) / "out"
            staged.mkdir(mode=0o700)
            crypto.seal(plain, staged / "snapshot.age", options["age"], options["recipient"])
            _save(staged / "state.json", {"generation": uuid.uuid4().hex, "digest": digest})
            os.replace(staged, directory / "pending")
        _publish_pending(options, remote, identity, directory)
    return totals, local_runs


def run(cfg, *, receive_only=False, previous_device=None, source=None, rescan=False):
    options = cfg.get("vault")
    if not options:
        raise ValueError("Сначала настройте приватное хранилище.")
    directory = Path(options["state_dir"])
    with locked(directory):
        status = _json(directory / "status.json", {})
        status.update(attempt=now_iso(), error=None, state="sync", pid=os.getpid())
        _save(directory / "status.json", status)
        try:
            remote = GitHubVault(options["repository"], options["repository_id"], options["gh"], state_dir=directory)
            identity = secret_store.get(SERVICE, options["account"])
            if crypto.recipient(options["age_keygen"], identity) != options["recipient"]:
                raise ValueError("Закрытый ключ профиля не соответствует получателю.")
            if not receive_only:
                status["last_sync"], status["local_sources"] = _collect_and_publish(
                    cfg, options, directory, remote, identity, source=source, rescan=rescan)
                status["unavailable_sources"] = [name for name, info in status["local_sources"].items() if info["last_error"]]
                status["last_publish_check"] = now_iso()
            status.update(_receive_all(options, remote, identity, cfg["db_path"], previous_device, refresh=receive_only))
            status.update(last_receive=now_iso(), state="idle")
        except Exception as exc:
            # Record a diagnostic category without storing source data or secrets.
            status.update(error=type(exc).__name__, state="error")
            raise
        finally:
            status["finished_at"] = now_iso()
            _save(directory / "status.json", status)
        return status
