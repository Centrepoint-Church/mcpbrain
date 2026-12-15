"""mcpbrain.vec_matrix: the daemon's in-memory vector scan must return exactly
what the vec0 scan returns (same doc_ids, same order, same distances), on a
real Store, through inserts, updates, deletes, compaction moves, orphaned
vectors and duplicate vectors (ties), and must never answer from a stale or
foreign state."""
import random
import threading

import sqlite_vec

from mcpbrain import vec_matrix
from mcpbrain.store import Store

DIM = 8


def _store(tmp_path, name="brain.sqlite3"):
    s = Store(tmp_path / name, dim=DIM)
    s.init()
    return s


def _vec(rng):
    return [rng.uniform(-1, 1) for _ in range(DIM)]


def _insert(s, rng, start, n, *, dup_pool=None):
    """n chunks + vectors in one transaction. A dup_pool makes ~1/3 of the
    vectors exact copies of earlier ones, so distances tie."""
    with s._connect(write=True) as db:
        for i in range(start, start + n):
            db.execute("INSERT INTO chunks(doc_id, text, content_hash, metadata, embedded) "
                       "VALUES(?,?,?,?,1)", (f"d{i}", f"text {i}", f"h{i}", "{}"))
            rid = db.execute("SELECT rowid FROM chunks WHERE doc_id=?", (f"d{i}",)).fetchone()[0]
            if dup_pool and rng.random() < 0.33:
                v = rng.choice(dup_pool)
            else:
                v = _vec(rng)
                if dup_pool is not None:
                    dup_pool.append(v)
            db.execute("INSERT INTO vec_chunks(rowid, embedding) VALUES(?,?)",
                       (rid, sqlite_vec.serialize_float32(v)))


def _rowids(s):
    with s._connect() as db:
        return [r[0] for r in db.execute("SELECT rowid FROM vec_chunks_rowids")]


def _matrix(s):
    s.enable_vec_matrix()
    s._vmatrix.build_now()
    return s._vmatrix


def _same(s, vm, rng, queries=12, ks=(1, 7, 100)):
    for _ in range(queries):
        q = _vec(rng)
        for k in ks:
            want = s._vec_knn_sqlite(q, k)
            got = vm.knn(q, k)
            assert got is not None, "matrix fell back"
            assert got == want


def test_identical_through_inserts_updates_deletes_and_compaction(tmp_path):
    rng = random.Random(11)
    s = _store(tmp_path)
    pool = []
    _insert(s, rng, 0, 2500, dup_pool=pool)
    vm = _matrix(s)
    _same(s, vm, rng)
    n = 2500
    for step in range(8):
        rids = _rowids(s)
        # updates through the real write path (DELETE + INSERT in vec0)
        for rid in rng.sample(rids, 40):
            v = rng.choice(pool) if rng.random() < 0.3 else _vec(rng)
            s.write_embedding(rid, v)
        # deletes of whole chunks (vector + chunk row)
        with s._connect() as db:
            docs = [r[0] for r in db.execute(
                "SELECT doc_id FROM chunks ORDER BY random() LIMIT 60")]
        s.delete_chunks(docs)
        # a vector dropped but its chunk kept (write_embedding(vector=None))
        s.write_embedding(rng.choice(_rowids(s)), None)
        _insert(s, rng, n, 150, dup_pool=pool)
        n += 150
        if step % 3 == 2:
            s.compact_vec_index()        # moves: same rowid + vector, new slot
        _same(s, vm, rng, queries=4)
    assert vm.stats["fallbacks"] == 0
    assert vm.stats["deltas"] > 0


def test_ties_follow_vec0_chunk_and_slot_order(tmp_path):
    """Many copies of a few vectors spread over several vec0 chunks: the
    order among equal distances is vec0's (chunk_id asc, slot desc)."""
    rng = random.Random(3)
    s = _store(tmp_path)
    pool = [_vec(rng) for _ in range(3)]
    with s._connect(write=True) as db:
        for i in range(3500):
            db.execute("INSERT INTO chunks(doc_id, text, content_hash, metadata, embedded) "
                       "VALUES(?,?,?,?,1)", (f"d{i}", "t", f"h{i}", "{}"))
            rid = db.execute("SELECT rowid FROM chunks WHERE doc_id=?", (f"d{i}",)).fetchone()[0]
            db.execute("INSERT INTO vec_chunks(rowid, embedding) VALUES(?,?)",
                       (rid, sqlite_vec.serialize_float32(pool[i % 3])))
    # churn the slots so chunk/slot order is not rowid order
    rids = _rowids(s)
    for rid in rng.sample(rids, 300):
        s.write_embedding(rid, pool[rng.randrange(3)])
    vm = _matrix(s)
    for q in pool + [_vec(rng)]:
        for k in (1, 50, 1200, 4096):
            assert vm.knn(q, k) == s._vec_knn_sqlite(q, k)


def test_orphan_vector_takes_a_slot_then_is_dropped(tmp_path):
    """vec_knn joins chunks after vec0 picks k rows: a vector whose chunk row
    is gone occupies a slot and is dropped. The matrix does the same."""
    rng = random.Random(5)
    s = _store(tmp_path)
    _insert(s, rng, 0, 300)
    q = _vec(rng)
    nearest = s._vec_knn_sqlite(q, 1)[0][0]
    vm = _matrix(s)
    with s._connect(write=True) as db:
        db.execute("DELETE FROM chunks WHERE doc_id=?", (nearest,))
    want = s._vec_knn_sqlite(q, 10)
    assert len(want) == 9
    assert vm.knn(q, 10) == want


def test_large_delta_falls_back_then_background_catches_up(tmp_path, monkeypatch):
    monkeypatch.setattr(vec_matrix, "INLINE_MAX_ENTRIES", 10)
    rng = random.Random(9)
    s = _store(tmp_path)
    _insert(s, rng, 0, 500)
    vm = _matrix(s)
    _insert(s, rng, 500, 200)
    q = _vec(rng)
    assert vm.knn(q, 20) is None or vm.knn(q, 20) == s._vec_knn_sqlite(q, 20)
    assert s.vec_knn(q, 20) == s._vec_knn_sqlite(q, 20)   # Store falls back
    if vm._bg is not None:
        vm._bg.join(10)
    assert vm.knn(q, 20) == s._vec_knn_sqlite(q, 20)


def test_refresh_applies_writes_and_rebuilds_a_big_overlay(tmp_path, monkeypatch):
    monkeypatch.setattr(vec_matrix, "OVERLAY_MAX", 50)
    rng = random.Random(13)
    s = _store(tmp_path)
    _insert(s, rng, 0, 400)
    vm = _matrix(s)
    _insert(s, rng, 400, 30)
    s.refresh_vec_matrix()
    assert len(vm._snap.ov_rowids) == 30 and vm.stats["builds"] == 1
    _insert(s, rng, 430, 40)
    s.refresh_vec_matrix()                 # overlay would be 70 > 50: rebuild
    assert vm.stats["builds"] == 2 and len(vm._snap.ov_rowids) == 0
    _same(s, vm, rng, queries=3)


def test_pruned_log_past_the_snapshot_rebuilds(tmp_path):
    rng = random.Random(17)
    s = _store(tmp_path)
    _insert(s, rng, 0, 200)
    vm = _matrix(s)
    _insert(s, rng, 200, 100)
    assert s.prune_vec_changelog(keep=5) > 0
    q = _vec(rng)
    assert vm.knn(q, 10) is None           # cannot apply a gap: rebuild
    vm._bg.join(10)
    assert vm.knn(q, 10) == s._vec_knn_sqlite(q, 10)
    with s._connect() as db:
        assert db.execute("SELECT count(*) FROM vec_chunks_changelog").fetchone()[0] == 5


def test_prune_never_empties_the_log_and_skips_under_budget(tmp_path):
    rng = random.Random(19)
    s = _store(tmp_path)
    assert s.prune_vec_changelog(keep=1) == 0      # empty log
    _insert(s, rng, 0, 10)
    assert s.prune_vec_changelog() == 0             # under the default budget
    s.prune_vec_changelog(keep=1)
    with s._connect() as db:
        assert db.execute("SELECT count(*) FROM vec_chunks_changelog").fetchone()[0] == 1


def test_restore_gate_drops_the_matrix(tmp_path):
    rng = random.Random(23)
    s = _store(tmp_path)
    _insert(s, rng, 0, 100)
    vm = _matrix(s)
    with s.restoring_gate():
        assert vm._snap is None
    assert vm._snap is None


def test_a_replaced_file_is_never_answered_from_the_old_matrix(tmp_path):
    """A swap that bypassed the gate: the file identity no longer matches."""
    import os
    rng = random.Random(29)
    s = _store(tmp_path)
    _insert(s, rng, 0, 100)
    vm = _matrix(s)
    other = _store(tmp_path, "other.sqlite3")
    _insert(other, random.Random(31), 0, 100)
    for suffix in ("-wal", "-shm"):
        for p in (tmp_path / ("brain.sqlite3" + suffix),):
            if p.exists():
                p.unlink()
    with other._connect() as db:
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    os.replace(tmp_path / "other.sqlite3", tmp_path / "brain.sqlite3")
    s._drop_readers()
    q = _vec(rng)
    assert vm.knn(q, 5) is None
    vm._bg.join(10)
    assert vm.knn(q, 5) == s._vec_knn_sqlite(q, 5)


def test_missing_triggers_fall_back(tmp_path):
    rng = random.Random(37)
    s = _store(tmp_path)
    _insert(s, rng, 0, 100)
    vm = _matrix(s)
    with s._connect(write=True) as db:
        db.execute("DROP TRIGGER vec_chunks_changelog_ad")
    q = _vec(rng)
    assert vm.knn(q, 5) is None
    assert s.vec_knn(q, 5) == s._vec_knn_sqlite(q, 5)


def test_kill_switch_drops_and_falls_back(tmp_path):
    rng = random.Random(41)
    s = _store(tmp_path)
    _insert(s, rng, 0, 100)
    on = {"v": True}
    s.enable_vec_matrix(enabled=lambda: on["v"])
    vm = s._vmatrix
    vm.build_now()
    q = _vec(rng)
    assert vm.knn(q, 5) == s._vec_knn_sqlite(q, 5)
    on["v"] = False
    vm._enabled_cache = (0.0, True)       # expire the 30s cache
    assert vm.knn(q, 5) is None and vm._snap is None
    assert s.vec_knn(q, 5) == s._vec_knn_sqlite(q, 5)


def test_lazy_first_build_and_no_matrix_unless_enabled(tmp_path):
    rng = random.Random(43)
    s = _store(tmp_path)
    _insert(s, rng, 0, 100)
    assert getattr(s, "_vmatrix", None) is None      # MCP server / CLI handle
    s.refresh_vec_matrix()                           # no-op without a matrix
    s.enable_vec_matrix()
    q = _vec(rng)
    assert s.vec_knn(q, 5) == s._vec_knn_sqlite(q, 5)   # first call: SQLite
    s._vmatrix._bg.join(10)
    assert s._vmatrix._snap is not None
    assert s._vmatrix.knn(q, 5) == s._vec_knn_sqlite(q, 5)


def test_concurrent_readers_and_a_writer(tmp_path):
    rng = random.Random(47)
    s = _store(tmp_path)
    _insert(s, rng, 0, 1500)
    vm = _matrix(s)
    errors = []

    def reader(seed):
        r = random.Random(seed)
        for _ in range(30):
            q = _vec(r)
            got = vm.knn(q, 30)
            if got is None:
                continue
            # The writer may commit between the two calls; compare only when
            # the store did not move.
            want = s._vec_knn_sqlite(q, 30)
            again = vm.knn(q, 30)
            if again is not None and again != want and got == again:
                errors.append((q, got, want))

    def writer():
        w = random.Random(53)
        for i in range(10):
            _insert(s, w, 5000 + i * 20, 20)

    ts = [threading.Thread(target=reader, args=(i,)) for i in range(4)]
    ts.append(threading.Thread(target=writer))
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert not errors
    _same(s, vm, rng, queries=5)


def test_index_pending_refreshes_the_matrix(tmp_path, monkeypatch):
    from mcpbrain.index import index_pending
    monkeypatch.setenv("MCPBRAIN_HOME", str(tmp_path))
    rng = random.Random(59)
    s = _store(tmp_path)
    _insert(s, rng, 0, 50)
    vm = _matrix(s)
    with s._connect(write=True) as db:
        db.execute("INSERT INTO chunks(doc_id, text, content_hash, metadata, embedded) "
                   "VALUES('new', 'brand new text', 'hn', '{}', 0)")

    class _Embedder:
        def embed_passages(self, texts):
            return [[0.5] * DIM for _ in texts]

    index_pending(s, _Embedder(), home=str(tmp_path))
    assert vm._snap.seq > 0 and len(vm._snap.ov_rowids) == 1
    assert vm.knn([0.5] * DIM, 1)[0][0] == "new"
