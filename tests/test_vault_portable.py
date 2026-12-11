"""Real age and stdio MCP; isolated profiles and an in-memory GitHub Releases API."""
from contextlib import ExitStack, contextmanager
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from test_vault_transport import FakeGitHub

ROOT = Path(__file__).resolve().parents[1]
CI_NATIVE = os.environ.get("BRAIN_PORTABLE_CI") == "1"
HAS_AGE = bool(shutil.which("age") and shutil.which("age-keygen"))


def _line(event):
    return (json.dumps(event, ensure_ascii=False) + "\n").encode("utf-8")


def _reply(text):
    return {"type": "response_item", "timestamp": "2026-05-01T10:00:00Z",
            "payload": {"type": "message", "role": "assistant",
                        "content": [{"type": "output_text", "text": text}]}}


def _session(directory, title, token, number, project=None):
    directory.mkdir(parents=True, exist_ok=True)
    thread = f"00000000-0000-4000-8000-{number:012d}"
    target = directory / f"rollout-2026-05-01T10-00-00-{thread}.jsonl"
    meta = {"id": thread, "thread_source": "user"}
    if project:
        meta["cwd"] = str(project)
    ask = {"type": "message", "role": "user", "content": [{"type": "input_text", "text": title}]}
    target.write_bytes(_line({"type": "session_meta", "payload": meta}) +
                       _line({"type": "response_item", "timestamp": "2026-05-01T09:59:00Z", "payload": ask}) +
                       _line(_reply(token)))
    return target


@unittest.skipUnless(CI_NATIVE or (HAS_AGE and sys.version_info >= (3, 14)),
                     "portable integration needs Python 3.14 and age/age-keygen")
class PortableVaultTest(unittest.TestCase):
    def setUp(self):
        from brain import config, vault, vault_transport
        self.config = config
        self.vault = vault
        self.assertTrue(HAS_AGE, "age and age-keygen must be installed in portable CI")
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.key = self.root / "manual-transfer" / "recovery.agekey"
        self.backend = FakeGitHub()
        stack.enter_context(patch.object(vault_transport, "_GitHub", return_value=self.backend))
        stack.enter_context(patch.dict(os.environ, {"LOCALAPPDATA": str(self.root / "local"),
                                                   "BRAIN_LLM_API_KEY": "", "PYTHONUTF8": "1"}))
        os.environ.pop("BRAIN_DB", None)
        if CI_NATIVE:
            # Windows uses DPAPI in the temporary LOCALAPPDATA. The macOS job has a disposable keychain.
            os.environ.pop("BRAIN_SECURITY", None)
        else:
            saved = {}
            stack.enter_context(patch.object(vault.secret_store, "put",
                                side_effect=lambda service, account, secret: saved.update({(service, account): secret})))
            stack.enter_context(patch.object(vault.secret_store, "get",
                                side_effect=lambda service, account: saved[service, account]))

    @contextmanager
    def profile(self, name):
        root = self.root / name
        root.mkdir(exist_ok=True)
        with patch.dict(os.environ, {"BRAIN_CONFIG": str(root / "config.json")}):
            yield root

    def enroll(self, name, new=False, key=None):
        key = key or self.key
        with self.profile(name) as root:
            source = self.root / ("sessions-" + name)
            self.config.write_raw({"sources": {"codex": {"roots": [str(source / "sessions"),
                                                                    str(source / "archived_sessions")]}}})
            args = SimpleNamespace(repo="example/vault", gh=sys.executable, age="age", keygen="age-keygen",
                                   new_key=str(key) if new else None, key_file=None if new else str(key))
            self.vault.initialize(args)
            return self.config.load()

    def sync(self, name, **kwargs):
        with self.profile(name):
            return self.vault.run(self.config.load(), **kwargs)

    def search(self, name, word):
        with self.profile(name):
            requests = [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                 "params": {"clientInfo": {"name": "synthetic-portability-test"}}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                 "params": {"name": "search", "arguments": {"query": word}}}]
            proc = subprocess.run([sys.executable, "-m", "brain.mcp_server"], cwd=ROOT,
                                  input=b"".join(_line(r) for r in requests), capture_output=True, timeout=30,
                                  check=True)
        init, tool = [json.loads(line)["result"] for line in proc.stdout.splitlines()]
        self.assertEqual(init["serverInfo"]["name"], "brain")
        self.assertFalse(tool["isError"])
        return tool["content"][0]["text"]

    def test_import_rechecks_key_even_when_decrypted_cache_exists(self):
        from brain.vault_crypto import create_key
        from brain.vault_transport import VaultError

        writer = self.enroll("writer", new=True)
        _session(Path(writer["sources"]["codex"]["roots"][0]), "Cached fixture", "Lilac control phrase.", 3)
        self.sync("writer")
        self.enroll("reader")
        wrong_key = self.root / "manual-transfer" / "different.agekey"
        create_key(wrong_key, "age-keygen")
        # Simulate a clean config after an interrupted setup with a populated cache.
        with self.assertRaises(VaultError):
            self.enroll("reader", key=wrong_key)
        with self.profile("reader") as root:
            import sqlite3
            from contextlib import closing
            with closing(sqlite3.connect(root / "vault" / "search.db")) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM records WHERE title=?", ("Cached fixture",)).fetchone()[0], 1)

    def test_unavailable_notion_keeps_pages_and_publishes_active_chat(self):
        from brain.connectors.base import Batch, Record
        from brain.connectors.notion import NotionConnector

        cfg = self.enroll("writer", new=True)
        active = _session(Path(cfg["sources"]["codex"]["roots"][0]), "Comet fixture", "Original reply.", 1)
        with self.profile("writer"):
            self.config.save_sources({"notion": {"enabled": True, "every_minutes": 0}})
        page = Record("notion", "page-id", "Copperlake", "An earlier Notion page.", "2026-05-01T12:00:00Z")
        with patch.object(NotionConnector, "fetch", return_value=iter([Batch([page], "test-cursor")])):
            self.sync("writer")
        with active.open("ab") as out:
            out.write(_line(_reply("Frostglass appears in the active chat.")))
        with patch.object(NotionConnector, "fetch", side_effect=RuntimeError("Fixture is offline.")):
            status = self.sync("writer")
        self.assertEqual(status["unavailable_sources"], ["notion"])
        self.assertEqual(len(self.backend.releases), 2)
        self.enroll("reader")
        self.assertIn("Comet fixture", self.search("reader", "Frostglass"))
        self.assertIn("Copperlake", self.search("reader", "Copperlake"))

    def test_two_writers_key_offline_clean_restore_and_partial_message(self):
        mac = self.enroll("first", new=True)
        a = Path(mac["sources"]["codex"]["roots"][0])
        active = _session(a, "Meridian fixture", "Choose the violet specimen.", 1, self.root / "project")
        tail = _line(_reply("Hearthstone specimen completed."))
        with active.open("ab") as out:
            out.write(tail[:len(tail) // 2])
        docs = self.root / "documents"
        docs.mkdir()
        (docs / "sample.md").write_text("Quartzplate used for calibration.", encoding="utf-8")
        with self.profile("first"):
            self.config.save_sources({"documents": {"enabled": True, "paths": [str(docs)]}})
        self.sync("first")
        self.assertNotIn("Meridian", self.search("first", "Hearthstone"))
        windows = self.enroll("second")
        self.assertIn("Meridian", self.search("second", "Meridian"))
        self.assertIn("sample.md", self.search("second", "Quartzplate"))
        b = Path(windows["sources"]["codex"]["roots"][1])
        from compression import zstd
        archived = _session(b, "Marigold archive", "Choose the green specimen.", 2)
        archived.with_suffix(".jsonl.zst").write_bytes(zstd.compress(archived.read_bytes()))
        archived.unlink()
        offline = self.key.with_name("offline.agekey")
        self.key.rename(offline)
        with active.open("ab") as out:
            out.write(tail[len(tail) // 2:])
        self.sync("second")
        self.sync("first")
        self.sync("second")
        count = len(self.backend.releases)
        self.sync("first")
        self.assertEqual(len(self.backend.releases), count)
        stats = self.sync("second", receive_only=True)
        self.assertEqual(len(stats["versions"]), 2)
        self.assertEqual(stats["fallback"], [])
        self.assertIn("Marigold", self.search("first", "Marigold"))
        self.assertIn("Meridian", self.search("second", "Hearthstone"))
        self.enroll("clean", key=offline)
        self.assertIn("Meridian", self.search("clean", "Hearthstone"))
        self.assertIn("Marigold", self.search("clean", "Marigold"))
        self.assertIn("sample.md", self.search("clean", "Quartzplate"))
        self.sync("clean", previous_device=mac["vault"]["device_id"], receive_only=True)
        self.assertNotIn("Meridian", self.search("clean", "Hearthstone"))
        self.assertIn("Meridian", self.search("clean", "Meridian"))
        self.assertIn("Marigold", self.search("clean", "Marigold"))
        for assets in self.backend.assets.values():
            for asset in assets.values():
                self.assertTrue(asset["bytes"].startswith(b"age-encryption.org/v1\n"))
                self.assertNotIn(b"Meridian", asset["bytes"])
                self.assertNotIn(b"AGE-SECRET-KEY-", asset["bytes"])
