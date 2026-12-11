"""Local files explicitly selected for full-text search on this device."""
from __future__ import annotations

import errno
import json
import os
import re
import stat
import tempfile
from collections import Counter
from pathlib import Path
from typing import Iterable, List, Optional

from .. import config
from ..timeutil import now_iso, to_iso
from .base import Field, FileConnector, Record, SkippedFile, home_relative

DEFAULT_EXTENSIONS = (".md", ".txt")
MAX_BYTES = 8 * 1024 * 1024
MAX_EXAMPLES = 12
PROTECTED_NAMES = {"credentials", "credentials.json", "credentials.txt", "keychain", "keychains",
                   "secrets", "secrets.txt", "secrets.json", "passwords.txt", "keyrings",
                   "node_modules", "__pycache__"}
SECRET_MATERIAL = re.compile(
    r"AGE-SECRET-KEY(?:-[A-Z0-9]+)*-1[0-9A-Z]+|-----BEGIN (?:[A-Z0-9 ]*PRIVATE KEY|PGP PRIVATE KEY BLOCK)-----",
    re.IGNORECASE,
)


def report_path(cfg: dict) -> Path:
    return Path(cfg["db_path"]).expanduser().with_name("document-scan.json")


def is_link(st: os.stat_result) -> bool:
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0)
                                            & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def document_extensions(values) -> List[str]:
    if not isinstance(values, (list, tuple)):
        raise ValueError("Укажите список расширений текстовых файлов.")
    result = []
    for value in values:
        suffix = str(value).strip().lower().lstrip(".")
        if not re.fullmatch(r"[a-z0-9]{1,16}", suffix):
            raise ValueError("Используйте расширение файла, например .md или .txt.")
        extension = "." + suffix
        if extension not in result:
            result.append(extension)
    return result


class DocumentsConnector(FileConnector):
    name = source = "documents"
    title = "Файлы и папки"
    about = "текст выбранных локальных документов"
    empty_hint = "добавьте файлы или папки в настройках этого компьютера"
    setup_fields = (
        Field("paths", "Файлы и папки", kind="paths", required=True,
              help="Выберите объекты или введите по одному абсолютному пути на строку."),
        Field("extensions", "Расширения текстовых файлов", kind="list", required=True,
              help="Текст UTF-8. По умолчанию .md и .txt."),
    )
    one_record_per_file = False  # file_state uses a separate namespace for overlapping roots

    def __init__(self, cfg: dict):
        super().__init__(cfg)
        self.extensions = set(document_extensions(self.settings.get("extensions", DEFAULT_EXTENSIONS)))
        self.reasons = Counter()
        self.examples = []
        self.discovered = 0
        self.db_path = Path(cfg["db_path"]).expanduser().resolve()
        self.private_files = {self.db_path, config.config_path().resolve(), report_path(cfg).resolve()}
        self.private_dirs = {(config.ROOT / "data").resolve()}
        vault = cfg.get("vault") or {}
        if vault.get("key_file"):
            self.private_files.add(Path(vault["key_file"]).expanduser().resolve())
        if vault.get("state_dir"):
            self.private_dirs.add(Path(vault["state_dir"]).expanduser().resolve())
            self.private_dirs.add(config.config_path().expanduser().resolve().parent)
        self.private_dirs.update(Path(p).expanduser().resolve() for p in cfg.get("sources", {})
                                 .get("codex", {}).get("roots", []))

    def roots(self) -> List[str]:
        return [str(Path(value).expanduser()) for value in self.settings.get("paths", [])]

    def state_roots(self) -> List[str]:
        return ["documents:"]

    def state_path(self, path: Path) -> str:
        return "documents:/" + path.as_posix()

    def _skip(self, path: Path, reason: str) -> None:
        self.reasons[reason] += 1
        if len(self.examples) < MAX_EXAMPLES:
            self.examples.append({"path": home_relative(str(path)), "reason": reason})

    def _protected(self, path: Path) -> bool:
        names = [part.casefold() for part in path.parts]
        if any(part.startswith(".") or part in PROTECTED_NAMES for part in names):
            return True
        if path.suffix.casefold() in {".agekey", ".pem", ".key", ".p12", ".pfx", ".kdbx"}:
            return True
        return path in self.private_files or any(root == path or root in path.parents for root in self.private_dirs)

    def files(self) -> Iterable[Path]:
        self.reasons.clear()
        self.examples.clear()
        self.discovered = 0
        visited = set()
        pending = [(Path(root), None) for root in reversed(self.roots())]
        while pending:
            path, selected = pending.pop()
            try:
                if not path.is_absolute() or ".." in path.parts:
                    self._skip(path, "требуется абсолютный путь")
                    continue
                if is_link(path.lstat()):
                    self._skip(path, "ссылка")
                    continue
                # Normalize OS aliases such as /var on macOS before applying exclusions.
                canonical = path.resolve(strict=True)
                if selected is not None and (canonical != path or selected not in canonical.parents):
                    self._skip(path, "ссылка")
                    continue
                path = canonical
                if path in visited:
                    continue
                visited.add(path)
                if self._protected(path):
                    self._skip(path, "служебный или защищённый путь")
                    continue
                st = path.lstat()
                if is_link(st):
                    self._skip(path, "ссылка")
                elif stat.S_ISDIR(st.st_mode):
                    pending.extend((child, selected or path) for child in sorted(path.iterdir(), reverse=True))
                elif not stat.S_ISREG(st.st_mode):
                    self._skip(path, "необычный тип файла")
                elif path.suffix.casefold() not in self.extensions:
                    self._skip(path, "неподдерживаемое расширение")
                elif st.st_size > MAX_BYTES:
                    self._skip(path, "размер больше 8 МиБ")
                else:
                    self.discovered += 1
                    yield path
            except (OSError, RuntimeError):
                self._skip(path, "путь недоступен")

    def _reject(self, path: Path, reason: str):
        self._skip(path, reason)
        raise SkippedFile(reason)

    def parse(self, path: Path) -> List[Record]:
        if path.resolve(strict=True) != path or self._protected(path):
            self._reject(path, "служебный или защищённый путь")
        entry = path.lstat()
        if is_link(entry) or not stat.S_ISREG(entry.st_mode):
            self._reject(path, "ссылка или необычный тип файла")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        try:
            handle = os.open(path, flags)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                self._reject(path, "ссылка")
            raise
        with os.fdopen(handle, "rb") as stream:
            opened = os.fstat(stream.fileno())
            if not os.path.samestat(entry, opened) or path.resolve(strict=True) != path:
                self._reject(path, "путь изменился во время чтения")
            data = stream.read(MAX_BYTES + 1)
            final = os.fstat(stream.fileno())
        if (opened.st_size, opened.st_mtime_ns) != (final.st_size, final.st_mtime_ns):
            self._reject(path, "файл изменился во время чтения")
        if len(data) > MAX_BYTES:
            self._reject(path, "размер больше 8 МиБ")
        if b"\x00" in data:
            self._reject(path, "двоичный файл")
        try:
            body = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            self._reject(path, "кодировка отличается от UTF-8")
        if SECRET_MATERIAL.search(body):
            self._reject(path, "файл содержит закрытый ключ")
        location = home_relative(str(path))
        return [Record(source=self.source, external_id=location, title=path.name, body=body,
                       updated_at=to_iso(opened.st_mtime), location=location,
                       project=home_relative(str(path.parent)), kind="document")]

    def detect(self) -> Optional[str]:
        # The setup screen opens immediately even when a configured directory is large.
        configured = len(self.roots())
        return f"Выбрано путей: {configured}" if configured else None

    def check(self) -> str:
        roots = [Path(root) for root in self.roots()]
        if not roots:
            raise RuntimeError("Выберите файл или папку.")
        if not self.extensions:
            raise RuntimeError("Укажите хотя бы одно расширение.")
        for path in roots:
            if (not path.is_absolute() or ".." in path.parts or not path.exists()
                    or is_link(path.lstat()) or self._protected(path.resolve())):
                raise RuntimeError(f"Путь недоступен или защищён: {path}")
        return f"Доступно путей: {len(roots)}"

    def finish_scan(self):
        path = report_path(self.cfg)
        report = {"at": now_iso(), "candidates": self.discovered, "skipped": dict(self.reasons),
                  "examples": self.examples}
        path.parent.mkdir(parents=True, exist_ok=True)
        out_path = None
        try:
            with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as out:
                out_path = out.name
                json.dump(report, out, ensure_ascii=False)
            os.replace(out_path, path)
        finally:
            if out_path:
                Path(out_path).unlink(missing_ok=True)
