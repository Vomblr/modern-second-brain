"""Exercise Releases transitions without a GitHub login, network or personal data."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from brain import vault_transport as vt


class FakeGitHub:
    def __init__(self):
        self.info = {"id": 23, "full_name": "example/vault", "private": True, "visibility": "private"}
        self.releases = {}
        self.assets = {}
        self.tags = {}
        self.sequence = 0
        self.uploads = 0
        self.writes = 0
        self.fail = None
        self.digest = True

    def ident(self):
        self.sequence += 1
        return self.sequence

    def api(self, path="", method="GET", body=None):
        if not path:
            return self.info.copy()
        if method != "GET":
            self.writes += 1
        if path == "/releases" and method == "POST":
            rid = self.ident()
            row = {"id": rid, "tag_name": body["tag_name"], "body": body["body"], "draft": True,
                   "published_at": None}
            self.releases[rid] = row
            self.assets[rid] = {}
            if self.fail == "create_timeout":
                self.fail = None
                raise vt.GitHubError("timeout")
            return row.copy()
        if path.startswith("/git/ref/tags/") and method == "GET":
            tag = path.rsplit("/", 1)[1]
            if tag not in self.tags:
                raise vt.GitHubError("missing", 404)
            return {"object": {"sha": self.tags[tag]}}
        if path.startswith("/git/refs/tags/") and method == "DELETE":
            if self.fail == "tag_delete":
                self.fail = None
                raise vt.GitHubError("transient")
            self.tags.pop(path.rsplit("/", 1)[1])
            return None
        if path.startswith("/releases/assets/") and method == "DELETE":
            aid = int(path.rsplit("/", 1)[1])
            for group in self.assets.values():
                if aid in group:
                    del group[aid]
                    return None
        rid = int(path.rsplit("/", 1)[1])
        if rid not in self.releases:
            raise vt.GitHubError("missing", 404)
        row = self.releases[rid]
        if method == "PATCH":
            self.assert_draft(rid)
            row["draft"] = False
            row["published_at"] = f"2020-02-01T00:{rid:02d}:01Z"
            self.tags[row["tag_name"]] = "1" * 40
            if self.fail == "publish_timeout":
                self.fail = None
                raise vt.GitHubError("timeout")
        if method == "DELETE":
            del self.releases[rid]
            del self.assets[rid]
            return None
        return row.copy()

    def assert_draft(self, rid):
        if not self.releases[rid]["draft"]:
            raise AssertionError("expected a draft")

    def pages(self, path, columns, limit):
        if path == "/releases":
            return [row.copy() for row in self.releases.values()]
        rid = int(path.split("/")[2])
        return [{k: v for k, v in a.items() if k != "bytes"} for a in self.assets[rid].values()]

    def upload(self, tag, path):
        self.writes += 1
        self.uploads += 1
        rid = next(rid for rid, row in self.releases.items() if row["tag_name"] == tag)
        self.assert_draft(rid)
        data = path.read_bytes()
        aid = self.ident()
        self.assets[rid][aid] = {"name": path.name, "id": aid, "size": len(data), "state": "uploaded",
                                 "digest": ("sha256:" + hashlib.sha256(data).hexdigest()) if self.digest else None,
                                 "bytes": data}
        if self.fail == "starter":
            self.assets[rid][aid].update({"size": 0, "state": "starter", "bytes": b""})
            self.fail = None
            raise vt.GitHubError("bad gateway", 502)
        if self.fail == "upload_timeout":
            self.fail = None
            raise vt.GitHubError("timeout")

    def download(self, aid, size, out):
        asset = next(a[aid] for a in self.assets.values() if aid in a)
        data = asset["bytes"]
        if len(data) != size:
            raise vt.InvalidSnapshot("size mismatch")
        out.write(data)
        return hashlib.sha256(data).hexdigest()


class VaultTransportTests(unittest.TestCase):
    def setUp(self):
        self.space = tempfile.TemporaryDirectory()
        self.addCleanup(self.space.cleanup)
        self.dir = Path(self.space.name)
        self.api = FakeGitHub()
        self.vault = vt.GitHubVault("example/vault", 23, chunk_bytes=24, max_bytes=1024, state_dir=self.dir)
        self.vault._api = self.api
        self.device = "a" * 32

    def source(self, seed):
        path = self.dir / (seed + ".age")
        path.write_bytes(vt.AGE_HEADER + seed.encode() * 36)
        return path

    def publish(self, index, seed=None, device=None):
        path = self.source(seed or str(index))
        return self.vault.publish(device or self.device, f"{index:032x}", path,
                                  lambda staged: self.assertEqual(staged.read_bytes(), path.read_bytes()))

    def test_identity_is_pinned_and_private(self):
        with patch.object(vt, "_GitHub", return_value=self.api):
            self.assertEqual(vt.pin_repository("example/vault"), 23)
        for key, value in (("id", 55), ("private", False), ("visibility", "public"),
                           ("full_name", "example/public")):
            before = self.api.info.copy()
            self.api.info[key] = value
            with self.assertRaises(vt.VaultError):
                self.publish(1)
            with self.assertRaises(vt.VaultError):
                self.vault.list_snapshots()
            self.assertEqual(self.api.writes, 0)
            self.api.info = before

    def test_publication_is_verified_before_visible(self):
        path = self.source("q")
        def reject(staged):
            if staged == path:
                return
            self.assertTrue(all(row["draft"] for row in self.api.releases.values()))
            self.assertEqual(staged.read_bytes(), path.read_bytes())
            raise ValueError("test decryption failed")
        with self.assertRaises(ValueError):
            self.vault.publish(self.device, "f" * 32, path, reject)
        self.assertEqual(self.vault.list_snapshots(), {})
        self.assertEqual(self.api.tags, {})

    def test_failed_local_decryption_never_uploads(self):
        path = self.source("bad")
        with self.assertRaises(vt.InvalidSnapshot):
            self.vault.publish(self.device, "e" * 32, path, lambda _: False)
        self.assertEqual(self.api.writes, 0)

    def test_unknown_upload_outcome_and_idempotent_retry(self):
        for idx, fail in enumerate(("create_timeout", "upload_timeout", "publish_timeout"), 1):
            self.api.fail = fail
            first = self.publish(idx)
            uploads = self.api.uploads
            again = self.publish(idx)
            self.assertEqual(first, again)
            self.assertEqual(uploads, self.api.uploads)
        self.assertEqual(len(self.vault.list_snapshots()[self.device]), 2)

    def test_recover_starter_and_digestless_upload(self):
        self.api.fail = "starter"
        self.api.digest = False
        with self.assertRaises(vt.GitHubError):
            self.publish(1)
        self.assertEqual(len(self.vault.list_snapshots()), 0)
        self.publish(1)
        self.assertEqual(len(self.vault.list_snapshots()[self.device]), 1)
        self.assertEqual(self.api.uploads, 4)

    def test_retry_with_other_ciphertext_rejected(self):
        self.publish(1)
        old_uploads = self.api.uploads
        with self.assertRaises(vt.VaultError):
            self.publish(1, "wrong")
        self.assertEqual(old_uploads, self.api.uploads)

    def test_rotation_per_device_and_previous(self):
        first, second = self.publish(1), self.publish(2)
        other = self.publish(3, device="b" * 32)
        self.api.releases[300] = {"id": 300, "tag_name": "manual", "body": "", "draft": False}
        self.api.tags["manual"] = "2" * 40
        third = self.publish(4)
        self.assertEqual(self.vault.list_snapshots()[self.device], [third, second])
        self.assertEqual(set(self.api.tags), {second.tag, third.tag, other.tag, "manual"})
        self.assertNotIn(first.release_id, self.api.releases)
        dest = self.dir / "get.age"
        self.assertEqual(self.vault.download(self.device, dest, lambda _: None, previous=True), second)
        self.assertEqual(dest.read_bytes(), self.source("2").read_bytes())

    def test_cleanup_recovers_between_release_and_tag_deletion(self):
        first = self.publish(1)
        self.publish(2)
        self.api.fail = "tag_delete"
        with self.assertRaises(vt.GitHubError):
            self.publish(3)
        self.assertIn(first.tag, self.api.tags)
        self.assertNotIn(first.release_id, self.api.releases)
        self.vault.prune(self.device)
        self.assertNotIn(first.tag, self.api.tags)
        self.assertEqual(len(self.api.releases), 2)

    def test_download_falls_back_and_keeps_destination_if_both_invalid(self):
        first, latest = self.publish(1), self.publish(2)
        asset = next(iter(self.api.assets[latest.release_id].values()))
        asset["bytes"] = bytes(len(asset["bytes"]))
        dest = self.dir / "result.age"
        self.assertEqual(self.vault.download(self.device, dest, lambda _: None), first)
        before = dest.read_bytes()
        with self.assertRaises(vt.VaultError):
            def bad_key(_):
                raise ValueError("bad key")
            self.vault.download(self.device, dest, bad_key)
        self.assertEqual(dest.read_bytes(), before)

    def test_oversize_or_plain_source_rejected_before_upload(self):
        src = self.source("x")
        src.write_bytes(b"plain")
        with self.assertRaises(vt.InvalidSnapshot):
            self.vault.publish(self.device, "f" * 32, src, lambda _: None)
        src.write_bytes(vt.AGE_HEADER + b"x" * 1024)
        with self.assertRaises(vt.VaultError):
            self.vault.publish(self.device, "f" * 32, src, lambda _: None)
        self.assertEqual(self.api.uploads, 0)

    def test_missing_part_and_bad_manifest_fall_back(self):
        first, newer = self.publish(1), self.publish(2)
        self.api.assets[newer.release_id].popitem()
        dest = self.dir / "result.age"
        self.assertEqual(self.vault.download(self.device, dest, lambda _: None), first)
        row = self.api.releases[newer.release_id]
        meta = json.loads(row["body"])
        meta["chunk_bytes"] = 0
        row["body"] = json.dumps(meta)
        self.assertEqual(self.vault.download(self.device, dest, lambda _: None), first)
