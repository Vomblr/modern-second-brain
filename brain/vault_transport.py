"""Private GitHub Releases transport. Only encrypted snapshot bytes leave the device."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading

TAG_PREFIX = "brain-vault-v1-"
MARKER = "modern-second-brain/encrypted-snapshot/1"
ID = re.compile(r"[0-9a-f]{32}")
TAG = re.compile(TAG_PREFIX + r"([0-9a-f]{32})-([0-9a-f]{32})")
REPOSITORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}")
DIGEST = re.compile(r"[0-9a-f]{64}")
CHUNK_BYTES = 256 * 1024**2
MAX_CHUNK_BYTES = 2 * 1024**3 - 1
MAX_BYTES = 16 * 1024**3
MAX_PARTS = 256
BUFFER = 1024**2
AGE_HEADER = b"age-encryption.org/v1\n"


class VaultError(RuntimeError):
    """Message safe to show in a UI. GitHub command output can contain private data."""


class InvalidSnapshot(VaultError):
    pass


class GitHubError(VaultError):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def _valid_repo(repo):
    if not isinstance(repo, str) or not REPOSITORY.fullmatch(repo) or repo.split("/")[1] in (".", ".."):
        raise VaultError("Expected GitHub repository owner/name.")
    return repo


def _opaque(value):
    if not isinstance(value, str) or not ID.fullmatch(value):
        raise VaultError("Expected a 32-character lowercase hexadecimal identifier.")
    return value


def _gh_env():
    # Force github.com even if the user also has an enterprise host configured.
    return {**os.environ, "GH_HOST": "github.com", "GH_PROMPT_DISABLED": "1", "GH_PAGER": "cat"}


class _GitHub:
    def __init__(self, repo, gh):
        self.repo = _valid_repo(repo)
        self.gh = str(gh)
        self.base = "repos/" + repo

    def _run(self, args, payload=None, timeout=120, cwd=None):
        try:
            result = subprocess.run([self.gh, *args], input=payload or b"", stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, timeout=timeout, env=_gh_env(), cwd=cwd)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise GitHubError("GitHub CLI unavailable or timed out.") from exc
        if result.returncode:
            match = re.search(rb"\bHTTP (\d{3})\b", result.stderr)
            status = " (HTTP " + match.group(1).decode("ascii") + ")" if match else ""
            raise GitHubError("GitHub CLI request failed" + status + ".", int(match.group(1)) if match else None)
        return result.stdout

    def api(self, path="", method="GET", body=None, *, select=None):
        args = ["api", "--hostname", "github.com", "--method", method, self.base + path]
        payload = None
        if body is not None:
            args += ["--input", "-"]
            payload = json.dumps(body, allow_nan=False).encode("utf-8")
        if select:
            args += ["--jq", select]
        data = self._run(args, payload)
        try:
            return json.loads(data) if data.strip() else None
        except (ValueError, UnicodeError) as exc:
            raise GitHubError("Invalid GitHub API response.") from exc

    def pages(self, path, columns, limit):
        items = []
        for page in range(1, limit // 100 + 2):
            rows = self.api(f"{path}?per_page=100&page={page}", select="[.[] | {" + columns + "}]")
            if not isinstance(rows, list) or len(rows) > 100 or len(items) + len(rows) > limit:
                raise VaultError("GitHub listing exceeds its configured bound.")
            items.extend(rows)
            if len(rows) < 100:
                return items
        raise VaultError("Incomplete GitHub listing.")

    def upload(self, tag, file):
        self._run(["release", "upload", tag, file.name, "--repo", "github.com/" + self.repo],
                  timeout=1800, cwd=file.parent)

    def download(self, asset_id, expected_size, output):
        args = ["api", "--hostname", "github.com", "-H", "Accept: application/octet-stream",
                f"{self.base}/releases/assets/{asset_id}"]
        try:
            proc = subprocess.Popen([self.gh, *args], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                    stdin=subprocess.DEVNULL, env=_gh_env())
        except OSError as exc:
            raise GitHubError("Unable to start GitHub CLI for download.") from exc
        timer = threading.Timer(1800, proc.kill)
        timer.daemon = True
        timer.start()
        try:
            received = 0
            digest = hashlib.sha256()
            while True:
                data = proc.stdout.read(min(BUFFER, expected_size - received + 1))
                if not data:
                    break
                received += len(data)
                if received > expected_size:
                    raise InvalidSnapshot("Downloaded asset exceeds its declared size.")
                digest.update(data)
                output.write(data)
            if proc.wait() != 0:
                raise GitHubError("GitHub asset download failed.")
            if received != expected_size:
                raise InvalidSnapshot("Truncated GitHub asset.")
            return digest.hexdigest()
        finally:
            timer.cancel()
            proc.stdout.close()
            if proc.poll() is None:
                proc.kill()
            proc.wait()


def _private_id(api, repo):
    info = api.api()
    if (not isinstance(info, dict) or info.get("private") is not True or info.get("visibility") != "private"
            or str(info.get("full_name", "")).casefold() != _valid_repo(repo).casefold()
            or type(info.get("id")) is not int or info["id"] <= 0):
        raise VaultError("Vault must match the configured private GitHub repository.")
    return info["id"]


def pin_repository(repository, gh="gh"):
    """Resolve once during explicit enrollment. Future operations must use this ID."""
    return _private_id(_GitHub(repository, gh), repository)


@dataclass(frozen=True)
class Snapshot:
    device_id: str
    generation: str
    release_id: int
    tag: str
    draft: bool
    published_at: str
    manifest: dict


def _manifest(row):
    tag = row.get("tag_name", "")
    match = TAG.fullmatch(tag) if isinstance(tag, str) else None
    if not match:
        return None
    try:
        meta = json.loads(row.get("body") or "")
    except (ValueError, TypeError):
        return None
    if not isinstance(meta, dict) or meta.get("format") != MARKER:
        return None
    if type(row.get("id")) is not int or row["id"] <= 0 or type(row.get("draft")) is not bool:
        raise GitHubError("Invalid GitHub release identity.")
    return Snapshot(*match.groups(), row["id"], tag, row["draft"], row.get("published_at") or "", meta)


def _checked_size(snapshot, maximum):
    size, width = snapshot.manifest.get("bytes"), snapshot.manifest.get("chunk_bytes")
    digest = snapshot.manifest.get("sha256")
    if (type(size) is not int or size <= 0 or type(width) is not int or not 0 < width <= MAX_CHUNK_BYTES
            or not isinstance(digest, str) or not DIGEST.fullmatch(digest)):
        raise InvalidSnapshot("Invalid snapshot manifest.")
    parts = (size + width - 1) // width
    if size > maximum or parts > MAX_PARTS:
        raise InvalidSnapshot("Snapshot exceeds the configured size or part count.")
    return parts


def _part_name(index):
    return f"snapshot-{index + 1:04d}.agepart"


def _verify_snapshot(verify, path):
    if verify(path) is False:
        raise InvalidSnapshot("Snapshot failed local restoration checks.")


def _read_digest(path):
    digest = hashlib.sha256()
    with path.open("rb") as source:
        if source.read(len(AGE_HEADER)) != AGE_HEADER:
            raise InvalidSnapshot("An age-encrypted snapshot is required.")
        source.seek(0)
        for chunk in iter(lambda: source.read(BUFFER), b""):
            digest.update(chunk)
    return digest.hexdigest()


class GitHubVault:
    def __init__(self, repository, repository_id, gh="gh", *, chunk_bytes=CHUNK_BYTES, max_bytes=MAX_BYTES,
                 state_dir=None):
        self.repository = _valid_repo(repository)
        if type(repository_id) is not int or repository_id <= 0:
            raise VaultError("Pin the repository ID at enrollment.")
        if not 0 < chunk_bytes <= MAX_CHUNK_BYTES or not 0 < max_bytes <= MAX_BYTES:
            raise ValueError("Invalid vault size limits.")
        self.repository_id = repository_id
        self.chunk_bytes = chunk_bytes
        self.max_bytes = max_bytes
        self._api = _GitHub(repository, gh)
        if state_dir is None:
            if sys.platform == "darwin":
                state_dir = Path.home() / "Library" / "Application Support" / "ModernSecondBrain"
            elif os.name == "nt":
                state_dir = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "ModernSecondBrain"
            else:
                state_dir = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "modern-second-brain"
        self._rotation_dir = Path(state_dir) / "rotation" / str(repository_id)

    def _check(self):
        if _private_id(self._api, self.repository) != self.repository_id:
            raise VaultError("Repository ID has changed; vault access stopped.")

    def _release_rows(self):
        self._check()
        return self._api.pages("/releases", "id,tag_name,body,draft,published_at", 10000)

    def _releases(self):
        return [snap for row in self._release_rows() if (snap := _manifest(row)) is not None]

    def list_snapshots(self):
        """Return published copies by device, newest first; third copy may await rotation."""
        devices = {}
        for snapshot in self._releases():
            if not snapshot.draft:
                devices.setdefault(snapshot.device_id, []).append(snapshot)
        for snapshots in devices.values():
            snapshots.sort(key=lambda snap: (snap.published_at, snap.release_id), reverse=True)
        return devices

    def _assets(self, snap):
        rows = self._api.pages(f"/releases/{snap.release_id}/assets", "id,name,state,size,digest", MAX_PARTS)
        assets = {row["name"]: row for row in rows}
        if len(rows) != len(assets):
            raise InvalidSnapshot("Duplicate asset in snapshot.")
        return assets

    def _receive(self, snapshot, path):
        parts = _checked_size(snapshot, self.max_bytes)
        self._check()
        assets = self._assets(snapshot)
        if set(assets) != {_part_name(i) for i in range(parts)}:
            raise InvalidSnapshot("Incomplete snapshot asset set.")
        remaining = snapshot.manifest["bytes"]
        with path.open("wb") as out:
            for index in range(parts):
                asset = assets[_part_name(index)]
                size = min(snapshot.manifest["chunk_bytes"], remaining)
                if (asset.get("state") != "uploaded" or asset.get("size") != size
                        or type(asset.get("id")) is not int or asset["id"] <= 0):
                    raise InvalidSnapshot("Invalid snapshot asset metadata.")
                self._check()
                digest = self._api.download(asset["id"], size, out)
                if asset.get("digest") and asset["digest"] != "sha256:" + digest:
                    raise InvalidSnapshot("Snapshot asset digest mismatch.")
                remaining -= size
        if path.stat().st_size != snapshot.manifest["bytes"] or _read_digest(path) != snapshot.manifest["sha256"]:
            raise InvalidSnapshot("Encrypted snapshot digest mismatch.")

    def download(self, device_id, destination, verify, *, previous=False):
        """Install the newest verifiable ciphertext atomically, or explicitly the previous copy.

        verify(path) must check decryption and snapshot structure without altering the live database.
        The returned Snapshot identifies the version actually restored when the newest is damaged.
        """
        _opaque(device_id)
        snapshots = self.list_snapshots().get(device_id, [])[:2]
        candidates = snapshots[1:2] if previous else snapshots
        if not candidates:
            raise VaultError("Requested snapshot is unavailable.")
        destination = Path(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        last = None
        with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
            staged = Path(tmp) / "download.age"
            for snapshot in candidates:
                try:
                    self._receive(snapshot, staged)
                    _verify_snapshot(verify, staged)
                except Exception as exc:
                    last = exc
                    continue
                os.replace(staged, destination)
                return snapshot
        raise VaultError("No requested snapshot passed restoration checks.") from last

    def _draft(self, tag, metadata):
        rows = [row for row in self._release_rows() if row.get("tag_name") == tag]
        matching = [_manifest(row) for row in rows]
        if any(item is None for item in matching):
            raise VaultError("Tag already belongs to a different release.")
        if not matching:
            self._check()
            try:
                row = self._api.api("/releases", "POST", {"tag_name": tag, "name": tag,
                                     "body": json.dumps(metadata, sort_keys=True), "draft": True,
                                     "make_latest": "false"})
                candidate = _manifest(row)
                if candidate is None or candidate.tag != tag:
                    raise VaultError("Unconfirmed draft release.")
                matching = [candidate]
            except GitHubError:
                matching = [item for item in self._releases() if item.tag == tag]
                if not matching:
                    raise
        if len(matching) != 1 or matching[0].manifest != metadata:
            raise VaultError("Generation already exists with different encrypted content.")
        return matching[0]

    def _send_parts(self, snap, source, directory):
        assets = self._assets(snap)
        parts = _checked_size(snap, self.max_bytes)
        if set(assets) - {_part_name(i) for i in range(parts)}:
            raise InvalidSnapshot("Unexpected files in draft release.")
        with source.open("rb") as stream:
            for index in range(parts):
                part = directory / _part_name(index)
                size = min(snap.manifest["chunk_bytes"], snap.manifest["bytes"] - stream.tell())
                digest = hashlib.sha256()
                with part.open("wb") as out:
                    remaining = size
                    while remaining:
                        chunk = stream.read(min(remaining, BUFFER))
                        if not chunk:
                            raise InvalidSnapshot("Encrypted source changed while uploading.")
                        out.write(chunk)
                        digest.update(chunk)
                        remaining -= len(chunk)
                existing = assets.get(part.name)
                if existing:
                    if self._matches_asset(existing, size, digest.hexdigest()):
                        part.unlink()
                        continue
                    # A failed GitHub upload may leave a zero-byte asset in the starter state.
                    self._check()
                    self._api.api(f"/releases/assets/{int(existing['id'])}", "DELETE")
                self._check()
                try:
                    self._api.upload(snap.tag, part)
                except GitHubError:
                    self._check()
                    uploaded = self._assets(snap).get(part.name)
                    if not uploaded or not self._matches_asset(uploaded, size, digest.hexdigest()):
                        raise
                part.unlink()

    def _matches_asset(self, asset, size, sha):
        if asset.get("state") != "uploaded" or asset.get("size") != size:
            return False
        if asset.get("digest"):
            return asset["digest"] == "sha256:" + sha
        self._check()
        with open(os.devnull, "wb") as discard:
            return self._api.download(int(asset["id"]), size, discard) == sha

    def _lookup(self, path):
        try:
            return self._api.api(path)
        except GitHubError as exc:
            if exc.status != 404:
                raise
            return None

    def _finish_rotation(self, device_id, journal):
        """The release and its tag are two GitHub objects; recover across either delete."""
        entry = json.loads(journal.read_text(encoding="utf-8"))
        release_id = entry["release_id"]
        tag, sha = entry["tag"], entry["tag_sha"]
        match = TAG.fullmatch(tag)
        if (not match or match.group(1) != device_id or type(release_id) is not int or release_id <= 0
                or (sha is not None and (not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40,64}", sha)))):
            raise VaultError("Invalid local rotation record.")
        self._check()
        path = f"/releases/{release_id}"
        row = self._lookup(path)
        if row is not None:
            snapshot = _manifest(row)
            if not snapshot or snapshot.tag != tag or snapshot.draft or snapshot.release_id != release_id:
                raise VaultError("Release ownership changed during rotation.")
            self._api.api(path, "DELETE")
        if sha is not None:
            self._check()
            ref = self._lookup(f"/git/ref/tags/{tag}")
            if ref is not None:
                if ref.get("object", {}).get("sha") != sha:
                    raise VaultError("Tag changed during rotation.")
                if any(row.get("tag_name") == tag for row in self._release_rows()):
                    raise VaultError("Another release uses the tag held for rotation.")
                self._check()
                self._api.api(f"/git/refs/tags/{tag}", "DELETE")
        journal.unlink()

    def prune(self, device_id):
        _opaque(device_id)
        journal = self._rotation_dir / f"{device_id}.json"
        if journal.exists():
            self._finish_rotation(device_id, journal)
        older = self.list_snapshots().get(device_id, [])[2:]
        for old in older:
            self._check()
            current = _manifest(self._api.api(f"/releases/{old.release_id}"))
            if current != old:
                raise VaultError("Release changed during rotation.")
            ref = self._lookup(f"/git/ref/tags/{old.tag}")
            sha = ref["object"]["sha"] if ref is not None else None
            journal.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=journal.parent, mode="w", encoding="utf-8",
                                             delete=False) as out:
                temporary = Path(out.name)
                json.dump({"release_id": old.release_id, "tag": old.tag, "tag_sha": sha}, out)
                out.flush()
                os.fsync(out.fileno())
            try:
                os.replace(temporary, journal)
            finally:
                temporary.unlink(missing_ok=True)
            self._finish_rotation(device_id, journal)

    def publish(self, device_id, generation, encrypted_path, verify):
        """Retry with the same opaque generation and identical ciphertext until success."""
        _opaque(device_id)
        _opaque(generation)
        self._check()
        source = Path(encrypted_path)
        size = source.stat().st_size
        if size <= 0 or size > self.max_bytes or (size + self.chunk_bytes - 1) // self.chunk_bytes > MAX_PARTS:
            raise VaultError("Encrypted snapshot exceeds transfer limits.")
        meta = {"format": MARKER, "bytes": size, "chunk_bytes": self.chunk_bytes, "sha256": _read_digest(source)}
        _verify_snapshot(verify, source)
        snap = self._draft(f"{TAG_PREFIX}{device_id}-{generation}", meta)
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            if snap.draft:
                self._send_parts(snap, source, folder)
            downloaded = folder / "verified.age"
            self._receive(snap, downloaded)
            _verify_snapshot(verify, downloaded)
        if snap.draft:
            self._check()
            try:
                self._api.api(f"/releases/{snap.release_id}", "PATCH", {"draft": False, "make_latest": "false"})
            except GitHubError:
                current = _manifest(self._api.api(f"/releases/{snap.release_id}"))
                if not current or current.draft or current.tag != snap.tag or current.manifest != meta:
                    raise
        self._check()
        current = _manifest(self._api.api(f"/releases/{snap.release_id}"))
        if current is None or current.draft or current.tag != snap.tag or current.manifest != meta:
            raise VaultError("Unconfirmed release publication.")
        self.prune(device_id)
        return current
