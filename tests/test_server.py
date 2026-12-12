"""Тесты сервера панели: /usr/bin/python3 -m unittest tests.test_server (из корня проекта)."""
from __future__ import annotations

import http.client
import io
import json
import os
import stat
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_views import make_cfg, seed  # noqa: E402
import pathlib as _pathlib, sys as _sys  # noqa: E401
_sys.path.insert(0, str(_pathlib.Path(__file__).resolve().parent))  # и для `-m unittest tests.test_X`
import _pin_security  # noqa: F401,E402 — BRAIN_SECURITY не указывает на настоящую связку ключей
from brain import base_views, cli, db, facts, projects, server, setup_views  # noqa: E402


class ServerCase(unittest.TestCase):
    dev = False

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.cfg = make_cfg(self.tmp)
        projects.configure(self.cfg)
        conn = db.connect(self.cfg["db_path"])
        self.ids, self.a, self.b = seed(conn)
        conn.close()
        self.dist = self.tmp / "dist"
        self.dist.mkdir()
        (self.dist / "index.html").write_text("<!doctype html><title>приложение</title>", encoding="utf-8")
        (self.dist / "app.js").write_text("console.log(1)", encoding="utf-8")
        self.httpd, self.app = server.make_server(self.cfg, port=0, token="secret", dist=self.dist, dev=self.dev)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)
        self.base = f"http://127.0.0.1:{self.app.port}"

    def call(self, path, method="GET", body=None, cookie=True, headers=None):
        """(код, тело как JSON или текст, заголовки)."""
        h = {"Cookie": "brain_token=secret"} if cookie else {}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            h.update({"Content-Type": "application/json", "Origin": self.base})
        h.update(headers or {})
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=h)
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                status, raw, got = r.status, r.read(), r.headers
        except urllib.error.HTTPError as e:
            status, raw, got = e.code, e.read(), e.headers
        text = raw.decode("utf-8")
        try:
            return status, json.loads(text), got
        except ValueError:
            return status, text, got


class AccessTests(ServerCase):
    def test_api_without_cookie_is_401_and_ping_is_open(self):
        status, body, _ = self.call("/api/home", cookie=False)
        self.assertEqual(status, 401)
        self.assertIn("error", body)
        self.assertEqual(self.call("/api/home", headers={"Cookie": "brain_token=wrong"})[0], 401)
        self.assertEqual(self.call("/api/ping", cookie=False)[:2], (200, {"ok": True, "app": "brain"}))

    def test_foreign_host_is_403(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.app.port, timeout=5)
        conn.request("GET", "/api/ping", headers={"Host": "evil.example"})
        self.assertEqual(conn.getresponse().status, 403)
        conn.close()

    def test_login_sets_cookie_and_redirects(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.app.port, timeout=5)
        conn.request("GET", "/?t=secret")
        r = conn.getresponse()
        cookie = r.getheader("Set-Cookie")
        self.assertEqual((r.status, r.getheader("Location")), (303, "/"))
        self.assertIn("brain_token=secret", cookie)
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        conn.close()
        self.assertEqual(self.call("/?t=wrong", cookie=False)[0], 401)

    def test_write_needs_own_origin_and_json(self):
        path = f"/api/facts/{self.ids['open']}/status"
        self.assertEqual(self.call(path, "POST", {"status": "done"}, headers={"Origin": "http://evil.example"})[0], 403)
        self.assertEqual(self.call(path, "POST", {"status": "done"}, headers={"Content-Type": "text/plain"})[0], 415)
        self.assertEqual(self.call(path, "POST", {"status": "done"}, cookie=False)[0], 401)
        conn = db.connect(self.cfg["db_path"])
        self.assertEqual(facts.get_fact(conn, self.ids["open"])["status"], "active")
        conn.close()

    def test_no_cors_headers(self):
        _, _, headers = self.call("/api/home")
        self.assertIsNone(headers.get("Access-Control-Allow-Origin"))


class ApiTests(ServerCase):
    def test_status_poll_warms_topics_in_background(self):
        self.assertIsNone(self.app.similar.current())
        self.assertEqual(self.call("/api/status")[0], 200)
        for _ in range(50):
            if self.app.similar.current() is not None:
                break
            time.sleep(0.1)
        self.assertIsNotNone(self.app.similar.current())

    def test_home_shape(self):
        status, body, headers = self.call("/api/home")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Type"), "application/json; charset=utf-8")
        self.assertEqual(set(body), {"generated_at", "counts", "attention", "changes", "work", "weekly", "sources",
                                     "week_topics", "fact_types", "topics", "sync"})
        self.assertEqual([f["text"] for f in body["attention"]["overdue"]], ["Выложить пост"])

    def test_status_and_search(self):
        self.assertEqual(self.call("/api/status")[1]["state"], "none")
        status, body, _ = self.call("/api/search?q=%D1%81%D1%83%D0%B1%D1%82%D0%B8%D1%82%D1%80%D1%8B&type=todo")
        self.assertEqual((status, body["total"], body["items"][0]["atom"]["type"]), (200, 1, "todo"))
        self.assertEqual(self.call("/api/search?q=x&type=nonsense")[0], 400)
        self.assertEqual(self.call("/api/search?q=x&days=abc")[0], 400)

    def test_record_and_missing(self):
        status, body, _ = self.call(f"/api/records/{self.a}")
        self.assertEqual((status, body["title"]), (200, "Субтитры для рилса"))
        self.assertEqual(self.call("/api/records/999")[0], 404)
        self.assertEqual(self.call("/api/nothing")[0], 404)
        self.assertEqual(self.call(f"/api/records/{self.a}/body")[1], {"body": "текст записи"})
        self.assertEqual(self.call("/api/records/999/body")[0], 404)
        self.assertEqual(self.call(f"/api/records/{self.a}/body", cookie=False)[0], 401)

    def test_done_and_back(self):
        path = f"/api/facts/{self.ids['open']}/status"
        status, body, _ = self.call(path, "POST", {"status": "done"})
        self.assertEqual((status, body["ok"]), (200, True))
        self.assertEqual([f["id"] for f in self.call("/api/home")[1]["attention"]["open"]], [])
        self.assertEqual(self.call(path, "POST", {"status": "active"})[0], 200)
        conn = db.connect(self.cfg["db_path"])
        self.assertEqual(facts.get_fact(conn, self.ids["open"])["status"], "active")
        conn.close()
        self.assertEqual(self.call(path, "POST", {"status": "nope"})[0], 400)
        self.assertEqual(self.call("/api/facts/999/status", "POST", {"status": "done"})[0], 400)


class TopicApiTests(ServerCase):
    def path(self, name, tail=""):
        return "/api/topics/" + urllib.parse.quote(name, safe="") + tail

    def test_list_and_page(self):
        status, body, _ = self.call("/api/topics")
        self.assertEqual((status, [t["name"] for t in body["topics"]]), (200, ["Клуб"]))
        self.assertEqual(self.call("/api/topics", cookie=False)[0], 401)
        status, body, _ = self.call(self.path("клуб"))
        self.assertEqual((status, body["name"]), (200, "Клуб"))
        self.assertEqual(self.call(self.path("Нет такой"))[0], 404)

    def test_name_with_slash(self):
        conn = db.connect(self.cfg["db_path"])
        facts.add_fact(conn, facts.get_or_create_topic(conn, "Коворк/Код", "project")["id"], "state", "Есть",
                       "2026-11-20T10:00:00Z", "model")
        conn.commit()
        conn.close()
        self.assertEqual(self.call(self.path("Коворк/Код"))[1]["name"], "Коворк/Код")

    def test_rename_and_back_and_errors(self):
        status, body, _ = self.call(self.path("Клуб", "/rename"), "POST", {"name": "Клуб 2"})
        self.assertEqual((status, body["ok"], body["name"]), (200, True, "Клуб 2"))
        self.assertEqual(self.call(self.path("Клуб 2", "/rename"), "POST", {"name": "Клуб"})[1]["name"], "Клуб")
        status, body, _ = self.call(self.path("Клуб", "/rename"), "POST", {"name": ""})
        self.assertEqual(status, 400)
        self.assertIn("имя", body["error"])
        self.assertEqual(self.call(self.path("Клуб", "/kind"), "POST", {"kind": "self"})[0], 400)
        self.assertEqual(self.call(self.path("Клуб", "/merge"), "POST", {"into": "Клуб"},
                                   headers={"Origin": "http://evil.example"})[0], 403)

    def test_move_fact_to_missing_topic_is_400(self):
        status, body, _ = self.call(f"/api/facts/{self.ids['open']}/move", "POST", {"topic": "Новая"})
        self.assertEqual(status, 400)
        self.assertIn("не найдена", body["error"])

    def test_folders_list_link_and_reset(self):
        self.assertEqual([f["key"] for f in self.call("/api/folders")[1]["items"]], ["club-landing"])
        status, body, _ = self.call("/api/folders/club-landing", "POST", {"topic": "Клуб"})
        self.assertEqual((status, body["name"]), (200, "Клуб"))
        self.assertEqual(self.call("/api/folders")[1]["items"], [])
        self.call("/api/folders/club-landing", "POST", {"reset": True})
        self.assertEqual([f["key"] for f in self.call("/api/folders")[1]["items"]], ["club-landing"])
        self.assertEqual(self.call("/api/folders/nope", "POST", {"reset": True})[0], 400)


class BaseApiTests(ServerCase):
    def test_feed_filters_and_errors(self):
        status, body, _ = self.call("/api/feed")
        self.assertEqual((status, body["total"], len(body["items"])), (200, 2, 2))
        self.assertEqual(self.call("/api/feed", cookie=False)[0], 401)
        self.assertEqual(self.call("/api/feed?type=todo")[1]["total"], 1)
        q = urllib.parse.quote("субтитры")
        self.assertEqual([i["title"] for i in self.call(f"/api/feed?q={q}")[1]["items"]], ["Субтитры для рилса"])
        self.assertEqual(self.call("/api/feed?type=nope")[0], 400)
        self.assertEqual(self.call("/api/feed?topic=" + urllib.parse.quote("Нет такой"))[0], 400)

    def test_types_markdown_sources(self):
        self.assertEqual(self.call("/api/feed/types")[1]["decision"], 1)
        md = self.call("/api/feed/markdown?type=decision")[1]
        self.assertIn("Субтитры вшиваем через ffmpeg", md["markdown"])
        sources = self.call("/api/sources")[1]
        self.assertEqual(next(s for s in sources["items"] if s["source"] == "codex")["records"], 2)

    def test_sync_runs_kickstart_and_reports_conflicts(self):
        with mock.patch("brain.base_views.start_sync", return_value="Синхронизация запущена") as start:
            status, body, _ = self.call("/api/sync", "POST", {})
        self.assertEqual((status, body["message"]), (200, "Синхронизация запущена"))
        start.assert_called_once()
        with mock.patch("brain.base_views.start_sync", side_effect=base_views.SyncError("Синхронизация уже идёт")):
            status, body, _ = self.call("/api/sync", "POST", {})
        self.assertEqual((status, body["error"]), (409, "Синхронизация уже идёт"))
        self.assertEqual(self.call("/api/sync", "POST", {}, headers={"Origin": "http://evil.example"})[0], 403)


class SetupApiTests(ServerCase):
    def setUp(self):
        super().setUp()
        # После сохранения шага сервер перечитывает config.json: здесь — временный, с той же базой.
        env = mock.patch.dict(os.environ, {"BRAIN_CONFIG": str(self.tmp / "config.json"),
                                           "BRAIN_DB": self.cfg["db_path"]})
        env.start()
        self.addCleanup(env.stop)

    def test_needs_cookie_and_own_origin(self):
        self.assertEqual(self.call("/api/setup", cookie=False)[0], 401)
        for path in ("/api/setup/model", "/api/setup/sources/telegram", "/api/setup/sources/telegram/check",
                     "/api/setup/autostart", "/api/setup/knowledge", "/api/setup/finish"):
            with self.subTest(path=path):
                self.assertEqual(self.call(path, "POST", {}, cookie=False)[0], 401)
                self.assertEqual(self.call(path, "POST", {}, headers={"Origin": "http://evil.example"})[0], 403)

    def test_routes(self):
        with mock.patch.object(setup_views, "state", return_value={"needed": True}):
            self.assertEqual(self.call("/api/setup")[1], {"needed": True})
        with mock.patch.object(setup_views, "save_source", return_value={"check": None}) as save:
            self.assertEqual(self.call("/api/setup/sources/telegram", "POST", {"enabled": False})[0], 200)
        save.assert_called_once_with("telegram", {"enabled": False})
        with mock.patch.object(setup_views, "check_source", return_value={"ok": True, "text": "ok"}) as check:
            self.assertEqual(self.call("/api/setup/sources/telegram/check", "POST", {})[1]["text"], "ok")
        check.assert_called_once_with("telegram")
        with mock.patch.object(setup_views, "save_knowledge", return_value={"enabled": True, "owner": "Я"}):
            self.assertEqual(self.call("/api/setup/knowledge", "POST", {"enabled": True})[1]["owner"], "Я")
        self.assertEqual(self.call("/api/setup/nope", "POST", {})[0], 404)

    def test_errors(self):
        status, body, _ = self.call("/api/setup/sources/nope", "POST", {"enabled": True})
        self.assertEqual((status, body["error"]), (400, "Нет источника «nope»"))
        with mock.patch.object(setup_views.autostart, "enable", side_effect=RuntimeError("Bootstrap failed: 5")):
            status, body, _ = self.call("/api/setup/autostart", "POST", {"on": True})
        self.assertEqual((status, body["error"]), (409, "Bootstrap failed: 5"))

    def test_saved_step_reloads_settings(self):
        self.call("/api/setup/knowledge", "POST", {"enabled": False, "owner": "Иван"})
        self.assertEqual(self.app.cfg["knowledge"]["owner"], "Иван")
        self.assertEqual(self.app.cfg["db_path"], self.cfg["db_path"])

    def test_status_says_whether_setup_is_needed(self):
        self.assertTrue(self.call("/api/status")[1]["setup_needed"])
        (self.tmp / "config.json").write_text("{}")
        self.assertFalse(self.call("/api/status")[1]["setup_needed"])


class GraphApiTests(ServerCase):
    def test_graph(self):
        self.assertEqual(self.call("/api/graph", cookie=False)[0], 401)
        status, body, _ = self.call("/api/graph")
        self.assertEqual((status, sorted(body)), (200, ["hub_links", "hubs", "pairs", "records", "sources"]))
        self.assertEqual([h["key"] for h in body["hubs"]], ["t:Клуб", "s:codex"])
        self.assertEqual(len(body["records"]), 2)


class StaticTests(ServerCase):
    def test_shipped_favicon(self):
        self.app.dist = server.DIST
        self.assertIn('href="/favicon.ico"', self.call("/", cookie=False)[1])
        with urllib.request.urlopen(self.base + "/favicon.ico", timeout=5) as response:
            data = response.read()
            self.assertTrue(response.headers.get_content_type().startswith("image/"))
        self.assertTrue(data.startswith(b"\x00\x00\x01\x00"))
        self.assertEqual(data, (server.DIST.parent / "public" / "favicon.ico").read_bytes())

    def test_static_files_and_app_fallback(self):
        status, body, headers = self.call("/", cookie=False)
        self.assertEqual(status, 200)
        self.assertIn("приложение", body)
        self.assertEqual(headers.get("Content-Type"), "text/html; charset=utf-8")
        self.assertEqual(self.call("/app.js", cookie=False)[1], "console.log(1)")
        self.assertIn("приложение", self.call("/some/page", cookie=False)[1])
        self.assertIn("приложение", self.call("/../../etc/passwd", cookie=False)[1])

    def test_legacy_panel_needs_login_and_is_built(self):
        self.assertEqual(self.call("/legacy/", cookie=False)[0], 401)
        status, body, _ = self.call("/legacy/")
        self.assertEqual(status, 200)
        self.assertIn("<title>Второй мозг</title>", body)


class DevTests(ServerCase):
    dev = True

    def test_dev_lets_vite_in_without_cookie(self):
        self.assertEqual(self.call("/api/home", cookie=False)[0], 200)
        conn = http.client.HTTPConnection("127.0.0.1", self.app.port, timeout=5)
        conn.request("GET", "/api/home", headers={"Host": "localhost:5173"})
        self.assertEqual(conn.getresponse().status, 200)
        conn.close()
        path = f"/api/facts/{self.ids['open']}/status"
        self.assertEqual(self.call(path, "POST", {"status": "done"}, headers={"Origin": "http://localhost:5173"})[0], 200)


class StateTests(ServerCase):
    def test_state_file_points_to_live_server_and_is_private(self):
        path = server.write_state(self.cfg, self.app.port, self.app.token)
        self.assertEqual(path, self.tmp / "server.json")
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(server.read_state(self.cfg), {"pid": os.getpid(), "port": self.app.port, "token": "secret"})

    def test_dead_or_missing_state_is_none(self):
        self.assertIsNone(server.read_state(self.cfg))
        server.state_path(self.cfg).write_text(json.dumps({"pid": os.getpid(), "port": 1, "token": "x"}))
        self.assertIsNone(server.read_state(self.cfg))   # процесс жив, но порт не отвечает
        server.state_path(self.cfg).write_text("не json")
        self.assertIsNone(server.read_state(self.cfg))

    def test_serve_reuses_running_server_and_only_opens_browser(self):
        server.write_state(self.cfg, self.app.port, self.app.token)
        with mock.patch("brain.server.subprocess.run") as run, redirect_stdout(io.StringIO()):
            code = server.serve(self.cfg, open_browser=True)
        self.assertEqual(code, 0)
        run.assert_called_once_with(["/usr/bin/open", f"http://127.0.0.1:{self.app.port}/?t=secret"], check=False)

    def test_serve_without_built_app_explains_how_to_build(self):
        err = io.StringIO()
        with redirect_stderr(err):
            code = server.serve(self.cfg, dist=self.tmp / "nothing")
        self.assertEqual(code, 1)
        self.assertIn("npm run build", err.getvalue())


class CliTests(unittest.TestCase):
    def test_serve_command_passes_options(self):
        with mock.patch("brain.server.serve", return_value=0) as serve, \
                mock.patch("brain.cli.config.load", return_value={"db_path": "x"}):
            self.assertEqual(cli.main(["serve", "--open", "--port", "9000", "--dev"]), 0)
        serve.assert_called_once_with({"db_path": "x"}, port=9000, open_browser=True, dev=True)


if __name__ == "__main__":
    unittest.main()
