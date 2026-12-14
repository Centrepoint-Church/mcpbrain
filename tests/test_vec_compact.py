"""Store.compact_vec_index: repacking sparse vec0 chunks.

vec0 only fills its newest 1024-slot chunk and frees a chunk only once it is
empty, so deletes spread over old chunks leave them mostly empty while
vec_knn still reads every one. These tests build that shape on a real Store
and check compaction frees the chunks without changing a single vector or
KNN result.
"""
import random

import sqlite_vec

from mcpbrain.index import index_pending
from mcpbrain.store import Store

DIM = 4


def _store(tmp_path):
    s = Store(tmp_path / "brain.sqlite3", dim=DIM)
    s.init()
    return s


def _fill(s, n):
    """n embedded chunks with distinct vectors, written in one transaction
    (the per-call write_embedding path is the same vec0 INSERT, just slower)."""
    rng = random.Random(7)
    with s._connect(write=True) as db:
        for i in range(n):
            db.execute("INSERT INTO chunks(doc_id, text, content_hash, metadata, embedded) "
                       "VALUES(?,?,?,?,1)", (f"d{i}", f"text {i}", f"h{i}", "{}"))
            rid = db.execute("SELECT rowid FROM chunks WHERE doc_id=?", (f"d{i}",)).fetchone()[0]
            db.execute("INSERT INTO vec_chunks(rowid, embedding) VALUES(?,?)",
                       (rid, sqlite_vec.serialize_float32([rng.random() for _ in range(DIM)])))


def _drop_vectors(s, keep_every):
    """Delete the vectors of all but every `keep_every`-th chunk in the first
    two vec0 chunks: the scattered-delete shape churn leaves behind."""
    with s._connect(write=True) as db:
        rowids = [r[0] for r in db.execute(
            "SELECT rowid FROM vec_chunks_rowids WHERE chunk_id IN "
            "(SELECT chunk_id FROM vec_chunks_chunks ORDER BY chunk_id LIMIT 2)")]
        for i, rid in enumerate(sorted(rowids)):
            if i % keep_every:
                db.execute("DELETE FROM vec_chunks WHERE rowid=?", (rid,))


def _chunks(s):
    with s._connect() as db:
        return db.execute("SELECT count(*) FROM vec_chunks_chunks").fetchone()[0]


def _vectors(s):
    with s._connect() as db:
        return {r[0]: bytes(r[1]) for r in db.execute(
            "SELECT rowid, embedding FROM vec_chunks WHERE rowid IN "
            "(SELECT rowid FROM vec_chunks_rowids)")}


def _knn(s):
    return [s.vec_knn(q, 25) for q in ([1, 0, 0, 0], [0.2, 0.9, 0.1, 0.4], [0.5] * 4)]


def test_compaction_frees_sparse_chunks_and_changes_no_vector(tmp_path):
    s = _store(tmp_path)
    _fill(s, 3000)                       # chunks 1, 2 full; chunk 3 partial
    _drop_vectors(s, keep_every=10)      # chunks 1, 2 now ~10% live
    assert _chunks(s) == 3
    before_vecs, before_knn = _vectors(s), _knn(s)

    moved = s.compact_vec_index()

    assert moved == len(before_vecs) - 952   # every live row of chunks 1, 2
    assert _chunks(s) == 2               # the live rows now fit in two chunks
    assert _vectors(s) == before_vecs
    assert _knn(s) == before_knn
    with s._connect() as db:
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_compaction_is_a_noop_on_a_dense_index(tmp_path):
    s = _store(tmp_path)
    _fill(s, 2100)
    assert s.compact_vec_index() == 0
    assert _chunks(s) == 3


def test_compaction_respects_max_rows(tmp_path):
    s = _store(tmp_path)
    _fill(s, 3000)
    _drop_vectors(s, keep_every=10)      # ~103 live rows in each of chunks 1, 2
    moved = s.compact_vec_index(max_rows=150)
    assert 0 < moved <= 150
    assert _chunks(s) == 3               # one victim moved, the other left
    assert s.compact_vec_index() > 0     # the next call finishes the job
    assert _chunks(s) == 2


def test_read_only_store_never_compacts(tmp_path):
    s = _store(tmp_path)
    _fill(s, 3000)
    _drop_vectors(s, keep_every=10)
    ro = Store(tmp_path / "brain.sqlite3", dim=DIM, read_only=True)
    assert ro.compact_vec_index() == 0
    assert _chunks(s) == 3


def test_index_pending_compacts_the_vec_index(tmp_path, monkeypatch):
    monkeypatch.setenv("MCPBRAIN_HOME", str(tmp_path))
    s = _store(tmp_path)
    _fill(s, 3000)
    _drop_vectors(s, keep_every=10)

    class _Embedder:
        def embed_passages(self, texts):
            return [[1.0, 0, 0, 0] for _ in texts]

    index_pending(s, _Embedder(), home=str(tmp_path))
    assert _chunks(s) == 2


def test_section_brackets_each_victim_and_is_skipped_when_dense(tmp_path):
    """index_pending passes its bulk_section: held per victim move, never for
    the triage read, so a dense index never queues for the bulk lock."""
    from contextlib import contextmanager
    entered = []

    @contextmanager
    def section():
        entered.append(1)
        yield

    s = _store(tmp_path)
    _fill(s, 3000)
    assert s.compact_vec_index(section=section) == 0 and entered == []
    _drop_vectors(s, keep_every=10)
    s.compact_vec_index(section=section)
    assert len(entered) == 2             # one per victim chunk
