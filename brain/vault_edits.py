"""Replicate committed UI/MCP edits over the independently collected device snapshots."""
from __future__ import annotations

import json
import secrets


PRIMARY = {
    "records": ("id",), "topics": ("id",), "facts": ("id",), "fact_candidates": ("id",),
    "topic_aliases": ("alias",), "fact_sources": ("fact_id", "record_id"),
    "topic_folders": ("project_key",),
}
INTEGERS = {"id", "topic_id", "parent_id", "record_id", "fact_id", "replaced_by"}
ROW = "@"
MAX_CLOCK = 2**63 - 1
NULLABLE = {
    "records": {"location","project","started_at","ai_title","summary","questions","keywords","atoms","summarized_hash","summarized_at"},
    "topics": {"parent_id"},
    "facts": {"replaced_by","closed_at","due","client","conflict_note"},
    "fact_candidates": {"due","topic_parent","result"},
    "topic_folders": {"topic_id"},
}


def new_id(conn):
    """Collection DBs use SQLite rowids. UI-created rows need cross-device identities."""
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='vault_materialization' AND type='table'").fetchone():
        # Disjoint from 52-bit IDs derived from source rows and exactly representable in JS.
        return (1 << 52) + secrets.randbits(52)
    return None


def _array(exprs):
    return "json_array(" + ",".join(exprs) + ")"


def _write(table, key, field, value, when="1"):
    return f"""INSERT INTO vault_local_edits(tab,pk,field,clock,value)
               SELECT '{table}', {key}, '{field}', clock, {value} FROM vault_edit_clock WHERE {when}
               ON CONFLICT(tab,pk,field) DO UPDATE SET clock=excluded.clock,value=excluded.value;"""


def install_journal(conn, tables):
    conn.execute("""CREATE TABLE IF NOT EXISTS vault_edit_clock(clock INTEGER NOT NULL)""")
    conn.execute("INSERT INTO vault_edit_clock SELECT 0 WHERE NOT EXISTS(SELECT 1 FROM vault_edit_clock)")
    conn.execute("""CREATE TABLE IF NOT EXISTS vault_local_edits(
                    tab TEXT, pk TEXT, field TEXT, clock INTEGER NOT NULL, value TEXT NOT NULL,
                    PRIMARY KEY(tab,pk,field))""")
    for table, columns in tables.items():
        new_key = _array("NEW." + k for k in PRIMARY[table])
        old_key = _array("OLD." + k for k in PRIMARY[table])
        full_row = _array("NEW." + c for c in columns)
        # A creation or deletion supersedes all older edits from this writer to
        # that row. Retain just the replacement or tombstone in future backups.
        def supersede(key, value):
            return (f"DELETE FROM vault_local_edits WHERE tab='{table}' AND pk={key}; "
                    + _write(table, key, ROW, value))

        body = {
            "INSERT": supersede(new_key, full_row),
            "DELETE": supersede(old_key, "'null'"),
            "UPDATE": "".join(_write(table, new_key, c, f"json_quote(NEW.{c})", f"OLD.{c} IS NOT NEW.{c}")
                              for c in columns if c not in PRIMARY[table]),
        }
        for event, sql in body.items():
            # A rebuild temporarily removes the sentinel row under the same write lock.
            conn.execute(f"""CREATE TRIGGER IF NOT EXISTS vault_journal_{table}_{event} AFTER {event} ON {table}
                             WHEN EXISTS(SELECT 1 FROM vault_materialization)
                             BEGIN UPDATE vault_edit_clock SET clock=clock+1; {sql} END""")
        # No application writer changes primary keys; silently accepting such an edit
        # would apply it to the wrong row on another device.
        conn.execute(f"""CREATE TRIGGER IF NOT EXISTS vault_fixed_pk_{table} BEFORE UPDATE ON {table}
                         WHEN {old_key}!={new_key} AND EXISTS(SELECT 1 FROM vault_materialization)
                         BEGIN SELECT RAISE(ABORT,'Change a key by deleting and inserting the row'); END""")


def _check_value(table, column, value):
    if value is None:
        if column not in NULLABLE.get(table, ()):
            raise ValueError("Missing required edit value")
    elif column in INTEGERS:
        if type(value) is not int or not 0 < value < 2**53:
            raise ValueError("Invalid edit identifier")
    elif not isinstance(value, str):
        raise ValueError("Invalid edit value")


def check(row, tables):
    if len(row) != 5:
        raise ValueError("Invalid edit row")
    table, key, field, clock, value = row
    if not isinstance(table,str) or table not in tables or not isinstance(key,list) or len(key) != len(PRIMARY[table]):
        raise ValueError("Invalid edit table or primary key")
    for col, data in zip(PRIMARY[table], key):
        _check_value(table, col, data)
        if data is None:
            raise ValueError("Missing edit key")
    if type(clock) is not int or not 0 < clock < MAX_CLOCK:
        raise ValueError("Invalid edit clock")
    if field == ROW:
        if value is None:
            return
        if not isinstance(value,list) or len(value) != len(tables[table]):
            raise ValueError("Invalid edit row content")
        record = dict(zip(tables[table], value))
        if [record[k] for k in PRIMARY[table]] != key:
            raise ValueError("Edit primary key mismatch")
        for column, item in record.items():
            _check_value(table, column, item)
    elif isinstance(field,str) and field in tables[table] and field not in PRIMARY[table]:
        _check_value(table, field, value)
    else:
        raise ValueError("Unknown edit field")


def setup_received(conn):
    conn.execute("""CREATE TABLE vault_received_edits(
                    writer TEXT, tab TEXT, pk TEXT, field TEXT, clock INTEGER NOT NULL, value TEXT NOT NULL,
                    PRIMARY KEY(writer,tab,pk,field))""")


def receive(conn, writer, row):
    table, key, field, clock, value = row
    conn.execute("INSERT INTO vault_received_edits VALUES(?,?,?,?,?,?)",
                 (writer, table, json.dumps(key,ensure_ascii=False,separators=(",",":")), field,
                  clock, json.dumps(value,ensure_ascii=False,separators=(",",":"))))


def apply(conn, tables, device):
    # Import only this writer's history into its journal. Foreign edits always
    # come from their owner's snapshot and never get republished by this device.
    conn.execute("""INSERT INTO vault_local_edits(tab,pk,field,clock,value)
                    SELECT tab,pk,field,clock,value FROM incoming.vault_received_edits WHERE writer=?
                    ON CONFLICT(tab,pk,field) DO UPDATE SET clock=excluded.clock,value=excluded.value
                    WHERE excluded.clock > vault_local_edits.clock""", (device,))
    conn.execute("""DELETE FROM vault_local_edits AS old WHERE old.field!='@' AND EXISTS(
                    SELECT 1 FROM vault_local_edits AS marker WHERE marker.tab=old.tab AND
                    marker.pk=old.pk AND marker.field='@' AND marker.clock>=old.clock)""")
    entries = conn.execute("""SELECT writer,tab,pk,field,clock,value FROM incoming.vault_received_edits
                              WHERE writer!=? UNION ALL SELECT ?,tab,pk,field,clock,value FROM vault_local_edits
                              ORDER BY clock,writer,tab,pk,field""", (device, device))
    max_clock = 0
    for _, table, pk, field, clock, raw in entries:
        max_clock = max(max_clock, clock)
        value = json.loads(raw)
        key = json.loads(pk)
        where = " AND ".join(c+"=?" for c in PRIMARY[table])
        if field != ROW:
            conn.execute(f"UPDATE {table} SET {field}=? WHERE {where}", (value,*key))
        elif value is None:
            conn.execute(f"DELETE FROM {table} WHERE {where}", key)
        else:
            cols = tables[table]
            names = ",".join(cols)
            marks = ",".join("?" for _ in cols)
            keys = ",".join(PRIMARY[table])
            assignments = ",".join(f"{c}=excluded.{c}" for c in cols if c not in PRIMARY[table])
            action = "UPDATE SET "+assignments if assignments else "NOTHING"
            conn.execute(f"INSERT INTO {table}({names}) VALUES({marks}) ON CONFLICT({keys}) DO {action}", value)
    conn.execute("UPDATE vault_edit_clock SET clock=MAX(clock,?)", (max_clock,))
