import hashlib
import json
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from brain import db, facts
from brain.connectors.base import Record
from brain.vault_snapshot import export_snapshot, rebuild_database, validate_snapshot


TIME = "2026-01-01T11:30:00Z"


class VaultSnapshotTest(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        self.root = Path(self.scratch.name)
        self.view = self.root / "search.db"

    def device(self, device, chats):
        source = self.root / (device + ".db")
        with closing(db.connect(str(source))) as conn:
            for ext, body in chats:
                db.upsert(conn, Record("codex", ext, "Fixture", body, TIME))
            conn.commit()
        snapshot = self.root / (device + ".ndjson")
        export_snapshot(source, snapshot, device)
        return source, snapshot

    def test_private_deterministic_export_and_committed_wal_data(self):
        source, snapshot = self.device("mac", [("one","first committed marker")])
        with closing(db.connect(str(source))) as conn:
            db.set_cursor(conn, "notion", "example-cursor-excluded")
            db.set_file_state(conn, "example-filename-excluded", 123, 8)
            conn.execute("UPDATE records SET summary_error='example-error-excluded'")
            conn.commit()
            db.upsert(conn, Record("codex", "two", "Later", "not yet committed", TIME))
            digest = export_snapshot(source, snapshot, "mac")
            raw = snapshot.read_bytes()
            self.assertEqual(digest, hashlib.sha256(raw).hexdigest())
            self.assertEqual(validate_snapshot(snapshot, "mac"), "mac")
            self.assertNotIn(b"excluded", raw)
            self.assertNotIn(b"not yet committed", raw)
            again = self.root / "same.ndjson"
            self.assertEqual(export_snapshot(source, again, "mac"), digest)
            conn.commit()
            self.assertNotEqual(export_snapshot(source,snapshot,"mac"), digest)
            self.assertIn(b"not yet committed", snapshot.read_bytes())

    def test_dedup_conflicts_stable_ids_and_search(self):
        _, a = self.device("mac", [("a","Mac marker"),("shared","Shared transcript"),("conflict","North location")])
        _, b = self.device("windows", [("b","Windows marker"),("shared","Shared transcript"),("conflict","South location")])
        self.assertEqual(rebuild_database([a,b], self.view)["records"], 5)
        with closing(db.connect(str(self.view))) as conn:
            ids = list(conn.execute("SELECT id FROM records ORDER BY id"))
            first = [r[0] for r in ids]
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM vault_record_origins").fetchone()[0], 6)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM records_fts WHERE records_fts MATCH 'transcript'").fetchone()[0],1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM records_fts WHERE records_fts MATCH 'location'").fetchone()[0],2)
            self.assertEqual(conn.execute("SELECT count(*) FROM records WHERE title LIKE '%[windows]%'").fetchone()[0],1)
        rebuild_database([b,a], self.view)
        with closing(db.connect(str(self.view))) as conn:
            self.assertEqual(first, [r[0] for r in conn.execute("SELECT id FROM records ORDER BY id")])

    def test_facts_links_replacements_and_manual_unlink(self):
        source, snapshot = self.device("mac", [("one","blue fixture")])
        with closing(db.connect(str(source))) as conn:
            rid = conn.execute("SELECT id FROM records").fetchone()[0]
            project = facts.get_or_create_topic(conn,"Parent","project",TIME)
            topic = facts.get_or_create_topic(conn,"Child","area",TIME,parent="Parent")
            facts.add_alias(conn, topic["id"], "Fixture alias")
            old = facts.add_fact(conn, topic["id"], "decision","original decision",TIME,"model",record_id=rid,now=TIME)
            new = facts.add_fact(conn, topic["id"], "decision","replacement decision",TIME,"human",now=TIME)
            facts.change_status(conn,old,"replaced",replaced_by=new,closed_at=TIME,now=TIME)
            conn.execute("INSERT INTO topic_folders VALUES (?,?,?)", ("blue",project["id"],TIME))
            conn.execute("INSERT INTO topic_folders VALUES (?,NULL,?)", ("unlinked",TIME))
            conn.execute("""INSERT INTO fact_candidates(record_id,topic,topic_kind,type,text,valid_from) VALUES(?,?,?,?,?,?)""",
                         (rid,"Child","area","decision","candidate fixture",TIME))
            conn.commit()
        export_snapshot(source,snapshot,"mac")
        rebuild_database([snapshot],self.view)
        with closing(db.connect(str(self.view))) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM facts").fetchone()[0],2)
            self.assertEqual(conn.execute("SELECT count(*) FROM facts_fts WHERE facts_fts MATCH 'replacement'").fetchone()[0],1)
            self.assertEqual(conn.execute("SELECT count(*) FROM facts_fts WHERE facts_fts MATCH 'original'").fetchone()[0],0)
            self.assertEqual(conn.execute("SELECT b.text FROM facts a JOIN facts b ON b.id=a.replaced_by").fetchone()[0],"replacement decision")
            self.assertEqual(conn.execute("SELECT r.body FROM fact_sources s JOIN records r ON r.id=s.record_id").fetchone()[0],"blue fixture")
            self.assertEqual(conn.execute("SELECT r.body FROM fact_candidates c JOIN records r ON r.id=c.record_id").fetchone()[0],"blue fixture")
            child = facts.find_topic(conn,"Fixture alias")
            self.assertEqual(facts.get_topic(conn,child["parent_id"])["name"],"Parent")
            self.assertIsNone(conn.execute("SELECT topic_id FROM topic_folders WHERE project_key='unlinked'").fetchone()[0])

    def test_corrupt_or_wrong_device_preserves_previous_database(self):
        _, a = self.device("mac", [("one","good marker")])
        rebuild_database([a], self.view)
        with self.assertRaises(ValueError):
            validate_snapshot(a,"windows")
        with self.assertRaises(ValueError):
            rebuild_database([a,a],self.view)
        a.write_bytes(a.read_bytes()[:-15])
        with self.assertRaises(ValueError):
            rebuild_database([a],self.view)
        with closing(db.connect(str(self.view))) as conn:
            self.assertEqual(conn.execute("SELECT body FROM records").fetchone()[0],"good marker")

    def test_manual_edits_converge_and_preserve_writes_since_export(self):
        source, a = self.device("mac", [("one","a")])
        other_source, b = self.device("windows", [("other","Original content")])
        windows = self.root / "windows-search.db"
        rebuild_database([a,b], self.view, device_id="mac")
        rebuild_database([a,b], windows, device_id="windows")
        with self.assertRaisesRegex(ValueError,"existing collection"):
            rebuild_database([a],source)
        with self.assertRaisesRegex(ValueError,"local collection"):
            export_snapshot(self.view,self.root/"reflected.ndjson","windows")
        with closing(db.connect(str(self.view))) as conn:
            facts.remember(conn,"A manual decision","First","decision",now=TIME)
            mac_fact = conn.execute("SELECT id FROM facts").fetchone()[0]
            conn.execute("UPDATE records SET summary='From Mac' WHERE external_id='other'")
            conn.commit()
        with closing(db.connect(str(windows))) as conn:
            facts.remember(conn,"Windows decision","Second","decision",now=TIME)
            win_fact = conn.execute("SELECT id FROM facts").fetchone()[0]
            self.assertNotEqual(mac_fact, win_fact)
        export_snapshot(source,a,"mac",edit_db_path=self.view)
        export_snapshot(other_source,b,"windows",edit_db_path=windows)
        # A writer commits after export and before the merge acquires its write lock.
        with closing(db.connect(str(self.view))) as conn:
            facts.change_status(conn,mac_fact,"done",now=TIME)
            conn.execute("DELETE FROM records WHERE external_id='one'")
            conn.commit()
        with closing(db.connect(str(other_source))) as conn:
            db.upsert(conn,Record("codex","other","Fixture","Updated transcript",TIME))
            conn.commit()
        export_snapshot(other_source,b,"windows",edit_db_path=windows)
        rebuild_database([a,b],self.view,device_id="mac")
        export_snapshot(source,a,"mac",edit_db_path=self.view)
        self.assertNotIn(b"Windows decision",a.read_bytes())
        self.assertEqual(validate_snapshot(a,"mac"),"mac")
        # A newly provisioned computer sees both sides; replays remain idempotent.
        for view, device in ((windows,"windows"),(self.view,"mac"),(self.root/"fresh.db","new")):
            rebuild_database([a,b],view,device_id=device)
            with closing(db.connect(str(view))) as conn:
                self.assertEqual(conn.execute("SELECT count(*) FROM facts").fetchone()[0],2)
                self.assertEqual(conn.execute("SELECT status FROM facts WHERE id=?",(mac_fact,)).fetchone()[0],"done")
                self.assertEqual(conn.execute("SELECT count(*) FROM records").fetchone()[0],1)
                self.assertEqual(tuple(conn.execute("SELECT body,summary FROM records").fetchone()),
                                 ("Updated transcript","From Mac"))
                self.assertEqual(conn.execute("SELECT count(*) FROM facts_fts WHERE facts_fts MATCH 'Windows'").fetchone()[0],1)

    def test_concurrent_same_field_and_disjoint_fields_converge(self):
        mac_source, a = self.device("mac", [("one","First turn")])
        win_source, b = self.device("windows", [])
        original = self.root / "initial.ndjson"
        original.write_bytes(a.read_bytes())
        for source, snapshot, device in ((mac_source,a,"mac"),(win_source,b,"windows")):
            view = self.root / (device+"-edits.db")
            # Both devices edit from the same published state without contacting one another.
            rebuild_database([original,b],view,device_id=device)
            with closing(db.connect(str(view))) as conn:
                initial_id = conn.execute("SELECT id FROM records").fetchone()[0]
                conn.execute("UPDATE records SET summary=?,ai_title=CASE WHEN ?='mac' THEN 'Manual title' ELSE ai_title END",
                             (device,device))
                conn.commit()
            export_snapshot(source,snapshot,device,edit_db_path=view)
        with closing(db.connect(str(mac_source))) as conn:
            db.upsert(conn,Record("codex","one","Fixture","New turn",TIME))
            conn.commit()
        export_snapshot(mac_source,a,"mac",edit_db_path=self.root/"mac-edits.db")
        for order in ([a,b],[b,a]):
            rebuild_database(order,self.view)
            with closing(db.connect(str(self.view))) as conn:
                self.assertEqual(tuple(conn.execute("SELECT id,body,summary,ai_title FROM records").fetchone()),
                                 (initial_id,"New turn","windows","Manual title"))

    def test_rehashed_dangling_reference_is_rejected(self):
        _, snapshot = self.device("mac", [("chat","marker")])
        rows = [json.loads(line) for line in snapshot.read_bytes().splitlines()]
        rows.insert(-1,["topic_aliases","dangling",876])
        rows[-1][1]["topic_aliases"] += 1
        enc = lambda row: json.dumps(row,separators=(",",":"),sort_keys=True).encode() + b"\n"
        payload = b"".join(map(enc,rows[:-1]))
        rows[-1][2] = hashlib.sha256(payload).hexdigest()
        snapshot.write_bytes(payload + enc(rows[-1]))
        with self.assertRaisesRegex(ValueError,"references"):
            validate_snapshot(snapshot,"mac")

    def test_mailbox_identity(self):
        snapshots = []
        for device, account in (("a","left@example.test"),("b","right@example.test"),("c","left@example.test")):
            source, snap = self.device(device, [])
            with closing(db.connect(str(source))) as conn:
                db.upsert(conn,Record("yandex_mail","inbox:1","mail","same body",TIME))
                conn.commit()
            export_snapshot(source,snap,device,accounts={"yandex_mail":account})
            self.assertNotIn(account.encode(), snap.read_bytes())
            snapshots.append(snap)
        self.assertEqual(rebuild_database(snapshots,self.view)["records"],2)
