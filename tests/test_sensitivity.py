"""Sensitive sources: HR, legal and safeguarding mail and files stay searchable
on request but never flow anywhere automatically (mcpbrain/sensitivity.py).

Real Store on tmp throughout: the gates are SQL predicates on a new column, and
a fake would prove nothing about them."""
import json

import pytest

from mcpbrain import org_contrib, sensitivity, session_hooks, settings_api
from mcpbrain.store import Store


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "brain.db", dim=4)
    s.init()
    return s


@pytest.fixture
def home(tmp_path):
    h = tmp_path / "home"
    h.mkdir()
    return h


def _rules(home, **block):
    (home / "config.json").write_text(json.dumps({"sensitive": block}))


def _mail(store, doc_id, thread, sender, to="dana@northgate.example", text="body"):
    store.upsert_chunk(doc_id, f"{text} {doc_id}", f"h-{doc_id}", {
        "source_type": "gmail", "thread_id": thread, "message_id": doc_id,
        "sender": sender, "to": to, "subject": "s"})


def _file(store, file_id, folder):
    store.upsert_chunk(f"gdrive-{file_id}-0", f"file {file_id}", f"h-{file_id}", {
        "source_type": "gdrive", "file_id": file_id, "folder_path": folder})


def _flagged(store, *doc_ids):
    return store.sensitive_doc_ids(list(doc_ids))


def _unenriched(store):
    return {c["doc_id"] for c in store.unenriched_chunks()}


def test_no_rules_marks_nothing(store, home):
    _mail(store, "m1", "t1", "hr@northgate.example")
    out = sensitivity.refresh(store, str(home))
    assert "error" not in out
    assert _flagged(store, "m1") == set()
    assert "m1" in _unenriched(store)


def test_sender_rule_marks_the_whole_thread_and_keeps_it_from_enrichment(store, home):
    _rules(home, senders=["hr@northgate.example"])
    _mail(store, "m1", "t-hr", "hr@northgate.example")
    _mail(store, "m2", "t-hr", "dana@northgate.example", to="marcus@northgate.example")
    _mail(store, "m3", "t-other", "marcus@northgate.example")
    sensitivity.refresh(store, str(home))
    assert _flagged(store, "m1", "m2", "m3") == {"m1", "m2"}   # reply inherits
    assert _unenriched(store) == {"m3"}
    assert store.sensitive_keys() == {"t-hr": "sender:hr@northgate.example"}


def test_recipient_and_domain_rules_match(store, home):
    _rules(home, senders=["@counsel.example"])
    _mail(store, "m1", "t1", "dana@northgate.example", to="Priya <priya@law.counsel.example>")
    sensitivity.refresh(store, str(home))
    assert _flagged(store, "m1") == {"m1"}


def test_a_later_message_in_a_marked_thread_is_marked_incrementally(store, home):
    _rules(home, senders=["hr@northgate.example"])
    _mail(store, "m1", "t-hr", "hr@northgate.example")
    assert sensitivity.refresh(store, str(home))["full"] is True
    _mail(store, "m2", "t-hr", "dana@northgate.example")
    _mail(store, "m3", "t-new", "hr@northgate.example")
    _mail(store, "m0", "t-new", "dana@northgate.example")    # older msg, same thread
    out = sensitivity.refresh(store, str(home))
    assert out["full"] is False
    assert _flagged(store, "m1", "m2", "m3", "m0") == {"m1", "m2", "m3", "m0"}


def test_changing_the_rules_unmarks(store, home):
    _rules(home, senders=["hr@northgate.example"])
    _mail(store, "m1", "t-hr", "hr@northgate.example")
    sensitivity.refresh(store, str(home))
    _rules(home, senders=[])
    assert sensitivity.refresh(store, str(home))["full"] is True
    assert _flagged(store, "m1") == set()
    assert store.sensitive_keys() == {}
    assert "m1" in _unenriched(store)


def test_drive_folder_rule_covers_subfolders_only(store, home):
    _rules(home, drive_folders=["My Drive/HR/"])
    _file(store, "f1", "My Drive/HR/Reviews")
    _file(store, "f2", "My Drive/HR")
    _file(store, "f3", "My Drive/HRM")
    sensitivity.refresh(store, str(home))
    assert _flagged(store, "gdrive-f1-0", "gdrive-f2-0", "gdrive-f3-0") == {
        "gdrive-f1-0", "gdrive-f2-0"}


def test_a_session_note_mark_survives_a_rules_recompute(store, home):
    store.upsert_chunk("note-session-abc", "Session text", "h", {
        "source": "note", "note_id": "note-session-abc"})
    sensitivity.mark_source(store, "note-session-abc", sensitivity.SESSION_RULE)
    assert _flagged(store, "note-session-abc") == {"note-session-abc"}
    _rules(home, senders=["hr@northgate.example"])
    sensitivity.refresh(store, str(home))
    assert _flagged(store, "note-session-abc") == {"note-session-abc"}


class _Gmail:
    """users().threads().list(...).execute() over {label: [thread ids]}."""

    def __init__(self, by_label):
        self.by_label, self.calls = by_label, 0

    def users(self):
        return self

    def threads(self):
        return self

    def list(self, **kw):
        self.calls += 1
        name = kw["q"].split('"')[1]
        self._resp = {"threads": [{"id": t} for t in self.by_label.get(name, [])]}
        return self

    def execute(self, num_retries=0):
        return self._resp


def test_gmail_label_marks_threads_and_is_rechecked_hourly(store, home):
    from datetime import datetime, timedelta, timezone
    _rules(home, gmail_labels=["Sensitive"])
    _mail(store, "m1", "t-lab", "dana@northgate.example")
    _mail(store, "m2", "t-plain", "dana@northgate.example")
    gm = _Gmail({"Sensitive": ["t-lab"]})
    now = datetime(2026, 12, 17, 9, tzinfo=timezone.utc)
    out = sensitivity.refresh(store, str(home), gmail_service=gm, now=now)
    assert out["labels"] == {"Sensitive": 1}
    assert _flagged(store, "m1", "m2") == {"m1"}
    # not due again within the hour: no Gmail call
    sensitivity.refresh(store, str(home), gmail_service=gm, now=now + timedelta(minutes=5))
    assert gm.calls == 1
    # label taken off in Gmail: the next due lookup un-marks the thread
    gm.by_label = {}
    sensitivity.refresh(store, str(home), gmail_service=gm, now=now + timedelta(hours=2))
    assert _flagged(store, "m1") == set()


def test_removing_the_label_rule_clears_its_marks_at_once(store, home):
    from datetime import datetime, timezone
    _rules(home, gmail_labels=["Sensitive"])
    _mail(store, "m1", "t-lab", "dana@northgate.example")
    now = datetime(2026, 12, 17, 9, tzinfo=timezone.utc)
    sensitivity.refresh(store, str(home), gmail_service=_Gmail({"Sensitive": ["t-lab"]}),
                        now=now)
    _rules(home, gmail_labels=[])
    sensitivity.refresh(store, str(home), gmail_service=_Gmail({}), now=now)
    assert _flagged(store, "m1") == set()


def test_a_gmail_failure_keeps_the_old_marks(store, home):
    _rules(home, gmail_labels=["Sensitive"])
    _mail(store, "m1", "t-lab", "dana@northgate.example")
    sensitivity.refresh(store, str(home), gmail_service=_Gmail({"Sensitive": ["t-lab"]}))

    class _Broken(_Gmail):
        def execute(self, num_retries=0):
            raise RuntimeError("quota")
    _rules(home, gmail_labels=["Sensitive", "Legal"])        # due now
    out = sensitivity.refresh(store, str(home), gmail_service=_Broken({}))
    assert "labels_error" in out
    assert _flagged(store, "m1") == {"m1"}


def test_org_contribution_refuses_a_sensitive_source(store, home):
    _rules(home, senders=["hr@northgate.example"])
    _mail(store, "m1", "t-hr", "hr@northgate.example")
    _mail(store, "m2", "t-ok", "marcus@northgate.example")
    sensitivity.refresh(store, str(home))
    assert org_contrib._chunk_provenance(store, "m1") == (False, "email")
    assert org_contrib._chunk_provenance(store, "m2") == (True, "email")


def test_review_packets_carry_no_sensitive_span(store, home):
    from mcpbrain import review
    _rules(home, senders=["hr@northgate.example"])
    _mail(store, "m1", "t-hr", "hr@northgate.example", text="salary review notes")
    sensitivity.refresh(store, str(home))
    with store._connect(write=True) as db:
        db.execute("INSERT INTO actions(text, thread_id, source_doc_id, status) "
                   "VALUES('Reply to HR', 't-hr', 'm1', 'open')")
        aid = db.execute("SELECT id FROM actions").fetchone()[0]
    sub = review._action_sub(store, aid)
    assert sub is not None and not any("salary" in s for s in json.dumps(sub).split("\n"))


def test_served_sensitive_reads_the_transcript(tmp_path):
    served = tmp_path / "a.jsonl"
    served.write_text(json.dumps({"type": "user", "message": {"content": [
        {"type": "tool_result", "content": json.dumps(
            {"source": {"kind": "email", "sensitive": True}, "text": "x"})}]}}) + "\n")
    stub = tmp_path / "b.jsonl"
    stub.write_text(json.dumps({"type": "user", "message": {"content": [
        {"type": "tool_result", "content": json.dumps(
            {"source": {"kind": "email", "sensitive": "withheld"}, "text": ""})}]}}) + "\n")
    assert session_hooks._served_sensitive(str(served)) is True
    assert session_hooks._served_sensitive(str(stub)) is False
    assert session_hooks._served_sensitive(str(tmp_path / "missing.jsonl")) is True


def test_settings_round_trip_the_sensitive_lists(home):
    out = settings_api.apply_settings(home, {"sensitive": {"senders": ["hr@northgate.example"]}})
    assert out["ok"] is True
    assert out["settings"]["sensitive"] == {
        "senders": ["hr@northgate.example"], "gmail_labels": [], "drive_folders": []}
    assert sensitivity.Rules.from_config(str(home)).addresses == frozenset(
        {"hr@northgate.example"})
    bad = settings_api.apply_settings(home, {"sensitive": {"people": ["x"]}})
    assert bad["ok"] is False


# --- recall: drop for the prompt hook, stub for brain_search, include on request

class _KnnStore:
    """Real store for sensitivity and sources; a fixed KNN (no vectors needed)."""

    def __init__(self, real, knn):
        self._real, self._knn = real, knn

    def vec_knn(self, qv, k):
        return self._knn[:k]

    def __getattr__(self, name):
        return getattr(self._real, name)


class _Emb:
    dim = 4

    def embed_query(self, text):
        return [0.0] * 4


def _search(store, tmp_path, monkeypatch, mode):
    import mcpbrain.daemon as daemon_mod
    from mcpbrain.daemon import Daemon, SingleWriterLock
    monkeypatch.setattr(daemon_mod, "hybrid_search", lambda *a, **k: [
        {"doc_id": "m1", "score": 1.0, "text": "salary review",
         "metadata": store.get_chunk("m1")["metadata"]},
        {"doc_id": "m3", "score": 0.8, "text": "rota",
         "metadata": store.get_chunk("m3")["metadata"]}])
    d = Daemon(_KnnStore(store, [("m1", 0.5), ("m3", 0.6)]), _Emb(), services={},
               lock=SingleWriterLock(tmp_path / "d.lock"))
    kw = {} if mode == "drop" else {"sensitive": mode}
    return d.search("review", 5, **kw)


@pytest.fixture
def marked(store, home, monkeypatch):
    monkeypatch.setenv("MCPBRAIN_HOME", str(home))
    _rules(home, senders=["hr@northgate.example"])
    _mail(store, "m1", "t-hr", "hr@northgate.example")
    _mail(store, "m3", "t-ok", "marcus@northgate.example")
    sensitivity.refresh(store, str(home))
    return store


def test_prompt_recall_never_sees_a_sensitive_hit(marked, tmp_path, monkeypatch):
    out = _search(marked, tmp_path, monkeypatch, "drop")
    assert [h["doc_id"] for h in out] == ["m3"]


def test_brain_search_gets_a_textless_pointer(marked, tmp_path, monkeypatch):
    out = _search(marked, tmp_path, monkeypatch, "stub")
    hit = out[0]
    assert hit["doc_id"] == "m1" and hit["text"] == "" and hit["withheld"]
    assert hit["source"]["sensitive"] == "withheld"
    assert "title" not in hit["source"] and "from" not in hit["source"]
    assert out[1]["text"] == "rota" and "sensitive" not in out[1]["source"]


def test_include_serves_the_hit_flagged(marked, tmp_path, monkeypatch):
    out = _search(marked, tmp_path, monkeypatch, "include")
    assert out[0]["text"] == "salary review"
    assert out[0]["source"]["sensitive"] is True


def test_brain_read_flags_a_sensitive_source(marked):
    from mcpbrain.source_view import read_scoped
    out = read_scoped(marked, "m1", "document")
    assert out["source"]["sensitive"] is True
    assert "sensitive" not in read_scoped(marked, "m3", "document")["source"]


def test_a_capture_that_served_sensitive_text_is_marked(store, tmp_path):
    from mcpbrain import drain
    inbox = tmp_path / "capture_inbox"
    inbox.mkdir()
    env = {"kind": "ingest", "captured_at": "2026-12-17T09:00:00Z", "source": "code",
           "title": "Session abcdef12 2026-12-17", "content": "we read the review",
           "tags": "session", "observation_type": "note",
           "claude_session_id": "abcdef12-0000", "sensitive": True}
    (inbox / "cap-1.json").write_text(json.dumps(env))
    drain.drain_captures(store, home=tmp_path)
    nid = drain._session_base_id("abcdef12-0000")
    assert store.is_sensitive_key(nid)
    assert _flagged(store, nid) == {nid}
    # a later capture of the same session, without the flag, stays marked
    env2 = {**env, "captured_at": "2026-12-17T10:00:00Z", "content": "more", "sensitive": False}
    (inbox / "cap-2.json").write_text(json.dumps(env2))
    drain.drain_captures(store, home=tmp_path)
    assert _flagged(store, nid) == {nid}


def test_ingest_cache_never_publishes_a_sensitive_file(store, home, monkeypatch):
    from mcpbrain import ingest_cache
    monkeypatch.setenv("MCPBRAIN_HOME", str(home))
    _rules(home, drive_folders=["Shared/HR"])
    _file(store, "f1", "Shared/HR")     # not yet refreshed: the rule itself refuses it
    chunk = ingest_cache.CacheChunk(idx=0, text="x", embedding_b64="",
                                    metadata={"folder_path": "Shared/HR"})
    assert ingest_cache._sensitive_file(store, "f1", [chunk]) is True
    other = ingest_cache.CacheChunk(idx=0, text="x", embedding_b64="",
                                    metadata={"folder_path": "Shared/Rota"})
    assert ingest_cache._sensitive_file(store, "f2", [other]) is False
