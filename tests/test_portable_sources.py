"""Source boundaries and active Codex imports on a synthetic profile."""
import contextlib
import copy
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from brain import config, db, setup_views, sync
from brain.connectors.documents import report_path


def event(role, text):
    kind = "input_text" if role == "user" else "output_text"
    return {"type": "response_item", "timestamp": "2026-01-10T11:00:00Z", "payload":
            {"type": "message", "role": role, "content": [{"type": kind, "text": text}]}}


class PortableSourcesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.cfg = copy.deepcopy(config.DEFAULTS)
        self.cfg["db_path"] = str(self.root / "state" / "brain.db")
        self.cfg["sources"]["codex"]["roots"] = [str(self.root / "sessions")]
        self.conn = db.connect(self.cfg["db_path"])
        self.addCleanup(self.conn.close)
        self.docs = self.root / "My, documents"
        self.docs.mkdir()
        self.cfg["sources"]["documents"].update(enabled=True, paths=[str(self.docs)])

    def collect(self, source):
        return sync.sync(self.cfg, self.conn, only=source, log=lambda _: None)[source]

    def test_active_boundaries_do_not_lose_or_duplicate_messages(self):
        root = self.root / "sessions"
        root.mkdir()
        path = root / "rollout-chat.jsonl"
        meta = {"type": "session_meta", "payload": {"id": "active", "thread_source": "user"}}
        user = event("user", "Locate the answer")
        text = "archive-" + "a" * 20001 + " portable-tail"
        response = json.dumps(event("assistant", text)).encode()
        path.write_bytes((json.dumps(meta) + "\n" + json.dumps(user) + "\n").encode() + response[:65])
        self.assertEqual(self.collect("codex")["new"], 1)
        get = lambda: self.conn.execute("SELECT body FROM records WHERE external_id = 'active'").fetchone()[0]
        first = get()
        self.assertEqual(first, "Пользователь: Locate the answer")
        with path.open("ab") as stream:
            stream.write(response[65:] + b"\n")
        self.assertEqual(self.collect("codex")["changed"], 1)
        self.assertIn("portable-tail", get())
        self.assertEqual(get().count("Locate the answer"), 1)
        with path.open("ab") as stream:
            stream.write(b"{broken complete line}\n")
        self.assertEqual(self.collect("codex")["errors"], 1)
        self.assertIn("portable-tail", get())

    def test_documents_refresh_and_report_safe_exclusions(self):
        notes = self.docs / "team.md"
        notes.write_text("first revision", encoding="utf-8")
        (self.docs / "private.txt").write_text("# saved\nAGE-SECRET-KEY-1MOCKIDENTITY000\n")
        (self.docs / "slides.pdf").write_bytes(b"%PDF")
        (self.docs / "binary.txt").write_bytes(b"\x00pdf")
        (self.docs / ".git").mkdir()
        (self.docs / ".git" / "test.md").write_text("private state")
        (self.docs / "vault-state").mkdir()
        (self.docs / "vault-state" / "private.md").write_text("should stay local")
        identity = self.docs / "portable-copy.md"
        identity.write_text("configured key path must always be excluded")
        self.cfg["vault"] = {"state_dir": str(self.docs / "vault-state"), "key_file": str(identity)}
        with contextlib.suppress(OSError):
            (self.docs / "link.txt").symlink_to(notes)
        self.assertEqual(self.collect("documents")["new"], 1)
        read = lambda: list(self.conn.execute("SELECT title, body FROM records WHERE source='documents'"))
        self.assertEqual([tuple(row) for row in read()], [("team.md", "first revision")])
        report = json.loads(report_path(self.cfg).read_text())
        self.assertIn("файл содержит закрытый ключ", report["skipped"])
        self.assertIn("неподдерживаемое расширение", report["skipped"])
        notes.write_text("second revision", encoding="utf-8")
        self.assertEqual(self.collect("documents")["changed"], 1)
        self.assertEqual([tuple(row) for row in read()], [("team.md", "second revision")])

    def test_codex_indexes_user_markup_and_links(self):
        root = self.root / "sessions"
        root.mkdir()
        path = root / "rollout-markup.jsonl"
        meta = {"type": "session_meta", "payload": {"id": "markup", "source": "exec"}}
        text = "<message>Check [spec](https://example.test/unique-spec)</message>"
        private = event("assistant", "internal test placeholder")
        private["payload"]["channel"] = "analysis"
        path.write_text("\n".join(json.dumps(item) for item in (meta, event("user", text), private)) + "\n")
        self.assertEqual(self.collect("codex")["new"], 1)
        body = self.conn.execute("SELECT body FROM records WHERE external_id = 'markup'").fetchone()[0]
        self.assertEqual(body, "Пользователь: " + text)

    def test_setup_saves_paths_including_commas(self):
        settings = self.root / "profile" / "config.json"
        with mock.patch.dict(os.environ, {"BRAIN_CONFIG": str(settings)}), \
                mock.patch.object(setup_views, "_detect_all", return_value={"documents": None}):
            result = setup_views.save_source("documents", {"enabled": True, "fields":
                {"paths": str(self.docs), "extensions": "md, txt"}})
            self.assertTrue(result["check"]["ok"])
            self.assertEqual(config.read_raw()["sources"]["documents"]["paths"], [str(self.docs)])
            self.assertEqual(config.read_raw()["sources"]["documents"]["extensions"], [".md", ".txt"])


if __name__ == "__main__":
    unittest.main()
