"""Compressed, authenticated snapshots. Secret key material never enters argv."""
from __future__ import annotations

from compression import zstd
from contextlib import contextmanager
import os
from pathlib import Path
import shutil
import subprocess
import tempfile


def key_command(keygen, *args, secret=None):
    result = subprocess.run([keygen, *args], input=secret, capture_output=True, timeout=30)
    if result.returncode:
        raise ValueError("Не удалось прочитать ключ age.")
    return result.stdout


def _identity(content):
    if len(content) > 8192:
        raise ValueError("Файл ключа age слишком большой.")
    keys = [line.strip() for line in content.removeprefix(b"\xef\xbb\xbf").splitlines()
            if line.strip() and not line.lstrip().startswith(b"#")]
    prefixes = (b"AGE-SECRET-KEY-1", b"AGE-SECRET-KEY-PQ-1")
    if len(keys) != 1 or not keys[0].startswith(prefixes):
        raise ValueError("Требуется один переносимый нативный ключ age.")
    try:
        return keys[0].decode("ascii")
    except UnicodeError:
        raise ValueError("Файл содержит некорректный ключ age.") from None


def identity_from_file(path):
    with Path(path).open("rb") as fh:
        return _identity(fh.read(8193))


def recipient(keygen, identity):
    return key_command(keygen, "-y", secret=(identity + "\n").encode("ascii")).decode("ascii").strip()


def create_key(path, keygen):
    # Ask the binary to generate an identity but never let its stdout reach the terminal.
    # age 1.4 changed its default to PQ. Pick the compact interoperable X25519
    # identity explicitly on versions that expose this option. Older versions
    # already default to X25519. The list of flags contains no key material.
    help_text = subprocess.run([keygen, "--help"], capture_output=True, timeout=30)
    args = ("-pq=false",) if b"-pq" in help_text.stdout + help_text.stderr else ()
    raw = key_command(keygen, *args)
    recipient(keygen, _identity(raw))
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as fh:
        fh.write(raw)
        fh.flush()
        os.fsync(fh.fileno())


@contextmanager
def temporary_file(directory):
    fd, name = tempfile.mkstemp(dir=directory)
    os.close(fd)
    try:
        yield Path(name)
    finally:
        Path(name).unlink(missing_ok=True)


def seal(plain, encrypted, age, public_key, level=19):
    encrypted = Path(encrypted)
    with temporary_file(encrypted.parent) as compressed:
        with open(plain, "rb") as src, zstd.open(compressed, "wb", level=level) as dst:
            shutil.copyfileobj(src, dst, 1024 * 1024)
        with temporary_file(encrypted.parent) as staging:
            with staging.open("wb") as out:
                subprocess.run([age, "-r", public_key, str(compressed)], stdout=out,
                               stderr=subprocess.DEVNULL, check=True)
            os.replace(staging, encrypted)


def unseal(encrypted, plain, age, identity):
    plain = Path(plain)
    with temporary_file(plain.parent) as compressed:
        with compressed.open("wb") as out:
            result = subprocess.run([age, "-d", "-i", "-", str(encrypted)],
                                    input=(identity + "\n").encode("ascii"),
                                    stdout=out, stderr=subprocess.DEVNULL)
        if result.returncode:
            raise ValueError("Копия повреждена или ключ age не подходит.")
        with temporary_file(plain.parent) as staging:
            with zstd.open(compressed, "rb") as src, staging.open("wb") as dst:
                shutil.copyfileobj(src, dst, 1024 * 1024)
            os.replace(staging, plain)
