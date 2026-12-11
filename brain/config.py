"""Настройки: значения по умолчанию плюс config.json в корне проекта."""
from __future__ import annotations

import copy
import json
import os
import tempfile
from pathlib import Path
from typing import Dict

ROOT = Path(__file__).resolve().parent.parent

DEFAULTS = {
    "db_path": str(ROOT / "data" / "brain.db"),
    "inbox": str(ROOT / "inbox"),
    # Папки проектов, разговоры из которых в базу не берём (и удаляем, если уже есть).
    # Подпапки тоже исключаются: "~/Documents/dev/bot" убирает и "~/Documents/dev/bot/worker".
    "exclude_projects": [],
    # Слова и фразы, которые не считаются темами: своё имя, ник, название компании.
    "topic_stopwords": [],
    # Склейка проектов: {"modern-second-brain": "brain"} — записи репозитория считаются проектом brain.
    "project_aliases": {},
    # Что проектом не считать: шаблоны путей или имён, например ["~/bench-runs/*", "tmp-*"].
    "project_ignore": [],
    "llm": {
        # Любой OpenAI-совместимый API: OpenRouter, DeepSeek, Gemini, Ollama и т.д.
        "base_url": "",
        "api_key": "",
        "model": "",
        "json_mode": True,
        "timeout": 180,
        # Длинные разговоры режем: начало + конец, чтобы не платить за мегабайты.
        "max_input_chars": 60000,
        # Сколько записей пересказывать за один запуск sync.
        "batch_limit": 40,
        # Записи короче этого (пустой PR, видео без субтитров) модели не отправляем.
        "min_chars": 300,
    },
    "search": {
        # Через сколько дней вес свежести падает вдвое.
        "half_life_days": 120,
        # Доля итоговой оценки, которая зависит от свежести (0 — не учитывать дату).
        "recency_weight": 0.35,
    },
    "knowledge": {
        # Слой «Сейчас»: извлечение фактов при пересказе и сведение в sync. Выключен, пока качество
        # не проверено на копии базы: фоновая синхронизация работает из этой же папки.
        "enabled": False,
        # Чья это база (имя, как его пишут в записях): факты о нём идут в тему «я», а не в тему-человека.
        "owner": "",
        # Факты берутся из записей не старше стольких дней; более старое остаётся в архиве.
        "window_days": 90,
        # Сколько кандидатов сводить одним вызовом модели и сколько тем за один прогон.
        "batch_size": 20,
        "consolidate_limit": 20,
        # Задача, договорённость или приоритет без упоминаний дольше этого — «давно без движения».
        "stale_days": 30,
        # Сколько строк в блоках «Обзора».
        "overview_limits": {"self": 5, "priorities": 5, "projects": 10, "open": 15, "changes": 10},
    },
    "sources": {
        "claude_code": {"enabled": True, "roots": ["~/.claude/projects"], "idle_minutes": 30},
        "codex": {"enabled": True, "roots": ["~/.codex/sessions", "~/.codex/archived_sessions"], "idle_minutes": 0},
        "documents": {"enabled": False, "paths": [], "extensions": [".md", ".txt"], "idle_minutes": 0},
        "kimi": {
            "enabled": True,
            "roots": [
                "~/.kimi-code/sessions",
                "~/.kimi/sessions",
                "~/Library/Application Support/kimi-desktop/daimon-share/daimon/runtime/kimi-code/home/sessions",
            ],
            "idle_minutes": 30,
        },
        "chatgpt_export": {"enabled": True, "idle_minutes": 1},
        "github": {
            "enabled": True,
            "every_minutes": 60,
            # Первый прогон забирает столько дней назад, дальше — с курсора.
            "backfill_days": 730,
            # None — `gh auth token`; gh ищем и вне PATH, launchd его не передаёт.
            "token_command": None,
            "api_base": "https://api.github.com",
            # Шаблоны owner/name, допускается *: ["owner/tmp-*"].
            "exclude_repos": [],
        },
        "gmail": {
            # Включается, когда задан адрес и пароль приложения лежит в связке ключей (README, «Почта»).
            "enabled": False,
            "address": "",
            "every_minutes": 15,
            "backfill_days": 730,
            "summarize": True,
            "host": "imap.gmail.com",
            "keychain_service": "brain-mail",
            "password_command": None,  # для тестов; None — /usr/bin/security
        },
        "yandex_mail": {
            "enabled": False,
            "address": "",
            "every_minutes": 15,
            "backfill_days": 730,
            "summarize": True,
            "host": "imap.yandex.ru",
            "keychain_service": "brain-mail",
            "password_command": None,
        },
        "notion": {
            "enabled": False,
            "every_minutes": 15,
            "summarize": True,
            "api_base": "https://api.notion.com/v1",
            "keychain_service": "brain-notion",
            "keychain_account": "default",
            "max_pages_per_run": 100,
        },
        "youtube": {
            "enabled": False,
            # Свои каналы: "@handle", ссылка на канал или идентификатор UC…
            "channels": [],
            "every_minutes": 360,
            "summarize": True,
            "api_base": "https://www.googleapis.com/youtube/v3",
            "keychain_service": "brain-youtube",
            "keychain_account": "default",
            # Сколько веток комментариев брать под видео и сколько видео обновлять за прогон.
            "comments_per_video": 30,
            "max_videos_per_run": 100,
        },
        "telegram": {
            "enabled": False,
            # Свои публичные каналы: "имя", "@имя" или ссылка t.me/имя. Читается страница t.me/s/имя, вход не нужен.
            "channels": [],
            "every_minutes": 60,
            "summarize": True,
            "api_base": "https://t.me",
            # Сколько страниц (примерно по 17 постов) читать за прогон и пауза между запросами, секунды.
            "max_pages_per_run": 40,
            "request_pause": 1.0,
        },
    },
}


def _merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


def config_path() -> Path:
    return Path(os.environ.get("BRAIN_CONFIG", ROOT / "config.json"))


def read_raw() -> dict:
    """config.json как есть, без умолчаний: то, что человек или мастер записали сами."""
    path = config_path()
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("В config.json ожидается объект настроек.")
    return data


def write_raw(raw: dict) -> None:
    """Атомарно и с правами 0600: в файле ключ модели, оборванная запись не должна портить настройки."""
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=f".{path.name}.", suffix=".tmp", delete=False) as out:
            temporary = out.name
            if hasattr(os, "fchmod"):
                os.fchmod(out.fileno(), 0o600)
            json.dump(raw, out, ensure_ascii=False, indent=2)
            out.write("\n")
            out.flush()
            os.fsync(out.fileno())
        os.replace(temporary, path)
    finally:
        if temporary and os.path.exists(temporary):
            os.unlink(temporary)


def save_sources(changes: Dict[str, dict]) -> dict:
    """Влить настройки источников в config.json; остальные ключи и поля не трогаются."""
    raw = read_raw()
    sources = raw.setdefault("sources", {})
    for name, values in changes.items():
        sources.setdefault(name, {}).update(values)
    write_raw(raw)
    return raw


def load() -> dict:
    cfg = copy.deepcopy(DEFAULTS)
    path = config_path()
    if path.exists():
        cfg = _merge(cfg, json.loads(path.read_text(encoding="utf-8")))
    if os.environ.get("BRAIN_DB"):
        cfg["db_path"] = os.environ["BRAIN_DB"]
    if os.environ.get("BRAIN_LLM_API_KEY") and cfg["llm"].get("use_env_key", True):
        cfg["llm"]["api_key"] = os.environ["BRAIN_LLM_API_KEY"]
    from . import projects
    projects.configure(cfg)  # правила проектов общие для панели, терминала и MCP
    return cfg
