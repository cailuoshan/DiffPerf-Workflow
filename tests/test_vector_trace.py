import sqlite3
import unittest

from diffperf.vector_trace import analyze


class VectorTraceTest(unittest.TestCase):
    def setUp(self):
        db = self.db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript("""
        CREATE TABLE PldmFetch(stamp,rank,address);
        INSERT INTO PldmFetch VALUES(1,1,1234),(1,2,1238);
        CREATE TABLE PldmCommit(snfirst,instcount,stamp);
        INSERT INTO PldmCommit VALUES(257,1,20);
        CREATE TABLE VecDispatch(id INTEGER PRIMARY KEY,sn,uop,robtag,pdest,stamp,site,info,src_0);
        CREATE TABLE VecReady(id INTEGER PRIMARY KEY,sn,uop,robtag,pdest,stamp,site,info);
        CREATE TABLE VecPipe(id INTEGER PRIMARY KEY,sn,uop,robtag,pdest,stamp,site,info);
        INSERT INTO VecPipe VALUES(NULL,258,0,0,0,8,'Issue',1);
        """)
        for tag in (4, 5):
            db.execute("INSERT INTO VecDispatch VALUES(NULL,257,0,9,?,3,'Enqueue',262144,4100)", (tag,))
            db.execute("INSERT INTO VecReady VALUES(NULL,257,0,9,?,5,'Change',257)", (tag,))
            for t,site,info in [(6,'Issue',6),(7,'Issue',1),(9,'Execute',5),(10,'Result',1),(13,'Writeback',0)]:
                db.execute("INSERT INTO VecPipe VALUES(NULL,257,0,9,?,?,?,?)", (tag,t,site,info))

    def test_splits_and_stalls(self):
        events = []
        out = analyze(self.db, events.append)
        self.assertEqual(out["coverage"],dict(complete=2, keys=2, outside_or_squashed_events=1))
        self.assertEqual(out["hotspots"][0][1]["read_conflicts"], 2)
        self.assertEqual(events[0]["sources"], [(4,4)])
        self.assertEqual(events[0]["changes"], [(5,1,1,0)])

    def test_duplicate_incomplete_and_late(self):
        self.db.execute("INSERT INTO VecPipe VALUES(NULL,257,0,9,5,12,'Execute',5)")
        self.db.execute("UPDATE VecPipe SET stamp=24 WHERE site='Writeback'")
        stats = analyze(self.db)["coverage"]
        self.assertEqual(stats["ambiguous_or_incomplete"],1)
        self.assertEqual(stats["order_mismatch"],1)

    def test_bad_commit(self):
        self.db.execute("UPDATE PldmCommit SET instcount=3")
        with self.assertRaises(ValueError):
            analyze(self.db)

    def test_typed_wakeup_and_ambiguity(self):
        from diffperf.vector_trace import link_wakeups
        writer = dict(sn=10, uop=0, rob=3, dest=9, writes=8, result=12, memory=True)
        reader = dict(sn=10, uop=1, writes=0, memory=False, ready=0,
                      sources=[(4,9),(8,9),(8,9),(8,9),(8,9)],
                      changes=[(12,31,31,4)], enqueue=5, issue=14)
        link_wakeups([reader, writer])
        self.assertEqual([p["src"] for p in reader["producers"]], [1,3])
        link_wakeups([writer, reader, dict(writer, sn=9)])
        self.assertEqual(reader["producers"], [])
        reader["changes"].append((13, 0, 0, 0))
        link_wakeups([reader, writer])
        self.assertEqual(reader["producers"], [])
