"""Раздел «База» панели-приложения: лента записей со знаниями, источники и запуск синхронизации.

Лента — записи по свежести с фильтрами по слову, теме, периоду, типу знания, источнику и статусу пересказа.
Спека: docs/superpowers/specs/2026-12-02-dashboard-base-design.md.
"""
from __future__ import annotations

import os
import re
import sqlite3
import subprocess
from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, List, Optional, Tuple

from . import autostart, connectors, context, dashboard, health, projects, render, summarize, topic_views
from . import status as status_mod
from .views import ATOM_TYPES

PAGE, PAGE_MAX, MD_LIMIT = 40, 100, 200
STATUSES = ("card", "wait", "err")
WORD = re.compile(r"\w+", re.U)
CARD = "r.summarized_hash IS NOT NULL AND r.summarized_hash = r.content_hash"


class SyncError(Exception):
    """Синхронизацию нельзя запустить: уже идёт или фоновая синхронизация выключена."""


def _words(q: str) -> List[str]:
    """Слова запроса не короче трёх букв: короче полнотекстовый индекс (trigram) не ищет."""
    return [w for w in WORD.findall((q or "").lower().replace("ё", "е")) if len(w) >= 3]


def _stem(word: str) -> str:
    """Та же грубая основа, что у search.query_terms: «субтитры» найдёт и «субтитров»."""
    if word.isalpha() and len(word) >= 4:
        return word[:-2] if len(word) >= 6 else word[:-1]
    return word


def _match(words: List[str]) -> str:
    """Все слова должны быть в записи; каждое — само слово или его основа."""
    return " AND ".join("(" + " OR ".join(f'"{v}"' for v in dict.fromkeys((w, _stem(w)))) + ")" for w in words)


def _atoms(raw: Optional[str]) -> List[Dict[str, str]]:
    return [{"type": t, "text": x} for t, x in context.atoms_of(raw) if t]


def _select(conn: sqlite3.Connection, q: str, topic: str, days: Optional[int], atom_type: str, source: str,
            status: str, now: Optional[datetime]) -> List[Tuple[sqlite3.Row, List[dict]]]:
    """Все записи под фильтрами, свежие сверху, и знания, которые у каждой показать."""
    if atom_type and atom_type not in ATOM_TYPES:
        raise ValueError("type: одно из " + ", ".join(ATOM_TYPES))
    if status and status not in STATUSES:
        raise ValueError("status: одно из " + ", ".join(STATUSES))
    if days is not None and days < 1:
        raise ValueError("days: от 1")
    where, params = ["1"], []
    words = _words(q)
    if words:
        where.append("r.id IN (SELECT rowid FROM records_fts WHERE records_fts MATCH ?)")
        params.append(_match(words))
    if topic:
        ids = topic_views.record_ids(conn, topic)
        if ids is None:
            raise ValueError(f"темы «{topic}» нет")
        if not ids:
            return []
        where.append(f"r.id IN ({', '.join('?' * len(ids))})")
        params.extend(sorted(ids))
    if days:
        since = (now or datetime.now(timezone.utc)) - timedelta(days=days)
        where.append("r.updated_at > ?")
        params.append(since.strftime("%Y-%m-%dT%H:%M:%SZ"))
    if atom_type:
        where.append("r.atoms LIKE ?")
        params.append(f"%[{atom_type}]%")
    if source:
        where.append("r.source = ?")
        params.append(source)
    if status == "card":
        where.append(CARD)
    elif status == "wait":
        where.append(f"NOT ({CARD}) AND r.summary_error IS NULL")
    elif status == "err":
        where.append(f"NOT ({CARD}) AND r.summary_error IS NOT NULL")
    rows = conn.execute(
        f"""SELECT r.id, r.source, COALESCE(r.ai_title, r.title) AS title, r.project, r.updated_at, r.atoms,
                   ({CARD}) AS card, r.summary_error FROM records r WHERE {" AND ".join(where)}
            ORDER BY r.updated_at DESC""", params).fetchall()
    out = []
    for r in rows:
        atoms = _atoms(r["atoms"])
        shown = [a for a in atoms if a["type"] == atom_type] if atom_type else atoms
        if atom_type and not shown:
            continue
        # Слова, которых нет в названии, ищем в знаниях: показываем те, где они есть.
        own = [w for w in words if w not in (r["title"] or "").lower().replace("ё", "е")]
        if own:
            hit = [a for a in shown if all(_stem(w) in a["text"].lower().replace("ё", "е") for w in own)]
            if hit:
                shown = hit
        out.append((r, shown))
    return out


def feed(conn: sqlite3.Connection, cfg: dict, q: str = "", topic: str = "", days: Optional[int] = None,
         atom_type: str = "", source: str = "", status: str = "", offset: int = 0, limit: int = PAGE,
         now: Optional[datetime] = None) -> dict:
    found = _select(conn, q, topic, days, atom_type, source, status, now)
    limit, offset = max(1, min(int(limit), PAGE_MAX)), max(0, int(offset))
    page = found[offset:offset + limit]
    topics_of = topic_views.record_topics(conn) if page else {}
    items = []
    for r, shown in page:
        key, name = projects.project_key(r["project"])
        items.append({
            "id": r["id"], "title": r["title"], "source": r["source"], "source_title": render.source_name(r["source"]),
            "folder": name if key else "", "updated_at": r["updated_at"], "topics": topics_of.get(r["id"], []),
            "status": "card" if r["card"] else ("err" if r["summary_error"] else "wait"),
            "atoms": shown, "atoms_total": len(_atoms(r["atoms"])),
        })
    return {"total": len(found), "knowledge": sum(len(shown) for _, shown in found), "items": items}


def type_counts(conn: sqlite3.Connection) -> Dict[str, int]:
    """Сколько знаний каждого типа во всей базе — для счётчиков на кнопках фильтра."""
    out = {t: 0 for t in ATOM_TYPES}
    for (raw,) in conn.execute("SELECT atoms FROM records WHERE atoms IS NOT NULL AND atoms != ''"):
        for a in _atoms(raw):
            if a["type"] in out:
                out[a["type"]] += 1
    return out


WORD_TYPE = {"decision": "решение", "todo": "задача", "fix": "исправление", "command": "команда",
             "error": "ошибка", "fact": "факт"}


def markdown(conn: sqlite3.Connection, cfg: dict, now: Optional[datetime] = None, **filters) -> dict:
    """Лента с фильтрами Markdown-текстом для вставки в нейронку: до MD_LIMIT записей."""
    data = feed(conn, cfg, offset=0, limit=PAGE_MAX, now=now, **filters)
    items = data["items"]
    if data["total"] > len(items):
        items = items + feed(conn, cfg, offset=len(items), limit=MD_LIMIT - len(items), now=now, **filters)["items"]
    parts = []
    for r in items[:MD_LIMIT]:
        meta = ", ".join(x for x in (r["source_title"], r["folder"], r["updated_at"][:10]) if x)
        lines = [f"## {r['title']}", meta]
        if r["atoms"]:
            lines.append("")
            lines += [f"- **{WORD_TYPE.get(a['type'], a['type'])}:** {a['text']}" for a in r["atoms"]]
        parts.append("\n".join(lines))
    head = f"# База: {data['total']} записей"
    if data["total"] > MD_LIMIT:
        head += f" (здесь первые {MD_LIMIT})"
    return {"markdown": head + "\n\n" + "\n\n".join(parts) + "\n", "total": data["total"],
            "truncated": data["total"] > MD_LIMIT}


def sources(conn: sqlite3.Connection, cfg: dict, now: Optional[datetime] = None) -> dict:
    """Таблица источников — как в прежней панели — и очередь пересказа."""
    now = now or datetime.now(timezone.utc)
    week = (now - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
    total = dict(conn.execute("SELECT source, COUNT(*) FROM records GROUP BY source").fetchall())
    recent = dict(conn.execute("SELECT source, COUNT(*) FROM records WHERE updated_at > ? GROUP BY source", (week,)).fetchall())
    nocard = dict(conn.execute(f"SELECT r.source, COUNT(*) FROM records r WHERE NOT ({CARD}) GROUP BY r.source").fetchall())
    sync = {r["source"]: dict(r) for r in conn.execute("SELECT * FROM sync_state")}
    silence = {s["source"]: s for s in health.sources(conn, now)}
    seen = dashboard._files_seen(conn, cfg)
    run_status = status_mod.read(status_mod.status_path(cfg))
    if cfg.get("vault"):
        sync = run_status.get("local_sources", {})
    waiting = run_status.get("last_sync") or {}
    items = []
    for m in connectors.shown(cfg, set(total)):
        s, sil, n = sync.get(m["connector"]) or {}, silence.get(m["source"]) or {}, total.get(m["source"], 0)
        items.append({
            "source": m["source"], "title": m["title"], "about": m["about"], "hint": "" if n else m["hint"],
            "records": n, "week": recent.get(m["source"], 0), "nocard": nocard.get(m["source"], 0),
            "waiting": (waiting.get(m["connector"]) or {}).get("waiting", 0),
            "skipped": max(0, seen[m["source"]] - n) if m["source"] in seen else None,
            "ran": bool(s), "last_success": s.get("last_success_at"), "error": s.get("last_error"),
            "silent_days": sil.get("silent_days"), "usual_days": sil.get("usual_days"), "quiet": bool(sil.get("quiet")),
        })
    return {"items": items, "pending": summarize.pending_count(conn), "batch_limit": int(cfg["llm"].get("batch_limit", 40))}


def sync_running(cfg: dict) -> bool:
    """Идёт ли синхронизация или пересказ: по status.json и живому процессу."""
    st = status_mod.read(status_mod.status_path(cfg))
    return st.get("state") in ("sync", "summarize") and dashboard._alive(st.get("pid"))


def start_sync(cfg: dict, run: Callable = subprocess.run) -> str:
    """Запуск синхронизации из панели — той же задачей autostart, что значок: launchd не даст запустить вторую."""
    if sync_running(cfg):
        raise SyncError("Синхронизация уже идёт")
    if cfg.get("vault"):
        from . import vault_schedule
        try:
            vault_schedule.kick()
        except (OSError, subprocess.SubprocessError) as exc:
            raise SyncError("Расписание выключено или недоступно.") from exc
        return "Синхронизация запущена"
    try:
        done = run(["/bin/launchctl", "kickstart", f"gui/{os.getuid()}/{autostart.LABEL}"],
                   capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        done = None
    if done is None or done.returncode != 0:
        raise SyncError("Фоновая синхронизация выключена. Включи её в Настройках или запусти в терминале: brain sync")
    return "Синхронизация запущена"
