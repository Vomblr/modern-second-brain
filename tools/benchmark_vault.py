"""Compare compact SQLite and logical snapshots on deterministic synthetic data.

Python 3.14+, age and age-keygen on PATH. All files, including fresh test keys,
are in a temporary directory. Each combination runs in its own worker process.
Outputs are JSON lines. Peak RSS includes native libraries in the Python worker
and excludes the separate age process. Times are wall-clock seconds.
"""
from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import random
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from brain import db, facts, vault_crypto
from brain.connectors.base import Record
from brain.vault_snapshot import export_snapshot, rebuild_database


STAMP = "2026-01-02T15:00:00Z"
DEVICE = "synthetic-workstation"
SOURCES = ("codex", "gmail", "documents", "notion")
SEARCH_TERM = "amberwren"


def sqlite_connection(path):
    return sqlite3.connect(path)


def generate(directory, count):
    rng = random.Random(5073)
    vocabulary = ("review text notebook orange green violet column quartz reference "
                  "translation effort fixture example question migration draft yellow "
                  "garden river paper project document autumn toolkit train coffee").split()
    # Stable across platforms, Python hash seeds, local clocks and users.
    with closing(db.connect(str(directory / "input.db"))) as conn:
        topic = facts.get_or_create_topic(conn, "Fixture dataset", "project", STAMP)
        for i in range(count):
            paragraphs = [" ".join(rng.choices(vocabulary, k=130)) for _ in range(8)]
            if i % 13 == 0:
                paragraphs[0] += " " + SEARCH_TERM
            src = SOURCES[i % len(SOURCES)]
            rec = Record(src, f"fixture-{i}", f"Review {i}", "\n".join(paragraphs), STAMP,
                         kind="dialog" if src == "codex" else "document", project="fixtures")
            db.upsert(conn, rec)
            rid = conn.execute("SELECT id FROM records WHERE source=? AND external_id=?", (src, rec.external_id)).fetchone()[0]
            conn.execute("UPDATE records SET ingested_at=?,summary=?,summarized_at=? WHERE id=?",
                         (STAMP, f"Synthetic note {i % 11}", STAMP, rid))
            db.reindex(conn, rid)
            if i % 16 == 0:
                facts.add_fact(conn,topic["id"],"decision",f"Test decision n{i}",STAMP,"human",
                               record_id=rid,now=STAMP)
        conn.execute("INSERT INTO topic_folders VALUES (?,?,?)", ("fixtures", topic["id"], STAMP))
        conn.commit()


def logical_check(path):
    # Natural keys instead of device-local surrogate IDs. Include linked knowledge
    # and plaintext search results to exercise both FTS reconstruction and joins.
    checks = (
        "SELECT source,external_id,title,body,summary FROM records ORDER BY source,external_id",
        "SELECT t.name,f.text,f.status,r.external_id FROM topics t JOIN facts f ON f.topic_id=t.id "
        "JOIN fact_sources s ON s.fact_id=f.id JOIN records r ON r.id=s.record_id ORDER BY f.text",
        "SELECT f.project_key,t.name FROM topic_folders f JOIN topics t ON f.topic_id=t.id ORDER BY f.project_key",
        "SELECT r.external_id FROM records_fts JOIN records r ON r.id=records_fts.rowid "
        f"WHERE records_fts MATCH '{SEARCH_TERM}' ORDER BY r.external_id",
    )
    check = hashlib.sha256()
    with closing(sqlite_connection(path)) as conn:
        if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise RuntimeError("Invalid restored database")
        for statement in checks:
            for row in conn.execute(statement):
                check.update(json.dumps(row, ensure_ascii=True).encode())
                check.update(b"\n")
    return check.hexdigest()


def peak_rss_mib():
    if sys.platform != "win32":
        import resource
        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return round(rss / (1024**2 if sys.platform == "darwin" else 1024), 1)
    from ctypes import wintypes
    class Counters(ctypes.Structure):
        _fields_ = [("size",wintypes.DWORD),("faults",wintypes.DWORD)] + [
            (name,ctypes.c_size_t) for name in ("peak","working","peak_paged","paged","peak_nonpaged","nonpaged","swap","peak_swap")
        ]
    counts = Counters()
    counts.size = ctypes.sizeof(counts)
    ctypes.windll.kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    handle = ctypes.windll.kernel32.GetCurrentProcess()
    if not ctypes.windll.psapi.GetProcessMemoryInfo(wintypes.HANDLE(handle),ctypes.byref(counts),counts.size):
        raise ctypes.WinError()
    return round(counts.peak / 1024**2, 1)


def worker(directory, variant, level, age, keygen):
    with tempfile.TemporaryDirectory(dir=directory) as work:
        temp = Path(work)
        raw, encrypted, restored = (temp / n for n in ("payload", "cipher.age", "restored"))
        key = vault_crypto.identity_from_file(directory / "test.key")
        recipient = vault_crypto.recipient(keygen, key)
        begin = time.perf_counter()
        if variant == "logical":
            export_snapshot(directory / "input.db", raw, DEVICE)
        else:
            with closing(sqlite_connection(directory / "input.db")) as conn:
                conn.execute("VACUUM INTO ?", (str(raw),))
        vault_crypto.seal(raw, encrypted, age, recipient, level)
        sealed_at = time.perf_counter()
        vault_crypto.unseal(encrypted, restored, age, key)
        target = restored
        if variant == "logical":
            target = temp / "search.db"
            rebuild_database([restored], target)
        restored_at = time.perf_counter()
        if logical_check(target) != (directory / "expected").read_text(encoding="ascii"):
            raise RuntimeError("Restored contents, links or FTS query differ")
        return {
            "format":variant, "zstd_level":level, "raw_bytes":raw.stat().st_size,
            "encrypted_bytes":encrypted.stat().st_size,
            "prepare_s":round(sealed_at-begin,3), "restore_s":round(restored_at-sealed_at,3),
            "worker_peak_rss_mib":peak_rss_mib(), "verified":True
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--records",type=int,default=256)
    parser.add_argument("--levels",type=int,nargs="+",default=[3,12,19,22])
    parser.add_argument("--age",default="age")
    parser.add_argument("--keygen",default="age-keygen")
    parser.add_argument("--worker",nargs=3,metavar=("DIRECTORY","FORMAT","LEVEL"),help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.worker:
        directory, variant, level = args.worker
        print(json.dumps(worker(Path(directory),variant,int(level),args.age,args.keygen)))
        return
    if args.records < 1 or not all(1 <= level <= 22 for level in args.levels):
        parser.error("Use at least 1 record and Zstandard levels from 1 through 22.")
    age, keygen = shutil.which(args.age), shutil.which(args.keygen)
    if not age or not keygen:
        parser.error("Install age and age-keygen or pass explicit executable locations.")
    with tempfile.TemporaryDirectory(prefix="brain-benchmark-") as directory:
        root = Path(directory)
        generate(root, args.records)
        (root / "expected").write_text(logical_check(root / "input.db"),encoding="ascii")
        vault_crypto.create_key(root / "test.key", keygen)
        print(json.dumps({"records":args.records,"sqlite_bytes":(root/"input.db").stat().st_size,
                          "platform":sys.platform,"python":sys.version.split()[0],"sqlite":sqlite3.sqlite_version}),flush=True)
        for variant in ("logical","sqlite"):
            for level in args.levels:
                subprocess.run([sys.executable,str(Path(__file__).resolve()),"--worker",str(root),variant,str(level),
                                "--age",age,"--keygen",keygen],check=True)


if __name__ == "__main__":
    main()
