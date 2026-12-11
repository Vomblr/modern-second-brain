"""Versioned logical export of one device and transactional rebuild of its searchable view.

The archive consists of UTF-8 JSON lines. It contains data, never SQLite statements.
Collection databases retain all device-local cursors. A combined view cannot be
exported again. Committed UI and MCP edits travel in the originating device snapshot.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from . import db, facts, vault_edits


FORMAT = "modern-second-brain/snapshot"
VERSION = 2
# Explicit portable fields in wire order. Diagnostic errors can contain addresses
# or credentials and are intentionally local, like connector cursors and config.
FIELDS = {
    "records": "id source external_id title body location project kind started_at updated_at "
               "content_hash ingested_at ai_title summary questions keywords atoms summarized_hash summarized_at",
    "topics": "id name kind created_at parent_id",
    "topic_aliases": "alias topic_id",
    "facts": "id topic_id type text status replaced_by valid_from closed_at last_mentioned_at due "
             "author client conflict_note created_at updated_at",
    "fact_sources": "fact_id record_id",
    "fact_candidates": "id record_id topic topic_kind type text said_by due topic_parent valid_from status result",
    "topic_folders": "project_key topic_id updated_at",
}
COLUMNS = {name: fields.split() for name, fields in FIELDS.items()}
INTEGER_COLUMNS = {"id", "topic_id", "parent_id", "record_id", "fact_id", "replaced_by"}
IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z")
# These connectors have globally stable keys. Local filesystem sources and
# account-scoped mail can have identical IDs on completely independent machines.
GLOBAL_SOURCES = {"codex", "github", "notion", "telegram", "youtube", "chatgpt", "claude_code", "kimi"}
MATERIALIZED = "vault_materialization"


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")


def _digest(parts):
    return hashlib.sha256(_json(parts)).hexdigest()


def _device(value):
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise ValueError("Invalid snapshot device ID")
    return value


def _readonly(path):
    return sqlite3.connect(Path(path).expanduser().resolve().as_uri() + "?mode=ro", uri=True, timeout=30)


def _table_exists(conn, name):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _source_rows(conn, table):
    columns = COLUMNS[table]
    existing = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    if not existing and table != "records":
        return ()
    # Mirrors the defaults for the pre-kind and pre-topic hierarchy schemas.
    legacy = {"kind": "'dialog'", "parent_id": "NULL", "topic_parent": "NULL"}
    if any(col not in existing and col not in legacy for col in columns):
        raise ValueError(f"Unsupported source schema: {table}")
    selected = ",".join(col if col in existing else legacy[col] for col in columns)
    where = ""
    if table in ("fact_candidates", "fact_sources"):
        # Old versions could delete the originating record without removing its links.
        where = " WHERE record_id IN (SELECT id FROM records)"
    order = "fact_id,record_id" if table == "fact_sources" else columns[0]
    return conn.execute(f"SELECT {selected} FROM {table}{where} ORDER BY {order}")


def export_snapshot(db_path, output_path, device_id, accounts=None, *, edit_db_path=None):
    """Atomically write one coherent logical snapshot. Return SHA-256 of the entire file.

    Optional accounts maps a connector name to a nonsecret logical account identity,
    e.g. a mailbox address. Only its digest is included in the archive.
    """
    device_id = _device(device_id)
    scopes = {str(k): _digest(str(v).strip().casefold()) for k, v in (accounts or {}).items() if v}
    dest = Path(output_path)
    if dest.resolve() == Path(db_path).expanduser().resolve():
        raise ValueError("Source database and snapshot must have different paths")
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=".export-", dir=dest.parent)
    checksum = hashlib.sha256()
    try:
        with os.fdopen(fd, "wb") as out, closing(_readonly(db_path)) as conn:
            include_edits = edit_db_path is not None and Path(edit_db_path).is_file()
            if include_edits:
                conn.execute("ATTACH DATABASE ? AS editable", (Path(edit_db_path).resolve().as_uri()+"?mode=ro",))
            conn.execute("BEGIN")
            if _table_exists(conn, MATERIALIZED):
                raise ValueError("Export requires the local collection database")
            def emit(value):
                raw = _json(value) + b"\n"
                checksum.update(raw)
                out.write(raw)

            emit([FORMAT, VERSION, device_id, scopes])
            counts = {}
            for table in COLUMNS:
                counts[table] = 0
                for row in _source_rows(conn, table):
                    emit([table, *row])
                    counts[table] += 1
            counts["edits"] = 0
            if include_edits and conn.execute("SELECT 1 FROM editable.sqlite_master WHERE name='vault_local_edits' AND type='table'").fetchone():
                for table, pk, field, clock, value in conn.execute(
                    "SELECT tab,pk,field,clock,value FROM editable.vault_local_edits ORDER BY tab,pk,field"
                ):
                    emit(["edits", table, json.loads(pk), field, clock, json.loads(value)])
                    counts["edits"] += 1
            emit(["end", counts, checksum.hexdigest()])
            out.flush()
            os.fsync(out.fileno())
        os.replace(temp, dest)
        return checksum.hexdigest()
    finally:
        Path(temp).unlink(missing_ok=True)


def _header(line):
    data = json.loads(line)
    if not isinstance(data, list) or len(data) != 4 or (data[0] != FORMAT or type(data[1]) is not int or data[1] not in (1, VERSION)):
        raise ValueError("Unsupported vault snapshot")
    device = _device(data[2])
    scopes = data[3]
    if not isinstance(scopes, dict) or not all(isinstance(v, str) and re.fullmatch("[a-f0-9]{64}", v)
                                               for v in scopes.values()):
        raise ValueError("Invalid account identifiers")
    return device, scopes, data[1]


def _consume(path, write=None, expected_device=None):
    counts = dict.fromkeys(COLUMNS, 0)
    checksum = hashlib.sha256()
    with open(path, "rb") as src:
        header = src.readline()
        device, scopes, version = _header(header)
        if version >= 2:
            counts["edits"] = 0
        if expected_device is not None and device != expected_device:
            raise ValueError("Snapshot belongs to a different device")
        checksum.update(header)
        for raw in src:
            row = json.loads(raw)
            if not isinstance(row, list) or not row or not isinstance(row[0], str):
                raise ValueError("Invalid snapshot row")
            table = row[0]
            if table == "end":
                if row != ["end", counts, checksum.hexdigest()] or src.read(1):
                    raise ValueError("Invalid snapshot checksum or row counts")
                checksum.update(raw)
                return device, scopes, checksum.hexdigest()
            if table == "edits" and version >= 2:
                vault_edits.check(row[1:], COLUMNS)
                if write is not None:
                    write(table, row[1:])
                counts[table] += 1
                checksum.update(raw)
                continue
            if table not in COLUMNS or len(row) != len(COLUMNS[table]) + 1:
                raise ValueError("Invalid snapshot table or field count")
            values = row[1:]
            for col, value in zip(COLUMNS[table], values):
                if value is None:
                    if col in INTEGER_COLUMNS and col not in ("parent_id", "replaced_by") and (table, col) != ("topic_folders", "topic_id"):
                        raise ValueError(f"Missing identifier in {table}")
                    continue
                if col in INTEGER_COLUMNS:
                    if type(value) is not int or not 0 < value < 2**63:
                        raise ValueError(f"Invalid identifier in {table}")
                elif not isinstance(value, str):
                    raise ValueError(f"Invalid text in {table}")
            if write is not None:
                write(table, values)
            counts[table] += 1
            checksum.update(raw)
    raise ValueError("Incomplete vault snapshot")


def validate_snapshot(path, expected_device=None):
    """Verify checksum and restore all relationships in an isolated temporary DB.

    Called before release rotation. Never accepts a syntactically correct but
    unrestorable generation as a replacement for an earlier verified copy.
    """
    with open(path, "rb") as source:
        device, _, _ = _header(source.readline())
    if expected_device is not None and device != expected_device:
        raise ValueError("Snapshot belongs to a different device")
    with tempfile.TemporaryDirectory(prefix=".vault-check-") as working:
        temporary = Path(working)
        stage = temporary / "stage.db"
        with closing(db.connect(str(stage))) as conn:
            _stage(conn, [path], temporary, expected_device=device)
        with closing(db.connect(str(temporary / "check.db"))) as target:
            try:
                _install(target, stage, empty_catalog=False, device=device)
            except sqlite3.IntegrityError as exc:
                raise ValueError("Invalid snapshot edits") from exc
    return device


def _insert(conn, table, attrs, values):
    cols = ",".join(attrs)
    marks = ",".join("?" for _ in attrs)
    return conn.execute(f"INSERT INTO {table} ({cols}) VALUES ({marks})", values)


def _stable_id(*parts):
    # 52 bits retain exact integer semantics in the dashboard's JavaScript.
    return int(_digest(parts)[:13], 16) or 1


def _records(conn, src, device, scopes):
    mapping = {}
    for row in src.execute("SELECT * FROM records ORDER BY id"):
        data = {k: row[k] for k in COLUMNS["records"]}
        local_id = data["id"]
        source, original = data["source"], data["external_id"]
        scope = scopes.get(source, "" if source in GLOBAL_SOURCES else device)
        # Independently computed. A stale content_hash from a foreign database must
        # not hide different plaintext. Scope keeps separate mailboxes independent.
        variant = _digest([data["title"], data["body"], data["kind"]])
        identity = (source, scope, original, variant)
        prior = conn.execute("""SELECT record_id FROM vault_record_origins
                                WHERE source=? AND scope=? AND external_id=? AND variant=? LIMIT 1""",
                             identity).fetchone()
        if prior is None:
            sibling = conn.execute("""SELECT 1 FROM vault_record_origins
                                      WHERE source=? AND scope=? AND external_id=? LIMIT 1""",
                                   identity[:3]).fetchone()
            record_id = _stable_id("record", *identity[:3], device if sibling else "")
            conflict = conn.execute("SELECT 1 FROM records WHERE source=? AND external_id=?", (source, original)).fetchone()
            if conflict:
                data["external_id"] = f"{original} [vault:{device}:{variant}]"
                data["title"] += f" [{device}]"
                if data["ai_title"]:
                    data["ai_title"] += f" [{device}]"
            data["id"] = record_id
            _insert(conn, "records", data.keys(), tuple(data.values()))
        else:
            record_id = prior["record_id"]
            # The same text may have been summarized only on the second device.
            old = conn.execute("SELECT summary,summarized_at FROM records WHERE id=?", (record_id,)).fetchone()
            if data["summary"] and (not old["summary"] or (data["summarized_at"] or "") > (old["summarized_at"] or "")):
                fields = ("ai_title","summary","questions","keywords","atoms","summarized_hash","summarized_at")
                conn.execute("UPDATE records SET " + ",".join(k + "=?" for k in fields) + " WHERE id=?",
                             [data[k] for k in fields] + [record_id])
        conn.execute("INSERT INTO vault_record_origins VALUES(?,?,?,?,?,?,?)",
                     (device, local_id, record_id, *identity))
        mapping[local_id] = record_id
    return mapping


def _topics(conn, src):
    topics = {r["id"]: r for r in src.execute("SELECT * FROM topics ORDER BY id")}
    mapping = {}
    for local_id in topics:
        pending, visited = [], set()
        parent = local_id
        while parent is not None and parent not in mapping:
            if parent in visited or parent not in topics:
                raise ValueError("Invalid topic hierarchy")
            visited.add(parent)
            pending.append(parent)
            parent = topics[parent]["parent_id"]
        for key in reversed(pending):
            row = topics[key]
            parent_id = mapping.get(row["parent_id"])
            new_id = _stable_id("topic", row["kind"], row["name"], parent_id)
            old = conn.execute("SELECT name,kind,parent_id FROM topics WHERE id=?", (new_id,)).fetchone()
            if old is None:
                _insert(conn,"topics",COLUMNS["topics"],(new_id,row["name"],row["kind"],row["created_at"],parent_id))
            elif tuple(old) != (row["name"],row["kind"],parent_id):
                raise ValueError("Topic ID collision")
            mapping[key] = new_id
    return mapping


def _merge_device(conn, src, device, scopes):
    records = _records(conn, src, device, scopes)
    topics = _topics(conn, src)
    for alias, local_id in src.execute("SELECT alias,topic_id FROM topic_aliases ORDER BY alias"):
        target = topics[local_id]
        old = conn.execute("SELECT topic_id FROM topic_aliases WHERE alias=?", (alias,)).fetchone()
        if old and old[0] == target:
            continue
        if old:
            alias = facts.normalize(alias + " " + device)
        conn.execute("INSERT INTO topic_aliases VALUES (?,?)", (alias, target))

    fact_ids = {r[0]: _stable_id("fact",device,r[0]) for r in src.execute("SELECT id FROM facts")}
    for row in src.execute("SELECT * FROM facts ORDER BY id"):
        data = {k: row[k] for k in COLUMNS["facts"]}
        data.update(id=fact_ids[row["id"]], topic_id=topics[row["topic_id"]])
        if row["replaced_by"] is not None:
            data["replaced_by"] = fact_ids[row["replaced_by"]]
        _insert(conn,"facts",data.keys(),tuple(data.values()))
    for fid, rid in src.execute("SELECT fact_id,record_id FROM fact_sources"):
        conn.execute("INSERT INTO fact_sources VALUES(?,?)", (fact_ids[fid], records[rid]))
    for row in src.execute("SELECT * FROM fact_candidates ORDER BY id"):
        data = {k: row[k] for k in COLUMNS["fact_candidates"]}
        data.update(id=_stable_id("candidate",device,row["id"]), record_id=records[row["record_id"]])
        _insert(conn,"fact_candidates",data.keys(),tuple(data.values()))
    for project, tid, updated in src.execute("SELECT project_key,topic_id,updated_at FROM topic_folders"):
        target = topics[tid] if tid is not None else None
        conn.execute("INSERT INTO vault_folder_origins VALUES(?,?,?,?)",(device,project,target,updated))
        conn.execute("""INSERT INTO topic_folders(project_key,topic_id,updated_at) VALUES (?,?,?)
                        ON CONFLICT(project_key) DO UPDATE SET topic_id=excluded.topic_id,updated_at=excluded.updated_at
                        WHERE excluded.updated_at > topic_folders.updated_at""",(project,target,updated))


ORIGINS = {
    "vault_record_origins": "device TEXT,local_id INTEGER,record_id INTEGER,source TEXT,scope TEXT,external_id TEXT,"
                            "variant TEXT,PRIMARY KEY(device,local_id)",
    "vault_folder_origins": "device TEXT,project_key TEXT,topic_id INTEGER,updated_at TEXT,PRIMARY KEY(device,project_key)",
}


def _origins_schema(conn):
    for table, schema in ORIGINS.items():
        conn.execute(f"CREATE TABLE IF NOT EXISTS {table} ({schema})")
    conn.execute("""CREATE INDEX IF NOT EXISTS vault_records_by_origin
                    ON vault_record_origins(source, scope, external_id, variant)""")


def _stage(conn, paths, temporary, expected_device=None):
    devices = {}
    for path in paths:
        with open(path, "rb") as src:
            device, _, _ = _header(src.readline())
        if expected_device is not None and device != expected_device:
            raise ValueError("Snapshot belongs to a different device")
        if device in devices:
            raise ValueError("Multiple snapshots for one device")
        devices[device] = path
    _origins_schema(conn)
    vault_edits.setup_received(conn)
    for index, (device, path) in enumerate(sorted(devices.items())):
        # Only the trusted application schema is used to open SQLite. Archive
        # bytes never become a database file or executable SQL.
        incoming = temporary / f"device-{index}.db"
        with closing(db.connect(str(incoming))) as src:
            def write(table, values):
                if table == "edits":
                    vault_edits.receive(conn, device, values)
                else:
                    _insert(src,table,COLUMNS[table],values)
            try:
                _, scopes, _ = _consume(path, write, expected_device=device)
                _merge_device(conn, src, device, scopes)
            except (KeyError, sqlite3.IntegrityError) as exc:
                raise ValueError("Invalid snapshot rows or references") from exc
        incoming.unlink()
    conn.commit()


def _install(target, stage, empty_catalog, device):
    target.execute("ATTACH DATABASE ? AS incoming", (str(stage),))
    try:
        target.execute("BEGIN IMMEDIATE")
        if _table_exists(target, MATERIALIZED):
            if empty_catalog and any(target.execute(f"SELECT 1 FROM {t} LIMIT 1").fetchone() for t in COLUMNS):
                raise ValueError("An empty catalog cannot replace the populated combined database")
            if target.execute("SELECT dirty FROM vault_materialization").fetchone()[0]:
                raise ValueError("Combined database contains local edits. Preserve this database and reconcile the edits before rebuilding.")
        elif any(target.execute(f"SELECT 1 FROM {t} LIMIT 1").fetchone() for t in COLUMNS):
            raise ValueError("Refusing to overwrite an existing collection database")
        _origins_schema(target)
        target.execute("CREATE TABLE IF NOT EXISTS vault_materialization (dirty INTEGER NOT NULL)")
        target.execute("DELETE FROM vault_materialization")
        vault_edits.install_journal(target, COLUMNS)
        for table in (*COLUMNS, *ORIGINS):
            target.execute(f"DELETE FROM {table}")
            cols = ",".join(COLUMNS[table]) if table in COLUMNS else "*"
            into = f"({cols})" if cols != "*" else ""
            target.execute(f"INSERT INTO {table} {into} SELECT {cols} FROM incoming.{table}")
        vault_edits.apply(target, COLUMNS, device)
        target.execute("DELETE FROM records_fts")
        target.execute("DELETE FROM facts_fts")
        for row in target.execute("SELECT id FROM records"):
            db.reindex(target, row[0])
        for row in target.execute("SELECT id FROM facts WHERE status='active'"):
            facts.reindex_fact(target,row[0])
        target.execute("INSERT INTO vault_materialization VALUES(0)")
        if target.execute("PRAGMA main.quick_check").fetchone()[0] != "ok":
            raise ValueError("Restored database failed its SQLite integrity check")
        counts = {table: target.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for table in COLUMNS}
        target.commit()
        return counts
    finally:
        if target.in_transaction:
            target.rollback()
        target.execute("DETACH DATABASE incoming")


def rebuild_database(snapshot_paths, db_path, *, device_id="local"):
    """Rebuild combined search atomically. Readers see old or new complete data.

    Returns row counts by table. Fail closed for an existing collection database
    and preserve this device's concurrent local edits. The caller retains the device
    collection DB and snapshots independently from this derived view.
    """
    snapshot_paths = list(snapshot_paths)
    dest = Path(db_path).expanduser().resolve()
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".vault-view-",dir=dest.parent) as tmp:
        temporary = Path(tmp)
        stage = temporary / "stage.db"
        with closing(db.connect(str(stage))) as staging:
            _stage(staging, snapshot_paths, temporary)
        with closing(db.connect(str(dest))) as target:
            return _install(target, stage, empty_catalog=not snapshot_paths, device=_device(device_id))
