"""In-memory vector scan for the daemon's recall path (Store.vec_knn).

`Store.vec_knn` is a sqlite-vec vec0 brute-force scan: every call reads every
vector (~0.39 GB on a 256k-chunk store) through SQLite pages, 0.1-0.4 s a call
and mostly pread copies under concurrent recalls. This module keeps the same
vectors in one float32 numpy matrix per daemon process and answers the same
query with a matrix-vector product, returning EXACTLY what vec_knn returns:
the same doc_ids, in the same order, with the same distances.

How the result is made identical (sqlite-vec 0.1.x, read from its source):

- vec0 here is declared `float[dim]` with no distance_metric, so the metric is
  L2: distance = sqrt(sum((v - q)^2)) computed in float32 by
  `distance_l2_sqr_float` (NEON/AVX or scalar, whatever the build has).
- The matrix scan only SELECTS CANDIDATES: approximate squared distances
  (|v|^2 - 2 v.q + |q|^2, float32) and every row within a rounding-error
  margin of the k-th smallest. The margin bounds the float32 error of both
  computations, so every row of the true top k is a candidate.
- Each candidate's distance is then computed by sqlite-vec itself
  (`vec_distance_l2`, the same `distance_l2_sqr_float`, on the same float32
  bytes), so distances are bit-identical to vec0's.
- Ties (identical vectors are common: duplicate chunks) are ordered as vec0
  orders them: vec0 scans its chunks in chunk_id order, keeps the earlier
  chunk's row on a tie when merging, and within one chunk picks the HIGHER
  slot first (min_idx compares with <=). The key is therefore
  (distance, chunk_id, -chunk_offset), read for the candidates from
  vec_chunks_rowids at query time.
- vec_knn joins chunks AFTER vec0 picks its k rows, so a vector whose chunk
  row is gone takes a slot and is then dropped. The same is done here: top k
  over every vector, then rows with no chunk are dropped.

Freshness: triggers on vec0's own shadow table `vec_chunks_rowids` (created by
Store.init) append every inserted / updated / deleted vector rowid to
`vec_chunks_changelog`. Each query reads the log's newest seq; a snapshot
that is behind applies the delta first (small deltas inline, large ones in a
background refresh while the query falls back to SQLite). The candidates'
distances, positions and doc_ids are read in ONE read transaction that also
re-checks the seq, so a result never mixes two states: a write that lands
mid-query makes the query retry. Nothing stale is ever returned, and a
deleted chunk can never appear.

Memory: one immutable snapshot per process, swapped atomically: the base
matrix (n x dim float32), its row norms and rowids, plus a small overlay for
vectors written since the base was built and a list of superseded base rows.
A compaction move (same rowid, same vector, new slot) changes nothing in the
matrix. When the overlay grows past OVERLAY_MAX the base is rebuilt in the
background. A build reads vec0's shadow tables chunk by chunk into a
preallocated array (no transient copy of the whole matrix).

Anything unexpected (missing triggers, a shadow layout this code does not
know, a restored file) makes `knn` return None and Store.vec_knn uses the
SQLite scan: the matrix is an accelerator, never a second source of truth.
"""
from __future__ import annotations

import logging
import threading
import time

import numpy as np

log = logging.getLogger(__name__)

CHANGELOG = "vec_chunks_changelog"
TRIGGERS = ("vec_chunks_changelog_ai", "vec_chunks_changelog_au",
            "vec_chunks_changelog_ad")

# vec0 refuses k above this (SQLITE_VEC_VEC0_K_MAX); let it raise its own error.
K_MAX = 4096
# Log entries a query may apply inline before it hands the delta to a
# background refresh and answers from SQLite instead. One vector write logs
# two or three entries (the rowids INSERT, its UPDATE; a DELETE logs one).
INLINE_MAX_ENTRIES = 3000
# Vectors written since the base was built that the snapshot carries in its
# overlay before the base is rebuilt.
OVERLAY_MAX = 20000
# A refresh that finds more distinct changed rowids than this rebuilds.
DELTA_MAX = 60000
# Bound variables per IN list / distance statement.
_BATCH = 500
_U = 2.0 ** -24          # float32 unit roundoff
_ENABLED_TTL_S = 30.0
_FAIL_BACKOFF_S = 600.0


class Unsupported(RuntimeError):
    """The store's vec0 layout or change log is not what this module reads."""


class _Snapshot:
    """Immutable once published; a refresh builds a new one."""

    __slots__ = ("vecs", "norm2", "rowids", "sorted_rowids", "sorted_pos",
                 "dead", "ov_vecs", "ov_norm2", "ov_rowids", "seq", "ident",
                 "root", "max_norm", "dim", "built_at")

    @property
    def live(self) -> int:
        return len(self.rowids) - len(self.dead) + len(self.ov_rowids)


class VecMatrix:
    """One per daemon Store (Store.enable_vec_matrix)."""

    def __init__(self, store, enabled=None):
        self._store = store
        self._enabled_fn = enabled
        self._enabled_cache = (0.0, True)
        self._snap: _Snapshot | None = None
        self._lock = threading.Lock()          # serialises refresh/build
        self._full_running = False
        self._bg: threading.Thread | None = None
        self._fail_until = 0.0
        self.stats = {"builds": 0, "deltas": 0, "fallbacks": 0, "hits": 0,
                      "last_build_s": None}

    # ---- public ---------------------------------------------------------

    def knn(self, query_vec, k: int):
        """vec_knn's result from the matrix, or None: the caller runs the
        SQLite scan (snapshot not built yet, disabled, behind by a large
        delta, or anything unexpected)."""
        try:
            res = self._knn(query_vec, k)
        except Unsupported as e:
            self._fail_until = time.monotonic() + _FAIL_BACKOFF_S
            self.drop()
            log.warning("vec matrix: not usable on this store (%s); "
                        "recall uses the SQLite scan", e)
            res = None
        except Exception:  # noqa: BLE001 - an accelerator never breaks recall
            log.warning("vec matrix: query failed; using the SQLite scan",
                        exc_info=True)
            res = None
        if res is None:
            self.stats["fallbacks"] += 1
        else:
            self.stats["hits"] += 1
        return res

    def refresh(self) -> None:
        """Bring a built snapshot up to date (any delta size; rebuilds when
        that is cheaper). Called by the indexer after it writes vectors so a
        recall rarely applies a delta itself. Never builds the first
        snapshot: that stays lazy, on the first recall."""
        if self._snap is None or not self._is_enabled():
            return
        with self._lock:
            self._refresh_locked(allow_full=True)

    def drop(self) -> None:
        """Forget the snapshot (restore swap, kill switch). The next recall
        starts a rebuild in the background."""
        self._snap = None

    def build_now(self) -> None:
        """Build synchronously (tests, benchmarks)."""
        with self._lock:
            self._build_locked()

    # ---- query ----------------------------------------------------------

    def _knn(self, query_vec, k):
        if not self._is_enabled():
            self.drop()
            return None
        dim = self._store.dim
        if k <= 0 or k > K_MAX or len(query_vec) != dim:
            return None
        snap = self._snap
        if snap is None:
            self._kick()
            return None
        q = np.asarray(query_vec, dtype=np.float32)
        if not np.all(np.isfinite(q)):
            return None
        for _ in range(3):
            ok, res = self._scan(snap, q, k)
            if ok:
                return res
            snap = self._catch_up(snap, res)
            if snap is None:
                return None
        return None

    def _catch_up(self, snap, state):
        """A snapshot at the store's current state (`state`, read by the scan
        that found `snap` behind), or None (fall back): a different file, a
        structural change, a large delta, or a full build running."""
        if state is None or snap.ident != state["ident"]:
            self.drop()
            self._kick()
            return None
        why = _structural_change(snap, state)
        if why:
            log.info("vec matrix: %s; rebuilding", why)
            self.drop()
            self._kick()
            return None
        if state["seq"] - snap.seq > INLINE_MAX_ENTRIES or self._full_running:
            self._kick()
            return None
        if not self._lock.acquire(timeout=0.5):
            return None
        try:
            cur = self._snap
            if cur is not None and cur is not snap and cur.seq >= state["seq"]:
                return cur             # another caller already caught up
            self._refresh_locked(allow_full=False)
            return self._snap
        finally:
            self._lock.release()

    def _scan(self, snap: _Snapshot, q: np.ndarray, k: int):
        """(True, hits) when `snap` is the store's current state, else
        (False, state) with the state that was read (None: unreadable)."""
        qn = float(np.dot(q, q))
        d2 = snap.norm2 - 2.0 * (snap.vecs @ q)
        d2 += qn
        if len(snap.dead):
            d2[snap.dead] = np.inf
        n_base = len(snap.rowids)
        if len(snap.ov_rowids):
            ov = snap.ov_norm2 - 2.0 * (snap.ov_vecs @ q)
            ov += qn
            d2 = np.concatenate([d2, ov])
        kk = min(k, snap.live)
        rows = []
        if kk > 0:
            kth = float(np.partition(d2, kk - 1)[kk - 1])
            # Bound on |approx d^2 - exact d^2| for both float32 computations
            # (dot/norm accumulation error <= (dim+2)u * (|v|+|q|)^2 each, plus
            # the sqrt/square round trip), doubled for the two sides of the
            # cut, with ~2x slack on top. A few extra candidates cost nothing.
            margin = 8.0 * (snap.dim + 8) * _U * (snap.max_norm + qn ** 0.5) ** 2
            for i in np.flatnonzero(d2 <= kth + margin).tolist():
                if i < n_base:
                    rows.append((int(snap.rowids[i]), snap.vecs[i]))
                else:
                    j = i - n_base
                    rows.append((int(snap.ov_rowids[j]), snap.ov_vecs[j]))
        qb = q.tobytes()
        with self._store._read() as db:
            db.execute("BEGIN")
            try:
                # Inside a reader the restore gate cannot swap the file, so
                # this identity is the file every read below comes from.
                state = _state(db)
                state["ident"] = self._store._file_ident()
                if (state["seq"] != snap.seq or state["ident"] != snap.ident
                        or state["root"] != snap.root or not state["triggers"]):
                    return False, state
                dists = []
                for part in _chunks(rows, _BATCH):
                    sql = "SELECT " + ",".join(
                        f"vec_distance_l2(?{j + 2}, ?1)" for j in range(len(part)))
                    dists.extend(db.execute(
                        sql, [qb] + [v.tobytes() for _r, v in part]).fetchone())
                where = {}
                ids = [r for r, _v in rows]
                for part in _chunks(ids, _BATCH):
                    ph = ",".join("?" * len(part))
                    for r in db.execute(
                            "SELECT r.rowid, r.chunk_id, r.chunk_offset, c.doc_id "
                            "FROM vec_chunks_rowids r LEFT JOIN chunks c "
                            f"ON c.rowid = r.rowid WHERE r.rowid IN ({ph})", part):
                        where[r[0]] = (r[1], r[2], r[3])
            finally:
                db.execute("COMMIT")
        if len(where) != len(rows):
            # Same seq but a candidate has no vec0 row: the log missed a
            # write. Never answer from that; rebuild.
            log.warning("vec matrix: snapshot disagrees with vec0; rebuilding")
            return False, None
        ranked = sorted(
            ((dists[i], where[r][0], -where[r][1], r) for i, (r, _v) in enumerate(rows)))
        out = []
        for dist, _cid, _off, r in ranked[:k]:
            doc_id = where[r][2]
            if doc_id is not None:      # vec_knn's JOIN drops vectors with no chunk
                out.append((doc_id, dist))
        return True, out

    # ---- refresh / build ------------------------------------------------

    def _kick(self) -> None:
        """Start a background refresh/build unless one is running or a recent
        failure is backing off."""
        if time.monotonic() < self._fail_until or not self._is_enabled():
            return
        bg = self._bg
        if bg is not None and bg.is_alive():
            return
        t = threading.Thread(target=self._bg_refresh, name="vec-matrix-refresh",
                             daemon=True)
        self._bg = t
        t.start()

    def _bg_refresh(self) -> None:
        try:
            with self._lock:
                self._refresh_locked(allow_full=True)
        except Unsupported as e:
            self._fail_until = time.monotonic() + _FAIL_BACKOFF_S
            log.warning("vec matrix: not usable on this store (%s); "
                        "recall uses the SQLite scan", e)
        except Exception:  # noqa: BLE001
            self._fail_until = time.monotonic() + _FAIL_BACKOFF_S
            log.warning("vec matrix: refresh failed; recall uses the SQLite scan",
                        exc_info=True)

    def _refresh_locked(self, *, allow_full: bool) -> None:
        snap = self._snap
        if snap is None or snap.ident != self._store._file_ident():
            if allow_full:
                self._build_locked()
            return
        with self._store._read() as db:
            db.execute("BEGIN")
            try:
                state = _state(db)
                if self._store._file_ident() != snap.ident:
                    pass                      # a different file: rebuild
                elif _structural_change(snap, state):
                    pass
                elif state["seq"] == snap.seq:
                    return
                else:
                    changed = [r[0] for r in db.execute(
                        f"SELECT DISTINCT vrowid FROM {CHANGELOG} "
                        "WHERE seq > ? AND seq <= ?", (snap.seq, state["seq"]))]
                    if len(changed) <= DELTA_MAX:
                        vecs = {}
                        for r in changed:
                            row = db.execute(
                                "SELECT embedding FROM vec_chunks WHERE rowid=?",
                                (r,)).fetchone()
                            if row is not None and row[0] is not None:
                                vecs[r] = np.frombuffer(row[0], dtype=np.float32)
                        new = _apply_delta(snap, changed, vecs, state["seq"])
                        self._snap = new
                        self.stats["deltas"] += 1
                        if len(new.ov_rowids) <= OVERLAY_MAX or not allow_full:
                            if len(new.ov_rowids) > OVERLAY_MAX:
                                self._kick_after_release()
                            return
            finally:
                db.execute("COMMIT")
        if allow_full:
            self._build_locked()
        else:
            self._kick_after_release()

    def _kick_after_release(self) -> None:
        # The kicked thread takes self._lock, so it simply waits for ours.
        self._kick()

    def _build_locked(self) -> None:
        self._full_running = True
        # Free the old matrix BEFORE reading the new one, so a rebuild never
        # holds two (recalls use the SQLite scan for the few seconds it takes).
        self._snap = None
        try:
            t0 = time.monotonic()
            snap = _build(self._store)
            self._snap = snap
            self.stats["builds"] += 1
            self.stats["last_build_s"] = round(time.monotonic() - t0, 3)
            log.info("vec matrix: built %d vectors (%.0f MiB) in %.2fs",
                     len(snap.rowids), snap.vecs.nbytes / 2**20,
                     time.monotonic() - t0)
        finally:
            self._full_running = False

    def _is_enabled(self) -> bool:
        if self._enabled_fn is None:
            return True
        at, val = self._enabled_cache
        now = time.monotonic()
        if now - at > _ENABLED_TTL_S:
            try:
                val = bool(self._enabled_fn())
            except Exception:  # noqa: BLE001
                val = True
            self._enabled_cache = (now, val)
        return val


# ---- helpers ------------------------------------------------------------

def _chunks(seq, n):
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def _seq(db) -> int:
    return db.execute(f"SELECT coalesce(max(seq), 0) FROM {CHANGELOG}").fetchone()[0]


def _state(db) -> dict:
    """The change log's range, the rowids table's identity and whether the
    triggers that feed the log exist."""
    try:
        seq, lo = db.execute(
            f"SELECT coalesce(max(seq), 0), coalesce(min(seq), 0) FROM {CHANGELOG}"
        ).fetchone()
    except Exception as e:   # sqlite3.OperationalError: no such table
        raise Unsupported(f"no {CHANGELOG} table") from e
    root = db.execute("SELECT rootpage FROM sqlite_master "
                      "WHERE type='table' AND name='vec_chunks_rowids'").fetchone()
    ph = ",".join("?" * len(TRIGGERS))
    trig = db.execute(f"SELECT count(*) FROM sqlite_master WHERE type='trigger' "
                      f"AND name IN ({ph})", TRIGGERS).fetchone()[0]
    return {"seq": seq, "lo": lo, "root": root[0] if root else None,
            "triggers": trig == len(TRIGGERS)}


def _structural_change(snap, state) -> str | None:
    if not state["triggers"]:
        raise Unsupported("change-log triggers missing")
    if state["root"] != snap.root:
        return "vec_chunks was recreated"
    if state["seq"] < snap.seq:
        return "change log went backwards"
    if state["seq"] > snap.seq and state["lo"] > snap.seq + 1:
        return "change log pruned past the snapshot"
    return None


def _build(store) -> _Snapshot:
    """Read every valid vector from vec0's shadow tables, chunk by chunk,
    into one preallocated float32 matrix, inside one read transaction (the
    change-log seq is read in the same transaction, so later writes are
    exactly the log entries after it)."""
    dim = store.dim
    with store._read() as db:
        ident = store._file_ident()   # inside the reader: no swap can intervene
        db.execute("BEGIN")
        try:
            state = _state(db)
            if not state["triggers"]:
                raise Unsupported("change-log triggers missing")
            if state["root"] is None:
                raise Unsupported("no vec_chunks_rowids table")
            metas = []
            n = 0
            for cid, size, validity, rowids in db.execute(
                    "SELECT chunk_id, size, validity, rowids FROM vec_chunks_chunks "
                    "ORDER BY chunk_id"):
                valid = np.unpackbits(np.frombuffer(validity, dtype=np.uint8),
                                      bitorder="little")[:size].astype(bool)
                rids = np.frombuffer(rowids, dtype=np.int64)
                if len(valid) != size or len(rids) != size:
                    raise Unsupported(f"chunk {cid}: validity/rowids size mismatch")
                c = int(valid.sum())
                if c:
                    metas.append((cid, size, valid, rids[valid]))
                    n += c
            vecs = np.empty((n, dim), dtype=np.float32)
            norm2 = np.empty(n, dtype=np.float32)
            rowids = np.empty(n, dtype=np.int64)
            p = 0
            for cid, size, valid, rids in metas:
                row = db.execute("SELECT vectors FROM vec_chunks_vector_chunks00 "
                                 "WHERE rowid=?", (cid,)).fetchone()
                if row is None:
                    raise Unsupported(f"chunk {cid}: no vectors row")
                arr = np.frombuffer(row[0], dtype=np.float32)
                if arr.size != size * dim:
                    raise Unsupported(f"chunk {cid}: vectors blob is {arr.size} "
                                      f"floats, expected {size * dim}")
                block = arr.reshape(size, dim)[valid]
                c = len(block)
                vecs[p:p + c] = block
                norm2[p:p + c] = np.einsum("ij,ij->i", block, block)
                rowids[p:p + c] = rids
                p += c
            count = db.execute("SELECT count(*) FROM vec_chunks_rowids "
                               "WHERE chunk_id IS NOT NULL").fetchone()[0]
            if count != n:
                raise Unsupported(f"{n} valid slots but {count} rowids rows")
        finally:
            db.execute("COMMIT")
    order = np.argsort(rowids, kind="stable")
    s = _Snapshot()
    s.vecs, s.norm2, s.rowids = vecs, norm2, rowids
    s.sorted_rowids, s.sorted_pos = rowids[order], order
    s.dead = np.empty(0, dtype=np.int64)
    s.ov_vecs = np.empty((0, dim), dtype=np.float32)
    s.ov_norm2 = np.empty(0, dtype=np.float32)
    s.ov_rowids = np.empty(0, dtype=np.int64)
    s.seq, s.root = state["seq"], state["root"]
    s.ident = ident
    s.max_norm = float(np.sqrt(norm2.max())) if n else 0.0
    s.dim = dim
    s.built_at = time.time()
    return s


def _base_index(snap, rowid) -> int | None:
    i = int(np.searchsorted(snap.sorted_rowids, rowid))
    if i < len(snap.sorted_rowids) and snap.sorted_rowids[i] == rowid:
        return int(snap.sorted_pos[i])
    return None


def _apply_delta(snap: _Snapshot, changed, vecs: dict, seq: int) -> _Snapshot:
    """A new snapshot: `changed` rowids now hold `vecs[rowid]` (absent = the
    vector is gone). Shares the base arrays with `snap`."""
    dead = set(snap.dead.tolist())
    ov = {int(r): (snap.ov_vecs[i], float(snap.ov_norm2[i]))
          for i, r in enumerate(snap.ov_rowids.tolist())}
    for r in changed:
        r = int(r)
        ov.pop(r, None)
        bi = _base_index(snap, r)
        v = vecs.get(r)
        if v is None:
            if bi is not None:
                dead.add(bi)
            continue
        if bi is not None and np.array_equal(snap.vecs[bi], v):
            dead.discard(bi)          # unchanged vector (a compaction move)
            continue
        if bi is not None:
            dead.add(bi)
        v = np.array(v, dtype=np.float32)
        ov[r] = (v, float(np.dot(v, v)))
    s = _Snapshot()
    s.vecs, s.norm2, s.rowids = snap.vecs, snap.norm2, snap.rowids
    s.sorted_rowids, s.sorted_pos = snap.sorted_rowids, snap.sorted_pos
    s.dead = np.array(sorted(dead), dtype=np.int64)
    dim = snap.dim
    if ov:
        keys = list(ov)
        s.ov_rowids = np.array(keys, dtype=np.int64)
        s.ov_vecs = np.stack([ov[r][0] for r in keys]).astype(np.float32, copy=False)
        s.ov_norm2 = np.array([ov[r][1] for r in keys], dtype=np.float32)
        ov_max = float(np.sqrt(s.ov_norm2.max()))
    else:
        s.ov_rowids = np.empty(0, dtype=np.int64)
        s.ov_vecs = np.empty((0, dim), dtype=np.float32)
        s.ov_norm2 = np.empty(0, dtype=np.float32)
        ov_max = 0.0
    s.seq, s.root, s.ident = seq, snap.root, snap.ident
    s.max_norm = max(snap.max_norm, ov_max)
    s.dim = dim
    s.built_at = snap.built_at
    return s
