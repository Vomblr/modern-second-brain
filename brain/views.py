"""Данные для панели-приложения: те же выборки, что у страниц для ИИ (pages), но структурой для JSON.

Сервер (server.py) только отдаёт то, что собрано здесь. Спека:
docs/superpowers/specs/2026-12-01-dashboard-app-design.md.
"""
from __future__ import annotations

import re
import sqlite3
import threading
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, List, Optional

from . import artifacts, connectors, context, dashboard, facts, folders, health, pages, projects, render, topics
from . import search as search_mod
from . import status as status_mod
from .timeutil import age_days, parse

ISO = "%Y-%m-%dT%H:%M:%SZ"
WEEKS, WORK_DAYS = 12, 7
WORK_LIMIT, CHANGES_LIMIT, TOPICS_LIMIT, WEEK_TOPICS = 5, 20, 8, 7
ATOM_TYPES = ("decision", "todo", "fix", "command", "error", "fact")
SEARCH_CAP = 200   # больше поиск не ранжирует; панель показывает «200+»
SEARCH_PAGE = 50


def _now(now: Optional[datetime]) -> datetime:
    return now or datetime.now(timezone.utc)


def _since(days: int, now: Optional[datetime]) -> str:
    return (_now(now) - timedelta(days=days)).strftime(ISO)


def fact_json(conn: sqlite3.Connection, f, now: Optional[datetime] = None) -> dict:
    records = [r[0] for r in conn.execute(
        "SELECT record_id FROM fact_sources WHERE fact_id = ? ORDER BY record_id DESC LIMIT 3", (f["id"],))]
    return {"id": f["id"], "topic": f["topic_name"], "type": f["type"], "text": f["text"],
            "valid_from": f["valid_from"], "due": f["due"], "overdue_days": pages.overdue_days(f, now),
            "age_days": int(age_days(f["valid_from"], _now(now))), "records": records}


def attention(conn: sqlite3.Connection, cfg: dict, now: Optional[datetime] = None) -> dict:
    """Открытые задачи и договорённости — так же, как на странице open_items, и свежие приоритеты."""
    stale_days = int(cfg["knowledge"]["stale_days"])
    rows = pages.open_sorted(pages._facts(conn, "f.status = 'active' AND f.type IN ('task', 'agreement')"))
    priorities = [f for f in pages._facts(conn, "f.status = 'active' AND f.type = 'priority'")
                  if not pages.is_stale(f, now, stale_days)]

    def to_json(items) -> List[dict]:
        return [fact_json(conn, f, now) for f in items]

    return {
        "overdue": to_json(f for f in rows if pages.overdue_days(f, now)),
        "open": to_json(f for f in rows if not pages.overdue_days(f, now) and not pages.is_stale(f, now, stale_days)),
        "stale": to_json(f for f in rows if pages.is_stale(f, now, stale_days)),
        "priorities": to_json(priorities),
    }


def topic_stats(conn: sqlite3.Connection) -> dict:
    """Темы с актуальными фактами в них самих или в частях: сколько их, каких видов и самые наполненные."""
    tree = facts.list_topics(conn)
    total = {t["id"]: t["active"] for t in tree}
    for t in reversed(tree):  # части стоят после родителя: снизу вверх суммы доходят до верхних тем
        if t["parent_id"] in total:
            total[t["parent_id"]] += total[t["id"]]
    shown = [t for t in tree if total[t["id"]]]
    top = sorted((t for t in shown if t["depth"] == 0), key=lambda t: -total[t["id"]])[:TOPICS_LIMIT]
    return {"total": len(shown), "kinds": dict(Counter(t["kind"] for t in shown)),
            "top": [{"name": t["name"], "kind": t["kind"], "total": total[t["id"]]} for t in top]}


def counts(conn: sqlite3.Connection, cfg: dict, topics_total: int) -> dict:
    with_records = {r[0] for r in conn.execute("SELECT DISTINCT source FROM records")}
    registry = connectors.shown(cfg, with_records)
    knowledge = sum(len(context.atoms_of(r[0])) for r in conn.execute(
        "SELECT atoms FROM records WHERE atoms IS NOT NULL AND atoms != ''"))
    return {
        "sources_on": sum(1 for m in registry if m["source"] in with_records),
        "sources_all": len(registry),
        "records": conn.execute("SELECT COUNT(*) FROM records").fetchone()[0],
        "knowledge": knowledge,
        "facts": conn.execute("SELECT COUNT(*) FROM facts WHERE status = 'active'").fetchone()[0],
        "topics": topics_total,
    }


def work(conn: sqlite3.Connection, now: Optional[datetime] = None) -> dict:
    """Где шла работа: записи за неделю по темам. Папка, привязанная к теме (brain/folders.py), считается
    за верхнюю тему этой темы; непривязанная папка остаётся со своим именем."""
    links = folders.links(conn)
    tops = folders.roots(conn)
    names = dict(conn.execute("SELECT id, name FROM topics").fetchall())
    groups: Dict[str, dict] = {}
    total = 0
    for r in conn.execute(
            """SELECT project, COALESCE(ai_title, title) AS title FROM records
               WHERE updated_at > ? ORDER BY updated_at DESC""", (_since(WORK_DAYS, now),)):
        total += 1
        key, name = projects.project_key(r["project"])
        if not key:
            continue
        tid = (links.get(key) or {}).get("topic_id")
        topic = names[tops.get(tid, tid)] if tid is not None else None
        group_key = f"topic:{topic}" if topic else key
        group = groups.setdefault(group_key, {"key": group_key, "name": topic or name, "count": 0,
                                              "last_title": r["title"], "topic": topic})
        group["count"] += 1
    items = sorted(groups.values(), key=lambda g: -g["count"])
    return {"records": total, "projects": len(items), "items": items[:WORK_LIMIT]}


def weekly(conn: sqlite3.Connection, now: Optional[datetime] = None) -> List[dict]:
    """Записи по неделям (понедельник — начало), по дате последней активности. Старые недели первыми."""
    today = _now(now).date()
    monday = today - timedelta(days=today.weekday())
    starts = [monday - timedelta(weeks=i) for i in range(WEEKS - 1, -1, -1)]
    since = datetime.combine(starts[0], datetime.min.time(), timezone.utc).strftime(ISO)
    count: Counter = Counter()
    for (updated,) in conn.execute("SELECT updated_at FROM records WHERE updated_at >= ?", (since,)):
        dt = parse(updated)
        if dt is not None:
            day = dt.date()
            count[day - timedelta(days=day.weekday())] += 1
    return [{"week": s.isoformat(), "count": count[s]} for s in starts]


def sources(conn: sqlite3.Connection, cfg: dict, now: Optional[datetime] = None) -> List[dict]:
    total = dict(conn.execute("SELECT source, COUNT(*) FROM records GROUP BY source").fetchall())
    week = dict(conn.execute("SELECT source, COUNT(*) FROM records WHERE updated_at > ? GROUP BY source",
                             (_since(WORK_DAYS, now),)).fetchall())
    # sync_state ведётся по имени коннектора, записи — по источнику (connectors.registry).
    errors = dict(conn.execute("SELECT source, last_error FROM sync_state WHERE last_error IS NOT NULL").fetchall())
    silent = {s["source"]: s["silent_days"] for s in health.sources(conn, now)}
    return [{"source": m["source"], "title": m["title"], "about": m["about"],
             "records": total.get(m["source"], 0), "week": week.get(m["source"], 0),
             "error": errors.get(m["connector"]), "silent_days": silent.get(m["source"])}
            for m in connectors.shown(cfg, set(total))]


def week_topics(conn: sqlite3.Connection, cfg: dict, now: Optional[datetime] = None,
                known: Optional[topics.Topics] = None) -> List[str]:
    """Темы недели: темы, которые встретились в записях недели хотя бы дважды.
    С готовым расчётом тем (known) — как в прежней панели: у каждой записи берём только её самые редкие
    темы, поэтому общие слова вроде «Claude Code» не вытесняют конкретные. Без него — все ключевые слова."""
    since = _since(WORK_DAYS, now)
    if known is not None:
        shown = Counter(t for (rid,) in conn.execute("SELECT id FROM records WHERE updated_at > ?", (since,))
                        for t in known.shown.get(rid, []))
        return [t for t, c in shown.most_common(WEEK_TOPICS) if c >= 2]
    banned = {topics.normalize(s) for s in (cfg.get("topic_stopwords") or ())}
    count: Counter = Counter()
    display: Dict[str, str] = {}
    for r in conn.execute(
            """SELECT keywords, COALESCE(ai_title, title) AS title FROM records
               WHERE updated_at > ? AND keywords IS NOT NULL AND keywords != ''""", (since,)):
        for key, word in topics.record_topics(r["keywords"], r["title"]):
            if key not in banned:
                count[key] += 1
                display.setdefault(key, word)
    return [display[k] for k, c in count.most_common(WEEK_TOPICS) if c >= 2]


def fact_types(conn: sqlite3.Connection) -> List[dict]:
    rows = dict(conn.execute("SELECT type, COUNT(*) FROM facts WHERE status = 'active' GROUP BY type").fetchall())
    return [{"type": t, "title": pages.TYPE_TITLES[t], "count": rows[t]} for t in facts.TYPES if rows.get(t)]


def sync_state(conn: sqlite3.Connection, cfg: dict) -> dict:
    """Что brain делает сейчас (data/status.json) и ошибки источников."""
    st = status_mod.read(status_mod.status_path(cfg))
    state = st.get("state") or "none"
    if state in ("sync", "summarize") and not dashboard._alive(st.get("pid")):
        state = "interrupted"
    errors = [{"source": r["source"], "error": r["last_error"]} for r in conn.execute(
        "SELECT source, last_error FROM sync_state WHERE last_error IS NOT NULL ORDER BY source")]
    if cfg.get("vault"):
        errors = [{"source": name, "error": detail["last_error"]}
                  for name, detail in st.get("local_sources", {}).items() if detail.get("last_error")]
        if st.get("error"):
            errors.append({"source": "vault", "error": st["error"]})
        for item in st.get("fallback", []):
            errors.append({"source": "vault", "error": f"Устройство {item['device']}: восстановлена предыдущая копия {item['restored']}."})
    # sources — порядок источников: по нему интерфейс красит записи на любой странице одинаково.
    return {"state": state, "finished_at": st.get("finished_at"), "progress": st.get("progress"), "errors": errors,
            "sources": [m["source"] for m in connectors.registry()]}


def home(conn: sqlite3.Connection, cfg: dict, now: Optional[datetime] = None,
         similar: Optional["Similar"] = None) -> dict:
    changed = pages.change_items(conn, now)
    stats = topic_stats(conn)
    return {
        "generated_at": _now(now).strftime(ISO),
        "counts": counts(conn, cfg, stats["total"]),
        "attention": attention(conn, cfg, now),
        "changes": {"total": len(changed), "items": changed[:CHANGES_LIMIT]},
        "work": work(conn, now),
        "weekly": weekly(conn, now),
        "sources": sources(conn, cfg, now),
        "week_topics": week_topics(conn, cfg, now, similar.current() if similar is not None else None),
        "fact_types": fact_types(conn),
        "topics": stats,
        "sync": sync_state(conn, cfg),
    }


def search(conn: sqlite3.Connection, cfg: dict, query: str, atom_type: Optional[str] = None,
           days: Optional[int] = None, source: Optional[str] = None, limit: int = 8, offset: int = 0,
           now: Optional[datetime] = None) -> dict:
    """Поиск для панели: тот же search.search, что у MCP, плюс фильтр по типу знания и постраничная выдача."""
    if atom_type and atom_type not in ATOM_TYPES:
        raise ValueError("type: одно из " + ", ".join(ATOM_TYPES))
    if days is not None and days < 1:
        raise ValueError("days: от 1")
    limit, offset = max(1, min(int(limit), SEARCH_PAGE)), max(0, int(offset))
    found = search_mod.search(conn, query, limit=SEARCH_CAP, source=source, days=days, now=now,
                              atom_type=atom_type, **cfg["search"])
    items = [{"id": r["id"], "title": r["title"], "source": r["source"],
              "source_title": render.source_name(r["source"]), "project": projects.project_key(r["project"])[1]
              if projects.project_key(r["project"])[0] else "", "updated_at": r["updated_at"], "atom": r["atom"]}
             for r in found[offset:offset + limit]]
    return {"total": len(found), "capped": len(found) >= SEARCH_CAP, "items": items}


class Similar:
    """Темы и похожие записи по всей базе (topics.build). Расчёт дорогой — секунды на тысячах записей,
    поэтому держим результат, пока записи не менялись."""

    def __init__(self) -> None:
        self.stamp = None
        self.topics: Optional[topics.Topics] = None
        self.lock = threading.Lock()
        self.warming = threading.Lock()  # занят, пока идёт фоновый пересчёт

    def refresh(self, conn: sqlite3.Connection, cfg: dict) -> topics.Topics:
        """Свежий расчёт: пересчитываем, только если записи изменились."""
        stamp = tuple(conn.execute("SELECT COUNT(*), MAX(updated_at), MAX(summarized_at) FROM records").fetchone())
        with self.lock:
            if stamp != self.stamp or self.topics is None:
                rows = conn.execute("SELECT id, keywords, COALESCE(ai_title, title) FROM records").fetchall()
                self.topics = topics.build(((r[0], r[1], r[2]) for r in rows), stop=cfg.get("topic_stopwords") or ())
                self.stamp = stamp
            return self.topics

    def current(self) -> Optional[topics.Topics]:
        """Последний готовый расчёт без проверки свежести — для того, что не должно ждать пересчёта."""
        return self.topics

    def warm(self, connect: Callable[[], sqlite3.Connection], cfg: dict) -> Optional[threading.Thread]:
        """Пересчитать в фоне, если записи изменились (после синхронизации), — карточка записи потом
        откроется без ожидания. Если пересчёт уже идёт, второй не запускаем: вернётся None."""
        if not self.warming.acquire(blocking=False):
            return None

        def run() -> None:
            conn = None
            try:
                conn = connect()
                self.refresh(conn, cfg)
            except Exception:  # noqa: BLE001 — фоновый пересчёт не должен ронять сервер
                pass
            finally:
                if conn is not None:
                    conn.close()
                self.warming.release()

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        return thread

    def of(self, conn: sqlite3.Connection, cfg: dict, rid: int) -> List[dict]:
        near = list(self.refresh(conn, cfg).neighbors.get(rid, []))
        out = []
        for other, score in near:
            r = conn.execute("SELECT id, source, COALESCE(ai_title, title) AS title, updated_at FROM records "
                             "WHERE id = ?", (other,)).fetchone()
            if r is not None:
                out.append({"id": r["id"], "source": r["source"], "title": r["title"],
                            "updated_at": r["updated_at"], "score": score})
        return out


def record(conn: sqlite3.Connection, cfg: dict, rid: int, similar: Optional[Similar] = None) -> Optional[dict]:
    """Карточка записи: пересказ, знания, факты из неё, похожие записи и начало текста."""
    r = search_mod.get_record(conn, rid)
    if r is None:
        return None
    key, name = projects.project_key(r["project"])
    atoms = context.atoms_of(r["atoms"])
    card = r["summarized_hash"] is not None and r["summarized_hash"] == r["content_hash"]
    linked = pages._facts(conn, "f.id IN (SELECT fact_id FROM fact_sources WHERE record_id = ?) "
                                "AND f.status != 'dropped'", (rid,))
    return {
        "id": r["id"], "source": r["source"], "source_title": render.source_name(r["source"]),
        "title": r["ai_title"] or r["title"], "project": {"key": key, "name": name} if key else None,
        "location": r["location"], "started_at": r["started_at"], "updated_at": r["updated_at"],
        "summary": r["summary"],
        "questions": [line.strip() for line in (r["questions"] or "").splitlines() if line.strip()],
        "keywords": [k.strip() for k in (r["keywords"] or "").split(",") if k.strip()],
        "atoms": [{"type": kind, "text": text} for kind, text in atoms],
        "facts": [{"id": f["id"], "topic": f["topic_name"], "type": f["type"], "text": f["text"],
                   "status": f["status"]} for f in linked],
        "similar": similar.of(conn, cfg, rid) if similar is not None else [],
        "preview": r["body"][:dashboard.PREVIEW_CHARS], "body_len": len(r["body"]),
        # Пересказ: есть, ждёт очереди или не удался; ссылка на оригинал, если источник — страница в интернете.
        "status": "card" if card else ("err" if r["summary_error"] else "wait"), "error": r["summary_error"],
        "source_url": r["location"] if re.match(r"https?://", r["location"] or "") else None,
        "artifacts": artifacts.extract(r["body"], atoms, r["location"]),
    }


def record_body(conn: sqlite3.Connection, rid: int) -> Optional[dict]:
    """Весь текст записи — для «Показать целиком» в карточке. Самые длинные записи — около 130 тысяч знаков."""
    row = conn.execute("SELECT body FROM records WHERE id = ?", (rid,)).fetchone()
    return {"body": row["body"]} if row is not None else None


def set_status(conn: sqlite3.Connection, fact_id, status) -> str:
    """Смена статуса из панели: «active» — открыть заново, остальное — как set_status в MCP."""
    if status == "active":
        return facts.reopen(conn, fact_id)
    return facts.set_status(conn, fact_id, status)
