"""Тестовая база без личных данных и сервер панели для сквозной проверки в браузере.

Запуск: app_fixture.py <папка> [setup]. Первой строкой печатает JSON с адресом входа и работает, пока не остановят.
С setup — первый запуск: настройка не пройдена, связка ключей, провайдер модели, Telegram, launchd
и синхронизация подменены, в сеть и в настоящую связку ключей проверка не ходит.
"""
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_views import card, make_cfg, record
from brain import base_views, config, db, facts, llm_settings, projects, secret_store, server, setup_views
from brain import document_picker
from brain.connectors.base import Record
from brain.connectors.github import GitHubConnector
from brain.connectors.telegram import TelegramConnector

out = Path(sys.argv[1])
out.mkdir(parents=True, exist_ok=True)
os.environ["BRAIN_CONFIG"] = str(out / "config.json")


def fake_first_run() -> None:
    """Подмены для сценария первого запуска; всё живёт в этом процессе, рядом с сервером."""
    (out / "claude" / "p").mkdir(parents=True, exist_ok=True)
    (out / "claude" / "p" / "a.jsonl").write_text("{}\n")
    note = out / "note, first.md"
    note.write_text("A local test document.", encoding="utf-8")
    document_picker.pick = lambda kind: str(note if kind == "file" else out)
    config.write_raw({"setup": {"done": False}, "db_path": str(out / "brain.db"), "inbox": str(out / "inbox"),
                      "sources": {"claude_code": {"roots": [str(out / "claude")]},
                                  "codex": {"roots": [str(out / "codex")]},
                                  "kimi": {"roots": [str(out / "kimi")]}}})
    keychain = {}
    secret_store.put = lambda service, account, secret, command=None: keychain.update(
        {(service, account): secret_store.check_secret(secret)})
    secret_store.exists = lambda service, account, command=None: (service, account) in keychain

    def get(service, account, command=None):
        if (service, account) not in keychain:
            raise RuntimeError("нет пароля в связке ключей")
        return keychain[(service, account)]

    secret_store.get = get

    def models(payload):  # провайдер «принимает» только ключ sk-test, и только из связки ключей
        settings = llm_settings.candidate(payload, llm_settings.read_raw())
        if llm_settings.api_key(settings) != "sk-test":
            raise RuntimeError("Провайдер вернул HTTP 401. Проверь API-ключ.")
        return {"models": ["gpt-6-luna"]}

    llm_settings.models = models
    GitHubConnector.detect = lambda self: None
    TelegramConnector.page = lambda self, channel, before: {"posts": [1], "title": "Мой канал"}
    autostart = {"on": False}
    setup_views.autostart.enabled = lambda: autostart["on"]
    setup_views.autostart.status = lambda: "автозапуск включён" if autostart["on"] else "автозапуск выключен"
    setup_views.autostart.enable = lambda root=None: autostart.update(on=True) or "синхронизация каждые 15 минут"
    setup_views.autostart.disable = lambda: autostart.update(on=False) or "автозапуск выключен"
    base_views.start_sync = lambda cfg: "Синхронизация запущена"
    setup_views.spawn_sync = lambda: None


if sys.argv[2:] == ["setup"]:
    fake_first_run()
    cfg = config.load()
else:
    (out / "config.json").write_text("{}")  # настройка пройдена: панель открывается сразу
    cfg = make_cfg(out)
projects.configure(cfg)
conn = db.connect(cfg["db_path"])
now = datetime.now(timezone.utc).replace(microsecond=0)


def iso(delta_days: int) -> str:
    return (now - timedelta(days=delta_days)).strftime("%Y-%m-%dT%H:%M:%SZ")


a = record(conn, "a", iso(1), title="Субтитры для рилса", project="~/dev/club-landing")
card(conn, a, "[decision] Субтитры вшиваем через ffmpeg\n[todo] Проверить шрифт на телефоне",
     "Собрали рилс с субтитрами", "рилс, субтитры")
b = record(conn, "b", iso(2), title="Шрифты лендинга", project="~/dev/club-landing")
card(conn, b, "[fact] Шрифт Golos", "Выбрали шрифт", "шрифт, рилс")
db.upsert(conn, Record("gmail", "c", "Письмо про аренду", "текст письма", iso(3)))   # запись без темы — серый центр графа
club = facts.get_or_create_topic(conn, "Клуб", "project")
facts.add_alias(conn, club["id"], "club-landing")  # папка привязывается к теме по имени
facts.add_fact(conn, club["id"], "task", "Выложить пост", iso(8), "model",
               due=(now - timedelta(days=3)).date().isoformat(), record_id=a)
facts.add_fact(conn, club["id"], "task", "Проверить шрифт", iso(2), "model")
facts.add_fact(conn, club["id"], "priority", "Запуск модуля", iso(1), "model")
facts.add_fact(conn, club["id"], "decision", "Пишем без ё", iso(1), "model")
conn.commit()
conn.close()

httpd, app = server.make_server(cfg, port=0)
print(json.dumps({"url": server.open_url(app.port, app.token)}), flush=True)
httpd.serve_forever()
