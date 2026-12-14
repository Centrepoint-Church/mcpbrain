"""Tests for mcpbrain.waiting_on — Phase 3 Task 5.

Sub-task 5.1: _matches / reconcile (match + clear logic).
Sub-task 5.2: store.inbound_chunks_after + run entry point (rowid cursor).
"""

import json
import pytest
from datetime import datetime, timedelta, timezone

from mcpbrain import graph_write as gw
from mcpbrain.store import Store
from mcpbrain.waiting_on import _normalise, _matches, reconcile, run


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "test.db", dim=64)
    s.init()
    return s


def _add_action(store, waiting_on="Dana Okafor", waiting_on_entity_id="",
                waiting_on_set_at=None, status="open", thread_id=""):
    """Insert an action with waiting_on set. Returns the new action id."""
    set_at = waiting_on_set_at or (
        datetime.now(timezone.utc) - timedelta(days=1)
    ).isoformat()
    with store._connect() as db:
        db.execute(
            "INSERT INTO actions(text, status, waiting_on, waiting_on_entity_id, "
            "waiting_on_set_at, thread_id) VALUES (?, ?, ?, ?, ?, ?)",
            ("Test action", status, waiting_on, waiting_on_entity_id, set_at, thread_id),
        )
        return db.execute("SELECT last_insert_rowid()").fetchone()[0]


def _insert_thread_chunk(store, doc_id, thread_id, *, date="2026-06-01",
                         sender="Dana Okafor", labels=None, enriched=1):
    """Insert a chunk carrying thread_id metadata, for re-extraction tests."""
    meta = json.dumps({"sender": sender, "date": date, "labels": labels or [],
                       "thread_id": thread_id})
    with store._connect() as db:
        db.execute(
            "INSERT INTO chunks(doc_id, text, content_hash, metadata, enriched) "
            "VALUES(?,?,?,?,?)",
            (doc_id, "test text", f"hash-{doc_id}", meta, enriched),
        )


def _make_chunk(doc_id="chunk-1", sender_name="Dana Okafor", sender_entity_id="",
                labels=None, date="2026-06-01"):
    meta = {
        "sender": sender_name,
        "sender_entity_id": sender_entity_id,
        "labels": labels or [],
        "date": date,
    }
    return {"doc_id": doc_id, "text": "test", "metadata": meta}


def _insert_chunk(store, doc_id, date="2026-06-01", sender="Dana Okafor", labels=None,
                  source_type="gmail"):
    """Insert a chunk directly into the store's chunks table."""
    meta = json.dumps({"sender": sender, "date": date, "labels": labels or [],
                       "source_type": source_type})
    with store._connect() as db:
        db.execute(
            "INSERT INTO chunks(doc_id, text, content_hash, metadata) VALUES(?,?,?,?)",
            (doc_id, "test text", f"hash-{doc_id}", meta),
        )


# ---------------------------------------------------------------------------
# Sub-task 5.1 — _matches tests
# ---------------------------------------------------------------------------

def test_matches_by_entity_id():
    """A chunk with sender_entity_id matching waiting_on_entity_id -> match."""
    chunk = _make_chunk(sender_entity_id="ent-dana-001")
    assert _matches(chunk, waiting_on="Dana Okafor", entity_id="ent-dana-001")


def test_matches_by_normalised_name():
    """waiting_on='Dana Okafor', chunk sender_name 'dana  okafor!' -> match."""
    chunk = _make_chunk(sender_name="dana  okafor!")
    assert _matches(chunk, waiting_on="Dana Okafor", entity_id=None)


def test_no_match_different_sender():
    """Different person -> no match."""
    chunk = _make_chunk(sender_name="Marcus Reyes", sender_entity_id="ent-marcus-001")
    assert not _matches(chunk, waiting_on="Dana Okafor", entity_id="ent-dana-001")


def test_normalise_strips_punctuation_and_collapses_whitespace():
    """_normalise strips non-word chars, lowercases, collapses whitespace."""
    assert _normalise("Dana  Okafor!") == "dana okafor"
    # "dana.okafor" -> dot stripped (not a word char or space), no space inserted
    assert _normalise("  dana.okafor  ") == "danaokafor"


def test_normalise_empty_inputs():
    assert _normalise(None) == ""
    assert _normalise("") == ""
    assert _normalise("   ") == ""


# ---------------------------------------------------------------------------
# Sub-task 5.1 — reconcile tests
# ---------------------------------------------------------------------------

def test_reconcile_clears_waiting(store):
    """Open action with waiting_on='Dana Okafor' + matching inbound chunk
    -> action's waiting_on nulled, reply_received=1, waiting_on_cleared_by_doc_id set."""
    action_id = _add_action(store, waiting_on="Dana Okafor")
    chunk = _make_chunk(doc_id="chunk-dana-1", sender_name="Dana Okafor")
    now = datetime.now(timezone.utc).isoformat()

    cleared = reconcile(store, [chunk], now=now)

    assert cleared == 1
    with store._connect() as db:
        row = db.execute("SELECT * FROM actions WHERE id=?", (action_id,)).fetchone()
    assert row["waiting_on"] is None
    assert row["reply_received"] == 1
    assert row["waiting_on_cleared_by_doc_id"] == "chunk-dana-1"


def test_reconcile_triggers_reextract_not_close(store):
    """A reply from the waited-on person must NOT auto-close the action --
    only put the thread back in front of the LLM extractor (same mechanism
    as stale_reextract.sweep), so a genuine close still goes through
    resolved_action_ids. Regression for the reconciler that detected a reply
    but never did anything with it (waiting_on_cleared_at set, action left
    open forever)."""
    _insert_thread_chunk(store, "chunk-orig", "t-wait", sender="Sam Chen",
                         enriched=1)
    action_id = _add_action(store, waiting_on="Dana Okafor", thread_id="t-wait")
    reply_chunk = _make_chunk(doc_id="chunk-reply", sender_name="Dana Okafor")
    reply_chunk["metadata"]["thread_id"] = "t-wait"
    now = datetime.now(timezone.utc).isoformat()

    cleared = reconcile(store, [reply_chunk], now=now)

    assert cleared == 1
    with store._connect() as db:
        row = db.execute("SELECT status FROM actions WHERE id=?", (action_id,)).fetchone()
    assert row["status"] == "open"  # never auto-closed by a mere reply

    # The thread's existing (already-enriched) chunk is reset so the normal
    # enrichment cycle reconsiders it with the reply in context.
    with store._connect() as db:
        orig = db.execute("SELECT enriched FROM chunks WHERE doc_id='chunk-orig'").fetchone()
    assert orig["enriched"] == 0
    assert store.get_stale_reextract("t-wait") is not None


def test_reconcile_no_thread_id_no_reextract_crash(store):
    """An action with no thread_id (e.g. a capture-sourced action) must not
    raise when the reconciler tries to trigger re-extraction."""
    _add_action(store, waiting_on="Dana Okafor", thread_id="")
    chunk = _make_chunk(sender_name="Dana Okafor")
    now = datetime.now(timezone.utc).isoformat()

    cleared = reconcile(store, [chunk], now=now)

    assert cleared == 1


def test_reconcile_respects_window(store):
    """Waiting action set 40 days ago with window=30 -> not cleared."""
    old_set_at = (
        datetime.now(timezone.utc) - timedelta(days=40)
    ).isoformat()
    action_id = _add_action(store, waiting_on="Dana Okafor",
                            waiting_on_set_at=old_set_at)
    chunk = _make_chunk(sender_name="Dana Okafor")
    now = datetime.now(timezone.utc).isoformat()

    cleared = reconcile(store, [chunk], now=now, window_days=30)

    assert cleared == 0
    with store._connect() as db:
        row = db.execute("SELECT waiting_on FROM actions WHERE id=?", (action_id,)).fetchone()
    # waiting_on must still be set
    assert row["waiting_on"] == "Dana Okafor"


def test_reconcile_ignores_outbound(store):
    """A SENT chunk does not clear waiting_on."""
    action_id = _add_action(store, waiting_on="Dana Okafor")
    # Chunk from Dana but labelled SENT (outbound)
    chunk = _make_chunk(sender_name="Dana Okafor", labels=["SENT"])
    now = datetime.now(timezone.utc).isoformat()

    cleared = reconcile(store, [chunk], now=now)

    assert cleared == 0
    with store._connect() as db:
        row = db.execute("SELECT waiting_on FROM actions WHERE id=?", (action_id,)).fetchone()
    assert row["waiting_on"] == "Dana Okafor"


def test_reconcile_only_clears_once_per_action(store):
    """Two matching chunks -> action cleared once (break after first match)."""
    _add_action(store, waiting_on="Dana Okafor")
    chunks = [
        _make_chunk(doc_id="chunk-a", sender_name="Dana Okafor"),
        _make_chunk(doc_id="chunk-b", sender_name="dana okafor"),
    ]
    now = datetime.now(timezone.utc).isoformat()

    cleared = reconcile(store, chunks, now=now)

    assert cleared == 1


def test_reconcile_no_actions_no_op(store):
    """No waiting actions -> nothing cleared."""
    chunk = _make_chunk(sender_name="Dana Okafor")
    cleared = reconcile(store, [chunk])
    assert cleared == 0


def test_reconcile_no_chunks_no_op(store):
    """Waiting actions but no chunks -> nothing cleared."""
    _add_action(store)
    cleared = reconcile(store, [])
    assert cleared == 0


# ---------------------------------------------------------------------------
# Sub-task 5.2 — inbound_chunks_after tests
# ---------------------------------------------------------------------------

def _rowid(store, doc_id):
    with store._connect() as db:
        return db.execute("SELECT rowid FROM chunks WHERE doc_id=?", (doc_id,)).fetchone()[0]


def test_inbound_chunks_after_is_a_rowid_window_without_text(store):
    _insert_chunk(store, "a")
    _insert_chunk(store, "b")
    _insert_chunk(store, "c")
    chunks, last = store.inbound_chunks_after(_rowid(store, "a"), _rowid(store, "b"))
    assert [c["doc_id"] for c in chunks] == ["b"]
    assert last == _rowid(store, "b")
    assert "text" not in chunks[0]
    assert chunks[0]["metadata"]["sender"] == "Dana Okafor"


def test_inbound_chunks_after_keeps_gmail_inbound_only(store):
    _insert_chunk(store, "in")
    _insert_chunk(store, "sent", labels=["SENT"])
    _insert_chunk(store, "sent-str", labels="INBOX,SENT")
    _insert_chunk(store, "drive", source_type="gdrive")
    _insert_chunk(store, "digest", source_type="gmail_enriched_v2")
    chunks, last = store.inbound_chunks_after(0, store.max_chunk_rowid())
    assert [c["doc_id"] for c in chunks] == ["in"]
    # SENT rows were scanned, so the page still reports them as covered.
    assert last == _rowid(store, "sent-str")


def test_inbound_chunks_after_pages(store):
    for i in range(7):
        _insert_chunk(store, f"m{i}")
    got, cursor, upto = [], 0, store.max_chunk_rowid()
    while True:
        chunks, last = store.inbound_chunks_after(cursor, upto, page=3)
        if last is None:
            break
        assert len(chunks) <= 3
        got += [c["doc_id"] for c in chunks]
        cursor = last
    assert got == [f"m{i}" for i in range(7)]


# ---------------------------------------------------------------------------
# Sub-task 5.2 — run entry point tests
# ---------------------------------------------------------------------------

def test_waiting_on_run_clears_and_advances_cursor(store):
    """run(store) reconciles new chunks then advances waiting_on_cursor meta."""
    # Insert a chunk (inbound) with a date
    _insert_chunk(store, "chunk-dana", date="2026-06-01", sender="Dana Okafor")
    # Add an open waiting action
    _add_action(store, waiting_on="Dana Okafor")
    now = datetime.now(timezone.utc).isoformat()

    result = run(store, now=now)

    assert result["cleared"] == 1
    # Cursor is the newest chunks rowid swept
    assert store.get_meta("waiting_on_rowid_cursor") == str(store.max_chunk_rowid())


def test_waiting_on_run_advances_cursor_so_second_run_sees_no_new(store):
    """Second run with no new chunks after cursor advanced -> cleared=0."""
    _insert_chunk(store, "chunk-dana", date="2026-06-01", sender="Dana Okafor")
    # Insert a new waiting action for the second run check
    _add_action(store, waiting_on="Dana Okafor")
    now = datetime.now(timezone.utc).isoformat()

    # First run: clears
    run(store, now=now)
    # Second run: the cursor is past the chunk's rowid -> no new chunks
    result = run(store, now=now)
    assert result["cleared"] == 0


def test_waiting_on_run_returns_cleared_zero_no_matches(store):
    """run with no matching chunks returns {"cleared": 0}."""
    _insert_chunk(store, "chunk-dana", date="2026-06-01", sender="Marcus Reyes")
    _add_action(store, waiting_on="Dana Okafor")
    now = datetime.now(timezone.utc).isoformat()

    result = run(store, now=now)
    assert result == {"cleared": 0}


def test_apply_to_reconcile_round_trip(store):
    """End-to-end producer -> consumer: apply() flags an action waiting on a
    person, and the reconciler clears it when that person's chunk arrives."""
    ext = {
        "thread_id": "t-wait", "org": "Acme", "content_type": "request",
        "summary": "Sam asks Dana to confirm the venue.", "contextual_summary": "",
        "entities": [{"name": "Dana Okafor", "type": "person",
                      "org": "Acme", "role": ""}],
        "topics": [], "reply_needed": True, "reply_reason": "",
        "resolved_action_ids": [], "updated_actions": [], "relations": [],
        "actions": [{"description": "Confirm the venue booking.",
                     "owner_name": "Sam Chen", "owner_fallback": "",
                     "due_date": "", "waiting_on": "Dana Okafor"}],
        "messages": [{"message_id": "wait-m1",
                      "sender": "Sam Chen <sam@example.org>",
                      "date": "2026-06-01", "labels": "INBOX", "subject": "Venue"}],
    }
    gw.apply(store, ext, doc_ids=["t-wait"])

    # The action is now awaiting Dana. Her reply chunk arrives.
    _insert_chunk(store, "chunk-dana", date="2026-06-02", sender="Dana Okafor")
    result = run(store, now="2026-06-03T00:00:00Z")

    assert result == {"cleared": 1}
    with store._connect() as db:
        row = db.execute(
            "SELECT waiting_on, reply_received FROM actions "
            "WHERE text='Confirm the venue booking.'").fetchone()
    assert row["waiting_on"] is None
    assert row["reply_received"] == 1


def test_rfc2822_and_future_dates_do_not_freeze_the_sweep(store):
    """The old cursor was the newest metadata.date compared as TEXT. Gmail
    dates are RFC 2822 ("Wed, 9 Sep ..."), so the cursor sat on the
    lexically largest weekday and later mail compared below it; a far-future
    date froze it the same way. The rowid cursor ignores dates."""
    _insert_chunk(store, "future", date="Wed, 9 Sep 2099 23:54:30 -0700", sender="Priya Anand")
    run(store, now=datetime.now(timezone.utc).isoformat())
    _insert_chunk(store, "reply", date="Mon, 14 Dec 2026 09:00:00 +0800", sender="Dana Okafor")
    _add_action(store, waiting_on="Dana Okafor")
    assert run(store, now=datetime.now(timezone.utc).isoformat()) == {"cleared": 1}


def test_cursor_skips_trailing_non_gmail_rows(store, monkeypatch):
    _insert_chunk(store, "m")
    for i in range(5):
        _insert_chunk(store, f"drive{i}", source_type="gdrive")
    run(store, now=datetime.now(timezone.utc).isoformat())
    assert store.get_meta("waiting_on_rowid_cursor") == str(store.max_chunk_rowid())
    calls = []
    real = store.inbound_chunks_after
    monkeypatch.setattr(store, "inbound_chunks_after",
                        lambda *a, **k: calls.append(a) or real(*a, **k))
    run(store, now=datetime.now(timezone.utc).isoformat())
    assert calls == []               # nothing new: no scan at all


def test_sweep_streams_pages_and_saves_the_cursor_per_page(store, monkeypatch):
    import mcpbrain.waiting_on as wo
    monkeypatch.setattr(wo, "_PAGE", 2)
    for i in range(5):
        _insert_chunk(store, f"m{i}", sender="Marcus Reyes")
    _insert_chunk(store, "reply", sender="Dana Okafor")
    _add_action(store, waiting_on="Dana Okafor")
    saved = []
    real_set = store.set_meta

    def spy(k, v):
        if k == wo.CURSOR_KEY:
            saved.append(v)
        real_set(k, v)
    monkeypatch.setattr(store, "set_meta", spy)
    assert run(store, now=datetime.now(timezone.utc).isoformat()) == {"cleared": 1}
    assert len(saved) == 3 and saved[-1] == str(_rowid(store, "reply"))


def test_upgrade_from_the_date_cursor_starts_at_the_newest_rowid(store):
    """An install that already swept with the old date cursor must not
    re-read its whole mail history: that would clear every open wait whose
    person had ever written."""
    _insert_chunk(store, "old-mail", sender="Dana Okafor")
    store.set_meta("waiting_on_cursor", "Wed, 9 Sep 2026 23:54:30 -0700")
    _add_action(store, waiting_on="Dana Okafor")
    assert run(store, now=datetime.now(timezone.utc).isoformat()) == {"cleared": 0}
    assert store.get_meta("waiting_on_rowid_cursor") == str(_rowid(store, "old-mail"))
    _insert_chunk(store, "new-reply", sender="Dana Okafor")
    assert run(store, now=datetime.now(timezone.utc).isoformat()) == {"cleared": 1}
