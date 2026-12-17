import asyncio
import json
import logging
import pytest
from unittest.mock import patch
from mcpbrain.store import Store
from mcpbrain.mcp_server import make_brain_search


def _push_tool_schema():
    """Pull brain_enrich_push's declared inputSchema out of the module-level
    builder, so the test reads exactly what the MCP client is offered."""
    from mcpbrain.tools import push_input_schema
    return push_input_schema()


class FakeControlClient:
    """Stand-in for ControlClient.recall(), used to test make_brain_search's
    thin passthrough without a real daemon (brain_search now routes recall
    through the daemon's /api/recall, not an in-process embedder)."""

    def __init__(self, results=None, error=None):
        self._results = results if results is not None else []
        self._error = error

    def recall(self, query, limit=10):
        if self._error is not None:
            raise self._error
        return self._results


def test_brain_search_tool_returns_results(tmp_path):
    client = FakeControlClient(results=[{"doc_id": "d-budget", "text": "the annual budget review"}])
    tool = make_brain_search(client)
    out = asyncio.run(tool("money planning", 5))
    assert any(r["doc_id"] == "d-budget" for r in out)


def test_brain_search_clean_error_when_empty(tmp_path):
    client = FakeControlClient(results=[])
    tool = make_brain_search(client)
    out = asyncio.run(tool("anything", 5))
    assert out == []  # empty, not an exception


def test_brain_search_logs_and_reraises_on_failure(tmp_path, caplog):
    # Re-raised, not swallowed into []: [] means "nothing matched". The MCP
    # dispatch turns the raise into an isError result (test_brain_search_failure).
    client = FakeControlClient(error=RuntimeError("boom"))
    tool = make_brain_search(client)
    with caplog.at_level(logging.ERROR, logger="mcpbrain.tools"):
        with pytest.raises(RuntimeError):
            asyncio.run(tool("anything", 5))
    assert any("brain_search failed" in r.message for r in caplog.records)


def test_brain_read_returns_full_chunk(tmp_path):
    s = Store(tmp_path / "b.sqlite3", dim=4)
    s.init()
    s.upsert_chunk("d-budget", "the annual budget review", "h1", {"source_type": "gmail"})
    chunk = s.get_chunk("d-budget")
    assert chunk["text"] == "the annual budget review"
    assert chunk["metadata"]["source_type"] == "gmail"
    assert s.get_chunk("missing") is None


# --- brain_context / brain_graph graph tools (Task 4.5) ------------------

from mcpbrain.mcp_server import make_brain_context, make_brain_graph


def _seed_graph_store(tmp_path):
    s = Store(tmp_path / "g.sqlite3", dim=4)
    s.init()
    s.upsert_entity("dana-okafor", "Dana Okafor", "person", org="Acme")
    s.upsert_entity("marcus-reyes", "Marcus Reyes", "person", org="Acme")
    s.upsert_entity("college-2026", "College 2026", "project")
    s.add_relation("dana-okafor", "reports_to", "marcus-reyes", "doc-1")
    s.add_relation("dana-okafor", "works_on", "college-2026", "doc-2")
    s.add_unified_action(text="Confirm college timetable", owner="Dana Okafor")
    return s


def test_brain_context_by_id(tmp_path):
    s = _seed_graph_store(tmp_path)
    tool = make_brain_context(s)
    out = asyncio.run(tool("dana-okafor"))
    assert out["entity"]["id"] == "dana-okafor"
    others = {r["other"] for r in out["relations"]}
    assert others == {"marcus-reyes", "college-2026"}
    assert all(r["direction"] == "out" for r in out["relations"])
    assert any(a["text"] == "Confirm college timetable" for a in out["actions"])


def test_brain_context_by_name(tmp_path):
    s = _seed_graph_store(tmp_path)
    tool = make_brain_context(s)
    out = asyncio.run(tool("Dana Okafor"))
    assert out["entity"]["id"] == "dana-okafor"
    assert len(out["relations"]) == 2
    assert len(out["actions"]) == 1


def test_brain_context_in_edge_labelled_correctly(tmp_path):
    s = _seed_graph_store(tmp_path)
    tool = make_brain_context(s)
    out = asyncio.run(tool("marcus-reyes"))
    assert len(out["relations"]) == 1
    assert out["relations"][0]["direction"] == "in"
    assert out["relations"][0]["other"] == "dana-okafor"
    assert out["relations"][0]["relation"] == "reports_to"


def test_brain_context_unknown_returns_empty(tmp_path):
    s = _seed_graph_store(tmp_path)
    tool = make_brain_context(s)
    assert asyncio.run(tool("nobody")) == {}


def test_brain_graph_one_hop(tmp_path):
    s = _seed_graph_store(tmp_path)
    tool = make_brain_graph(s)
    out = asyncio.run(tool("dana-okafor", 1))
    node_ids = {n["id"] for n in out["nodes"]}
    assert node_ids == {"dana-okafor", "marcus-reyes", "college-2026"}
    edge_rels = {(e["entity_a"], e["relation"], e["entity_b"]) for e in out["edges"]}
    assert ("dana-okafor", "reports_to", "marcus-reyes") in edge_rels
    assert ("dana-okafor", "works_on", "college-2026") in edge_rels


def test_brain_graph_caps_hops(tmp_path):
    s = _seed_graph_store(tmp_path)
    tool = make_brain_graph(s)
    out = asyncio.run(tool("dana-okafor", 99))  # must not error, behaves as <=3
    assert out["center"]["id"] == "dana-okafor"
    assert {n["id"] for n in out["nodes"]} == {"dana-okafor", "marcus-reyes", "college-2026"}


def test_brain_graph_unknown_returns_empty(tmp_path):
    s = _seed_graph_store(tmp_path)
    tool = make_brain_graph(s)
    assert asyncio.run(tool("nobody")) == {}


# --- action freshness surfaced through brain_context (Phase 4 exit) --------


def test_brain_context_actions_carry_freshness(tmp_path):
    """Every action returned by brain_context carries a freshness field, and an
    action whose thread has a later resolution message reads as 'stale'."""
    s = Store(tmp_path / "f.sqlite3", dim=4)
    s.init()
    s.upsert_entity("dana-okafor", "Dana Okafor", "person", org="Acme")
    # Source request and a later reply that resolves it, both on the same thread.
    s.upsert_chunk(
        "msg-req", "Can you confirm the college timetable?", "h-req",
        {"source_type": "gmail", "thread_id": "t-1", "date": "Mon, 01 Jun 2026 09:00:00 +0800"},
    )
    s.upsert_chunk(
        "msg-reply", "All sorted, timetable confirmed.", "h-reply",
        {"source_type": "gmail", "thread_id": "t-1", "date": "Mon, 01 Jun 2026 11:00:00 +0800"},
    )
    s.add_unified_action(text="Confirm college timetable", owner="Dana Okafor",
                         source_doc_id="msg-req", thread_id="t-1")

    tool = make_brain_context(s)
    out = asyncio.run(tool("dana-okafor"))

    assert out["actions"], "expected at least one action"
    for a in out["actions"]:
        assert a["freshness"] in ("fresh", "stale")
    # The resolved thread makes this action stale.
    stale = [a for a in out["actions"] if a["text"] == "Confirm college timetable"]
    assert stale and stale[0]["freshness"] == "stale"


# --- brain_context unified-table + projects/areas (Task 8.3) -------------


def test_brain_context_actions_from_unified_table(tmp_path):
    """brain_context actions come from the unified `actions` table."""
    s = Store(tmp_path / "u.sqlite3", dim=4)
    s.init()
    s.upsert_entity("dana-okafor", "Dana Okafor", "person", org="Acme")
    s.add_unified_action(text="Unified action", owner="Dana Okafor", status="open")

    tool = make_brain_context(s)
    out = asyncio.run(tool("dana-okafor"))
    texts = {a["text"] for a in out["actions"]}
    assert "Unified action" in texts


def test_brain_context_profile_has_no_projects_areas(tmp_path):
    s = Store(tmp_path / "no_pa.sqlite3", dim=4); s.init()
    s.upsert_entity("sam", "Sam Chen", "person", org="Acme")
    tool = make_brain_context(s)
    out = asyncio.run(tool("sam"))
    assert "projects" not in out and "areas" not in out
    assert {"entity", "relations", "actions"} <= set(out)


def test_brain_graph_at_time(tmp_path):
    s = Store(tmp_path / "gt.sqlite3", dim=4)
    s.init()
    s.upsert_entity("dana", "Dana", "person")
    s.upsert_entity("dana", "Dana", "person")
    s.add_relation("dana", "reports_to", "dana", "doc-1")
    with s._connect() as db:
        db.execute("UPDATE entity_relations SET valid_from=?, valid_to=? "
                   "WHERE entity_a='dana'", ("2024-01-01", "2025-01-01"))

    tool = make_brain_graph(s)
    inside = asyncio.run(tool("dana", 1, at_time="2024-06-01"))
    assert {n["id"] for n in inside["nodes"]} == {"dana", "dana"}
    after = asyncio.run(tool("dana", 1, at_time="2025-06-01"))
    assert {n["id"] for n in after["nodes"]} == {"dana"}  # edge no longer valid


def test_brain_graph_include_invalidated(tmp_path):
    s = Store(tmp_path / "gi.sqlite3", dim=4)
    s.init()
    s.upsert_entity("dana", "Dana", "person")
    s.upsert_entity("dana", "Dana", "person")
    s.add_relation("dana", "reports_to", "dana", "doc-1")
    with s._connect() as db:
        db.execute("UPDATE entity_relations SET invalidated_at=? "
                   "WHERE entity_a='dana'", ("2025-02-01",))

    tool = make_brain_graph(s)
    default = asyncio.run(tool("dana", 1))
    assert {n["id"] for n in default["nodes"]} == {"dana"}  # invalidated edge hidden
    incl = asyncio.run(tool("dana", 1, include_invalidated=True))
    assert {n["id"] for n in incl["nodes"]} == {"dana", "dana"}


# --- brain_actions MCP tool (Task 8.2) -----------------------------------

from mcpbrain.mcp_server import make_brain_actions


def test_make_brain_actions(tmp_path, monkeypatch):
    import json as _json
    (tmp_path / "config.json").write_text(_json.dumps({"owner_name": "Sam"}))
    monkeypatch.setenv("MCPBRAIN_HOME", str(tmp_path))

    s = Store(tmp_path / "act.sqlite3", dim=4)
    s.init()
    s.add_unified_action(text="Draft policy", owner="Sam", status="open",
                         thread_id="t1")
    s.add_unified_action(text="Send budget", owner="Sam", status="done",
                         thread_id="t1")
    s.add_unified_action(text="Book hall", owner="Dana", status="open")

    tool = make_brain_actions(s)

    # Defaults: owner=configured owner (Sam), status=open.
    out = asyncio.run(tool())
    assert [a["text"] for a in out] == ["Draft policy"]
    # Freshness annotation applied to every row.
    assert all(a["freshness"] in ("fresh", "stale") for a in out)

    # Owner + status filter.
    sam_done = asyncio.run(tool(owner="Sam", status="done"))
    assert [a["text"] for a in sam_done] == ["Send budget"]

    # Different owner.
    dana = asyncio.run(tool(owner="Dana", status="open"))
    assert [a["text"] for a in dana] == ["Book hall"]


def test_brain_actions_explicit_null_owner_defaults_to_configured(tmp_path, monkeypatch):
    """An MCP client passing an explicit null owner must default to the configured
    owner, not widen to every owner. unified_actions(owner=None) would return all
    owners, leaking Dana's actions into a Sam-scoped query."""
    import json
    (tmp_path / "config.json").write_text(json.dumps({"owner_name": "Sam"}))
    monkeypatch.setenv("MCPBRAIN_HOME", str(tmp_path))

    s = Store(tmp_path / "null.sqlite3", dim=4)
    s.init()
    s.add_unified_action(text="Draft policy", owner="Sam", status="open")
    s.add_unified_action(text="Book hall", owner="Dana", status="open")

    tool = make_brain_actions(s)

    # Explicit None for both owner and status must fall back to the defaults.
    out = asyncio.run(tool(owner=None, status=None))
    texts = {a["text"] for a in out}
    assert texts == {"Draft policy"}  # scoped to Sam, not all owners
    assert "Book hall" not in texts


def test_brain_context_owner_shortform_does_not_match(tmp_path):
    """Pins accepted behaviour: a Gemini-extracted short-form owner ("Dana")
    does NOT match a full entity name ("Dana Okafor"), so brain_context
    surfaces no actions for it. This is understood, not a silent surprise."""
    s = Store(tmp_path / "sf.sqlite3", dim=4)
    s.init()
    s.upsert_entity("dana-okafor", "Dana Okafor", "person", org="Acme")
    s.add_unified_action(text="Confirm college timetable", owner="Dana")  # short form, no match

    tool = make_brain_context(s)
    out = asyncio.run(tool("dana-okafor"))
    assert out["actions"] == []


# --- brain_context mode=communities (Phase 3 Task 1.4) --------------------


def _seed_communities(store):
    """Insert two community records directly via replace_communities."""
    partition = {
        "alice-id": 0,
        "bob-id": 0,
        "carol-id": 1,
    }
    store.upsert_entity("alice-id", "Alice", "person")
    store.upsert_entity("bob-id", "Bob", "person")
    store.upsert_entity("carol-id", "Carol", "person")
    summaries = {
        0: {"member_count": 2, "key_entities": "Alice, Bob", "title": "", "summary": "",
            "updated": "2026-06-03"},
        1: {"member_count": 1, "key_entities": "Carol", "title": "", "summary": "",
            "updated": "2026-06-03"},
    }
    store.replace_communities(partition, summaries)
    return partition, summaries


def test_brain_context_mode_communities(tmp_path):
    """mode='communities' with no community_id returns all community_summaries rows."""
    s = Store(tmp_path / "comm.sqlite3", dim=4)
    s.init()
    _seed_communities(s)

    tool = make_brain_context(s)
    out = asyncio.run(tool(mode="communities"))

    assert isinstance(out, list)
    assert len(out) == 2

    community_ids = {row["community_id"] for row in out}
    assert community_ids == {0, 1}

    # Each row must have member_count and key_entities.
    for row in out:
        assert "member_count" in row
        assert "key_entities" in row


def test_brain_context_mode_community_detail(tmp_path):
    """mode='communities' with community_id returns the member entities list."""
    s = Store(tmp_path / "comm2.sqlite3", dim=4)
    s.init()
    _seed_communities(s)

    tool = make_brain_context(s)
    out = asyncio.run(tool(mode="communities", community_id=0))

    assert isinstance(out, list)
    # Community 0 has Alice and Bob.
    member_ids = {row["id"] for row in out}
    assert member_ids == {"alice-id", "bob-id"}


def test_brain_context_communities_empty_store(tmp_path):
    """mode='communities' on a store with no communities returns an empty list."""
    s = Store(tmp_path / "empty.sqlite3", dim=4)
    s.init()

    tool = make_brain_context(s)
    out = asyncio.run(tool(mode="communities"))

    assert out == []


def test_brain_context_profile_still_works_after_signature_change(tmp_path):
    """Regression: the existing profile path still works with the new signature."""
    s = _seed_graph_store(tmp_path)
    tool = make_brain_context(s)
    out = asyncio.run(tool("dana-okafor", mode="profile"))
    assert out["entity"]["id"] == "dana-okafor"


def test_brain_context_profile_included(tmp_path):
    """A profiled entity's brain_context payload includes a 'profile' key with
    the profile text written by the profile_synthesis block."""
    s = Store(tmp_path / "prof.sqlite3", dim=4)
    s.init()
    s.upsert_entity("dana-okafor", "Dana Okafor", "person", org="Acme")
    # Simulate what the profile_synthesis drain writes.
    with s._connect() as db:
        db.execute(
            "UPDATE entities SET profile=? WHERE id=?",
            ("Executive Pastor at Acme Corp, responsible for staff and ministry teams.",
             "dana-okafor"),
        )

    tool = make_brain_context(s)
    out = asyncio.run(tool("dana-okafor"))

    assert "profile" in out["entity"], "'profile' key must be present in entity dict"
    assert "Executive Pastor" in out["entity"]["profile"]


# --- brain_proactive MCP tool (Phase 3 Task 4.4) -------------------------

from mcpbrain.mcp_server import make_brain_proactive


def _seed_proactive_store(tmp_path, name="pf.sqlite3"):
    """Insert proactive findings directly via store.record_finding."""
    s = Store(tmp_path / name, dim=4)
    s.init()
    # Insert a project finding
    s.record_finding(
        "project_no_next_action", "p-gap",
        summary="Project 'College 2026' has no open next action",
        severity="info",
    )
    # Insert an area finding
    s.record_finding(
        "area_overdue", "a-ops",
        org="Acme",
        summary="Area 'Operations' overdue by 3 days (weekly)",
        severity="info",
    )
    return s


def test_brain_proactive_returns_open_findings(tmp_path):
    """brain_proactive() with no filter returns both open findings."""
    s = _seed_proactive_store(tmp_path)
    tool = make_brain_proactive(s)
    out = asyncio.run(tool())
    assert len(out) == 2
    finding_types = {f["finding_type"] for f in out}
    assert finding_types == {"project_no_next_action", "area_overdue"}


def test_brain_proactive_filter_by_type(tmp_path):
    """brain_proactive(finding_type=...) returns only that type."""
    s = _seed_proactive_store(tmp_path)
    tool = make_brain_proactive(s)

    projects_only = asyncio.run(tool(finding_type="project_no_next_action"))
    assert len(projects_only) == 1
    assert projects_only[0]["ref_id"] == "p-gap"

    areas_only = asyncio.run(tool(finding_type="area_overdue"))
    assert len(areas_only) == 1
    assert areas_only[0]["ref_id"] == "a-ops"


def test_brain_proactive_includes_lint(tmp_path):
    """Lint findings (from lint_graph) live in proactive_findings alongside
    proactive findings; brain_proactive returns both when no filter is given."""
    s = _seed_proactive_store(tmp_path, name="lint_pf.sqlite3")
    # Insert a lint finding (same table, different finding_type)
    s.record_finding(
        "lint:missing_org", "dana-okafor",
        summary="Entity 'Dana Okafor' has no org",
        severity="warning",
    )
    tool = make_brain_proactive(s)

    # No filter -> all three findings returned
    out = asyncio.run(tool())
    assert len(out) == 3
    finding_types = {f["finding_type"] for f in out}
    assert "lint:missing_org" in finding_types

    # Filter by lint type only
    lint_only = asyncio.run(tool(finding_type="lint:missing_org"))
    assert len(lint_only) == 1
    assert lint_only[0]["ref_id"] == "dana-okafor"


def test_brain_proactive_filter_by_severity(tmp_path):
    """brain_proactive(severity=...) filters to that severity level."""
    s = _seed_proactive_store(tmp_path, name="sev_pf.sqlite3")
    s.record_finding(
        "lint:missing_org", "some-entity",
        summary="Entity has no org",
        severity="warning",
    )
    tool = make_brain_proactive(s)

    # "info" severity: should return the project and area findings
    info_findings = asyncio.run(tool(severity="info"))
    assert all(f["severity"] == "info" for f in info_findings)
    assert len(info_findings) == 2

    # "warning" severity: should return only the lint finding
    warn_findings = asyncio.run(tool(severity="warning"))
    assert len(warn_findings) == 1
    assert warn_findings[0]["finding_type"] == "lint:missing_org"


def test_brain_proactive_resolved_findings_excluded(tmp_path):
    """Resolved (closed) findings are not returned by brain_proactive."""
    s = _seed_proactive_store(tmp_path, name="res_pf.sqlite3")
    # Resolve the project finding
    with s._connect() as db:
        db.execute(
            "UPDATE proactive_findings SET resolved_at='2026-06-03T10:00:00Z' "
            "WHERE finding_type='project_no_next_action'"
        )
    tool = make_brain_proactive(s)
    out = asyncio.run(tool())
    assert all(f["finding_type"] != "project_no_next_action" for f in out)
    assert len(out) == 1  # only area_overdue remains


def test_brain_proactive_empty_store_returns_empty_list(tmp_path):
    """brain_proactive() on a store with no findings returns []."""
    s = Store(tmp_path / "empty_pf.sqlite3", dim=4)
    s.init()
    tool = make_brain_proactive(s)
    out = asyncio.run(tool())
    assert out == []


def test_brain_proactive_error_returns_empty_list(tmp_path, caplog):
    """An internal failure returns [] rather than raising."""
    s = Store(tmp_path / "err_pf.sqlite3", dim=4)
    s.init()
    tool = make_brain_proactive(s)
    with patch("mcpbrain.mcp_server.make_brain_proactive") as _:
        # Patch open_findings on the store to raise
        original = s.open_findings
        s.open_findings = lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("db-boom"))
        with caplog.at_level(logging.ERROR, logger="mcpbrain.tools"):
            out = asyncio.run(tool())
        s.open_findings = original
    assert out == []


# --- brain_draft_context + brain_draft_save (Task A4) ---------------------

from mcpbrain.mcp_server import make_brain_draft_context, make_brain_draft_save


def test_context_and_save(tmp_path):
    s = Store(tmp_path / "b.sqlite3", dim=4); s.init()
    with s._connect() as db:
        db.execute("INSERT INTO email_context(message_id,thread_id,sender,date_iso,subject,summary)"
                   " VALUES('m1','t1','Sam <s@x.com>','2026-06-01','Hi','q')")
    ctx = asyncio.run(make_brain_draft_context(s, str(tmp_path))("m1", intent="reply"))
    assert ctx["subject"] == "Hi"
    out = asyncio.run(make_brain_draft_save(s, str(tmp_path))("m1", "t1", "reply", "Hi Sam, yes — confirmed."))
    assert isinstance(out.get("draft_record_id"), int)


def test_old_draft_tools_removed():
    import mcpbrain.mcp_server as m
    assert not hasattr(m, "make_brain_draft_reply") and not hasattr(m, "make_brain_draft_refine")


# --- brain_enrich_push forwards review-block answers ---------------------

from mcpbrain.mcp_server import make_brain_enrich_push


def test_enrich_push_forwards_review_block_answers(tmp_path):
    """A review verdict must reach enrich_inbox under its own key. It used to
    be dropped: push filtered **blocks against ANSWER_BLOCKS only, so the
    registered review drainers could never fire."""
    _queue_unit(tmp_path, "u-review1")
    push = make_brain_enrich_push(str(tmp_path))

    out = asyncio.run(push(
        unit_id="u-review1",
        review_orphan=[{"finding_id": 7, "ref_id": "e-ghost", "verdict": "keep"}],
    ))

    assert out["written"] is True, out
    payload = json.loads((tmp_path / "enrich_inbox" / "u-review1.json").read_text())
    assert payload["review_orphan"] == [
        {"finding_id": 7, "ref_id": "e-ghost", "verdict": "keep"}]
    assert payload["extractions"] == []


def test_enrich_push_review_answer_satisfies_the_block_unit_guard(tmp_path):
    """extractions may be omitted for a block unit. A review answer counts as
    a block answer, so the derailed-subagent guard must not reject it."""
    _queue_unit(tmp_path, "u-review2")
    push = make_brain_enrich_push(str(tmp_path))

    out = asyncio.run(push(
        unit_id="u-review2",
        extractions=None,
        review_org=[{"finding_id": 9, "ref_id": "NCFI", "verdict": "skip"}],
    ))

    assert out["written"] is True, out


def test_enrich_push_schema_declares_every_push_block():
    """The inputSchema is what the MCP client is allowed to send. A key that
    is accepted by the handler but undeclared here is unreachable in
    practice."""
    from mcpbrain import enrich_blocks
    schema = _push_tool_schema()
    for key in enrich_blocks.PUSH_BLOCKS:
        assert key in schema["properties"], f"{key} missing from push inputSchema"
    assert "merge_answers" in schema["properties"]


# --- brain_finding_resolve MCP tool --------------------------------------

from mcpbrain.mcp_server import make_brain_finding_resolve


def _promotion_store(tmp_path, name="fr.sqlite3"):
    s = Store(tmp_path / name, dim=4)
    s.init()
    s.record_finding(
        "memory_promotion", "note-abc",
        summary="Memory note flagged for promotion: note-abc",
        detail="reason=durable preference target_hint=preferences",
        severity="info",
    )
    s.record_finding(
        "lint:orphan_entity", "e-ghost",
        summary="orphan_entity: Ghost", severity="info",
    )
    return s


def _finding_id(store, finding_type):
    return store.open_findings(finding_type)[0]["id"]


def test_finding_resolve_closes_a_memory_promotion(tmp_path):
    s = _promotion_store(tmp_path)
    fid = _finding_id(s, "memory_promotion")
    tool = make_brain_finding_resolve(s)

    out = asyncio.run(tool(finding_id=fid, outcome="promoted",
                           note="wrote memory/durable-preference.md"))

    assert out == {"resolved": True, "finding_id": fid, "outcome": "promoted"}
    assert s.open_findings("memory_promotion") == []


def test_finding_resolve_records_the_change(tmp_path):
    s = _promotion_store(tmp_path, name="fr_change.sqlite3")
    fid = _finding_id(s, "memory_promotion")
    tool = make_brain_finding_resolve(s)

    asyncio.run(tool(finding_id=fid, outcome="dismissed", note="not durable"))

    kinds = [c["change_type"] for c in s.recent_changes(limit=10)]
    assert "finding_resolved" in kinds


def test_finding_resolve_refuses_a_lint_finding(tmp_path):
    """lint types are owned by the review appliers. Closing one by hand is
    churn (the next lint run re-opens it) and would let any session quietly
    clear graph-hygiene work."""
    s = _promotion_store(tmp_path, name="fr_lint.sqlite3")
    fid = _finding_id(s, "lint:orphan_entity")
    tool = make_brain_finding_resolve(s)

    out = asyncio.run(tool(finding_id=fid, outcome="dismissed"))

    assert out["resolved"] is False
    assert "lint:orphan_entity" in out["error"]
    assert len(s.open_findings("lint:orphan_entity")) == 1


def test_finding_resolve_rejects_a_bad_outcome(tmp_path):
    s = _promotion_store(tmp_path, name="fr_outcome.sqlite3")
    fid = _finding_id(s, "memory_promotion")
    tool = make_brain_finding_resolve(s)

    out = asyncio.run(tool(finding_id=fid, outcome="done"))

    assert out["resolved"] is False
    assert "outcome" in out["error"]
    assert len(s.open_findings("memory_promotion")) == 1


def test_finding_resolve_rejects_unknown_and_already_resolved(tmp_path):
    s = _promotion_store(tmp_path, name="fr_missing.sqlite3")
    tool = make_brain_finding_resolve(s)

    missing = asyncio.run(tool(finding_id=99999, outcome="dismissed"))
    assert missing["resolved"] is False
    assert "not found" in missing["error"]

    fid = _finding_id(s, "memory_promotion")
    asyncio.run(tool(finding_id=fid, outcome="merged"))
    again = asyncio.run(tool(finding_id=fid, outcome="merged"))
    assert again["resolved"] is False
    assert "already resolved" in again["error"]


def test_finding_resolve_verdict_survives_redetection(tmp_path):
    """The closure-durability fix: a memory_promotion finding closed via
    brain_finding_resolve must not reopen if memory_distil re-flags the same
    doc_id on a later run."""
    s = _promotion_store(tmp_path, name="fr_redetect.sqlite3")
    fid = _finding_id(s, "memory_promotion")
    tool = make_brain_finding_resolve(s)

    asyncio.run(tool(finding_id=fid, outcome="dismissed", note="not durable"))
    assert s.get_finding(fid)["verdict"] == "dismissed"

    # Re-detection: memory_distil flags the same note again on a later run.
    s.record_finding(
        "memory_promotion", "note-abc",
        summary="Memory note flagged for promotion: note-abc",
        detail="reason=durable preference target_hint=preferences",
        severity="info",
    )
    assert s.open_findings("memory_promotion") == []


def _queue_unit(home, *uids):
    """Queue block units so brain_enrich_push accepts their answers (it refuses
    a unit that is no longer queued)."""
    import json as _j
    d = home / "enrich_queue" / "units"
    d.mkdir(parents=True, exist_ok=True)
    for uid in uids:
        (d / f"{uid}.json").write_text(_j.dumps(
            {"unit_id": uid, "kind": "block", "block": "synthesis", "items": []}))
