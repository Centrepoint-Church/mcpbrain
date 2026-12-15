"""FTS5's averages record (bm25's row count + total tokens) must describe the
index: before SQLite 3.54 a contentless_delete table never decrements it, so
every chunk rewrite added a phantom row (live store: 6.2x). Real Store on tmp."""
import json
import sqlite3
import threading

import pytest

from mcpbrain import daemon as d
from mcpbrain.store import Store, _fts5_varint, _fts5_varints, fts5_supports_contentless

pytestmark = pytest.mark.skipif(not fts5_supports_contentless(), reason="SQLite < 3.43")

TEXTS = ["septic tank pump out at the hall", "volunteer roster for the hall",
         "the budget meeting notes", "roof leak in the hall office",
         "the the the the the the long filler text about nothing in particular"]


def _store(tmp_path, name="b.sqlite3"):
    s = Store(tmp_path / name, dim=4)
    s.init()
    return s


def _add(s, texts, start=0):
    with s._connect(write=True) as db:
        for i, t in enumerate(texts):
            db.execute("INSERT INTO chunks(doc_id, text, metadata, embedded) "
                       "VALUES(?,?,'{}',1)", (f"d{start + i}", t))
            rid = db.execute("SELECT last_insert_rowid()").fetchone()[0]
            db.execute("INSERT INTO fts_chunks(rowid, text) VALUES(?,?)", (rid, t))


def _rewrite_all(s):
    """The production rewrite path: reindex_fts_batch DELETEs + INSERTs each row."""
    with s._connect(write=True) as db:
        db.execute("UPDATE chunks SET fts_context_version=0")
    assert s.reindex_fts_batch(cap=1000) > 0


def _bm25(s, q="hall"):
    with s._read() as db:
        return [(r[0], round(r[1], 9)) for r in db.execute(
            "SELECT rowid, bm25(fts_chunks) FROM fts_chunks WHERE fts_chunks MATCH ? "
            "ORDER BY rowid", (q,)).fetchall()]


def _set_record(s, rows, tokens):
    with s._connect(write=True) as db:
        db.execute("UPDATE fts_chunks_data SET block=? WHERE id=1",
                   (_fts5_varint(rows) + _fts5_varint(tokens),))


def test_varint_round_trip():
    for v in (0, 1, 127, 128, 16383, 16384, 2**21, 2**35, 2**56 - 1, 2**56, 2**63 - 1):
        assert _fts5_varints(_fts5_varint(v)) == [v]
    # A record FTS5 itself wrote (copied from a real store) decodes the same.
    assert _fts5_varints(bytes.fromhex("e1997381c78c966b")) == [1592563, 417532779]


def test_rewrites_inflate_the_record_on_sqlite_before_3_54(tmp_path):
    """Pins the defect, and its upstream fix, on whichever SQLite runs this."""
    s = _store(tmp_path)
    _add(s, TEXTS)
    _rewrite_all(s)
    st = s.fts_averages_status()
    assert st["rows"] == len(TEXTS)
    fixed_upstream = sqlite3.sqlite_version_info >= (3, 54, 0)
    assert st["stored_rows"] == (len(TEXTS) if fixed_upstream else 2 * len(TEXTS))
    assert (Store.fts_averages_drift(st) == 0.0) == fixed_upstream


def test_recalibrate_makes_bm25_match_a_freshly_built_index(tmp_path):
    s = _store(tmp_path)
    _add(s, TEXTS)
    _rewrite_all(s)
    _set_record(s, 999_999, 12_345_678)      # drift on any SQLite version
    fresh = _store(tmp_path, "fresh.sqlite3")
    _add(fresh, TEXTS)
    assert _bm25(s) != _bm25(fresh)

    out = s.recalibrate_fts_averages()
    assert out["rewritten"] and out["stored_rows"] == 999_999 and out["rows"] == len(TEXTS)
    st = s.fts_averages_status()
    assert st["stored_rows"] == st["rows"] == len(TEXTS)
    assert st["stored_tokens"] == st["tokens"] == fresh.fts_averages_status()["tokens"]
    assert _bm25(s) == _bm25(fresh)
    with s._connect(write=True) as db:   # FTS5's own structural check still passes
        db.execute("INSERT INTO fts_chunks(fts_chunks, rank) VALUES('integrity-check', 0)")
    # Later writes count on from the corrected record.
    _add(s, ["one more hall note"], start=100)
    _add(fresh, ["one more hall note"], start=100)
    assert s.fts_averages_status()["stored_rows"] == len(TEXTS) + 1
    assert _bm25(s) == _bm25(fresh)


def test_min_drift_leaves_a_close_record_alone(tmp_path):
    s = _store(tmp_path)
    _add(s, TEXTS)
    true_tokens = s.fts_averages_status()["tokens"][0]
    _set_record(s, len(TEXTS), true_tokens + 1)          # tiny token error
    out = s.recalibrate_fts_averages(min_drift=0.5)
    assert not out["rewritten"] and 0 < out["drift"] < 0.5
    assert s.fts_averages_status()["stored_tokens"] == [true_tokens + 1]
    assert s.recalibrate_fts_averages()["rewritten"]
    assert not s.recalibrate_fts_averages()["rewritten"]  # exact now: a no-op


def test_empty_index_is_a_no_op(tmp_path):
    s = _store(tmp_path)
    assert s.fts_averages_status() is None
    out = s.recalibrate_fts_averages(marker="m")
    assert out["rewritten"] is False and out["rows"] == 0
    assert json.loads(s.get_meta("m"))["rows"] == 0


def test_interrupted_recalibration_rolls_back_record_and_marker(tmp_path, monkeypatch):
    s = _store(tmp_path)
    _add(s, TEXTS)
    _set_record(s, 50, 500)
    import mcpbrain.store as store_mod

    def boom(v):
        raise RuntimeError("killed mid-write")
    monkeypatch.setattr(store_mod, "_fts5_varint", boom)
    with pytest.raises(RuntimeError):
        s.recalibrate_fts_averages(marker="m")
    assert s.fts_averages_status()["stored_rows"] == 50
    assert s.get_meta("m") is None
    monkeypatch.undo()
    assert s.recalibrate_fts_averages(marker="m")["rewritten"]       # resumes
    assert s.fts_averages_status()["stored_rows"] == len(TEXTS)
    assert json.loads(s.get_meta("m"))["stored_rows"] == 50


def _bare_daemon(s):
    dm = d.Daemon.__new__(d.Daemon)
    dm._store = s
    dm._clock = lambda: 1000.0
    dm._fts_calibrate_interval_s = 3600.0
    dm._last_fts_calibrate = None
    dm._restoring = False
    dm._bulk_lock = threading.Lock()
    return dm


def test_daemon_pass_registered_bulk_locked_hourly():
    cp = next(c for c in d._CADENCE_PASSES if c.name == "fts_calibrate")
    assert cp.needs_bulk_lock and not cp.needs_configured
    assert "fts_calibrate_interval_s" in d._CADENCE_KEYS
    assert d._CADENCE_DEFAULTS["fts_calibrate_interval_s"] == 3600.0
    assert "fts_calibrate" not in d._RESTORE_HOLD_PASSES


def test_daemon_heals_once_then_guards_by_threshold(tmp_path):
    s = _store(tmp_path)
    _add(s, TEXTS * 40)                                   # 200 rows
    true_tokens = s.fts_averages_status()["tokens"][0]
    _set_record(s, 201, true_tokens)                      # 0.5% off
    dm = _bare_daemon(s)

    out = dm._run_fts_calibrate()                         # heal: exact, any drift
    assert out["heal"] and out["rewritten"] and out["stored_rows"] == 201
    assert json.loads(s.get_meta(d.FTS_AVERAGES_HEAL_MARKER))["rows"] == 200
    assert dm._run_fts_calibrate() is None                # not due again yet

    dm._last_fts_calibrate = None
    _set_record(s, 201, true_tokens)                      # below the guard's 1%
    out = dm._run_fts_calibrate()
    assert not out["heal"] and not out["rewritten"]
    assert s.fts_averages_status()["stored_rows"] == 201

    dm._last_fts_calibrate = None
    _set_record(s, 400, true_tokens)                      # a mass rewrite: 100% off
    out = dm._run_fts_calibrate()
    assert out["rewritten"] and not out["heal"]
    assert s.fts_averages_status()["stored_rows"] == 200
    heal = json.loads(s.get_meta(d.FTS_AVERAGES_HEAL_MARKER))
    assert heal["stored_rows"] == 201                     # the marker is the heal's


def test_daemon_pass_waits_out_a_restore_and_survives_errors(tmp_path, monkeypatch):
    s = _store(tmp_path)
    _add(s, TEXTS)
    _set_record(s, 50, 500)
    dm = _bare_daemon(s)
    dm._restoring = True
    assert dm._run_fts_calibrate() is None
    assert dm._last_fts_calibrate is None                 # still due
    assert s.get_meta(d.FTS_AVERAGES_HEAL_MARKER) is None
    dm._restoring = False

    def boom(**k):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(s, "recalibrate_fts_averages", boom)
    out = dm._run_fts_calibrate()
    assert out["fts_calibrate"] is False and dm._last_fts_calibrate is None
    monkeypatch.undo()
    assert dm._run_fts_calibrate()["heal"]
    assert s.fts_averages_status()["stored_rows"] == len(TEXTS)
