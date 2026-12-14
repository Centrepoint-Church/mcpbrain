import pytest

from mcpbrain.graph_write import upsert_relation
from mcpbrain.store import Store, _meta_extract


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "brain.db", dim=4)
    s.init()
    return s


def test_init_creates_tables_and_roundtrips_chunk(tmp_path):
    s = Store(tmp_path / "b.sqlite3", dim=4)
    s.init()
    s.upsert_chunk(doc_id="gmail-1-body-0", text="annual budget review",
                   content_hash="h1", metadata={"source_type": "gmail"})
    rows = s.unembedded_chunks()
    assert len(rows) == 1
    assert rows[0]["doc_id"] == "gmail-1-body-0"
    assert rows[0]["text"] == "annual budget review"


def test_upsert_is_idempotent_on_content_hash(tmp_path):
    s = Store(tmp_path / "b.sqlite3", dim=4); s.init()
    for _ in range(2):
        s.upsert_chunk(doc_id="d1", text="x", content_hash="same", metadata={})
    assert len(s.unembedded_chunks()) == 1


def test_upsert_chunk_returns_changed_bool(tmp_path):
    s = Store(tmp_path / "b.sqlite3", dim=4); s.init()
    assert s.upsert_chunk("d1", "x", "h1", {}) is True       # new insert
    assert s.upsert_chunk("d1", "x", "h1", {}) is False      # unchanged no-op
    assert s.upsert_chunk("d1", "y", "h2", {}) is True       # content changed


def test_wal_enabled_and_readonly_rejects_writes(tmp_path):
    p = tmp_path / "b.sqlite3"
    s = Store(p, dim=4); s.init()
    with s._connect() as db:
        assert db.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    ro = Store(p, dim=4, read_only=True)
    import pytest
    import sqlite3
    with pytest.raises(sqlite3.OperationalError):
        ro.upsert_chunk("d2", "y", "h2", {})  # read-only connection cannot write


# --- doc_ids_for_messages: Drive file_id resolution ----------------------

def test_doc_ids_for_messages_resolves_drive_file_id(tmp_path):
    """A Drive doc's message identity is its file_id: reassemble_thread emits
    message_id=file_id, but Drive chunks carry no metadata.message_id and their
    doc_id is gdrive-<file_id>-<idx>. doc_ids_for_messages must bridge file_id
    back to every chunk of that file (rowid order), so drain can mark them."""
    s = Store(tmp_path / "b.sqlite3", dim=4); s.init()
    fid = "1Tj2fbHCq5CN5d4uAZXjE0Is3zptIbu1P"
    for i in range(3):
        s.upsert_chunk(f"gdrive-{fid}-{i}", f"page {i}", f"h{i}",
                       {"source_type": "gdrive", "file_id": fid, "chunk_index": i})
    assert s.doc_ids_for_messages([fid]) == [
        f"gdrive-{fid}-0", f"gdrive-{fid}-1", f"gdrive-{fid}-2"]


def test_doc_ids_for_messages_email_and_doc_id_paths_unaffected(tmp_path):
    """Regression guard: resolution by metadata.message_id and the message_id-is-
    NULL doc_id fallback still work after the file_id branch is added."""
    s = Store(tmp_path / "b.sqlite3", dim=4); s.init()
    s.upsert_chunk("gmail-x-body-0", "hi", "he",
                   {"source_type": "gmail", "message_id": "msg-x"})
    s.upsert_chunk("bare-doc-0", "yo", "hb", {"source_type": "note"})
    assert s.doc_ids_for_messages(["msg-x"]) == ["gmail-x-body-0"]
    assert s.doc_ids_for_messages(["bare-doc-0"]) == ["bare-doc-0"]


def test_init_indexes_chunk_metadata_lookup_paths(tmp_path):
    """doc_ids_for_messages (called per-extraction by drain) resolves chunks by
    metadata.message_id and metadata.file_id. Without an index on those JSON
    paths every call is a full `SCAN chunks` (~1.4s on the ~108k-chunk live
    store), so a drain cycle spends ~24 min scanning and starves recall. init()
    must create expression indexes matching exactly the _meta_extract() paths
    the query uses (json_extract, unconditionally and on every SQLite version —
    see store._meta_extract for why it must never be version-dependent), so the
    planner can turn the SCAN into an index SEARCH."""
    s = Store(tmp_path / "b.sqlite3", dim=4); s.init()
    with s._connect() as db:
        idx_sql = {
            row["name"]: (row["sql"] or "")
            for row in db.execute(
                "SELECT name, sql FROM sqlite_master "
                "WHERE type='index' AND tbl_name='chunks'").fetchall()
        }
    # An index whose expression matches the query's _meta_extract() path exactly.
    assert any(_meta_extract("$.message_id").replace(" ", "") in s.replace(" ", "")
               for s in idx_sql.values()), \
        f"no index on metadata.message_id; have {list(idx_sql)}"
    assert any(_meta_extract("$.file_id").replace(" ", "") in s.replace(" ", "")
               for s in idx_sql.values()), \
        f"no index on metadata.file_id; have {list(idx_sql)}"


def test_doc_ids_for_messages_query_is_index_backed(tmp_path):
    """The resolution query must be planned as index SEARCHes, never a full
    `SCAN chunks`. A single OR across the metadata paths defeats SQLite's
    index use (it can't union expression-indexes across an OR), so the query is
    built as a UNION of single-path SELECTs — each independently index-backed.
    Guards against a regression back to the OR form, which reintroduces the
    ~1.4s/call full scan that wedged the daemon."""
    s = Store(tmp_path / "b.sqlite3", dim=4); s.init()
    with s._connect() as db:
        # Representative distribution (as the live store has): distinct values in
        # each metadata path so every index is selective, mirroring gmail + Drive
        # + note chunks. Enough rows that the planner prefers indexes over a scan.
        for i in range(2000):
            db.execute("INSERT INTO chunks(doc_id,text,content_hash,metadata) "
                       "VALUES(?,?,?,?)",
                       (f"gmail-{i}-body-0", "x", f"h{i}",
                        f'{{"source_type":"gmail","message_id":"msg-{i}"}}'))
        for i in range(2000):
            db.execute("INSERT INTO chunks(doc_id,text,content_hash,metadata) "
                       "VALUES(?,?,?,?)",
                       (f"gdrive-F{i}-0", "x", f"hd{i}",
                        f'{{"source_type":"gdrive","file_id":"F{i}"}}'))
        # I6 added a fourth (event_id) arm for split calendar events, and the
        # anarlog meeting-session work added a fifth (session_id) arm, so the
        # binding count below is ids*5 rather than ids*3 and both the event and
        # session indexes have to be exercised too — same contract, two more
        # indexed paths.
        for i in range(2000):
            db.execute("INSERT INTO chunks(doc_id,text,content_hash,metadata) "
                       "VALUES(?,?,?,?)",
                       (f"cal-E{i}-0", "x", f"hc{i}",
                        f'{{"source_type":"calendar","event_id":"E{i}"}}'))
        for i in range(2000):
            db.execute("INSERT INTO chunks(doc_id,text,content_hash,metadata) "
                       "VALUES(?,?,?,?)",
                       (f"anarlog-S{i}-summary-0", "x", f"ha{i}",
                        f'{{"source_type":"anarlog","session_id":"S{i}"}}'))
        for i in range(2000):
            db.execute("INSERT INTO chunks(doc_id,text,content_hash,metadata) "
                       "VALUES(?,?,?,?)",
                       (f"note-{i}", "x", f"hn{i}", '{"source_type":"note"}'))
        db.execute("ANALYZE")
        plan = " ".join(
            tuple(r)[-1] for r in
            db.execute("EXPLAIN QUERY PLAN " + s._doc_ids_query(1),
                       ["x"] * 6).fetchall())
    assert "SCAN chunks" not in plan, f"full scan not eliminated: {plan}"
    assert "idx_chunks_msgid" in plan and "idx_chunks_fileid" in plan, \
        f"metadata indexes not used: {plan}"
    assert "idx_chunks_eventid" in plan, f"event_id arm not index-backed: {plan}"
    assert "idx_chunks_sessionid" in plan, \
        f"session_id arm not index-backed: {plan}"
    assert "idx_chunks_noteid" in plan, f"note_id arm not index-backed: {plan}"


def test_doc_ids_for_messages_strips_the_cal_prefix_for_the_event_arm(tmp_path):
    """thread_enrich._chunk_key emits `cal-<event_id>` as a calendar event's
    enrichment identity (the namespace every calendar row already uses), while
    the chunks carry the BARE id in metadata.event_id — so the event arm has to
    be bound with the prefix stripped or a split event resolves to nothing and
    drain discards its extraction forever."""
    s = Store(tmp_path / "b.sqlite3", dim=4); s.init()
    for i in range(3):
        s.upsert_chunk(f"cal-E7-{i}", f"part {i}", f"h{i}",
                       {"source_type": "calendar", "event_id": "E7",
                        "chunk_index": i, "chunk_total": 3})

    assert s.doc_ids_for_messages(["cal-E7"]) == ["cal-E7-0", "cal-E7-1", "cal-E7-2"]
    # The bare id is NOT the identity any more; nothing emits it, and it must not
    # resolve as a second namespace for the same event.
    assert s.doc_ids_for_messages(["E7"]) == []


def test_doc_ids_for_messages_does_not_widen_a_recurring_instance(tmp_path):
    """Only the `cal-` prefix is stripped, never the recurring-instance
    `_YYYYMMDDTHHMMSSZ` suffix (_base_cal_event_id's job, for series matching):
    each instance is its own document and must resolve to its own chunks only."""
    s = Store(tmp_path / "b.sqlite3", dim=4); s.init()
    for inst in ("R1_20260601T090000Z", "R1_20260608T090000Z"):
        s.upsert_chunk(f"cal-{inst}-0", "agenda", f"h{inst}",
                       {"source_type": "calendar", "event_id": inst,
                        "chunk_index": 0, "chunk_total": 2})

    assert s.doc_ids_for_messages(["cal-R1_20260601T090000Z"]) == [
        "cal-R1_20260601T090000Z-0"]


def test_init_indexes_thread_and_date_lookup_paths(tmp_path):
    """thread_chunks (recall expansion via retrieval_expand + stale passes)
    filters on metadata.thread_id; inbound_chunks_since (waiting-on, every cycle)
    range-filters on COALESCE(date,date_iso). Both full-scan the ~108k-chunk live
    store (~4.3s / ~2.9s) without matching expression indexes."""
    s = Store(tmp_path / "b.sqlite3", dim=4); s.init()
    with s._connect() as db:
        have = " ".join(
            (row["sql"] or "").replace(" ", "")
            for row in db.execute("SELECT sql FROM sqlite_master "
                "WHERE type='index' AND tbl_name='chunks'").fetchall())
    assert _meta_extract("$.thread_id").replace(" ", "") in have, \
        f"no index on metadata.thread_id: {have}"
    assert (_meta_extract("$.date").replace(" ", "") in have
            and _meta_extract("$.date_iso").replace(" ", "") in have), \
        f"no index on the inbound date expression: {have}"


def test_chunks_for_file_query_is_index_backed(tmp_path):
    """chunks_for_file resolves a Drive file's chunks. The old
    `doc_id LIKE ... ESCAPE` form disables SQLite's LIKE-index optimisation
    (full SCAN, ~432ms on the live store); resolving by metadata.file_id instead
    uses idx_chunks_fileid."""
    s = Store(tmp_path / "b.sqlite3", dim=4); s.init()
    with s._connect() as db:
        for i in range(2000):
            db.execute("INSERT INTO chunks(doc_id,text,content_hash,metadata) "
                       "VALUES(?,?,?,?)",
                       (f"gdrive-F{i}-0", "x", f"h{i}",
                        f'{{"file_id":"F{i}","chunk_index":0}}'))
        db.execute("ANALYZE")
        plan = " ".join(
            tuple(r)[-1] for r in
            db.execute("EXPLAIN QUERY PLAN " + s._chunks_for_file_query(),
                       ("F1",)).fetchall())
    assert "SCAN chunks" not in plan, f"full scan not eliminated: {plan}"
    assert "idx_chunks_fileid" in plan, f"file_id index not used: {plan}"


def test_chunks_for_file_resolves_file_id_with_like_metacharacters(tmp_path):
    """Regression guard for the file_id rewrite: a base64url file_id can contain
    '_' or '%' (LIKE metacharacters); resolution must still return every chunk of
    the file, in chunk_index order."""
    s = Store(tmp_path / "b.sqlite3", dim=4); s.init()
    fid = "aB_c%dE-f"
    for i in (2, 0, 1):  # insert out of order; output must be idx-ordered
        s.upsert_chunk(f"gdrive-{fid}-{i}", f"p{i}", f"h{i}",
                       {"file_id": fid, "chunk_index": i})
    assert [c["doc_id"] for c in s.chunks_for_file(fid)] == [
        f"gdrive-{fid}-{i}" for i in range(3)]


# --- graph tables (Task 4.2) ---------------------------------------------

def _store(tmp_path):
    s = Store(tmp_path / "g.sqlite3", dim=4)
    s.init()
    return s


def test_upsert_entity_idempotent_on_id_and_bumps_mentions(tmp_path):
    s = _store(tmp_path)
    first = s.upsert_entity("dana-okafor", "Dana Okafor", "person",
                            org="Acme", seen="2026-05-30")
    second = s.upsert_entity("dana-okafor", "Dana Okafor", "person",
                             org="Acme", seen="2026-05-31")
    assert first is True   # new entity row created
    assert second is False  # existing entity merged
    ents = s.list_entities()
    assert len(ents) == 1
    e = s.get_entity("dana-okafor")
    assert e["name"] == "Dana Okafor"
    assert e["org"] == "Acme"
    assert e["mentions"] == 2
    assert e["first_seen"] == "2026-05-30"
    assert e["last_seen"] == "2026-05-31"


def test_upsert_entity_fills_empty_org_and_name(tmp_path):
    s = _store(tmp_path)
    s.upsert_entity("marcus-reyes", "", "unknown", org="", seen="2026-05-30")
    s.upsert_entity("marcus-reyes", "Marcus Reyes", "person",
                    org="Acme", seen="2026-05-30")
    e = s.get_entity("marcus-reyes")
    assert e["name"] == "Marcus Reyes"
    assert e["org"] == "Acme"


def test_upsert_entity_backfills_empty_first_seen(tmp_path):
    s = _store(tmp_path)
    s.upsert_entity("stub-ent", "Stub", "unknown", org="", seen="")
    assert s.get_entity("stub-ent")["first_seen"] == ""
    s.upsert_entity("stub-ent", "Stub", "person", org="", seen="2026-05-30")
    assert s.get_entity("stub-ent")["first_seen"] == "2026-05-30"


def test_upsert_entity_preserves_earliest_first_seen(tmp_path):
    s = _store(tmp_path)
    s.upsert_entity("early-ent", "Early", "person", org="", seen="2026-05-01")
    s.upsert_entity("early-ent", "Early", "person", org="", seen="2026-05-30")
    assert s.get_entity("early-ent")["first_seen"] == "2026-05-01"


def test_get_entity_returns_none_when_absent(tmp_path):
    s = _store(tmp_path)
    assert s.get_entity("nobody") is None


def test_add_relation_dedups(tmp_path):
    s = _store(tmp_path)
    # entity_relations endpoints are enforced foreign keys into entities.
    for eid in ("dana-okafor", "marcus-reyes"):
        s.upsert_entity(eid, eid.replace("-", " ").title(), "person", "Acme", "2026-05-12")
    first = s.add_relation("dana-okafor", "reports_to", "marcus-reyes", source_doc_id="d1")
    second = s.add_relation("dana-okafor", "reports_to", "marcus-reyes", source_doc_id="d2")
    assert first is True   # new triple inserted
    assert second is False  # duplicate triple ignored
    rels = s.list_relations()
    assert len(rels) == 1
    assert rels[0]["entity_a"] == "dana-okafor"
    assert rels[0]["relation"] == "reports_to"
    assert rels[0]["entity_b"] == "marcus-reyes"


# --- meta accessors (Task 4.3) -------------------------------------------

def test_set_and_get_meta(tmp_path):
    s = _store(tmp_path)
    s.set_meta("enrich_mode", "deferred")
    assert s.get_meta("enrich_mode") == "deferred"


def test_get_meta_returns_none_when_absent(tmp_path):
    s = _store(tmp_path)
    assert s.get_meta("nonexistent_key") is None


def test_set_meta_overwrites_existing_value(tmp_path):
    s = _store(tmp_path)
    s.set_meta("enrich_mode", "deferred")
    s.set_meta("enrich_mode", "live")
    assert s.get_meta("enrich_mode") == "live"


def test_set_meta_does_not_touch_dim(tmp_path):
    # init() seeds dim; set_meta must not clobber it
    s = _store(tmp_path)
    s.set_meta("enrich_mode", "deferred")
    assert s.get_meta("dim") == "4"


def test_delete_meta_removes_row(tmp_path):
    s = _store(tmp_path)
    s.set_meta("some_key", "some_value")
    assert s.get_meta("some_key") == "some_value"
    s.delete_meta("some_key")
    assert s.get_meta("some_key") is None


def test_delete_meta_absent_key_is_noop(tmp_path):
    s = _store(tmp_path)
    s.delete_meta("nonexistent_key")   # must not raise
    assert s.get_meta("nonexistent_key") is None


# --- thread_chunks reader (Task 4.4) -------------------------------------

def test_thread_chunks_returns_matching_thread_only(tmp_path):
    s = _store(tmp_path)
    # Two chunks in thread t1, one chunk in thread t2.
    s.upsert_chunk("gmail-t1-a", "Can you send the campus budget?", "h1",
                   {"thread_id": "t1", "message_id": "msg-a", "source_type": "gmail"})
    s.upsert_chunk("gmail-t1-b", "Done, sent it through.", "h2",
                   {"thread_id": "t1", "message_id": "msg-b", "source_type": "gmail"})
    s.upsert_chunk("gmail-t2-a", "Unrelated thread message.", "h3",
                   {"thread_id": "t2", "message_id": "msg-c", "source_type": "gmail"})

    results = s.thread_chunks("t1")
    doc_ids = {r["doc_id"] for r in results}

    assert len(results) == 2
    assert doc_ids == {"gmail-t1-a", "gmail-t1-b"}
    # metadata must be parsed (not raw JSON string)
    for r in results:
        assert isinstance(r["metadata"], dict)
        assert r["metadata"]["thread_id"] == "t1"


def test_thread_chunks_returns_empty_for_unknown_thread(tmp_path):
    s = _store(tmp_path)
    s.upsert_chunk("gmail-t1-a", "Some message.", "h1",
                   {"thread_id": "t1", "source_type": "gmail"})
    assert s.thread_chunks("no-such-thread") == []


# --- graph readers for brain_context / brain_graph (Task 4.5) ------------

def _seed_graph(s):
    s.upsert_entity("dana-okafor", "Dana Okafor", "person", org="Acme")
    s.upsert_entity("marcus-reyes", "Marcus Reyes", "person", org="Acme")
    s.upsert_entity("college-2026", "College 2026", "project")
    s.add_relation("dana-okafor", "reports_to", "marcus-reyes", "doc-1")
    s.add_relation("dana-okafor", "works_on", "college-2026", "doc-2")
    s.add_unified_action(text="Confirm college timetable", owner="Dana Okafor")


def test_find_entity_by_id(tmp_path):
    s = _store(tmp_path)
    _seed_graph(s)
    ent = s.find_entity("dana-okafor")
    assert ent is not None
    assert ent["id"] == "dana-okafor"


def test_find_entity_by_name_case_insensitive(tmp_path):
    s = _store(tmp_path)
    _seed_graph(s)
    ent = s.find_entity("dana okafor")
    assert ent is not None
    assert ent["id"] == "dana-okafor"


def test_find_entity_by_slug_of_display_name(tmp_path):
    s = _store(tmp_path)
    _seed_graph(s)
    # "Dana Okafor" is neither a literal id nor matched by the name branch
    # exactly, but slugify("Dana Okafor") == "dana-okafor".
    ent = s.find_entity("Dana Okafor")
    assert ent is not None
    assert ent["id"] == "dana-okafor"


def test_find_entity_miss_returns_none(tmp_path):
    s = _store(tmp_path)
    _seed_graph(s)
    assert s.find_entity("nobody") is None


def test_relations_for_returns_in_and_out_edges(tmp_path):
    s = _store(tmp_path)
    _seed_graph(s)
    # Dana has two out-edges.
    dana = s.relations_for("dana-okafor")
    assert len(dana) == 2
    # Dana has one in-edge (dana reports_to dana).
    dana = s.relations_for("marcus-reyes")
    assert len(dana) == 1
    assert dana[0]["entity_a"] == "dana-okafor"
    assert dana[0]["entity_b"] == "marcus-reyes"


# --- enriched-chunk tracker (Task H1) ------------------------------------

def test_enriched_defaults_zero_on_upsert(tmp_path):
    s = _store(tmp_path)
    s.upsert_chunk("d1", "body", "h1", {"source_type": "gmail"})
    with s._connect() as db:
        row = db.execute("SELECT enriched FROM chunks WHERE doc_id=?", ("d1",)).fetchone()
    assert row["enriched"] == 0


def test_unenriched_chunks_returns_only_enriched_zero(tmp_path):
    s = _store(tmp_path)
    s.upsert_chunk("d1", "body one", "h1", {"k": 1})
    s.upsert_chunk("d2", "body two", "h2", {"k": 2})
    s.mark_enriched(["d1"])

    rows = s.unenriched_chunks()
    assert [r["doc_id"] for r in rows] == ["d2"]
    assert rows[0]["text"] == "body two"
    assert rows[0]["metadata"] == {"k": 2}  # metadata json-loaded


def test_unenriched_chunks_limit_caps_rows(tmp_path):
    """limit caps the rows returned; no-arg still returns the full backlog."""
    s = _store(tmp_path)
    for i in range(5):
        s.upsert_chunk(f"d{i}", f"body {i}", f"h{i}", {"k": i})

    assert len(s.unenriched_chunks(limit=2)) == 2
    assert len(s.unenriched_chunks()) == 5


def test_unenriched_chunks_never_returns_a_digest_chunk(tmp_path):
    """A digest chunk (doc_id "enriched-<thread_id>") is enrichment OUTPUT, never
    input — it must never be selected as backlog for (re-)extraction, regardless
    of how it ended up with enriched=0.

    Found while investigating whether a version-bump-triggered reflow could
    corrupt the entity graph: reflow_outdated_chunks resets enriched=0 on ANY
    chunk below the target version, including the digest chunks themselves
    (graph_write.apply calls store.mark_enriched([semantic_doc_id]) at whatever
    ENRICH_LOGIC_VERSION was current when the thread was enriched). Before this
    fix, group_unenriched_threads then pulled the digest into the SAME batch as
    its own thread's real messages (both share thread_id), and
    thread_enrich.reassemble_thread's own enriched- special-case split it back
    out into a fake extra "message" — subject and date intact, sender empty,
    body = the synthesized "People: .../Actions: .../Topics: ..." text — hands
    the model its own PRIOR SUMMARY presented as if it were another email in the
    thread. That risks re-deriving near-duplicate entities that the anti-
    hallucination check could catch, because the digest text trivially contains
    the exact names being checked against itself.
    """
    s = _store(tmp_path)
    s.upsert_chunk("gmail-m1-body-0", "real message content", "h1",
                   {"thread_id": "t1", "source_type": "gmail"})
    s.upsert_chunk("enriched-t1", "[Org] Email: Subject\n\nSummary here.", "h2",
                   {"thread_id": "t1", "source_type": "gmail_enriched_v2"})
    # Simulate the version-bump reset: BOTH the raw message and its own digest
    # sitting at enriched=0 at the same time.
    with s._connect(write=True) as db:
        db.execute("UPDATE chunks SET enriched=0")

    doc_ids = [r["doc_id"] for r in s.unenriched_chunks()]

    assert doc_ids == ["gmail-m1-body-0"], (
        f"the digest chunk leaked into the extraction backlog: {doc_ids}"
    )


def test_unenriched_chunks_independent_of_embedding(tmp_path):
    """Gated on enriched=0 only — an embedded-but-unenriched chunk still shows."""
    s = _store(tmp_path)
    s.upsert_chunk("d1", "body", "h1", {})
    rows = s.unembedded_chunks()
    s.write_embedding(rows[0]["rowid"], [1.0, 0, 0, 0])  # now embedded=1
    # still unenriched
    assert [r["doc_id"] for r in s.unenriched_chunks()] == ["d1"]


def test_mark_enriched_flips_rows(tmp_path):
    s = _store(tmp_path)
    s.upsert_chunk("d1", "x", "h1", {})
    s.upsert_chunk("d2", "y", "h2", {})
    assert len(s.unenriched_chunks()) == 2
    s.mark_enriched(["d1", "d2"])
    assert s.unenriched_chunks() == []


def test_mark_enriched_empty_list_is_noop(tmp_path):
    s = _store(tmp_path)
    s.upsert_chunk("d1", "x", "h1", {})
    s.mark_enriched([])  # must not raise, must not flip anything
    assert len(s.unenriched_chunks()) == 1


def test_init_migrates_legacy_chunks_table_missing_enriched(tmp_path):
    """init() must ADD enriched to a pre-existing chunks table that lacks it,
    without losing data, and unenriched_chunks must work afterwards."""
    import json
    p = tmp_path / "legacy.sqlite3"
    s = Store(p, dim=4)
    s.init()

    # Simulate a legacy store: drop the modern chunks table and recreate it
    # WITHOUT the enriched column, then insert a row.
    with s._connect() as db:
        db.execute("DROP TABLE chunks")
        db.execute("""CREATE TABLE chunks(
            rowid INTEGER PRIMARY KEY,
            doc_id TEXT UNIQUE, text TEXT, content_hash TEXT,
            metadata TEXT, embedded INTEGER DEFAULT 0)""")
        db.execute(
            "INSERT INTO chunks(doc_id,text,content_hash,metadata) VALUES(?,?,?,?)",
            ("legacy-1", "old body", "h1", json.dumps({"source_type": "gmail"})),
        )
        cols = {r["name"] for r in db.execute("PRAGMA table_info(chunks)").fetchall()}
        assert "enriched" not in cols  # confirm the legacy shape

    # Re-running init() must add the column without dropping the existing row.
    s.init()

    with s._connect() as db:
        cols = {r["name"] for r in db.execute("PRAGMA table_info(chunks)").fetchall()}
    assert "enriched" in cols

    rows = s.unenriched_chunks()
    assert len(rows) == 1
    assert rows[0]["doc_id"] == "legacy-1"
    assert rows[0]["text"] == "old body"  # no data loss
    assert rows[0]["metadata"] == {"source_type": "gmail"}

    # column is usable
    s.mark_enriched(["legacy-1"])
    assert s.unenriched_chunks() == []


def test_init_migration_is_idempotent(tmp_path):
    """Calling init() repeatedly on a store that already has enriched is safe."""
    s = _store(tmp_path)
    s.init()
    s.init()  # must not raise (no duplicate-column error)
    s.upsert_chunk("d1", "x", "h1", {})
    assert len(s.unenriched_chunks()) == 1


# --- upsert_chunk enriched-reset regression (Task H1 bug fix) ------------

def test_upsert_chunk_content_change_resets_enriched_and_embedded(tmp_path):
    """Changed content must reset both embedded=0 and enriched=0.

    Regression: the original UPDATE only reset embedded=0, leaving a changed
    chunk with enriched=1 — so the new content was re-embedded but never
    re-enriched, and stale graph rows from the old content were never corrected.
    """
    s = _store(tmp_path)

    # 1. Initial upsert; write embedding and mark enriched so both flags are 1.
    s.upsert_chunk("d1", "original text", "hash-v1", {"source_type": "gmail"})
    unembedded = s.unembedded_chunks()
    s.write_embedding(unembedded[0]["rowid"], [1.0, 0.0, 0.0, 0.0])
    s.mark_enriched(["d1"])

    # Confirm the chunk is no longer in either pending queue.
    assert s.unenriched_chunks() == []
    assert s.unembedded_chunks() == []

    # 2. Upsert the SAME doc_id with DIFFERENT text/content_hash.
    s.upsert_chunk("d1", "updated text", "hash-v2", {"source_type": "gmail"})

    # Must reappear in unenriched_chunks (enriched reset to 0).
    unenriched = s.unenriched_chunks()
    assert len(unenriched) == 1
    assert unenriched[0]["doc_id"] == "d1"
    assert unenriched[0]["text"] == "updated text"

    # Must also reappear in unembedded_chunks (embedded reset to 0).
    unembedded = s.unembedded_chunks()
    assert len(unembedded) == 1
    assert unembedded[0]["doc_id"] == "d1"


def test_upsert_chunk_same_content_hash_does_not_reset_enriched(tmp_path):
    """Idempotent path (same content_hash) must NOT touch enriched.

    Upserting unchanged content after marking enriched must leave the chunk
    out of unenriched_chunks.
    """
    s = _store(tmp_path)

    s.upsert_chunk("d1", "stable text", "hash-v1", {"source_type": "gmail"})
    s.mark_enriched(["d1"])
    assert s.unenriched_chunks() == []

    # Re-upsert with the SAME content_hash — must be a no-op.
    s.upsert_chunk("d1", "stable text", "hash-v1", {"source_type": "gmail"})

    # Still not in unenriched_chunks.
    assert s.unenriched_chunks() == []


# --- entity merge + audit (R4) -------------------------------------------

def test_merge_repoints_dedups_drops_self_loops_and_removes_loser(tmp_path):
    """merge_entities repoints relations onto the winner, dedups against the
    UNIQUE triple, drops self-loops, and removes the loser from relations."""
    s = _store(tmp_path)
    s.upsert_entity("dana", "dana", "person", org="", seen="2026-05-30")
    s.upsert_entity("ps-dana", "Ps Dana", "person", org="Acme", seen="2026-05-30")
    s.upsert_entity("acc", "NCF", "org", org="", seen="2026-05-30")

    s.add_relation("ps-dana", "works_at", "acc")        # repoints cleanly
    s.add_relation("dana", "works_at", "acc")            # collides on UNIQUE after repoint
    s.add_relation("ps-dana", "mentioned_with", "dana")  # becomes a self-loop after repoint

    s.merge_entities("ps-dana", "dana", canonical_name="Marcus Reyes", method="llm")

    ids = {e["id"] for e in s.list_entities()}
    assert "ps-dana" not in ids
    assert "dana" in ids

    rels = s.list_relations()
    # No relation references the loser.
    assert all(r["entity_a"] != "ps-dana" and r["entity_b"] != "ps-dana" for r in rels)
    # Exactly one (dana, works_at, acc) — the collision was deduped.
    works = [r for r in rels if r["relation"] == "works_at"]
    assert len(works) == 1
    assert works[0]["entity_a"] == "dana" and works[0]["entity_b"] == "acc"
    # No self-loop.
    assert all(r["entity_a"] != r["entity_b"] for r in rels)


def test_merge_scalar_precedence_and_mention_sum(tmp_path):
    s = _store(tmp_path)
    # Winner is a stub: empty org, unknown type. Loser carries the real values.
    s.upsert_entity("dana", "dana", "unknown", org="", seen="2026-05-30")  # mentions=1
    s.upsert_entity("ps-dana", "Ps Dana", "person", org="Acme", seen="2026-05-30")
    s.upsert_entity("ps-dana", "Ps Dana", "person", org="Acme", seen="2026-05-31")  # mentions=2

    s.merge_entities("ps-dana", "dana", canonical_name="Marcus Reyes", method="llm")

    win = s.get_entity("dana")
    assert win["name"] == "Marcus Reyes"      # canonical_name override
    assert win["org"] == "Acme"          # winner org was "" -> loser's real org
    assert win["type"] == "person"              # winner was "unknown" -> upgraded
    assert win["mentions"] == 3                  # 1 + 2 summed


def test_merge_writes_audit_row(tmp_path):
    s = _store(tmp_path)
    s.upsert_entity("dana", "dana", "person", org="Acme", seen="2026-05-30")
    s.upsert_entity("ps-dana", "Ps Dana", "person", org="Acme", seen="2026-05-30")

    s.merge_entities("ps-dana", "dana", method="llm")

    merges = s.list_entity_merges()
    assert len(merges) == 1
    row = merges[-1]
    assert row["loser_id"] == "ps-dana"
    assert row["winner_id"] == "dana"
    assert row["method"] == "llm"
    assert row["loser_name"] == "Ps Dana"
    assert row.get("at")  # CURRENT_TIMESTAMP populated


def test_merge_is_noop_when_loser_equals_winner(tmp_path):
    s = _store(tmp_path)
    s.upsert_entity("dana", "Dana", "person", org="Acme", seen="2026-05-30")
    s.merge_entities("dana", "dana")
    assert {e["id"] for e in s.list_entities()} == {"dana"}
    assert s.list_entity_merges() == []


def test_merge_is_noop_when_an_id_is_missing(tmp_path):
    s = _store(tmp_path)
    s.upsert_entity("dana", "Dana", "person", org="Acme", seen="2026-05-30")
    # Neither call should crash or mutate anything.
    s.merge_entities("ghost", "dana")
    s.merge_entities("dana", "ghost")
    assert {e["id"] for e in s.list_entities()} == {"dana"}
    assert s.list_entity_merges() == []


def test_entities_for_resolution_returns_five_fields(tmp_path):
    s = _store(tmp_path)
    s.upsert_entity("dana", "Dana", "person", org="Acme", seen="2026-05-30")
    s.upsert_entity("acc", "NCF", "org", org="", seen="2026-05-30")
    rows = s.entities_for_resolution()
    assert len(rows) == 2
    for r in rows:
        assert set(r.keys()) == {"id", "name", "type", "org", "mentions"}
    by_id = {r["id"]: r for r in rows}
    assert by_id["dana"]["name"] == "Dana"
    assert by_id["dana"]["org"] == "Acme"


def test_stale_reextract_roundtrip(tmp_path):
    from mcpbrain.store import Store
    s = Store(tmp_path / "b.sqlite3", dim=4)
    s.init()
    assert s.get_stale_reextract("thread-A") is None
    s.set_stale_reextract("thread-A", "sig123", "2026-06-09T00:00:00Z")
    row = s.get_stale_reextract("thread-A")
    assert row["thread_id"] == "thread-A"
    assert row["signature"] == "sig123"
    assert row["triggered_at"] == "2026-06-09T00:00:00Z"
    # upsert replaces in place
    s.set_stale_reextract("thread-A", "sig456", "2026-06-09T01:00:00Z")
    assert s.get_stale_reextract("thread-A")["signature"] == "sig456"


def _add_thread_chunk(s, doc_id, thread_id, text, chash, enriched):
    # Insert a chunk with a thread_id in metadata, then set enriched directly.
    s.upsert_chunk(doc_id, text, chash, {"thread_id": thread_id})
    with s._connect() as db:
        db.execute("UPDATE chunks SET enriched=? WHERE doc_id=?", (enriched, doc_id))


def test_thread_helpers(tmp_path):
    from mcpbrain.store import Store
    s = Store(tmp_path / "b.sqlite3", dim=4)
    s.init()
    _add_thread_chunk(s, "d1", "T1", "hello", "h1", enriched=1)
    _add_thread_chunk(s, "d2", "T1", "world", "h2", enriched=1)
    _add_thread_chunk(s, "d3", "T2", "other", "h3", enriched=0)

    # T1 fully enriched -> no unenriched; T2 has an unenriched chunk
    assert s.thread_has_unenriched("T1") is False
    assert s.thread_has_unenriched("T2") is True

    # signature is stable and order-independent of insertion
    sig_before = s.thread_signature("T1")
    assert isinstance(sig_before, str) and len(sig_before) == 64

    # mark_thread_unenriched flips only T1's chunks, returns the count
    assert s.mark_thread_unenriched("T1") == 2
    assert s.thread_has_unenriched("T1") is True
    assert s.thread_has_unenriched("T2") is True  # untouched

    # resetting enriched does NOT change content -> signature unchanged
    assert s.thread_signature("T1") == sig_before

    # changing content DOES change the signature
    _add_thread_chunk(s, "d1", "T1", "hello edited", "h1b", enriched=1)
    assert s.thread_signature("T1") != sig_before


def test_clickup_closed_setter(tmp_path):
    from mcpbrain.store import Store
    s = Store(tmp_path / "b.sqlite3", dim=4)
    s.init()
    aid = s.add_unified_action(text="Do thing", owner="Sam")
    # default is NULL (never observed)
    assert s.get_unified_action(aid)["clickup_closed"] is None
    s.set_action_clickup_closed(aid, True)
    assert s.get_unified_action(aid)["clickup_closed"] == 1
    s.set_action_clickup_closed(aid, False)
    assert s.get_unified_action(aid)["clickup_closed"] == 0


def test_store_dim_from_path_returns_none_for_missing_db(tmp_path):
    from mcpbrain.store import store_dim_from_path
    assert store_dim_from_path(tmp_path / "missing.sqlite3") is None


def test_store_dim_from_path_returns_dim_for_existing_store(tmp_path):
    from mcpbrain.store import Store, store_dim_from_path
    s = Store(tmp_path / "b.sqlite3", dim=4)
    s.init()
    assert store_dim_from_path(tmp_path / "b.sqlite3") == 4


def test_mark_enriched_stamps_logic_version(tmp_path):
    from mcpbrain.store import Store, ENRICH_LOGIC_VERSION
    s = Store(tmp_path / "b.sqlite3", dim=4); s.init()
    s.upsert_chunk("d1", "x", "h1", {})
    s.mark_enriched(["d1"])
    with s._connect() as db:
        row = db.execute("SELECT enriched, enriched_version FROM chunks WHERE doc_id='d1'").fetchone()
    assert row["enriched"] == 1 and row["enriched_version"] == ENRICH_LOGIC_VERSION


def test_enrich_logic_version_is_not_bumped_for_derivable_metadata():
    """Guard on a decision, not on a number.

    ENRICH_LOGIC_VERSION was bumped 1->2 on 2026-07-29 to push spec 2's C2/C4
    metadata fixes through the whole corpus, and reverted a day later: `date` is
    recoverable from each digest's own "Date:" line (~70%) and `source_type`
    entirely from `thread_id`, so the bump would have re-enriched ~56.6k chunks
    through Haiku for what mcpbrain/digest_provenance.py does for free — and for
    the other 30% it could not have worked either, their source chunks having been
    pruned by retention.

    Bump this when the enrichment LOGIC changes, i.e. when the model's OUTPUT
    would differ. This test is here to make anyone bumping it for a metadata
    backfill stop and read that reasoning first."""
    from mcpbrain.store import ENRICH_LOGIC_VERSION

    assert ENRICH_LOGIC_VERSION == 1


def test_reflow_outdated_chunks_resets_only_old_versions(tmp_path):
    from mcpbrain.store import Store, ENRICH_LOGIC_VERSION
    s = Store(tmp_path / "b.sqlite3", dim=4); s.init()
    s.upsert_chunk("old", "x", "h1", {}); s.upsert_chunk("cur", "y", "h2", {})
    s.mark_enriched(["old"], version=0)         # enriched under older logic
    s.mark_enriched(["cur"])                    # current version
    with s._connect() as db:                    # pretend both are embedded
        db.execute("UPDATE chunks SET embedded=1")
    assert s.reflow_outdated_chunks(ENRICH_LOGIC_VERSION, cap=10) == 1
    with s._connect() as db:
        rows = {r["doc_id"]: r for r in
                db.execute("SELECT doc_id, enriched, embedded FROM chunks").fetchall()}
    assert rows["old"]["enriched"] == 0 and rows["old"]["embedded"] == 1   # re-flowed, embedding kept
    assert rows["cur"]["enriched"] == 1                                    # current stays
    assert s.reflow_outdated_chunks(ENRICH_LOGIC_VERSION, cap=10) == 0     # nothing left outdated


def test_reflow_outdated_chunks_never_resets_a_digest_chunk(tmp_path):
    """A digest (doc_id enriched-<thread_id>) is enrichment OUTPUT, never input:
    there is nothing to "re-flow" for the digest ITSELF — when its thread is
    genuinely re-extracted, graph_write.apply regenerates and re-stamps this
    exact chunk anyway. Resetting it here only manufactures backlog noise and
    (before unenriched_chunks' own doc_id guard) risked the digest text being
    fed back to the model as if it were a real thread message. Belt-and-
    suspenders: this is the WRITE-side half of that fix, so a future
    ENRICH_LOGIC_VERSION bump cannot reintroduce the reset even if the
    unenriched_chunks guard were ever removed."""
    from mcpbrain.store import Store, ENRICH_LOGIC_VERSION
    s = Store(tmp_path / "b.sqlite3", dim=4); s.init()
    s.upsert_chunk("old", "x", "h1", {})
    s.upsert_chunk("enriched-t1", "[Org] Email: s\n\nSummary.", "h2",
                  {"thread_id": "t1", "source_type": "gmail_enriched_v2"})
    s.mark_enriched(["old"], version=0)
    s.mark_enriched(["enriched-t1"], version=0)
    with s._connect() as db:
        db.execute("UPDATE chunks SET embedded=1")

    reset = s.reflow_outdated_chunks(ENRICH_LOGIC_VERSION, cap=10)

    assert reset == 1, "only the real chunk should have been reset"
    with s._connect() as db:
        rows = {r["doc_id"]: r["enriched"] for r in
                db.execute("SELECT doc_id, enriched FROM chunks").fetchall()}
    assert rows["old"] == 0
    assert rows["enriched-t1"] == 1, "the digest chunk must never be reset"


# --- reversible entity suppression (Session-4, Task 2.1) -----------------

def test_suppress_entity_writes_row_and_returns_true(tmp_path):
    s = _store(tmp_path)
    s.upsert_entity("e1", "Junk Entity", "person", org="", seen="2026-05-30")

    assert s.suppress_entity("e1", reason="extraction noise") is True

    with s._connect() as db:
        row = db.execute(
            "SELECT entity_id, reason, suppressed_at FROM entity_suppressions WHERE entity_id='e1'"
        ).fetchone()
    assert row is not None
    assert row["reason"] == "extraction noise"
    assert row["suppressed_at"]  # ISO timestamp populated


def test_suppress_entity_does_not_touch_entities_table(tmp_path):
    """Suppression is purely a row in entity_suppressions — the entities row
    (and thus the entity's data) is never mutated or deleted."""
    s = _store(tmp_path)
    s.upsert_entity("e1", "Junk Entity", "person", org="Acme", seen="2026-05-30")

    s.suppress_entity("e1", reason="orphan")

    entities = {e["id"]: e for e in s.list_entities()}
    assert "e1" in entities
    assert entities["e1"]["name"] == "Junk Entity"


def test_suppress_entity_returns_false_for_unknown_id(tmp_path):
    s = _store(tmp_path)
    assert s.suppress_entity("ghost", reason="noise") is False
    with s._connect() as db:
        row = db.execute("SELECT * FROM entity_suppressions WHERE entity_id='ghost'").fetchone()
    assert row is None


def test_unsuppress_entity_removes_row_entity_recoverable(tmp_path):
    s = _store(tmp_path)
    s.upsert_entity("e1", "Junk Entity", "person", org="", seen="2026-05-30")
    s.suppress_entity("e1", reason="noise")

    assert s.unsuppress_entity("e1") is True

    with s._connect() as db:
        row = db.execute("SELECT * FROM entity_suppressions WHERE entity_id='e1'").fetchone()
    assert row is None
    # Entity row itself was never touched, so it's still there post-unsuppress.
    assert "e1" in {e["id"] for e in s.list_entities()}


def test_unsuppress_entity_returns_false_when_no_row(tmp_path):
    s = _store(tmp_path)
    s.upsert_entity("e1", "Junk Entity", "person", org="", seen="2026-05-30")
    assert s.unsuppress_entity("e1") is False


def _seed_entity(store, eid="e1", name="Alice", **kw):
    with store._connect() as db:
        db.execute("INSERT INTO entities(id,name,type) VALUES(?,?,'person')", (eid, name))

def test_rename_entity_sets_name_and_keeps_alias(tmp_path):
    from mcpbrain.store import Store
    s = Store(tmp_path / "b.sqlite3", dim=4); s.init(); _seed_entity(s)
    assert s.rename_entity("e1", "Alice Smith") is True
    e = s.get_entity("e1")
    assert e["name"] == "Alice Smith"
    assert "Alice" in e["aliases"].split("|")

def test_rename_entity_unknown_id(tmp_path):
    from mcpbrain.store import Store
    s = Store(tmp_path / "b.sqlite3", dim=4); s.init()
    assert s.rename_entity("nope", "X") is False

def test_set_entity_email_and_notes(tmp_path):
    from mcpbrain.store import Store
    s = Store(tmp_path / "b.sqlite3", dim=4); s.init(); _seed_entity(s)
    assert s.set_entity_email("e1", "alice@acme.com") is True
    assert s.set_entity_notes("e1", "prefers email") is True
    e = s.get_entity("e1")
    assert e["email_addr"] == "alice@acme.com" and e["notes"] == "prefers email"


def test_append_occurrence_inserts(tmp_path):
    s = Store(tmp_path / "b.sqlite3", dim=4); s.init()
    s.upsert_entity("meeting-acme-board", "Board", "meeting", "Acme", "2026-01-01")
    assert s.append_occurrence("meeting-acme-board", "2026-01-05", "budget review", "m1") is True
    with s._connect() as db:
        rows = db.execute(
            "SELECT valid_from, value, source, attribute FROM entity_observations "
            "WHERE entity_id='meeting-acme-board'").fetchall()
    assert len(rows) == 1
    assert rows[0]["attribute"] == "occurrence"
    assert rows[0]["valid_from"] == "2026-01-05"


def test_append_occurrence_idempotent(tmp_path):
    s = Store(tmp_path / "b.sqlite3", dim=4); s.init()
    s.upsert_entity("meeting-acme-board", "Board", "meeting", "Acme", "2026-01-01")
    s.append_occurrence("meeting-acme-board", "2026-01-05", "v", "m1")
    assert s.append_occurrence("meeting-acme-board", "2026-01-05", "v", "m1") is False
    with s._connect() as db:
        n = db.execute("SELECT COUNT(*) FROM entity_observations "
                       "WHERE entity_id='meeting-acme-board'").fetchone()[0]
    assert n == 1


def test_append_occurrence_distinct_dates_coexist(tmp_path):
    s = Store(tmp_path / "b.sqlite3", dim=4); s.init()
    s.upsert_entity("meeting-acme-board", "Board", "meeting", "Acme", "2026-01-01")
    s.append_occurrence("meeting-acme-board", "2026-01-05", "a", "m1")
    s.append_occurrence("meeting-acme-board", "2026-01-12", "b", "m2")
    with s._connect() as db:
        n = db.execute("SELECT COUNT(*) FROM entity_observations "
                       "WHERE entity_id='meeting-acme-board'").fetchone()[0]
    assert n == 2  # occurrences accumulate; no supersession


def test_meeting_source_doc_ids_via_email_link(store):
    store.upsert_entity("board-12-may", "Board 12 May", "meeting", "Acme", "2026-05-12")
    store.upsert_chunk("gmail-m1-body-0", "text", "h1", {"message_id": "m1"})
    store.link_email_entity("m1", "board-12-may", role="about")
    assert store.meeting_source_doc_ids() == ["gmail-m1-body-0"]


def test_reset_enriched(store):
    store.upsert_chunk("d1", "t", "h", {})
    store.mark_enriched(["d1"])
    assert store.reset_enriched(["d1"]) == 1
    with store._connect() as db:
        row = db.execute("SELECT enriched, enriched_version FROM chunks WHERE doc_id='d1'").fetchone()
    assert row["enriched"] == 0 and row["enriched_version"] == 0


def test_drop_cold_filters_cold_chunks_preserving_order(store):
    # drain's Drive file-wide resolve can return a mix of hot and cold chunks
    # (file_id matches are enrich_state-blind); drop_cold is the seam that
    # filters cold ones out right before apply/mark_enriched so a Drive
    # extraction only marks the chunks its text actually covered.
    store.upsert_chunk("d1", "t", "h1", {})
    store.upsert_chunk("d2", "t", "h2", {})
    store.upsert_chunk("d3", "t", "h3", {})
    store.set_enrich_state(["d2"], "cold")
    assert store.drop_cold(["d1", "d2", "d3"]) == ["d1", "d3"]


def test_drop_cold_noop_when_no_cold_chunks(store):
    store.upsert_chunk("d1", "t", "h1", {})
    store.upsert_chunk("d2", "t", "h2", {})
    assert store.drop_cold(["d1", "d2"]) == ["d1", "d2"]


def test_drop_cold_empty_input_returns_empty(store):
    assert store.drop_cold([]) == []


def test_meeting_series_for_old_unique_match(store):
    # old bare entity + new series both linked to message m1 -> maps old->series.
    # The series candidate must carry an occurrence observation (M8) to count
    # as GENUINE — that's what append_occurrence records for a re-extracted series.
    store.upsert_entity("board-12-may", "Board 12 May", "meeting", "Acme", "2026-05-12")
    store.upsert_entity("meeting-acme-board", "Board", "meeting", "Acme", "2026-05-12")
    store.append_occurrence("meeting-acme-board", "2026-05-12", "board mtg", "m1")
    store.link_email_entity("m1", "board-12-may", role="about")
    store.link_email_entity("m1", "meeting-acme-board", role="about")
    assert store.meeting_series_for_old("board-12-may") == "meeting-acme-board"


def test_meeting_series_for_old_ignores_legacy_bare_slug_without_occurrence(store):
    # A legacy bare 'meeting-*' slug with no occurrence observation must never
    # be counted as a candidate series (M8) — it isn't a genuine re-extracted
    # series, just an old id that happens to share the 'meeting-' prefix.
    store.upsert_entity("board-12-may", "Board 12 May", "meeting", "Acme", "2026-05-12")
    store.upsert_entity("meeting-with-bob", "Meeting with Bob", "meeting", "Acme", "2026-05-12")
    store.link_email_entity("m1", "board-12-may", role="about")
    store.link_email_entity("m1", "meeting-with-bob", role="about")
    assert store.meeting_series_for_old("board-12-may") is None


def test_meeting_series_for_old_ambiguous_returns_none(store):
    store.upsert_entity("board-12-may", "Board 12 May", "meeting", "Acme", "2026-05-12")
    store.upsert_entity("meeting-acme-board", "Board", "meeting", "Acme", "2026-05-12")
    store.upsert_entity("meeting-acme-staff", "Staff", "meeting", "Acme", "2026-05-12")
    # Both candidates must be GENUINE series (carry an occurrence observation) for
    # this to exercise the real 2-series ambiguity path — without them the
    # occurrence-EXISTS filter in meeting_series_for_old would drop both and return
    # None for the wrong reason (zero candidates, not ambiguity).
    store.append_occurrence("meeting-acme-board", "2026-05-12", "occ", "m1")
    store.append_occurrence("meeting-acme-staff", "2026-05-12", "occ", "m2")
    store.link_email_entity("m1", "board-12-may", role="about")
    store.link_email_entity("m1", "meeting-acme-board", role="about")
    store.link_email_entity("m1", "meeting-acme-staff", role="about")
    assert store.meeting_series_for_old("board-12-may") is None


def test_meeting_series_for_old_matches_via_calendar_evidence(store):
    # A calendar-sourced legacy meeting predates the email_entities linkage
    # convention entirely (real-store finding: ALL 294 legacy meetings had zero
    # email_entities rows), so the email_entities join can never match it. The
    # calendar-evidence fallback matches old_id's entity_relations.evidence (the
    # bare Calendar event id) against the new series' own calendar-derived
    # email_entities.message_id ('cal-<event_id>').
    store.upsert_entity("meeting-standup-20260512", "Standup 12 May", "meeting",
                        "Acme", "2026-05-12")
    store.upsert_entity("meeting-acme-standup", "Standup", "meeting", "Acme", "2026-05-12")
    store.append_occurrence("meeting-acme-standup", "2026-05-12", "standup", "cal-evt123")
    store.link_email_entity("cal-evt123", "meeting-acme-standup", role="about")
    store.upsert_entity("topic-standup", "standup", "topic", "Acme", "2026-05-12")
    upsert_relation(store, "meeting-standup-20260512", "involved_in", "topic-standup",
                     valid_from="2026-05-12", evidence="evt123", source_doc_id="")
    assert store.meeting_series_for_old("meeting-standup-20260512") == "meeting-acme-standup"


def test_meeting_series_for_old_matches_via_calendar_evidence_recurring_instance(store):
    # old_id's evidence is the bare event id; the new series may be linked via a
    # recurring-instance-suffixed doc_id ('cal-<event_id>_<instant>') — base
    # event id comparison must still match.
    store.upsert_entity("meeting-standup-20260512", "Standup 12 May", "meeting",
                        "Acme", "2026-05-12")
    store.upsert_entity("meeting-acme-standup", "Standup", "meeting", "Acme", "2026-05-12")
    store.append_occurrence("meeting-acme-standup", "2026-05-12", "standup",
                            "cal-evt123_20260512T090000Z")
    store.link_email_entity("cal-evt123_20260512T090000Z", "meeting-acme-standup", role="about")
    store.upsert_entity("topic-standup", "standup", "topic", "Acme", "2026-05-12")
    upsert_relation(store, "meeting-standup-20260512", "involved_in", "topic-standup",
                     valid_from="2026-05-12", evidence="evt123", source_doc_id="")
    assert store.meeting_series_for_old("meeting-standup-20260512") == "meeting-acme-standup"


def test_meeting_series_for_old_calendar_evidence_ambiguous_returns_none(store):
    # old_id's evidence matches TWO distinct genuine series via the calendar
    # fallback -> ambiguous, must stay None (non-destructive policy).
    store.upsert_entity("meeting-standup-20260512", "Standup 12 May", "meeting",
                        "Acme", "2026-05-12")
    store.upsert_entity("meeting-acme-standup", "Standup", "meeting", "Acme", "2026-05-12")
    store.upsert_entity("meeting-acme-sync", "Sync", "meeting", "Acme", "2026-05-12")
    store.append_occurrence("meeting-acme-standup", "2026-05-12", "standup", "cal-evt123")
    store.append_occurrence("meeting-acme-sync", "2026-05-12", "sync", "cal-evt123")
    store.link_email_entity("cal-evt123", "meeting-acme-standup", role="about")
    store.link_email_entity("cal-evt123", "meeting-acme-sync", role="about")
    store.upsert_entity("topic-standup", "standup", "topic", "Acme", "2026-05-12")
    upsert_relation(store, "meeting-standup-20260512", "involved_in", "topic-standup",
                     valid_from="2026-05-12", evidence="evt123", source_doc_id="")
    assert store.meeting_series_for_old("meeting-standup-20260512") is None


def test_merge_repoints_observations_email_and_carries_aliases(tmp_path):
    """merge_entities must not orphan the loser's observations/email links, and
    must carry the loser's name (and aliases) onto the winner as aliases."""
    from mcpbrain.store import Store
    s = Store(tmp_path / "m.sqlite3", dim=4); s.init()
    with s._connect() as db:
        db.execute("INSERT INTO entities(id,name,type) VALUES('alice','Alice','person')")
        db.execute("INSERT INTO entities(id,name,type,aliases) VALUES('al','Alice A.','person','Ali')")
        db.execute("INSERT INTO entity_observations(entity_id,attribute,value) VALUES('al','role','Lead')")
        db.execute("INSERT INTO email_entities(message_id,entity_id,role) VALUES('m1','al','from')")
    s.merge_entities("al", "alice")
    with s._connect() as db:
        assert db.execute("SELECT entity_id FROM entity_observations WHERE attribute='role'").fetchone()["entity_id"] == "alice"
        assert db.execute("SELECT entity_id FROM email_entities WHERE message_id='m1'").fetchone()["entity_id"] == "alice"
        assert db.execute("SELECT COUNT(*) FROM entity_observations WHERE entity_id='al'").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM email_entities WHERE entity_id='al'").fetchone()[0] == 0
    aliases = s.get_entity("alice")["aliases"].split("|")
    assert "Alice A." in aliases and "Ali" in aliases   # loser name + loser's own alias carried


# --- doc_ids_for_file (exact metadata.file_id match, not a doc_id LIKE/range) --

def test_doc_ids_for_file_a_hyphenated_file_id_does_not_leak_into_a_prefix_sibling(tmp_path):
    """Drive file ids use the base64url alphabet (embed '-'), so file_id 'abc'
    and file_id 'abc-1' are both real shapes, and 'gdrive-abc-1-0' (file
    'abc-1', chunk 0) would satisfy any `doc_id LIKE 'gdrive-abc-%'` or RANGE
    bound built from file 'abc'. An exact metadata.file_id match can't
    confuse them regardless of what characters either file id contains."""
    s = Store(tmp_path / "b.sqlite3", dim=4); s.init()
    s.upsert_chunk("gdrive-abc-0", "short file's only chunk", "h1",
                   {"source_type": "gdrive", "file_id": "abc"})
    s.upsert_chunk("gdrive-abc-1-0", "the OTHER file's chunk 0", "h2",
                   {"source_type": "gdrive", "file_id": "abc-1"})

    assert s.doc_ids_for_file("abc") == ["gdrive-abc-0"]
    assert s.doc_ids_for_file("abc-1") == ["gdrive-abc-1-0"]


def test_doc_ids_for_file_is_case_sensitive(tmp_path):
    """SQL LIKE is ASCII case-insensitive by default; an exact metadata match
    is not, so a file_id differing only in case must not cross-match."""
    s = Store(tmp_path / "b.sqlite3", dim=4); s.init()
    s.upsert_chunk("gdrive-FID-0", "upper", "h1",
                   {"source_type": "gdrive", "file_id": "FID"})
    s.upsert_chunk("gdrive-fid-0", "lower", "h2",
                   {"source_type": "gdrive", "file_id": "fid"})

    assert s.doc_ids_for_file("FID") == ["gdrive-FID-0"]
    assert s.doc_ids_for_file("fid") == ["gdrive-fid-0"]


def test_doc_ids_for_file_a_like_wildcard_char_does_not_over_match(tmp_path):
    """file_id 'F_1' contains a SQL LIKE single-char wildcard; it must not
    match doc_ids for an unrelated file_id like 'FA1'."""
    s = Store(tmp_path / "b.sqlite3", dim=4); s.init()
    s.upsert_chunk("gdrive-F_1-0", "underscore file", "h1",
                   {"source_type": "gdrive", "file_id": "F_1"})
    s.upsert_chunk("gdrive-FA1-0", "unrelated file", "h2",
                   {"source_type": "gdrive", "file_id": "FA1"})

    assert s.doc_ids_for_file("F_1") == ["gdrive-F_1-0"]


# --- doc_root_content_hashes (content-hash dedup's document-cluster signal) --

def _gdrive_meta(file_id):
    return {"source_type": "gdrive", "file_id": file_id}


def test_doc_root_content_hashes_returns_full_set_per_root(tmp_path):
    """Each root's returned set is the DISTINCT content_hash values across every
    chunk under that root, not just one chunk's hash — the whole-document
    fingerprint hybrid_search's dedup needs to tell a genuine duplicate FILE
    from a document that merely shares one chunk with another."""
    s = Store(tmp_path / "b.sqlite3", dim=4); s.init()
    s.upsert_chunk("gdrive-p-0", "alpha", "h0", _gdrive_meta("p"))
    s.upsert_chunk("gdrive-p-1", "beta", "h1", _gdrive_meta("p"))
    s.upsert_chunk("gdrive-q-0", "gamma", "h2", _gdrive_meta("q"))

    result = s.doc_root_content_hashes(["gdrive-p", "gdrive-q"])

    assert result["gdrive-p"] == frozenset({"h0", "h1"})
    assert result["gdrive-q"] == frozenset({"h2"})


def test_doc_root_content_hashes_equal_sets_for_true_duplicate_files(tmp_path):
    """Two independently-chunked copies of the same whole file (identical text,
    different file_ids) must resolve to EQUAL hash sets — this equality is
    exactly what lets hybrid_search's dedup tell them apart from two merely
    similar documents."""
    s = Store(tmp_path / "b.sqlite3", dim=4); s.init()
    s.upsert_chunk("gdrive-p-0", "alpha", "h0", _gdrive_meta("p"))
    s.upsert_chunk("gdrive-p-1", "beta", "h1", _gdrive_meta("p"))
    s.upsert_chunk("gdrive-q-0", "alpha", "h0", _gdrive_meta("q"))
    s.upsert_chunk("gdrive-q-1", "beta", "h1", _gdrive_meta("q"))

    result = s.doc_root_content_hashes(["gdrive-p", "gdrive-q"])

    assert result["gdrive-p"] == result["gdrive-q"] == frozenset({"h0", "h1"})


def test_doc_root_content_hashes_unequal_sets_when_only_one_chunk_matches(tmp_path):
    """Two documents that share only ONE chunk (e.g. a boilerplate/template
    header) while the rest of their own chunks diverge must resolve to
    UNEQUAL sets, so hybrid_search's dedup does not mistake them for a
    duplicate whole file."""
    s = Store(tmp_path / "b.sqlite3", dim=4); s.init()
    s.upsert_chunk("gdrive-p-0", "shared header", "hshared", _gdrive_meta("p"))
    s.upsert_chunk("gdrive-p-1", "p body", "hp1", _gdrive_meta("p"))
    s.upsert_chunk("gdrive-q-0", "shared header", "hshared", _gdrive_meta("q"))
    s.upsert_chunk("gdrive-q-1", "q body", "hq1", _gdrive_meta("q"))

    result = s.doc_root_content_hashes(["gdrive-p", "gdrive-q"])

    assert result["gdrive-p"] != result["gdrive-q"]
    assert result["gdrive-p"] & result["gdrive-q"] == frozenset({"hshared"})


def test_doc_root_content_hashes_batches_many_roots_in_one_call(tmp_path):
    """The whole point of batching (vs. one query per candidate) is that an
    arbitrary number of roots resolve correctly from a SINGLE call."""
    s = Store(tmp_path / "b.sqlite3", dim=4); s.init()
    roots = [f"gdrive-r{i}" for i in range(12)]
    for i, root in enumerate(roots):
        s.upsert_chunk(f"{root}-0", f"text-{i}", f"hash-{i}", _gdrive_meta(f"r{i}"))

    result = s.doc_root_content_hashes(roots)

    assert len(result) == 12
    for i, root in enumerate(roots):
        assert result[root] == frozenset({f"hash-{i}"})


def test_doc_root_content_hashes_empty_input_returns_empty_dict(tmp_path):
    s = Store(tmp_path / "b.sqlite3", dim=4); s.init()
    assert s.doc_root_content_hashes([]) == {}


def test_doc_root_content_hashes_unknown_root_is_empty_set(tmp_path):
    """A root with no matching chunks (e.g. a doc_id with no recognisable
    '-<n>' chunk-index suffix, or one that was purged) resolves to an empty
    set rather than raising or being omitted from the result."""
    s = Store(tmp_path / "b.sqlite3", dim=4); s.init()
    s.upsert_chunk("gdrive-p-0", "alpha", "h0", _gdrive_meta("p"))

    result = s.doc_root_content_hashes(["gdrive-p", "gdrive-nonexistent"])

    assert result["gdrive-p"] == frozenset({"h0"})
    assert result["gdrive-nonexistent"] == frozenset()


def test_doc_root_content_hashes_a_hyphenated_file_id_does_not_leak_into_a_prefix_sibling(tmp_path):
    """Drive file ids use the base64url alphabet (embed '-'), so file_id 'abc'
    and file_id 'abc-1' are both real shapes, and 'gdrive-abc-1-0' (file
    'abc-1', chunk 0) satisfies any doc_id RANGE/prefix bound built from root
    'gdrive-abc' ('gdrive-abc-' <= 'gdrive-abc-1-0' < 'gdrive-abc.'). Resolving
    gdrive roots via an exact metadata.file_id match (not a doc_id range) means
    this can't happen regardless of what characters either file id contains."""
    s = Store(tmp_path / "b.sqlite3", dim=4); s.init()
    s.upsert_chunk("gdrive-abc-0", "short file's only chunk", "h-short", _gdrive_meta("abc"))
    s.upsert_chunk("gdrive-abc-1-0", "the OTHER file's chunk 0", "h-other",
                   _gdrive_meta("abc-1"))

    result = s.doc_root_content_hashes(["gdrive-abc", "gdrive-abc-1"])

    assert result["gdrive-abc"] == frozenset({"h-short"})
    assert result["gdrive-abc-1"] == frozenset({"h-other"})


def test_doc_root_content_hashes_ignores_metadata_free_gdrive_doc_ids(tmp_path):
    """A gdrive-shaped doc_id whose metadata never got a file_id (shouldn't
    happen via the real sync path, but the store API doesn't enforce it) is
    invisible to the exact-match query rather than silently falling back to a
    doc_id-shape guess that would reopen the prefix-collision hole this
    function exists to close."""
    s = Store(tmp_path / "b.sqlite3", dim=4); s.init()
    s.upsert_chunk("gdrive-orphan-0", "no file_id stamped", "h0", {})

    result = s.doc_root_content_hashes(["gdrive-orphan"])

    assert result["gdrive-orphan"] == frozenset()


def _rowid_for(store, doc_id):
    with store._connect() as db:
        return db.execute("SELECT rowid FROM chunks WHERE doc_id=?", (doc_id,)).fetchone()["rowid"]


def test_fts_search_falls_back_to_or_when_the_strict_and_match_finds_nothing(tmp_path):
    """Real natural-language queries rarely contain every one of their own
    words verbatim in the matching document (paraphrase, different word
    forms, form-field text). Requiring literal-AND-of-all-tokens then finds
    nothing for the majority of realistic queries (14/20 on the live gold
    set) even though a real match exists. Falling back to OR only when AND
    finds zero rows recovers those without ever touching a query AND already
    satisfies."""
    s = Store(tmp_path / "b.sqlite3", dim=4)
    s.init()
    s.upsert_chunk("gdrive-a-0",
                   "CPKIDS Volunteer Onboarding Submitted Brisa Rojas Bibra Lake campus",
                   "h1", {})
    s.write_embedding(_rowid_for(s, "gdrive-a-0"), [0.0, 0.0, 0.0, 0.0])

    # None of these words co-occur verbatim as a full phrase set with the doc
    # text's exact tokens plus extra query words the doc doesn't contain.
    hits = [d for d, _ in s.fts_search(
        "Northgate Trust church kids ministry volunteer application Brisa Rojas Bibra Lake", 10)]

    assert "gdrive-a-0" in hits


def test_fts_search_and_or_fallback_never_regresses_a_query_that_already_matches(tmp_path):
    """A query whose strict AND match already finds the right document must
    not be displaced by looser OR-only noise (the gold-set regression a naive
    always-OR approach caused: a generic term like 'financial statement'
    flooded in unrelated documents that outscored the one true AND match)."""
    s = Store(tmp_path / "b.sqlite3", dim=4)
    s.init()
    s.upsert_chunk("gdrive-a-0",
                   "Harvest Net 2025 special purpose financial statement accounting policies",
                   "h1", {})
    s.write_embedding(_rowid_for(s, "gdrive-a-0"), [0.0, 0.0, 0.0, 0.0])
    for i in range(5):
        doc_id = f"gdrive-noise-{i}-0"
        s.upsert_chunk(doc_id,
                       f"Generic financial statement policies document number {i}",
                       f"noise-{i}", {})
        s.write_embedding(_rowid_for(s, doc_id), [0.0, 0.0, 0.0, 0.0])

    hits = [d for d, _ in s.fts_search(
        "Harvest Net 2025 special purpose financial statement accounting policies", 10)]

    assert hits[0] == "gdrive-a-0"


def test_fts_search_still_returns_empty_for_a_query_with_no_usable_tokens(tmp_path):
    s = Store(tmp_path / "b.sqlite3", dim=4)
    s.init()
    s.upsert_chunk("gdrive-a-0", "some content", "h1", {})

    assert s.fts_search("-", 10) == []


def test_fts_match_query_require_all_false_joins_with_or(tmp_path):
    from mcpbrain.store import _fts_match_query

    assert _fts_match_query("alpha beta") == '"alpha" "beta"'
    assert _fts_match_query("alpha beta", require_all=False) == '"alpha" OR "beta"'


def _fts_corpus(tmp_path, texts, monkeypatch):
    # These corpora are tiny: drop the absolute floor so the 20% rule applies.
    monkeypatch.setattr(Store, "FTS_OR_PRUNE_MIN_ROWS", 0)
    s = Store(tmp_path / "b.sqlite3", dim=4)
    s.init()
    for i, text in enumerate(texts):
        s.upsert_chunk(f"note-{i}", text, f"h{i}", {})
        s.write_embedding(_rowid_for(s, f"note-{i}"), [0.0, 0.0, 0.0, 0.0])
    return s


def test_fts_or_fallback_leaves_out_words_in_a_fifth_of_the_corpus(tmp_path, monkeypatch):
    """The OR fallback scores every chunk any query word matches; a word like
    "the" matched most of the live corpus and made bm25 the largest CPU cost
    of a recall. Words in >= FTS_OR_MAX_DF of the chunks are left out of the
    OR query, so a chunk that shares only such a word is no longer a hit."""
    texts = ([f"the weekly roster entry {i}" for i in range(8)]
             + ["Northgate Trust grant acquittal report", "plain unrelated words"])
    s = _fts_corpus(tmp_path, texts, monkeypatch)

    hits = [d for d, _ in s.fts_search("the Northgate acquittal deadline", 10)]

    assert hits == ["note-8"]
    with s._read() as db:
        assert s._fts_or_terms(db, "the Northgate acquittal") == "Northgate acquittal"


def test_fts_or_fallback_keeps_the_whole_query_when_every_word_is_common(tmp_path, monkeypatch):
    """Pruning must never leave an empty OR query: if every word is common the
    fallback runs the old OR of all of them."""
    s = _fts_corpus(tmp_path, [f"the weekly roster entry {i}" for i in range(8)], monkeypatch)

    with s._read() as db:
        assert s._fts_or_terms(db, "the weekly") == "the weekly"
        assert s._fts_or_terms(db, "the holiday") == "holiday"


def test_fts_strict_and_pass_still_uses_the_common_words(tmp_path, monkeypatch):
    """Only the OR fallback is pruned: a query whose every word (common ones
    included) is in a chunk still matches through the strict AND pass."""
    texts = [f"the weekly roster entry {i}" for i in range(8)] + ["the acquittal is due"]
    s = _fts_corpus(tmp_path, texts, monkeypatch)

    assert [d for d, _ in s.fts_search("the acquittal", 10)] == ["note-8"]


# --- enrich_payloads schema migration (Task 3) --------------------------

def test_init_creates_the_file_keyed_enrich_payloads_table(tmp_path):
    store = Store(tmp_path / "s.sqlite3", dim=4)
    store.init()
    with store._connect() as db:
        cols = {r["name"] for r in db.execute("PRAGMA table_info(enrich_payloads)")}
    assert "file_id" in cols and "doc_id" not in cols


def test_init_sets_a_legacy_doc_keyed_table_aside(tmp_path):
    """A store written before this change is keyed per chunk doc_id. init()
    must move it aside instantly (metadata-only) rather than collapse it —
    freeing 41,916 rows' overflow pages is minutes of I/O and init() blocks
    daemon startup."""
    path = tmp_path / "s.sqlite3"
    store = Store(path, dim=4)
    store.init()
    with store._connect(write=True) as db:            # recreate the OLD shape
        db.execute("DROP TABLE enrich_payloads")
        db.execute("CREATE TABLE enrich_payloads(doc_id TEXT PRIMARY KEY, "
                   "payload TEXT NOT NULL, logic_version INTEGER DEFAULT 0, "
                   "at TEXT DEFAULT CURRENT_TIMESTAMP)")
        db.executemany("INSERT INTO enrich_payloads(doc_id,payload,logic_version) "
                       "VALUES(?,?,?)",
                       [(f"gdrive-FILE1-{i}", '{"x":1}', 3) for i in range(5)])

    Store(path, dim=4).init()

    with store._connect() as db:
        cols = {r["name"] for r in db.execute("PRAGMA table_info(enrich_payloads)")}
        assert "file_id" in cols and "doc_id" not in cols
        assert db.execute("SELECT count(*) FROM enrich_payloads").fetchone()[0] == 0
        assert db.execute(
            "SELECT count(*) FROM enrich_payloads_legacy").fetchone()[0] == 5


def test_init_is_idempotent_over_the_legacy_rename(tmp_path):
    """Restoring a pre-fix artifact into a post-fix build must migrate it, and
    running init() again must not clobber a legacy table still draining."""
    path = tmp_path / "s.sqlite3"
    store = Store(path, dim=4)
    store.init()
    with store._connect(write=True) as db:
        db.execute("DROP TABLE enrich_payloads")
        db.execute("CREATE TABLE enrich_payloads(doc_id TEXT PRIMARY KEY, "
                   "payload TEXT NOT NULL, logic_version INTEGER DEFAULT 0, "
                   "at TEXT DEFAULT CURRENT_TIMESTAMP)")
        db.execute("INSERT INTO enrich_payloads(doc_id,payload) VALUES('gdrive-A-0','{}')")

    Store(path, dim=4).init()
    Store(path, dim=4).init()          # second run must be a no-op

    with store._connect() as db:
        assert db.execute(
            "SELECT count(*) FROM enrich_payloads_legacy").fetchone()[0] == 1


@pytest.mark.parametrize("doc_id,expected", [
    ("gdrive-1AbC-0", "1AbC"),
    ("gdrive-1AbC-12", "1AbC"),
    ("gdrive-a-b-c-7", "a-b-c"),          # file_id containing hyphens
    ("gdrive-file-2024-3", "file-2024"),  # file_id ending in digits
    ("gdrive-noindex", None),
    ("cal-event-1", None),
    ("", None),
])
def test_file_key_from_doc_id(doc_id, expected):
    """Drive file ids are base64url and can contain '-', so only a trailing
    '-<digits>' may be stripped. Splitting on the first or every hyphen would
    merge distinct files."""
    from mcpbrain.store import _file_key_from_doc_id
    assert _file_key_from_doc_id(doc_id) == expected


# --- enrich_payloads accessors + delete semantics use the file key (Task 4) -

def test_enrich_payload_roundtrips_on_the_file_key(tmp_path):
    store = Store(tmp_path / "s.sqlite3", dim=4)
    store.init()
    store.set_enrich_payload("FILE1", '{"entities":[]}', 3)
    got = store.get_enrich_payload("FILE1")
    assert got == {"payload": '{"entities":[]}', "logic_version": 3}
    assert store.get_enrich_payload("NOPE") is None


def test_delete_chunks_keeps_the_payload_while_any_chunk_of_the_file_remains(tmp_path):
    """A Drive file that SHRANK still has chunks and must keep its cached
    payload. Deleting it here would be a behaviour change: before the re-key,
    the file's other per-chunk rows survived and publish_file found one."""
    store = Store(tmp_path / "s.sqlite3", dim=4)
    store.init()
    for i in range(3):
        store.upsert_chunk(f"gdrive-FILE1-{i}", f"t{i}", f"h{i}", {"file_id": "FILE1"})
    store.set_enrich_payload("FILE1", "{}", 1)

    store.delete_chunks(["gdrive-FILE1-2"])

    assert store.get_enrich_payload("FILE1") is not None


def test_delete_chunks_drops_the_payload_when_the_last_chunk_goes(tmp_path):
    store = Store(tmp_path / "s.sqlite3", dim=4)
    store.init()
    for i in range(2):
        store.upsert_chunk(f"gdrive-FILE1-{i}", f"t{i}", f"h{i}", {"file_id": "FILE1"})
    store.set_enrich_payload("FILE1", "{}", 1)

    store.delete_chunks(["gdrive-FILE1-0", "gdrive-FILE1-1"])

    assert store.get_enrich_payload("FILE1") is None


# --- migrate_enrich_payloads_batch drains the legacy doc_id-keyed table (Task 5) -

def test_migrate_enrich_payloads_batch_collapses_to_one_row_per_file(tmp_path):
    path = tmp_path / "s.sqlite3"
    store = Store(path, dim=4)
    store.init()
    with store._connect(write=True) as db:
        db.execute("DROP TABLE enrich_payloads")
        db.execute("CREATE TABLE enrich_payloads(doc_id TEXT PRIMARY KEY, "
                   "payload TEXT NOT NULL, logic_version INTEGER DEFAULT 0, "
                   "at TEXT DEFAULT CURRENT_TIMESTAMP)")
        db.executemany(
            "INSERT INTO enrich_payloads(doc_id,payload,logic_version) VALUES(?,?,?)",
            [(f"gdrive-F{f}-{i}", '{"n":%d}' % f, 2) for f in range(3) for i in range(4)])
    store = Store(path, dim=4)
    store.init()

    res = store.migrate_enrich_payloads_batch(limit=2)
    assert res["migrated"] == 2 and res["done"] is False

    while not store.migrate_enrich_payloads_batch(limit=2)["done"]:
        pass

    with store._connect() as db:
        rows = db.execute("SELECT file_id, payload FROM enrich_payloads "
                          "ORDER BY file_id").fetchall()
        assert [r["file_id"] for r in rows] == ["F0", "F1", "F2"]
        assert db.execute("SELECT count(*) FROM sqlite_schema WHERE name="
                          "'enrich_payloads_legacy'").fetchone()[0] == 0


def test_migrate_enrich_payloads_batch_is_a_noop_without_a_legacy_table(tmp_path):
    store = Store(tmp_path / "s.sqlite3", dim=4)
    store.init()
    assert store.migrate_enrich_payloads_batch() == {
        "migrated": 0, "deleted": 0, "done": True}


def test_migrate_enrich_payloads_batch_never_overwrites_a_fresh_row(tmp_path):
    """A payload written since the rename is current; a legacy row for the same
    file is stale and must not clobber it."""
    path = tmp_path / "s.sqlite3"
    store = Store(path, dim=4)
    store.init()
    with store._connect(write=True) as db:
        db.execute("CREATE TABLE enrich_payloads_legacy(doc_id TEXT PRIMARY KEY, "
                   "payload TEXT NOT NULL, logic_version INTEGER DEFAULT 0, "
                   "at TEXT DEFAULT CURRENT_TIMESTAMP)")
        db.execute("INSERT INTO enrich_payloads_legacy(doc_id,payload) "
                   "VALUES('gdrive-F1-0','\"stale\"')")
    store.set_enrich_payload("F1", '"fresh"', 5)

    while not store.migrate_enrich_payloads_batch()["done"]:
        pass

    assert store.get_enrich_payload("F1")["payload"] == '"fresh"'


def test_migrate_enrich_payloads_batch_discards_unrecognised_keys(tmp_path):
    """The table has only ever been written by drain's gdrive- filter, so a key
    that is not a Drive chunk doc_id means an assumption broke. It is dropped,
    never guessed at -- the payload is a regenerable cache."""
    path = tmp_path / "s.sqlite3"
    store = Store(path, dim=4)
    store.init()
    with store._connect(write=True) as db:
        db.execute("CREATE TABLE enrich_payloads_legacy(doc_id TEXT PRIMARY KEY, "
                   "payload TEXT NOT NULL, logic_version INTEGER DEFAULT 0, "
                   "at TEXT DEFAULT CURRENT_TIMESTAMP)")
        db.execute("INSERT INTO enrich_payloads_legacy(doc_id,payload) "
                   "VALUES('weird-key','{}')")

    while not store.migrate_enrich_payloads_batch()["done"]:
        pass

    with store._connect() as db:
        assert db.execute("SELECT count(*) FROM enrich_payloads").fetchone()[0] == 0


def test_migrate_enrich_payloads_batch_keeper_is_numeric_not_lexicographic(tmp_path):
    """Chunk indices are unpadded, so string order disagrees with numeric order
    once a file has 10+ chunks: "gdrive-F-9" > "gdrive-F-89" lexicographically,
    even though 9 < 89. The keeper must be picked by parsed int, not by
    comparing doc_id strings -- otherwise a file with many chunks silently
    keeps a stale, lower-index row instead of the true latest one."""
    path = tmp_path / "s.sqlite3"
    store = Store(path, dim=4)
    store.init()
    with store._connect(write=True) as db:
        db.execute("CREATE TABLE enrich_payloads_legacy(doc_id TEXT PRIMARY KEY, "
                   "payload TEXT NOT NULL, logic_version INTEGER DEFAULT 0, "
                   "at TEXT DEFAULT CURRENT_TIMESTAMP)")
        db.executemany(
            "INSERT INTO enrich_payloads_legacy(doc_id,payload) VALUES(?,?)",
            [("gdrive-F-9", '"newer"'), ("gdrive-F-89", '"newest"')])

    while not store.migrate_enrich_payloads_batch()["done"]:
        pass

    assert store.get_enrich_payload("F")["payload"] == '"newest"'


def test_write_embedding_with_none_vector_writes_fts_but_not_vec_chunks(tmp_path):
    from mcpbrain.store import Store

    s = Store(tmp_path / "test.db", dim=4)
    s.init()
    s.upsert_chunk("d1", "some table text", "h1", {})
    with s._connect() as db:
        rowid = db.execute(
            "SELECT rowid FROM chunks WHERE doc_id='d1'").fetchone()["rowid"]

    s.write_embedding(rowid, None)

    with s._connect() as db:
        assert db.execute(
            "SELECT COUNT(*) FROM vec_chunks WHERE rowid=?", (rowid,)
        ).fetchone()[0] == 0
        assert db.execute(
            "SELECT COUNT(*) FROM fts_chunks WHERE rowid=?", (rowid,)
        ).fetchone()[0] == 1
        assert db.execute(
            "SELECT embedded FROM chunks WHERE rowid=?", (rowid,)
        ).fetchone()["embedded"] == 1
