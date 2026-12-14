"""Self-describing recall hits and whole-document / whole-thread brain_read.

Real Store on tmp throughout (fakes have hidden real defects in this area).
Fictional cast only.
"""
import json

import pytest

import mcpbrain.daemon as daemon_mod
from mcpbrain import prompt_recall
from mcpbrain.source_view import _strip_overlap, describe, iso_date


@pytest.fixture
def store(tmp_path):
    from mcpbrain.store import Store
    s = Store(tmp_path / "brain.sqlite3", dim=4, read_only=False)
    s.init()
    return s


def _gmail(store, mid, *, thread, date, body_pieces, subject="Hall booking",
           sender="Dana Okafor <dana@example.org>", attachments=(), labels="INBOX",
           extra=None):
    for i, piece in enumerate(body_pieces):
        meta = {"source_type": "gmail", "message_id": mid, "thread_id": thread,
                "subject": subject, "sender": sender, "to": "Marcus Reyes <m@example.org>",
                "date": date, "labels": labels, "content_type": "email_body",
                "chunk_index": i, "chunk_total": len(body_pieces), **(extra or {})}
        store.upsert_chunk(f"gmail-{mid}-body-{i}", piece, f"h-{mid}-{i}", meta)
    for a, (name, text) in enumerate(attachments):
        store.upsert_chunk(f"gmail-{mid}-att-{a}-0", text, f"h-{mid}-a{a}", {
            "source_type": "gmail", "message_id": mid, "thread_id": thread,
            "subject": subject, "sender": sender, "date": date,
            "content_type": "email_attachment", "attachment_name": name,
            "chunk_index": 0, "chunk_total": 1})


def _seed_thread(store):
    # Inserted newest-first on purpose: the read must order by date, not rowid.
    _gmail(store, "m3", thread="t-1", date="Wed, 4 Mar 2026 08:00:00 +0800",
           body_pieces=["Confirmed for Thursday. Priya will open the hall."])
    _gmail(store, "m1", thread="t-1", date="Mon, 2 Mar 2026 09:00:00 +0800",
           body_pieces=["Could we move the hall booking to Thursday?"],
           attachments=[("floorplan.pdf", "ATTACHMENT BODY TEXT")])
    _gmail(store, "m2", thread="t-1", date="Tue, 3 Mar 2026 10:00:00 +0800",
           sender="Marcus Reyes <m@example.org>",
           body_pieces=["Thursday works for Northgate Trust."])
    # A meeting recorded against an event, and a synthetic digest of the
    # thread: neither may ever appear in a Gmail thread read.
    store.upsert_chunk("anarlog-s1-0", "MEETING TRANSCRIPT TEXT", "h-mt", {
        "source_type": "anarlog", "session_id": "s1", "event_id": "ev-1",
        "thread_id": "t-1", "meeting_title": "Hall planning", "chunk_index": 0})
    store.upsert_chunk("enriched-t-1", "DIGEST TEXT", "h-dg", {
        "source_type": "gmail_enriched_v2", "thread_id": "t-1",
        "subject": "Hall booking", "date_iso": "2026-03-04"})
    store.upsert_thread_context("t-1", subject="Hall booking", email_count=3,
                                summary="Hall booking moved to Thursday.")


# --- the identity block -----------------------------------------------------

def test_describe_each_kind():
    e = describe("gmail-m1-body-0", {"subject": "Hall booking", "sender": "Dana Okafor <d@x>",
                                     "date": "Mon, 2 Mar 2026 09:00:00 +0800",
                                     "thread_id": "t-1", "message_id": "m1"})
    assert e == {"kind": "email", "title": "Hall booking", "from": "Dana Okafor <d@x>",
                 "date": "2026-03-02T09:00:00+08:00", "thread_id": "t-1",
                 "message_id": "m1"}
    f = describe("gdrive-F1-3", json.dumps({"file_id": "F1", "file_name": "Budget.xlsx",
                                            "modified": "2026-02-01T10:00:00Z",
                                            "chunk_total": 7}))
    assert f["kind"] == "file" and f["file_name"] == "Budget.xlsx"
    assert f["link"] == "https://drive.google.com/open?id=F1" and f["parts"] == 7
    assert describe("cal-E1-0", {"summary": "Elders", "start": "2026-03-05T19:00:00+08:00",
                                 "event_id": "E1"})["kind"] == "event"
    assert describe("note-abc", {"title": "Idea"})["kind"] == "note"
    assert describe("enriched-t-1", {"subject": "S", "date_iso": "2026-03-04",
                                     "thread_id": "t-1"})["kind"] == "digest"
    assert describe("community:4", None) == {"kind": "community"}
    assert iso_date("garbage") == ""


def test_recall_hits_carry_source_with_one_summary_query(store, tmp_path, monkeypatch):
    """daemon.search end to end over a real Store: doc_id/score/text unchanged,
    plus `source`; thread summary from thread_context."""
    from mcpbrain.daemon import Daemon, SingleWriterLock

    monkeypatch.setenv("MCPBRAIN_HOME", str(tmp_path))
    _seed_thread(store)
    store.upsert_chunk("gdrive-F1-0", "Budget lines", "h-f", {
        "source_type": "gdrive", "file_id": "F1", "file_name": "Budget.xlsx",
        "modified": "2026-02-01T10:00:00Z", "chunk_index": 0, "chunk_total": 2})

    class _Emb:
        dim = 4

        def embed_query(self, text):
            return [0.0] * 4

    monkeypatch.setattr(store, "vec_knn", lambda qv, k: [("gmail-m2-body-0", 0.3)])
    ranked = ["gmail-m2-body-0", "gdrive-F1-0"]

    def _hybrid(st, emb, q, limit, **kw):
        got = st.get_chunks(ranked)
        return [{**got[d], "score": 1.0 - i / 10} for i, d in enumerate(ranked)]

    monkeypatch.setattr(daemon_mod, "hybrid_search", _hybrid)
    calls = []
    real = store.thread_summaries
    monkeypatch.setattr(store, "thread_summaries",
                        lambda *a, **k: calls.append(a) or real(*a, **k))
    d = Daemon(store, _Emb(), services={}, lock=SingleWriterLock(tmp_path / "d.lock"))
    out = d.search("hall booking", 5)

    assert [h["doc_id"] for h in out] == ranked
    assert out[0]["text"] == "Thursday works for Northgate Trust."
    assert set(out[0]) == {"doc_id", "score", "distance", "text", "source"}
    s0 = out[0]["source"]
    assert s0["kind"] == "email" and s0["title"] == "Hall booking"
    assert s0["from"].startswith("Marcus Reyes") and s0["date"].startswith("2026-03-03")
    assert s0["thread_id"] == "t-1"
    assert s0["summary"] == "Hall booking moved to Thursday."
    s1 = out[1]["source"]
    assert s1["kind"] == "file" and s1["link"].endswith("F1") and "summary" not in s1
    assert len(calls) == 1          # batched: one lookup per hit list
    json.dumps(out)


# --- brain_read scope="thread" ----------------------------------------------

def test_thread_read_is_ordered_with_headers_and_excludes_meetings(store):
    _seed_thread(store)
    out = store.read_doc("gmail-m3-body-0", scope="thread")
    text = out["text"]
    assert out["messages"] == 3 and out["next_offset"] is None
    assert out["source"]["kind"] == "thread" and out["source"]["thread_id"] == "t-1"
    assert out["source"]["summary"] == "Hall booking moved to Thursday."
    i1 = text.index("Could we move")
    i2 = text.index("Thursday works")
    i3 = text.index("Confirmed for Thursday")
    assert i1 < i2 < i3                                  # oldest first
    assert "=== Message 1 of 3 ===" in text
    assert "From: Dana Okafor" in text and "From: Marcus Reyes" in text
    assert "Date: 2026-03-02T09:00:00+08:00" in text
    assert "Subject: Hall booking" in text
    assert "Attachments: floorplan.pdf [gmail-m1-att-0-0]" in text
    assert "ATTACHMENT BODY TEXT" not in text            # names only
    assert "MEETING TRANSCRIPT TEXT" not in text         # privacy boundary
    assert "DIGEST TEXT" not in text                     # derived, not a message


def test_thread_read_from_a_digest_and_refused_for_other_kinds(store):
    _seed_thread(store)
    assert store.read_doc("enriched-t-1", scope="thread")["messages"] == 3
    err = store.read_doc("anarlog-s1-0", scope="thread")
    assert "error" in err and "text" not in err
    assert store.read_doc("nope", scope="thread") is None


def test_superseded_draft_versions_are_skipped(store):
    _seed_thread(store)
    _gmail(store, "d0", thread="t-1", date="Wed, 4 Mar 2026 09:00:00 +0800",
           body_pieces=["OLD DRAFT"], labels="DRAFT", extra={"superseded": True})
    _gmail(store, "d1", thread="t-1", date="Wed, 4 Mar 2026 09:30:00 +0800",
           body_pieces=["NEW DRAFT"], labels="DRAFT")
    text = store.read_doc("gmail-m1-body-0", scope="thread")["text"]
    assert "OLD DRAFT" not in text
    assert "NEW DRAFT" in text and "Status: draft (not sent)" in text


# --- brain_read scope="document" --------------------------------------------

def _seed_file(store, n=30):
    words = [f"w{i}" for i in range(n * 40)]
    pieces = []
    for i in range(n):
        start = max(0, i * 40 - 12)        # 12-word overlap seed, like chunk_text
        pieces.append(" ".join(words[start:(i + 1) * 40]))
    # Inserted in reverse: order comes from chunk_index, not rowid.
    for i in reversed(range(n)):
        store.upsert_chunk(f"gdrive-F9-{i}", pieces[i], f"h-f9-{i}", {
            "source_type": "gdrive", "file_id": "F9", "file_name": "Plan.docx",
            "chunk_index": i, "chunk_total": n})
    return words


def test_document_read_is_in_order_without_overlap(store):
    words = _seed_file(store)
    out = store.read_doc("gdrive-F9-17", scope="document")
    assert out["parts"] == 30 and out["next_offset"] is None
    assert out["source"]["file_name"] == "Plan.docx"
    assert out["text"].split() == words          # every word once, in order


def test_document_read_pages_and_reassembles_exactly(store):
    _seed_file(store)
    full = store.read_doc("gdrive-F9-0", scope="document", max_chars=200_000)["text"]
    pages, offset = [], 0
    while offset is not None:
        page = store.read_doc("gdrive-F9-0", scope="document", max_chars=1000,
                              offset=offset)
        assert len(page["text"]) <= 1000 and page["total_chars"] == len(full)
        assert page["offset"] == offset
        pages.append(page["text"])
        offset = page["next_offset"]
    assert "".join(pages) == full and len(pages) > 1
    # A page never ends mid-word when a break is available.
    first = store.read_doc("gdrive-F9-0", scope="document", max_chars=1000)
    assert first["text"].endswith((" ", "\n"))


def test_email_document_is_the_message_and_an_attachment_is_its_own(store):
    _seed_thread(store)
    msg = store.read_doc("gmail-m1-body-0", scope="document")
    assert msg["text"].startswith("From: Dana Okafor")
    assert "Could we move" in msg["text"] and "Thursday works" not in msg["text"]
    att = store.read_doc("gmail-m1-att-0-0", scope="document")
    assert att["text"] == "ATTACHMENT BODY TEXT"
    assert att["source"]["attachment"] == "floorplan.pdf"


def test_lossless_note_document_round_trips(store):
    body = "First line.\n\nSecond paragraph with words.\nThird."
    pieces = ["First line.\n\n", "Second paragraph with words.\n", "Third."]
    assert "".join(pieces) == body
    for i, p in enumerate(pieces):
        store.upsert_chunk(f"note-abc-{i}", p, f"h-n{i}", {
            "title": "Idea", "note_id": "note-abc", "split": "lossless",
            "chunk_index": i, "chunk_total": 3})
    out = store.read_doc("note-abc", scope="document")
    assert out["text"] == body and out["parts"] == 3


def test_calendar_document_never_includes_a_meeting(store):
    store.upsert_chunk("cal-ev-1-0", "Event description", "h-c", {
        "source_type": "calendar", "event_id": "ev-1", "summary": "Hall planning",
        "chunk_index": 0})
    store.upsert_chunk("anarlog-s1-0", "MEETING TRANSCRIPT TEXT", "h-mt", {
        "source_type": "anarlog", "session_id": "s1", "event_id": "ev-1",
        "chunk_index": 0})
    out = store.read_doc("cal-ev-1-0", scope="document")
    assert out["text"] == "Event description"


def test_chunk_scope_is_unchanged(store):
    _seed_thread(store)
    assert store.read_doc("gmail-m1-body-0") == store.read_doc("gmail-m1-body-0",
                                                                 scope="chunk")
    assert store.read_doc("gmail-m1-body-0")["text"] == "Could we move the hall booking to Thursday?"


def test_strip_overlap_leaves_ordinary_text_alone():
    assert _strip_overlap("one two three", "one two three four") == "one two three four"
    prev = " ".join(f"a{i}" for i in range(20))
    nxt = " ".join(f"a{i}" for i in range(12, 20)) + " b1 b2"
    assert _strip_overlap(prev, nxt) == "b1 b2"


# --- prompt injection stays bounded -----------------------------------------

def test_prompt_recall_labels_hits_and_stays_bounded():
    long = "x" * 5000
    hits = [{"doc_id": f"d{i}", "score": 1.0, "text": "word " * 400,
             "source": {"kind": "email", "date": "2026-03-02T09:00:00+08:00",
                        "title": long, "from": long, "summary": long}}
            for i in range(10)]
    block, injected = prompt_recall._format_context(hits, set())
    body = block.split("\n", 1)[1]
    assert len(body) <= prompt_recall._MAX_TOTAL + 10
    assert len(injected) == prompt_recall._KEEP
    first = body.splitlines()[0]
    assert first.startswith("- (email · 2026-03-02 · ")
    assert long not in block                      # summary is never injected
    assert all(v == ("word " * 400).strip()[:prompt_recall._SNIPPET].strip()
               for v in injected.values())        # quote-back scores the snippet


# --- per-document summaries (Drive files, notes) ----------------------------

def _apply_drive(store, tmp_path, monkeypatch, fid="F7"):
    """Seed a Drive file and run the REAL graph_write.apply on its extraction,
    keyed the way thread_enrich._chunk_key keys a file (thread_id and lead
    message_id are the file_id)."""
    from mcpbrain import graph_write
    monkeypatch.setenv("MCPBRAIN_HOME", str(tmp_path))
    for i in range(2):
        store.upsert_chunk(f"gdrive-{fid}-{i}", f"Roster section {i}", f"h-{fid}-{i}", {
            "source_type": "gdrive", "file_id": fid, "file_name": "Roster.xlsx",
            "modified": "2026-02-01T10:00:00Z", "chunk_index": i, "chunk_total": 2})
    extraction = {
        "thread_id": fid, "org": "unknown", "content_type": "fyi",
        "summary": "Volunteer roster.",
        "contextual_summary": "A volunteer roster for Northgate Trust events.",
        "messages": [{"message_id": fid, "sender": "", "date": "2026-02-01"}],
        "entities": [], "relations": [], "actions": [], "topics": []}
    graph_write.apply(store, extraction, doc_ids=[f"gdrive-{fid}-0", f"gdrive-{fid}-1"],
                      home=tmp_path)


def _hits(store, ids):
    got = store.get_chunks(ids)
    return [{**got[d], "doc_id": d} for d in ids]


def test_apply_writes_a_drive_file_summary(store, tmp_path, monkeypatch):
    _apply_drive(store, tmp_path, monkeypatch)
    got = store.doc_summaries(["F7", "missing", ""])
    assert set(got) == {"F7"}
    assert got["F7"]["contextual_summary"].startswith("A volunteer roster")
    assert got["F7"]["summary"] == "Volunteer roster."
    assert got["F7"]["content_type"] == "fyi"


def test_drive_hit_and_document_read_carry_the_file_summary(store, tmp_path, monkeypatch):
    from mcpbrain.source_view import sources_for
    _apply_drive(store, tmp_path, monkeypatch)
    _seed_thread(store)
    hits = _hits(store, ["gdrive-F7-1", "gmail-m2-body-0"])
    calls = []
    real = store.doc_summaries
    monkeypatch.setattr(store, "doc_summaries",
                        lambda *a, **k: calls.append(a) or real(*a, **k))
    srcs = sources_for(store, hits)
    assert srcs["gdrive-F7-1"]["summary"] == "A volunteer roster for Northgate Trust events."
    assert srcs["gmail-m2-body-0"]["summary"] == "Hall booking moved to Thursday."
    assert len(calls) == 1                     # batched per hit list
    out = store.read_doc("gdrive-F7-0", scope="document")
    assert out["source"]["summary"] == "A volunteer roster for Northgate Trust events."
    assert "volunteer roster" not in out["text"]   # never mixed into the text


def test_file_summary_falls_back_to_headline_and_file_without_row_has_none(store):
    from mcpbrain.source_view import sources_for
    store.upsert_email_context("F8", summary="Budget headline.", contextual_summary="")
    for fid in ("F8", "F9x"):
        store.upsert_chunk(f"gdrive-{fid}-0", "x", f"h-{fid}", {
            "source_type": "gdrive", "file_id": fid, "file_name": "B.xlsx",
            "chunk_index": 0})
    srcs = sources_for(store, _hits(store, ["gdrive-F8-0", "gdrive-F9x-0"]))
    assert srcs["gdrive-F8-0"]["summary"] == "Budget headline."
    assert "summary" not in srcs["gdrive-F9x-0"]


def test_note_carries_its_summary_and_a_meeting_never_does(store):
    from mcpbrain.source_view import sources_for
    store.upsert_chunk("note-n1", "Idea text", "h-n1", {"title": "Idea", "note_id": "note-n1"})
    store.upsert_email_context("note-n1", summary="An idea about the hall.")
    store.upsert_chunk("anarlog-s1-summary-0", "MEETING SUMMARY", "h-ms", {
        "source_type": "anarlog", "session_id": "s1", "thread_id": "anarlog-s1",
        "meeting_title": "Hall planning", "chunk_index": 0})
    store.upsert_email_context("anarlog-s1", summary="MEETING ENRICHMENT")
    store.upsert_thread_context("anarlog-s1", summary="MEETING ENRICHMENT")
    srcs = sources_for(store, _hits(store, ["note-n1", "anarlog-s1-summary-0"]))
    assert srcs["note-n1"]["summary"] == "An idea about the hall."
    assert "summary" not in srcs["anarlog-s1-summary-0"]
    assert store.doc_summaries(["anarlog-s1"]) == {}
    out = store.read_doc("anarlog-s1-summary-0", scope="document")
    assert "summary" not in out["source"]
