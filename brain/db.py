"""SQLite-база: записи, полнотекстовый индекс FTS5 и отметки синхронизации."""
from __future__ import annotations

import hashlib
import os
import sqlite3
from pathlib import Path
from typing import List, Optional, Set, Tuple

from .connectors.base import Record
from .redact import redact
from .vault_edits import new_id
from .timeutil import now_iso

SCHEMA = """
CREATE TABLE IF NOT EXISTS records (
    id INTEGER PRIMARY KEY,
    source TEXT NOT NULL,
    external_id TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    body TEXT NOT NULL,
    location TEXT,
    project TEXT,
    kind TEXT NOT NULL DEFAULT 'dialog',
    started_at TEXT,
    updated_at TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    ingested_at TEXT NOT NULL,
    ai_title TEXT,
    summary TEXT,
    questions TEXT,
    keywords TEXT,
    atoms TEXT,
    summarized_hash TEXT,
    summarized_at TEXT,
    summary_error TEXT,
    UNIQUE (source, external_id)
);
CREATE INDEX IF NOT EXISTS records_updated ON records (updated_at);

-- Индекс заголовков почты (Яндекс): заголовок каждого письма забираем один раз, а треды собираем
-- по этой таблице. pending = 1 — тред письма ещё не пересобран после того, как письмо попало в индекс.
CREATE TABLE IF NOT EXISTS mail_index (
    source TEXT NOT NULL,
    folder TEXT NOT NULL,
    validity INTEGER NOT NULL,
    uid INTEGER NOT NULL,
    message_id TEXT NOT NULL,
    root TEXT NOT NULL,
    pending INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (source, folder, uid)
);
CREATE INDEX IF NOT EXISTS mail_index_root ON mail_index (source, root);

-- Отдельная копия текста под поиск. trigram ищет по подстрокам,
-- поэтому «клуб» находит и «клуба», и «клубу».
CREATE VIRTUAL TABLE IF NOT EXISTS records_fts USING fts5 (
    title, summary, questions, keywords, atoms, body,
    tokenize = 'trigram'
);

-- Курсор файловых коннекторов: файл перечитываем, только если он изменился.
CREATE TABLE IF NOT EXISTS file_state (
    path TEXT PRIMARY KEY,
    mtime REAL NOT NULL,
    size INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS sync_state (
    source TEXT PRIMARY KEY,
    last_run_at TEXT,
    last_success_at TEXT,
    last_error TEXT,
    last_new INTEGER NOT NULL DEFAULT 0,
    last_changed INTEGER NOT NULL DEFAULT 0
);

-- Курсор API-коннекторов: до какого места источник уже забран. Формат знает только коннектор.
CREATE TABLE IF NOT EXISTS source_cursor (
    source TEXT PRIMARY KEY,
    cursor TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- Ядро знаний (docs/superpowers/specs/2026-11-28-knowledge-core-design.md).
-- Тема — то, о чём знание; синонимы ищутся в нормализованном виде (facts.normalize).
-- parent_id — тема, частью которой эта является: лендинг и платформа — части клуба.
CREATE TABLE IF NOT EXISTS topics (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    kind TEXT NOT NULL,
    created_at TEXT NOT NULL,
    parent_id INTEGER
);
CREATE TABLE IF NOT EXISTS topic_aliases (
    alias TEXT PRIMARY KEY,
    topic_id INTEGER NOT NULL
);
-- Факт не удаляется, только меняет статус: active, replaced, done, cancelled, wrong.
CREATE TABLE IF NOT EXISTS facts (
    id INTEGER PRIMARY KEY,
    topic_id INTEGER NOT NULL,
    type TEXT NOT NULL,
    text TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    replaced_by INTEGER,
    valid_from TEXT NOT NULL,
    closed_at TEXT,
    last_mentioned_at TEXT NOT NULL,
    due TEXT,
    author TEXT NOT NULL,
    client TEXT,
    conflict_note TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS facts_topic ON facts (topic_id, status);
CREATE TABLE IF NOT EXISTS fact_sources (
    fact_id INTEGER NOT NULL,
    record_id INTEGER NOT NULL,
    PRIMARY KEY (fact_id, record_id)
);
-- Очередь кандидатов из пересказа: их сводит consolidate.
CREATE TABLE IF NOT EXISTS fact_candidates (
    id INTEGER PRIMARY KEY,
    record_id INTEGER NOT NULL,
    topic TEXT NOT NULL,
    topic_kind TEXT NOT NULL,
    type TEXT NOT NULL,
    text TEXT NOT NULL,
    said_by TEXT NOT NULL DEFAULT 'me',
    due TEXT,
    topic_parent TEXT,
    valid_from TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    result TEXT,
    error TEXT
);
CREATE INDEX IF NOT EXISTS fact_candidates_pending ON fact_candidates (status, valid_from);
-- Ручная привязка папки или репозитория к теме (brain/folders.py). topic_id NULL — отвязана руками,
-- автоматическое правило её больше не привязывает.
CREATE TABLE IF NOT EXISTS topic_folders (
    project_key TEXT PRIMARY KEY,
    topic_id INTEGER,
    updated_at TEXT NOT NULL
);
-- В поиске только актуальные факты.
CREATE VIRTUAL TABLE IF NOT EXISTS facts_fts USING fts5 (text, topic, tokenize = 'trigram');
"""


def migrate(conn: sqlite3.Connection) -> None:
    """Базы, созданные до колонки kind: все их записи — разговоры с ИИ.
    Базы с ядром знаний до иерархии тем: темы без родителя."""
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(records)")}
    if "kind" not in columns:
        conn.execute("ALTER TABLE records ADD COLUMN kind TEXT NOT NULL DEFAULT 'dialog'")
        conn.commit()
    for table, column in (("topics", "parent_id INTEGER"), ("fact_candidates", "topic_parent TEXT")):
        if column.split()[0] not in {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column}")
            conn.commit()


def connect(path: str) -> sqlite3.Connection:
    p = Path(path).expanduser()
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.executescript(SCHEMA)
    migrate(conn)
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass
    return conn


def content_hash(rec: Record) -> str:
    return hashlib.sha256(f"{rec.title}\0{rec.body}".encode("utf-8")).hexdigest()


def upsert(conn: sqlite3.Connection, rec: Record) -> str:
    """Возвращает 'new', 'changed' или 'same'."""
    rec.title = redact(rec.title)
    rec.body = redact(rec.body)
    h = content_hash(rec)
    row = conn.execute(
        "SELECT id, content_hash, location FROM records WHERE source = ? AND external_id = ?",
        (rec.source, rec.external_id),
    ).fetchone()
    if row and row["content_hash"] == h:
        # Тот же разговор в другом файле (Codex сжал rollout-….jsonl в .jsonl.zst): поправить только путь.
        if rec.location and rec.location != row["location"]:
            conn.execute("UPDATE records SET location = ? WHERE id = ?", (rec.location, row["id"]))
        return "same"
    if row:
        conn.execute(
            """UPDATE records SET title = ?, body = ?, location = ?, project = ?, kind = ?,
                   started_at = ?, updated_at = ?, content_hash = ?, ingested_at = ?
               WHERE id = ?""",
            (rec.title, rec.body, rec.location, rec.project, rec.kind, rec.started_at,
             rec.updated_at, h, now_iso(), row["id"]),
        )
        rid, status = row["id"], "changed"
    else:
        cur = conn.execute(
            """INSERT INTO records (id, source, external_id, title, body, location, project, kind,
                   started_at, updated_at, content_hash, ingested_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (new_id(conn), rec.source, rec.external_id, rec.title, rec.body, rec.location, rec.project, rec.kind,
             rec.started_at, rec.updated_at, h, now_iso()),
        )
        rid, status = cur.lastrowid, "new"
    reindex(conn, rid)
    return status


def reindex(conn: sqlite3.Connection, rid: int) -> None:
    r = conn.execute("SELECT * FROM records WHERE id = ?", (rid,)).fetchone()
    conn.execute("DELETE FROM records_fts WHERE rowid = ?", (rid,))
    if r is None:
        return
    title = " ".join(x for x in (r["ai_title"], r["title"]) if x)
    conn.execute(
        """INSERT INTO records_fts (rowid, title, summary, questions, keywords, atoms, body)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (rid, title, r["summary"] or "", r["questions"] or "", r["keywords"] or "",
         r["atoms"] or "", r["body"]),
    )


def delete_records(conn: sqlite3.Connection, ids) -> None:
    for rid in ids:
        conn.execute("DELETE FROM records_fts WHERE rowid = ?", (rid,))
        conn.execute("DELETE FROM records WHERE id = ?", (rid,))


def get_file_state(conn: sqlite3.Connection, path: str) -> Optional[Tuple[float, int]]:
    row = conn.execute("SELECT mtime, size FROM file_state WHERE path = ?", (path,)).fetchone()
    return (row["mtime"], row["size"]) if row else None


def set_file_state(conn: sqlite3.Connection, path: str, mtime: float, size: int) -> None:
    conn.execute(
        "INSERT INTO file_state (path, mtime, size) VALUES (?, ?, ?) "
        "ON CONFLICT(path) DO UPDATE SET mtime = excluded.mtime, size = excluded.size",
        (path, mtime, size),
    )


def forget_files(conn: sqlite3.Connection, roots: List[str], keep: Set[str]) -> int:
    """Забывает файлы в папках roots, которых больше нет на диске (их нет среди keep)."""
    prefixes = tuple(r.rstrip("/") + "/" for r in roots)
    gone = [(r["path"],) for r in conn.execute("SELECT path FROM file_state")
            if prefixes and r["path"].startswith(prefixes) and r["path"] not in keep]
    conn.executemany("DELETE FROM file_state WHERE path = ?", gone)
    return len(gone)


def get_cursor(conn: sqlite3.Connection, source: str) -> Optional[str]:
    row = conn.execute("SELECT cursor FROM source_cursor WHERE source = ?", (source,)).fetchone()
    return row["cursor"] if row else None


def set_cursor(conn: sqlite3.Connection, source: str, cursor: str) -> None:
    """Без commit: sync коммитит курсор вместе с записями пачки."""
    conn.execute(
        "INSERT INTO source_cursor (source, cursor, updated_at) VALUES (?, ?, ?) "
        "ON CONFLICT(source) DO UPDATE SET cursor = excluded.cursor, updated_at = excluded.updated_at",
        (source, cursor, now_iso()),
    )


def reset_cursor(conn: sqlite3.Connection, source: str) -> None:
    conn.execute("DELETE FROM source_cursor WHERE source = ?", (source,))


def record_run(conn: sqlite3.Connection, source: str, error: Optional[str], new: int, changed: int) -> None:
    now = now_iso()
    conn.execute(
        """INSERT INTO sync_state (source, last_run_at, last_success_at, last_error, last_new, last_changed)
           VALUES (?, ?, ?, ?, ?, ?)
           ON CONFLICT(source) DO UPDATE SET
               last_run_at = excluded.last_run_at,
               last_success_at = COALESCE(excluded.last_success_at, sync_state.last_success_at),
               last_error = excluded.last_error,
               last_new = excluded.last_new,
               last_changed = excluded.last_changed""",
        (source, now, None if error else now, error, new, changed),
    )
