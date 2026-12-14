"""Store._read: the pooled read-only connections behind the recall hot path.

vec_knn / fts_search / get_chunk(s) / doc_root_content_hashes borrow an idle
read-only connection instead of opening one per call. These tests pin what
that must never cost: an idle reader must not pin the WAL, must see every new
commit, must not survive a restore swap, and must never write. Real Store on
tmp throughout.
"""
import os
import sqlite3
import threading

import pytest
import sqlite_vec

from mcpbrain import store as store_mod
from mcpbrain.store import Store, StoreRestoringError

DIM = 4


def _store(path, docs):
    s = Store(path, dim=DIM)
    s.init()
    with s._connect(write=True) as db:
        for i, (doc_id, text) in enumerate(docs):
            db.execute("INSERT INTO chunks(doc_id, text, content_hash, metadata, embedded) "
                       "VALUES(?,?,?,?,1)", (doc_id, text, f"h-{doc_id}", "{}"))
            rid = db.execute("SELECT rowid FROM chunks WHERE doc_id=?", (doc_id,)).fetchone()[0]
            db.execute("INSERT INTO fts_chunks(rowid, text) VALUES(?,?)", (rid, text))
            db.execute("INSERT INTO vec_chunks(rowid, embedding) VALUES(?,?)",
                       (rid, sqlite_vec.serialize_float32([float(i + 1)] * DIM)))
    return s


def _count_opens(monkeypatch):
    opened = []
    real = store_mod._open_db

    def spy(*a, **k):
        db = real(*a, **k)
        opened.append(k.get("read_only", a[1] if len(a) > 1 else False))
        return db
    monkeypatch.setattr(store_mod, "_open_db", spy)
    return opened


def test_recall_reads_reuse_one_connection(tmp_path, monkeypatch):
    s = _store(tmp_path / "brain.sqlite3", [("d1", "budget meeting"), ("d2", "roster")])
    opened = _count_opens(monkeypatch)
    for _ in range(5):
        assert s.vec_knn([1.0] * DIM, 2)
        assert s.fts_search("budget", 10)
        assert s.get_chunks(["d1", "d2"]).keys() == {"d1", "d2"}
        assert s.get_chunk("d1")["text"] == "budget meeting"
        s.doc_root_content_hashes(["d1"])
    assert opened == [True]          # one read-only connection, reused


def test_idle_reader_does_not_pin_the_wal(tmp_path):
    s = _store(tmp_path / "brain.sqlite3", [("d1", "alpha")])
    assert s.fts_search("alpha", 5)              # a reader now sits idle in the pool
    for i in range(20):
        with s._connect(write=True) as db:
            db.execute("INSERT INTO chunks(doc_id, text, content_hash, metadata) "
                       "VALUES(?,?,?,?)", (f"w{i}", "x" * 4000, f"hw{i}", "{}"))
    with s._connect() as db:
        busy, log, done = db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    assert busy == 0 and log == done
    assert os.path.getsize(f"{s.path}-wal") == 0


def test_reader_sees_every_new_commit(tmp_path):
    s = _store(tmp_path / "brain.sqlite3", [("d1", "alpha")])
    assert s.get_chunk("d2") is None
    with s._connect(write=True) as db:
        db.execute("INSERT INTO chunks(doc_id, text, content_hash, metadata) "
                   "VALUES('d2','beta','h2','{}')")
    assert s.get_chunk("d2")["text"] == "beta"


def test_pooled_reader_cannot_write(tmp_path):
    s = _store(tmp_path / "brain.sqlite3", [("d1", "alpha")])
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        with s._read() as db:
            db.execute("DELETE FROM chunks")
    assert s.get_chunk("d1") is not None


def test_restore_gate_closes_idle_readers_and_refuses_reads(tmp_path):
    live = _store(tmp_path / "brain.sqlite3", [("old", "alpha")])
    stage = _store(tmp_path / "stage.sqlite3", [("new", "beta")])
    with stage._connect() as db:
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    assert live.get_chunk("old") is not None     # pool now holds a reader on the old file
    idle = list(live._reader_pool()["idle"])
    assert idle
    with live.restoring_gate():
        assert live._reader_pool()["idle"] == []
        with pytest.raises(sqlite3.ProgrammingError):
            idle[0][0].execute("SELECT 1")       # closed before the swap
        with pytest.raises(StoreRestoringError):
            live.get_chunk("old")
        raw = sqlite3.connect(live.path)        # as backup._checkpoint_for_swap does
        assert raw.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
        raw.close()
        for suffix in ("-wal", "-shm"):
            if os.path.exists(f"{stage.path}{suffix}"):
                os.remove(f"{stage.path}{suffix}")
        os.replace(stage.path, live.path)
    assert live.get_chunk("old") is None
    assert live.get_chunk("new")["text"] == "beta"
    with live._connect() as db:
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_borrowed_reader_holds_the_restore_gate(tmp_path):
    s = _store(tmp_path / "brain.sqlite3", [("d1", "alpha")])
    with s._read():
        with pytest.raises(StoreRestoringError, match="still open"):
            with s.restoring_gate(timeout_s=0.05):
                pass
    with s.restoring_gate(timeout_s=1):
        pass


def test_file_replaced_outside_the_gate_is_not_read_stale(tmp_path):
    live = _store(tmp_path / "brain.sqlite3", [("old", "alpha")])
    other = _store(tmp_path / "other.sqlite3", [("new", "beta")])
    with other._connect() as db:
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    assert live.get_chunk("old") is not None
    with live._connect() as db:
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    for suffix in ("-wal", "-shm"):
        for p in (live.path, other.path):
            if os.path.exists(f"{p}{suffix}"):
                os.remove(f"{p}{suffix}")
    os.replace(other.path, live.path)
    assert live.get_chunk("old") is None
    assert live.get_chunk("new")["text"] == "beta"


def test_failed_read_discards_its_connection(tmp_path, monkeypatch):
    s = _store(tmp_path / "brain.sqlite3", [("d1", "alpha")])
    opened = _count_opens(monkeypatch)
    with pytest.raises(sqlite3.OperationalError):
        with s._read() as db:
            db.execute("SELECT nope FROM chunks")
    assert s._reader_pool()["idle"] == []
    assert s.get_chunk("d1") is not None
    assert len(opened) == 2


def test_concurrent_reads_share_a_bounded_pool(tmp_path):
    s = _store(tmp_path / "brain.sqlite3",
               [(f"d{i}", f"budget roster item {i}") for i in range(50)])
    errors = []

    def work():
        try:
            for _ in range(25):
                assert len(s.fts_search("budget", 10)) == 10
                assert len(s.vec_knn([1.0] * DIM, 5)) == 5
                assert len(s.get_chunks([f"d{i}" for i in range(50)])) == 50
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
    threads = [threading.Thread(target=work) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert errors == []
    assert 1 <= len(s._reader_pool()["idle"]) <= Store._READ_POOL_MAX
    assert s._gate_active == 0


_OLD_FTS_SQL = ("SELECT c.doc_id, bm25(fts_chunks) AS rank FROM fts_chunks "
                "JOIN chunks c ON c.rowid=fts_chunks.rowid "
                "WHERE fts_chunks MATCH ? ORDER BY rank LIMIT ?")


@pytest.mark.parametrize("query", [
    "budget",                         # AND path
    "budget roster",                  # AND path, two terms
    "the budget for easter zebra",    # AND finds nothing -> OR fallback
])
def test_fts_search_matches_the_join_first_query(tmp_path, query):
    words = ["budget", "roster", "easter", "the", "for", "meeting", "insurance"]
    docs = [(f"d{i}", " ".join(words[j] for j in range(len(words)) if (i >> j) & 1) or "x")
            for i in range(128)]
    s = _store(tmp_path / "brain.sqlite3", docs)
    got = s.fts_search(query, 10)
    and_q = store_mod._fts_match_query(query)
    with s._connect() as db:
        want = db.execute(_OLD_FTS_SQL, (and_q, 10)).fetchall()
        if not want:
            or_q = store_mod._fts_match_query(query, require_all=False)
            want = db.execute(_OLD_FTS_SQL, (or_q, 10)).fetchall()
    assert len(got) == 10
    assert sorted(r for _, r in got) == [r for _, r in got]
    # The same score at every position; rows tied on score may swap, so the
    # untied rows (score strictly better than the cut-off) must match exactly.
    assert [round(r, 9) for _, r in got] == [round(r["rank"], 9) for r in want]
    cut = round(want[-1]["rank"], 9)
    assert {d for d, r in got if round(r, 9) < cut} == \
        {r["doc_id"] for r in want if round(r["rank"], 9) < cut}


def test_recall_scans_the_vector_index_once(tmp_path, monkeypatch):
    """daemon.search's off-topic gate already ran vec_knn at hybrid_search's
    depth; hybrid_search reuses it instead of a second full vector scan, and
    the ranking is the same as a search that runs its own KNN."""
    from mcpbrain.daemon import Daemon, SingleWriterLock
    from mcpbrain.retrieval import hybrid_search

    monkeypatch.setenv("MCPBRAIN_HOME", str(tmp_path))
    s = _store(tmp_path / "brain.sqlite3",
               [(f"d{i}", f"budget roster item {i}") for i in range(30)])

    class _Emb:
        dim = DIM

        def embed_query(self, text):
            return [0.1] * DIM

    calls = []
    real_knn = s.vec_knn
    monkeypatch.setattr(s, "vec_knn", lambda qv, k: calls.append(k) or real_knn(qv, k))
    (tmp_path / "config.json").write_text('{"recall_max_distance": 100}')
    d = Daemon(s, _Emb(), services={}, lock=SingleWriterLock(tmp_path / "d.lock"))
    got = d.search("budget roster", 4)
    assert len(calls) == 1
    want = hybrid_search(s, _Emb(), "budget roster", 4, query_vec=[0.1] * DIM)
    assert [h["doc_id"] for h in got] == [h["doc_id"] for h in want]
