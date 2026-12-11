"""Локальный сервер панели: JSON API и собранный интерфейс из brain/app/dist.

Слушает только 127.0.0.1. Видит всю базу и умеет писать, поэтому пускает по токену запуска (кука),
проверяет Host и Origin и не отдаёт заголовков CORS.
Спека: docs/superpowers/specs/2026-12-01-dashboard-app-design.md.
"""
from __future__ import annotations

import json
import mimetypes
import os
import re
import secrets
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.request
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional, Tuple
from urllib.parse import parse_qs, unquote, urlsplit

from . import base_views, config, dashboard, db, folders, graph_views, setup_views, topic_views, views

DIST = Path(__file__).resolve().parent / "app" / "dist"
DEFAULT_PORT = 8787
PORT_TRIES = 20
COOKIE = "brain_token"
DEV_HOSTS = ("localhost:5173", "127.0.0.1:5173")   # Vite при разработке интерфейса
LEGACY_MAX_AGE = 15 * 60                            # старую панель пересобираем не чаще
WRITE_WAIT_MS = 5000
MAX_BODY = 64 * 1024


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


class App:
    """Состояние одного запуска сервера: настройки, токен, порт, кеш похожих записей."""

    def __init__(self, cfg: dict, token: Optional[str] = None, dist: Path = DIST, dev: bool = False):
        self.cfg = cfg
        self.token = token or secrets.token_urlsafe(24)
        self.dist = Path(dist)
        self.dev = dev
        self.port = 0
        self.similar = views.Similar()
        self.legacy_lock = threading.Lock()

    def connect(self) -> sqlite3.Connection:
        """Соединение на запрос. Запись ждёт занятую базу недолго: дальше сервер ответит 503."""
        conn = db.connect(self.cfg["db_path"])
        conn.execute(f"PRAGMA busy_timeout = {WRITE_WAIT_MS}")
        return conn

    def hosts(self) -> Tuple[str, ...]:
        own = (f"127.0.0.1:{self.port}", f"localhost:{self.port}")
        return own + DEV_HOSTS if self.dev else own

    def legacy(self) -> Path:
        """Старая панель (brain dashboard): собираем при первом обращении и когда снимок устарел."""
        out = Path(self.cfg["db_path"]).expanduser().parent / "dashboard.html"
        with self.legacy_lock:
            if not out.exists() or time.time() - out.stat().st_mtime > LEGACY_MAX_AGE:
                conn = self.connect()
                try:
                    out = dashboard.build(conn, self.cfg)
                finally:
                    conn.close()
        return out


def _int(value: str, name: str) -> Optional[int]:
    if value == "":
        return None
    try:
        return int(value)
    except ValueError:
        raise ApiError(400, f"{name}: нужно целое число")


class Handler(BaseHTTPRequestHandler):
    server_version = "brain"
    app: App  # задаётся в make_server

    def log_message(self, fmt, *args) -> None:  # в терминале и логе значка тишина
        pass

    def do_GET(self) -> None:
        self.route("GET")

    def do_POST(self) -> None:
        self.route("POST")

    def route(self, method: str) -> None:
        try:
            if (self.headers.get("Host") or "").lower() not in self.app.hosts():
                raise ApiError(403, "Чужой адрес")
            url = urlsplit(self.path)
            query = parse_qs(url.query)
            if url.path == "/api/ping":
                self.send_json(200, {"ok": True, "app": "brain"})
            elif url.path.startswith("/api/"):
                self.check_token()
                if method == "POST":
                    self.check_write()
                self.send_json(200, self.api(method, url.path, query))
            elif method != "GET":
                raise ApiError(405, "Метод не поддерживается")
            elif url.path == "/" and "t" in query:
                self.login(query["t"][0])
            elif url.path == "/legacy" or url.path.startswith("/legacy/"):
                self.check_token()
                self.send_file(self.app.legacy(), "text/html; charset=utf-8")
            else:
                self.static(url.path)
        except ApiError as exc:
            self.send_json(exc.status, {"error": exc.message})
        except ValueError as exc:  # неверные параметры: тип знания, статус, номер факта
            self.send_json(400, {"error": str(exc)})
        except sqlite3.OperationalError as exc:
            busy = "locked" in str(exc) or "busy" in str(exc)
            self.send_json(503 if busy else 500, {"error": "База занята, попробуй ещё раз" if busy else str(exc)})
        except Exception as exc:  # noqa: BLE001 — один запрос не должен ронять сервер
            self.send_json(500, {"error": f"Внутренняя ошибка: {exc}"})

    # ---- доступ
    def check_token(self) -> None:
        if self.app.dev:
            return
        try:
            cookie = SimpleCookie(self.headers.get("Cookie") or "")
        except CookieError:
            cookie = SimpleCookie()
        got = cookie[COOKIE].value if COOKIE in cookie else ""
        if not secrets.compare_digest(got.encode("utf-8"), self.app.token.encode("utf-8")):
            raise ApiError(401, "Нужен вход: открой базу из значка в меню или командой brain serve --open")

    def check_write(self) -> None:
        if (self.headers.get("Origin") or "") not in tuple("http://" + h for h in self.app.hosts()):
            raise ApiError(403, "Запись только со страницы панели")
        if (self.headers.get("Content-Type") or "").split(";")[0].strip().lower() != "application/json":
            raise ApiError(415, "Нужен Content-Type: application/json")

    def login(self, token: str) -> None:
        if not secrets.compare_digest(token.encode("utf-8"), self.app.token.encode("utf-8")):
            raise ApiError(401, "Ссылка устарела: открой базу заново")
        self.send_response(303)
        self.send_header("Location", "/")
        self.send_header("Set-Cookie", f"{COOKIE}={self.app.token}; Path=/; HttpOnly; SameSite=Strict")
        self.send_header("Content-Length", "0")
        self.end_headers()

    # ---- API
    def api(self, method: str, path: str, query: dict) -> dict:
        def q(name: str) -> str:
            return (query.get(name) or [""])[0]

        if path == "/api/setup" or path.startswith("/api/setup/"):
            return self.api_setup(method, path)
        conn = self.app.connect()
        try:
            if method == "GET" and path == "/api/home":
                return views.home(conn, self.app.cfg, similar=self.app.similar)
            if method == "GET" and path == "/api/status":
                # Интерфейс спрашивает раз в 30 секунд: заодно пересчитываем темы, если прошла синхронизация.
                self.app.similar.warm(self.app.connect, self.app.cfg)
                return dict(views.sync_state(conn, self.app.cfg), setup_needed=setup_views.needed())
            if method == "GET" and path == "/api/search":
                return views.search(conn, self.app.cfg, q("q"), atom_type=q("type") or None,
                                    days=_int(q("days"), "days"), source=q("source") or None,
                                    limit=_int(q("limit"), "limit") or 8, offset=_int(q("offset"), "offset") or 0)
            m = re.fullmatch(r"/api/records/(\d+)", path)
            if method == "GET" and m:
                rec = views.record(conn, self.app.cfg, int(m.group(1)), self.app.similar)
                if rec is None:
                    raise ApiError(404, "Такой записи нет")
                return rec
            m = re.fullmatch(r"/api/records/(\d+)/body", path)
            if method == "GET" and m:
                body = views.record_body(conn, int(m.group(1)))
                if body is None:
                    raise ApiError(404, "Такой записи нет")
                return body
            m = re.fullmatch(r"/api/facts/(\d+)/status", path)
            if method == "POST" and m:
                return {"ok": True, "message": views.set_status(conn, int(m.group(1)), self.read_json().get("status"))}
            if method == "GET" and path == "/api/graph":
                return graph_views.graph(conn, self.app.cfg, self.app.similar)
            if path.startswith(("/api/feed", "/api/sources", "/api/sync")):
                return self.api_base(conn, method, path, query)
            return self.api_topics(conn, method, path)
        finally:
            conn.close()

    # Экран «Настройка». Источник в адресе — ключ из connectors.ALL.
    def api_setup(self, method: str, path: str) -> dict:
        if method == "GET" and path == "/api/setup":
            return setup_views.state()
        if method == "POST" and path == "/api/setup/documents/pick":
            from .document_picker import pick
            try:
                return {"path": pick(self.read_json().get("kind"))}
            except RuntimeError as exc:
                raise ApiError(409, str(exc))
        m = re.fullmatch(r"/api/setup/sources/([a-z_]+)(/check)?", path)
        if method != "POST" or not (m or path in ("/api/setup/model", "/api/setup/autostart",
                                                  "/api/setup/knowledge", "/api/setup/finish")):
            raise ApiError(404, "Нет такого адреса")
        try:
            if m and m.group(2):
                result = setup_views.check_source(m.group(1))
            elif m:
                result = setup_views.save_source(m.group(1), self.read_json())
            else:
                step = {"/api/setup/model": setup_views.save_model, "/api/setup/autostart": setup_views.set_autostart,
                        "/api/setup/knowledge": setup_views.save_knowledge, "/api/setup/finish": setup_views.finish}
                result = step[path](self.read_json())
        except RuntimeError as exc:  # launchd или связка ключей отказали: причину показать в карточке шага
            raise ApiError(409, str(exc))
        self.app.cfg = config.load()  # источники, модель и слой знаний поменялись — без перезапуска сервера
        return result

    # Раздел «Проекты»: темы, их правка и привязка папок. Имя темы и ключ папки в адресе — encodeURIComponent.
    TOPIC_EDITS = {"rename": (topic_views.rename_topic, "name"), "parent": (topic_views.set_parent, "parent"),
                   "kind": (topic_views.set_kind, "kind"), "merge": (topic_views.merge, "into")}

    def api_topics(self, conn: sqlite3.Connection, method: str, path: str) -> dict:
        if method == "GET" and path == "/api/topics":
            return topic_views.topic_list(conn, self.app.cfg)
        m = re.fullmatch(r"/api/topics/([^/]+)", path)
        if method == "GET" and m:
            page = topic_views.topic_page(conn, self.app.cfg, unquote(m.group(1)))
            if page is None:
                raise ApiError(404, "Такой темы нет")
            return page
        m = re.fullmatch(r"/api/topics/([^/]+)/(rename|parent|kind|merge)", path)
        if method == "POST" and m:
            func, field = self.TOPIC_EDITS[m.group(2)]
            return dict(func(conn, unquote(m.group(1)), self.read_json().get(field)), ok=True)
        m = re.fullmatch(r"/api/facts/(\d+)/move", path)
        if method == "POST" and m:
            return dict(topic_views.move_fact(conn, int(m.group(1)), self.read_json().get("topic")), ok=True)
        if method == "GET" and path == "/api/folders":
            return {"items": folders.unlinked(conn)}
        m = re.fullmatch(r"/api/folders/([^/]+)", path)
        if method == "POST" and m:
            return dict(topic_views.folder(conn, unquote(m.group(1)), self.read_json()), ok=True)
        raise ApiError(404, "Нет такого адреса")

    # Раздел «База»: лента записей, источники, запуск синхронизации.
    def api_base(self, conn: sqlite3.Connection, method: str, path: str, query: dict) -> dict:
        def q(name: str) -> str:
            return (query.get(name) or [""])[0]

        filters = {"q": q("q"), "topic": q("topic"), "days": _int(q("days"), "days"), "atom_type": q("type"),
                   "source": q("source"), "status": q("status")}
        if method == "GET" and path == "/api/feed":
            return base_views.feed(conn, self.app.cfg, offset=_int(q("offset"), "offset") or 0,
                                   limit=_int(q("limit"), "limit") or base_views.PAGE, **filters)
        if method == "GET" and path == "/api/feed/types":
            return base_views.type_counts(conn)
        if method == "GET" and path == "/api/feed/markdown":
            return base_views.markdown(conn, self.app.cfg, **filters)
        if method == "GET" and path == "/api/sources":
            return base_views.sources(conn, self.app.cfg)
        if method == "POST" and path == "/api/sync":
            try:
                return {"ok": True, "message": base_views.start_sync(self.app.cfg)}
            except base_views.SyncError as exc:
                raise ApiError(409, str(exc))
        raise ApiError(404, "Нет такого адреса")

    def read_json(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_BODY:
            raise ApiError(400, "Пустой или слишком большой запрос")
        try:
            data = json.loads(self.rfile.read(length).decode("utf-8"))
        except ValueError:
            raise ApiError(400, "Тело запроса — не JSON")
        if not isinstance(data, dict):
            raise ApiError(400, "Тело запроса — не объект")
        return data

    # ---- ответы
    def send_json(self, status: int, data: dict) -> None:
        self.send_bytes(status, json.dumps(data, ensure_ascii=False).encode("utf-8"),
                        "application/json; charset=utf-8", "no-store")

    def send_file(self, file: Path, ctype: str) -> None:
        self.send_bytes(200, file.read_bytes(), ctype, "no-cache")

    def send_bytes(self, status: int, body: bytes, ctype: str, cache: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def static(self, path: str) -> None:
        """Файл из dist; любой другой путь — само приложение (index.html)."""
        root = self.app.dist.resolve()
        file = (root / path.lstrip("/")).resolve()
        if root not in file.parents or not file.is_file():
            file = root / "index.html"
        ctype = mimetypes.guess_type(file.name)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json", "image/svg+xml"):
            ctype += "; charset=utf-8"
        self.send_file(file, ctype)


def make_server(cfg: dict, port: int = DEFAULT_PORT, token: Optional[str] = None, dist: Path = DIST,
                dev: bool = False) -> Tuple[ThreadingHTTPServer, App]:
    """Сервер на 127.0.0.1. port=0 — любой свободный; иначе этот порт или один из следующих PORT_TRIES."""
    app = App(cfg, token, dist, dev)
    handler = type("BrainHandler", (Handler,), {"app": app})
    last: Optional[OSError] = None
    httpd = None
    for candidate in ([0] if port == 0 else range(port, port + PORT_TRIES)):
        try:
            httpd = ThreadingHTTPServer(("127.0.0.1", candidate), handler)
            break
        except OSError as exc:
            last = exc
    if httpd is None:
        raise last or OSError("нет свободного порта")
    httpd.daemon_threads = True
    app.port = httpd.server_address[1]
    return httpd, app


def open_url(port: int, token: str) -> str:
    return f"http://127.0.0.1:{port}/?t={token}"


def state_path(cfg: dict) -> Path:
    return Path(cfg["db_path"]).expanduser().parent / "server.json"


def write_state(cfg: dict, port: int, token: str) -> Path:
    """Где живёт сервер — для повторного brain serve --open. В файле токен, поэтому права 600."""
    path = state_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps({"pid": os.getpid(), "port": port, "token": token}), encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return path


def read_state(cfg: dict) -> Optional[dict]:
    """Живой сервер по server.json: процесс существует и на его порту отвечает наш /api/ping."""
    try:
        st = json.loads(state_path(cfg).read_text(encoding="utf-8"))
        pid, port, token = int(st["pid"]), int(st["port"]), str(st["token"])
        if not dashboard._alive(pid):
            return None
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/ping", timeout=1) as r:
            if json.loads(r.read().decode("utf-8")).get("app") != "brain":
                return None
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return {"pid": pid, "port": port, "token": token}


def _open_browser(url: str) -> None:
    if os.name == "nt":
        import webbrowser
        webbrowser.open(url)
    else:
        subprocess.run(["/usr/bin/open", url], check=False)


def serve(cfg: dict, port: int = DEFAULT_PORT, open_browser: bool = False, dev: bool = False,
          dist: Path = DIST) -> int:
    """brain serve: поднять сервер и работать до Ctrl+C. Если сервер уже есть — только открыть браузер."""
    running = read_state(cfg)
    if running:
        print(f"Сервер уже работает: http://127.0.0.1:{running['port']}/")
        if open_browser:
            _open_browser(open_url(running["port"], running["token"]))
        return 0
    if not (Path(dist) / "index.html").is_file():
        print("Нет собранного интерфейса (brain/app/dist). Собери: cd brain/app && npm ci && npm run build",
              file=sys.stderr)
        return 1
    httpd, app = make_server(cfg, port, dist=dist, dev=dev)
    # Темы по всей базе — до открытия браузера: первый экран сразу с темами недели, карточка без ожидания.
    conn = app.connect()
    try:
        app.similar.refresh(conn, cfg)
    finally:
        conn.close()
    path = write_state(cfg, app.port, app.token)
    url = open_url(app.port, app.token)
    print(f"Панель: {url}\nОстановить: Ctrl+C", flush=True)
    if open_browser:
        _open_browser(url)

    def stop(*_args) -> None:  # значок меню завершает сервер сигналом TERM
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        try:
            path.unlink()
        except OSError:
            pass
    return 0
