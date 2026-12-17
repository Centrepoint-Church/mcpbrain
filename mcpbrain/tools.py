"""Every mcpbrain tool: its handler factory AND its registry declaration.

The EXECUTABLE half of the tool seam. `tool_registry` holds the mechanism
(declare/tool/ToolSpec, deep-freezing, ordering); this module holds the 27
declarations and the 25 handler factories that back them, and importing it is
what populates the registry.

Split out of `mcp_server` so BOTH sides of the seam can reach the tools. The
registry was already stdlib-only, but every `@tool(...)` declaration below
evaluates at import time -- so as long as the factories lived in the module that
builds the MCP `Server`, reading the registry meant importing `mcp` + pydantic +
starlette + uvicorn (measured: 601 modules / ~0.26s, against 143 / ~12ms without).
The daemon will execute Store-touching tools by reading this registry, and it is
already contended on the GIL and the DB (see the 0.7.105/0.7.110 recall-timeout
work); it must not pay the protocol stack's import to learn a tool's schema.

So: NO `mcp` import here, direct or transitive, and no Store or native (fastembed
/onnxruntime/sqlite_vec) import either -- `tests/test_tool_registry.py` pins both
with an AST guard and a subprocess sys.modules check. Annotations are the stdlib
`tool_registry.ToolAnnotations`; `mcp_server._sdk_annotations` converts them to
the SDK model at the tools/list boundary, which is the only place mcp is needed.
The factories take `store`/`client`/`home` as ARGUMENTS and import mcpbrain's
heavier modules inside their handler bodies, which is what keeps that true.

`mcp_server` is the protocol adapter over this module: it imports the factories,
wires them into `build_server`, and dispatches `on_call_tool` to them.

DECLARATION ORDER IS THE ADVERTISED ORDER. tools/list iterates the registry in
registration order, i.e. top-to-bottom through this file, so moving a factory
reorders the surface the model sees (test_advertised_order_is_registration_order).
"""
import logging
import re

from mcpbrain import config
from mcpbrain.enrich_blocks import PUSH_BLOCKS as _PUSH_BLOCKS
from mcpbrain.retrieval import annotate_action_freshness
from mcpbrain.source_view import (
    READ_MAX_CHARS_DEFAULT as _read_default,
    READ_MAX_CHARS_MAX as _read_max,
    READ_MAX_CHARS_MIN as _read_min,
    SCOPES as _read_scopes,
)
from mcpbrain.tool_registry import ToolAnnotations, declare, tool

_log = logging.getLogger("mcpbrain.tools")


# --- Tool annotation shorthands ---------------------------------------------
# The five safety-annotation shapes every tool falls into. Module-level because
# each @tool declaration below evaluates at import.
#
# These build the stdlib tool_registry.ToolAnnotations, NOT mcp.types'. That is
# what keeps the declaration path -- and so this whole block of factories --
# importable without the MCP protocol stack; _sdk_annotations converts at the
# tools/list boundary. Do not "simplify" these back to the SDK model.
#
# open_world_hint is False for 26 of the 27: each of those touches only the local
# store, local files, or the loopback control API. The one exception is
# brain_meetings_today, which calls dashboard.calendar_today(home) ->
# auth.build_google_services(...) + a live Calendar events().list(...)
# synchronously as part of the tool call -- a real trust-boundary crossing. The
# annotation describes the CALL, not which process makes it: Phase 4 routes this
# tool to the daemon (tool_exec_in_daemon, default ON), so the Calendar request
# now leaves from there rather than from the MCP server, but it is still one
# outbound network call made on the caller's behalf while it waits. It spells its
# annotations out at its declaration rather than using a shorthand.


def _ro(title: str) -> ToolAnnotations:
    return ToolAnnotations(
        title=title, read_only_hint=True, destructive_hint=False,
        idempotent_hint=True, open_world_hint=False,
    )


def _append(title: str) -> ToolAnnotations:
    # Queued capture: each call appends a new envelope, so two calls create two.
    return ToolAnnotations(
        title=title, read_only_hint=False, destructive_hint=False,
        idempotent_hint=False, open_world_hint=False,
    )


def _idempotent(title: str) -> ToolAnnotations:
    return ToolAnnotations(
        title=title, read_only_hint=False, destructive_hint=False,
        idempotent_hint=True, open_world_hint=False,
    )


def _lease(title: str) -> ToolAnnotations:
    # Reads work but claims a 15-minute lease: not a safe read, not idempotent
    # (two calls hand out different units, by design).
    return ToolAnnotations(
        title=title, read_only_hint=False, destructive_hint=False,
        idempotent_hint=False, open_world_hint=False,
    )


def _destructive(title: str) -> ToolAnnotations:
    return ToolAnnotations(
        title=title, read_only_hint=False, destructive_hint=True,
        idempotent_hint=False, open_world_hint=False,
    )


# The queued-capture envelope, shared by the six write-through-capture tools.
# Still a factory, for the reason it always was: one object referenced six times
# means an in-place edit to any of them silently rewrites all six. (The registry
# now deep-freezes what it stores, so that edit would raise rather than corrupt --
# belt and braces.)
def _queued_output_schema() -> dict:
    return {
        "type": "object",
        "properties": {
            "queued": {"type": "boolean"},
            "path": {"type": "string"},
            "error": {"type": "string"},
        },
        "required": ["queued"],
    }


@tool(
    "brain_search",
    description=(
        "Search your Gmail/Calendar/Drive/notes index by meaning and keywords. "
        "Each hit is ONE matching chunk (an excerpt), one hit per file or email "
        "message, and carries `source`: what it is a piece of -- kind (email / "
        "file / event / meeting / note / digest), title or subject, date, sender "
        "or file name + Drive link, thread_id / file_id, and the thread's summary "
        "when one exists. Treat a hit as a pointer: when the answer depends on the "
        "whole conversation or document, call brain_read with the hit's doc_id and "
        "scope='thread' (every message of the email thread, oldest first) or "
        "scope='document' (the whole file / note / email message). A hit from a "
        "sensitive source (HR, legal, safeguarding) comes back as a pointer with "
        "no text and `withheld` set; pass include_sensitive=true only when the "
        "owner is asking for that material in this conversation, never in a "
        "scheduled or background task."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "query": {"type": "string"},
            "limit": {"type": "integer", "default": 10},
            "include_sensitive": {
                "type": "boolean", "default": False,
                "description": "return sensitive hits in full; only when the owner "
                               "asked for them in this conversation"},
        },
        "required": ["query"],
    },
    annotations=_ro("Search the brain"),
)
def make_brain_search(client):
    async def brain_search(query: str, limit: int = 10,
                           include_sensitive: bool = False) -> list[dict]:
        # Re-raises: [] is reserved for "nothing matched". The MCP dispatch turns
        # a failure into a readable isError result (mcp_server._search_or_fail).
        # to_thread: recall is a blocking urllib call that can take tens of
        # seconds under load, and must not stall the server's event loop.
        import asyncio
        try:
            if include_sensitive:
                return await asyncio.to_thread(client.recall, query, limit,
                                               include_sensitive=True)
            return await asyncio.to_thread(client.recall, query, limit)
        except Exception:
            _log.exception("brain_search failed for query %r", query)
            raise
    return brain_search


# brain_read has no factory -- it is dispatched inline in on_call_tool as a bare
# store.read_doc(...) -- so it declares itself here, in the position it is
# advertised in (registration order == tools/list order).
declare(
    "brain_read",
    description=(
        "Read a source by doc_id (from brain_search). scope='chunk' (default): the "
        "one chunk + its metadata. scope='document': the whole Drive file, note, "
        "calendar event or email message the chunk belongs to, in order (an email "
        "attachment is its own document). scope='thread': the whole Gmail thread, "
        "oldest message first, each with From/To/Date/Subject and attachment names "
        "(an attachment's [doc_id] reads it with scope='document'). document/thread "
        "reads are paged: up to max_chars (default 40000) from offset; the result "
        "has total_chars and next_offset -- call again with offset=next_offset "
        "until it is null."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "doc_id": {"type": "string"},
            "scope": {"type": "string", "enum": list(_read_scopes),
                      "default": "chunk"},
            "max_chars": {"type": "integer", "minimum": _read_min,
                          "maximum": _read_max, "default": _read_default},
            "offset": {"type": "integer", "minimum": 0, "default": 0},
        },
        "required": ["doc_id"],
    },
    annotations=_ro("Read a chunk, document or thread"),
)


def brain_read_kwargs(arguments: dict) -> dict:
    """The optional brain_read arguments to forward to Store.read_doc, shared
    by BOTH dispatch sites (mcp_server.on_call_tool and the daemon's routed
    handler) so the two cannot drift. Only arguments actually supplied are
    forwarded: a plain {doc_id} read stays a bare read_doc(doc_id) call."""
    return {k: arguments[k] for k in ("scope", "max_chars", "offset")
            if k in arguments}


@tool(
    "brain_context",
    description=(
        "Profile an entity or list community clusters. "
        "mode='profile' (default): entity is required — returns record, relations, "
        "actions, projects, and areas. "
        "mode='communities': returns all community summaries, or the member entities "
        "for a specific community when community_id is supplied."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "entity": {"type": "string"},
            "mode": {
                "type": "string",
                "default": "profile",
                "enum": ["profile", "communities"],
            },
            "community_id": {"type": "integer"},
        },
    },
    annotations=_ro("Profile an entity"),
)
def make_brain_context(store):
    async def brain_context(entity: str = "", mode: str = "profile",
                            community_id: int | None = None) -> dict | list:
        """Profile an entity or list community clusters.

        mode="profile" (default): entity is required. Returns the entity record,
            its relations (in + out), the actions it owns, and the projects/areas
            it owns. Returns {} when the entity is unknown.

        mode="communities": entity is ignored.
            - If community_id is given: returns the list of entity dicts that
              are members of that community.
            - Otherwise: returns all community_summaries rows (list of dicts).
        """
        try:
            if mode == "communities":
                if community_id is not None:
                    return store.community_members(community_id)
                return store.list_communities()

            # mode == "profile" (default)
            if not entity:
                return {}
            ent = store.find_entity(entity)
            if not ent:
                return {}
            rels = store.relations_for(ent["id"])
            relations = []
            for r in rels:
                if r["entity_a"] == ent["id"]:
                    relations.append({"relation": r["relation"], "other": r["entity_b"],
                                      "direction": "out", "source_doc_id": r["source_doc_id"]})
                else:
                    relations.append({"relation": r["relation"], "other": r["entity_a"],
                                      "direction": "in", "source_doc_id": r["source_doc_id"]})
            # owner must match ent["name"] exactly (case-insensitive); Gemini-extracted owners may use short forms and won't match.
            # Actions now come from the unified actions table, not graph_actions_legacy.
            # annotate_action_freshness is read-time only (no DB writes); keeps the MCP tool read-only.
            actions = annotate_action_freshness(store, store.unified_actions(owner=ent["name"]))
            return {"entity": {**ent, "profile": ent.get("profile", "")},
                    "relations": relations, "actions": actions}
        except Exception:
            _log.exception("brain_context failed for entity=%r mode=%r", entity, mode)
            return {}
    return brain_context


@tool(
    "brain_actions",
    description="Action items from the unified actions table, filtered by owner + status, with freshness.",
    input_schema={
        "type": "object",
        "properties": {
            "owner": {"type": "string", "default": "",
                      "description": "Empty defaults to the configured install owner."},
            "status": {"type": "string", "default": "open"},
        },
    },
    annotations=_ro("List open actions"),
)
def make_brain_actions(store):
    async def brain_actions(owner: str = "", status: str = "open") -> list[dict]:
        """Action items from the unified actions table, filtered by owner and
        status, with read-time freshness annotation. Empty owner defaults to
        the configured install owner. Returns [] on error."""
        try:
            if not owner:  # explicit None/empty must not widen to all owners
                owner = config.owner_name(str(config.app_dir()))
            status = status or "open"
            actions = store.unified_actions(owner=owner, status=status)
            return annotate_action_freshness(store, actions)
        except Exception:
            _log.exception("brain_actions failed for owner=%r status=%r", owner, status)
            return []
    return brain_actions


# Breadth bounds, the companions to GRAPH_MAX_HOPS below. Depth alone never
# bounded this walk: the live store's owner entity carries ~7,262 relations, so
# ANY 2-hop walk that reached it fanned out to 18,397 nodes / 55,034 edges -- a
# 14 MB payload, 34s at hops=2 and 177s at hops=3, which times out real clients.
#
# GRAPH_HUB_DEGREE is set above the live graph's p99 degree (81) and below its
# smallest genuine hub, so an ordinary entity is unaffected. A node past it is
# still REPORTED (you want to see "X is connected to Josh"); it is just not
# traversed THROUGH, because a node adjacent to everything carries no
# information about how its neighbours relate to each other.
#
# GRAPH_MAX_NODES/GRAPH_MAX_EDGES are the backstop for a graph that is merely
# wide rather than hubbed, and they are sized for THIS tool's only consumer --
# a model reading the result. The /graph web explorer does not come through
# here (it has its own /api/graph/* routes over graph_view.py), so these need
# not carry a renderer's appetite. 150 nodes sits far above the live graph's
# p95 degree (19), so an ordinary entity returns complete.
#
# All three bounds report themselves in the result (`truncated`,
# `hubs_not_expanded`) -- a silently truncated graph is indistinguishable from
# a sparse one, and that is exactly the class of bug this replaces.
GRAPH_HUB_DEGREE = 150
GRAPH_MAX_NODES = 150
GRAPH_MAX_EDGES = 1500

GRAPH_MAX_HOPS = 3  # traversal cap; on_call_tool's brain_graph branch reads
                    # this too, so a reported progress `total` can never drift
                    # from the depth the BFS below actually runs.


@tool(
    "brain_graph",
    description=("Traverse the relationship graph from an entity up to `hops` (max 3). "
                 "The walk is bounded: `hubs_not_expanded` lists nodes returned but not "
                 "traversed through (they connect to too much to be informative), and "
                 "`truncated` means the node/edge budget was reached, so absence of a "
                 "connection is not proof there is none."),
    input_schema={
        "type": "object",
        "properties": {
            "entity": {"type": "string"},
            "hops": {"type": "integer", "default": 1},
            "at_time": {"type": "string"},
            "include_invalidated": {"type": "boolean", "default": False},
        },
        "required": ["entity"],
    },
    annotations=_ro("Traverse the graph"),
)
def make_brain_graph(store):
    async def brain_graph(entity: str, hops: int = 1, *, at_time: str | None = None,
                          include_invalidated: bool = False, on_hop=None) -> dict:
        """Traverse the relationship graph from an entity up to `hops` (capped at
        GRAPH_MAX_HOPS).
        at_time scopes the traversal to relations valid at that ISO date;
        include_invalidated also follows superseded edges.
        Returns {center, nodes:[entity dicts], edges:[{entity_a,relation,entity_b}],
        truncated: bool, hubs_not_expanded: [ids]}; {} if unknown.

        The walk is bounded in BREADTH as well as depth (GRAPH_HUB_DEGREE,
        GRAPH_MAX_NODES, GRAPH_MAX_EDGES) -- see those constants for why. The
        bounds surface in the result so a bounded graph is never mistaken for a
        sparse one: `hubs_not_expanded` lists nodes included but not traversed
        through, and `truncated` says a node/edge budget was hit. `edges` is the
        subgraph induced on `nodes`, so every endpoint resolves.

        on_hop, if given, is awaited once per completed hop with the 1-based hop
        number -- optional and keyword-only so every existing direct caller
        (test_mcp_server.py calls this inner function without it) is unaffected.
        A hub entity's traversal can be hundreds of store queries per hop; this
        lets the MCP layer emit a progress notification between hops so the
        client's idle timer resets instead of staying silent for the whole walk.
        """
        try:
            center = store.find_entity(entity)
            if not center:
                return {}
            depth = max(0, min(hops, GRAPH_MAX_HOPS))  # cap; guard against runaway traversal
            visited = [center["id"]]        # list, not set: preserves BFS order
            seen = {center["id"]}
            edges = {}  # (entity_a, relation, entity_b) -> dict, dedup
            frontier = [center["id"]]
            hubs: list[str] = []
            truncated = False
            for hop in range(1, depth + 1):
                next_frontier = []
                for ent_id in frontier:
                    for r in store.relations_for(ent_id, at_time=at_time,
                                                 include_invalidated=include_invalidated):
                        key = (r["entity_a"], r["relation"], r["entity_b"])
                        if key not in edges:
                            edges[key] = {"entity_a": r["entity_a"], "relation": r["relation"],
                                          "entity_b": r["entity_b"]}
                        for nbr in (r["entity_a"], r["entity_b"]):
                            if nbr in seen:
                                continue
                            if len(visited) >= GRAPH_MAX_NODES:
                                truncated = True
                                continue
                            seen.add(nbr)
                            visited.append(nbr)
                            next_frontier.append(nbr)
                # Decide what the NEXT hop may expand through. One batched degree
                # query per hop, not one per node. The center is never withheld:
                # asking about a hub must still return its neighbourhood.
                if next_frontier and hop < depth:
                    degrees = store.entity_degrees(next_frontier)
                    keep = []
                    for nbr in next_frontier:
                        if degrees.get(nbr, 0) > GRAPH_HUB_DEGREE:
                            hubs.append(nbr)
                        else:
                            keep.append(nbr)
                    next_frontier = keep
                frontier = next_frontier
                if on_hop is not None:
                    await on_hop(hop)
                if not frontier:
                    break
            fetched = store.get_entities(visited)
            nodes = [fetched[i] for i in visited if i in fetched]
            # Induced subgraph: an edge survives only if BOTH endpoints made it
            # into `nodes`. The walk records every relation it reads, including
            # ones reaching neighbours the node budget then refused, and an edge
            # pointing at an id absent from `nodes` is a dangling reference no
            # consumer can resolve.
            kept = {n["id"] for n in nodes}
            out_edges = [e for e in edges.values()
                         if e["entity_a"] in kept and e["entity_b"] in kept]
            if len(out_edges) > GRAPH_MAX_EDGES:
                out_edges = out_edges[:GRAPH_MAX_EDGES]
                truncated = True
            return {"center": center, "nodes": nodes, "edges": out_edges,
                    "truncated": truncated, "hubs_not_expanded": sorted(hubs)}
        except Exception:
            _log.exception("brain_graph failed for %r", entity)
            return {}
    return brain_graph


@tool(
    "brain_proactive",
    description="Open proactive findings: projects without next actions, areas overdue, lint issues.",
    input_schema={
        "type": "object",
        "properties": {
            "finding_type": {
                "type": "string",
                "description": "Filter by type (e.g. 'project_no_next_action', 'lint:missing_org')",
            },
            "severity": {"type": "string"},
        },
    },
    annotations=_ro("List findings"),
)
def make_brain_proactive(store):
    async def brain_proactive(finding_type: str = "", severity: str = "") -> list:
        """Return open proactive findings, optionally filtered by type and/or severity."""
        try:
            findings = store.open_findings(finding_type or None)
            if severity:
                findings = [f for f in findings if f.get("severity") == severity]
            return findings
        except Exception:
            _log.exception("brain_proactive failed")
            return []
    return brain_proactive


# Finding types brain_finding_resolve may close. Deliberately narrow: every
# other type is owned by an automated resolver (the review appliers via
# drain.BLOCK_DRAINERS, or lint's own resolve_findings_not_in). Closing one of
# those by hand is churn — the next lint run re-opens it because the underlying
# entity is still there — and a general tool would let any session quietly clear
# the graph-hygiene queue. The dashboard route
# /api/dashboard/findings/<id>/dismiss remains the human override for any type.
MANUAL_RESOLVE_TYPES = ("memory_promotion",)

_RESOLVE_OUTCOMES = ("promoted", "merged", "dismissed")


@tool(
    "brain_finding_resolve",
    description=(
        "Close one proactive finding you have acted on. Only "
        "memory_promotion findings may be closed this way — every other "
        "type is resolved automatically. outcome: 'promoted' (a memory "
        "file was written), 'merged' (folded into an existing memory "
        "file), or 'dismissed' (not durable)."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "finding_id": {"type": "integer",
                           "description": "the finding's id, from brain_proactive"},
            "outcome": {"type": "string",
                        "enum": list(_RESOLVE_OUTCOMES),
                        "description": "what you did about it"},
            "note": {"type": "string",
                     "description": "short free text for the change log"},
        },
        "required": ["finding_id", "outcome"],
    },
    annotations=_idempotent("Resolve a finding"),
    output_schema={
        "type": "object",
        "properties": {
            "resolved": {"type": "boolean"},
            "error": {"type": "string"},
        },
        "required": ["resolved"],
    },
)
def make_brain_finding_resolve(store):
    async def brain_finding_resolve(finding_id: int, outcome: str,
                                    note: str = "") -> dict:
        """Close one proactive finding the caller has acted on.

        Only types in MANUAL_RESOLVE_TYPES may be closed this way. outcome is
        one of promoted | merged | dismissed and is recorded in the change log
        alongside `note`. Returns {"resolved": bool, ...} — never raises.
        """
        try:
            if outcome not in _RESOLVE_OUTCOMES:
                return {"resolved": False,
                        "error": f"outcome must be one of {list(_RESOLVE_OUTCOMES)}, "
                                 f"got {outcome!r}"}
            finding = store.get_finding(finding_id)
            if finding is None:
                return {"resolved": False, "error": f"finding {finding_id} not found"}
            if finding["resolved_at"]:
                return {"resolved": False,
                        "error": f"finding {finding_id} is already resolved"}
            ftype = finding["finding_type"]
            if ftype not in MANUAL_RESOLVE_TYPES:
                return {"resolved": False,
                        "error": f"{ftype} is resolved automatically and cannot be "
                                 f"closed by hand; only {list(MANUAL_RESOLVE_TYPES)} "
                                 f"may be"}
            if not store.resolve_finding(finding_id, verdict=outcome):
                return {"resolved": False,
                        "error": f"finding {finding_id} could not be resolved"}
            store.record_change(
                "finding_resolved", ref_id=str(finding_id),
                summary=f"{ftype} {outcome}: {finding['ref_id']}",
                detail=note, source="mcp")
            return {"resolved": True, "finding_id": finding_id, "outcome": outcome}
        except Exception as exc:  # noqa: BLE001 — a tool must return, not raise
            _log.exception("brain_finding_resolve failed")
            return {"resolved": False, "error": str(exc)}
    return brain_finding_resolve


# Every argument a correction op requires, keyed by op. Drives the `op` enum
# below (list(_CORRECT_REQUIRED)). Per-op enforcement is NOT in the advertised
# schema (see the @tool(...) comment below) -- graph_corrections.submit checks
# this same requirement itself and returns {"status": "refused", ...} naming
# the missing key, so this dict stays the single source either way.
_CORRECT_REQUIRED = {
    "reject_relation": ["basis", "reason", "entity_a", "relation", "entity_b"],
    "assert_relation": ["basis", "reason", "entity_a", "relation", "entity_b"],
    "merge": ["basis", "reason", "entity_id", "other_id"],
    "not_same": ["basis", "reason", "entity_id", "other_id"],
    "set_field": ["basis", "reason", "entity_id", "field", "value"],
    "hide": ["basis", "reason", "entity_id"],
    "undo": ["correction_id"],
}


@tool(
    "brain_graph_correct",
    description=(
        "Correct the knowledge graph. Use entity ids from brain_context or brain_graph, "
        "never names. ops: reject_relation (a relation is wrong), assert_relation (record "
        "a relation), merge (two entries are the same person/org/project), not_same (two "
        "entries are different), set_field (role, org, name or email), hide (junk entity), "
        "undo (reverse a correction by correction_id). Fields needed per op: "
        "reject_relation/assert_relation: entity_a, relation, entity_b; merge/not_same: "
        "entity_id, other_id; set_field: entity_id, field, value; hide: entity_id; undo: "
        "correction_id; every op but undo also needs basis and a non-empty reason (it is "
        "refused without one). basis: "
        "'user_stated' ONLY when the user said it in this conversation (applied at once); "
        "'inferred' when you worked it out yourself (the user is asked to confirm, or it "
        "waits for approval on the dashboard). undo needs no confirmation: the user can "
        "ask for any correction to be undone. Corrections survive re-enrichment. Report "
        "the returned status faithfully: never say a pending correction was applied."
    ),
    # additionalProperties + a flat `required: ["op"]` ONLY -- no top-level
    # oneOf/allOf/anyOf. This schema previously carried a per-op `allOf` of
    # if/then conditionals, which is REJECTED outright by the Anthropic
    # Messages API ("input_schema does not support oneOf, allOf, or anyOf at
    # the top level") -- a client that forwards this tool's advertised schema
    # verbatim would 400 on every request, not just a brain_graph_correct
    # call. Per-op requirements are advertised in the description above
    # instead, and ENFORCED by graph_corrections.submit's own required-key
    # check, which returns {"status": "refused", ...} naming the missing key
    # -- there is no second, schema-shaped copy of that rule to keep in step.
    # test_tool_registry.py guards against this schema (or any other tool's)
    # regaining a top-level oneOf/allOf/anyOf.
    input_schema={
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "op": {"type": "string", "enum": list(_CORRECT_REQUIRED)},
            "basis": {"type": "string", "enum": ["user_stated", "inferred"]},
            "reason": {"type": "string",
                       "description": "the user's words, or the evidence you inferred it from"},
            "entity_a": {"type": "string"},
            "relation": {"type": "string"},
            "entity_b": {"type": "string"},
            "valid_from": {"type": "string",
                           "description": "YYYY-MM-DD, assert_relation only; default today"},
            "entity_id": {"type": "string"},
            "other_id": {"type": "string"},
            "name": {"type": "string", "description": "merge only: the final display name"},
            "field": {"type": "string", "enum": ["role", "org", "name", "email"]},
            "value": {"type": "string"},
            "correction_id": {"type": "integer"},
        },
        "required": ["op"],
    },
    annotations=_destructive("Correct the knowledge graph"),
    output_schema={
        "type": "object",
        "properties": {
            "status": {"type": "string", "enum": [
                "applied", "pending", "declined", "duplicate", "refused", "failed",
                "reverted", "not_applied", "error"]},
            "correction_id": {"type": "integer"},
            "summary": {"type": "string"},
            "undo": {"type": "string"},
            "next": {"type": "string"},
            "error": {"type": "string"},
        },
        "required": ["status"],
    },
)
def make_brain_graph_correct(store):
    async def brain_graph_correct(arguments: dict, confirmation: dict | None = None) -> dict:
        """Apply, stage or undo a graph correction. `confirmation` is set ONLY by
        the MCP server (after an elicitation) and never comes from the model's
        arguments. Returns a status dict; never raises."""
        from mcpbrain import graph_corrections
        c = confirmation or {}
        try:
            return graph_corrections.submit(
                store, arguments, confirmed_via=c.get("via", ""),
                declined=bool(c.get("declined")))
        except Exception as exc:  # noqa: BLE001 -- a tool must return, not raise
            _log.exception("brain_graph_correct failed")
            return {"status": "error", "error": str(exc)}
    return brain_graph_correct


def _capture_envelope(kind: str, source: str = "mcp", **fields) -> dict:
    from datetime import datetime, timezone
    return {"kind": kind, "source": source,
            "captured_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            **fields}


@tool(
    "brain_ingest",
    description=(
        "Save a note, decision, or memory to your knowledge base. "
        "QUEUED: the item is searchable after the next sync cycle (~5 min), "
        "not immediately."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "title": {"type": "string"},
            "content": {"type": "string"},
            "tags": {"type": "string", "default": ""},
            "observation_type": {
                "type": "string",
                "default": "note",
                "enum": ["note", "decision", "memory", "reference"],
            },
            "org": {"type": "string", "default": ""},
        },
        "required": ["title", "content"],
    },
    annotations=_append("Capture a note or document"),
    output_schema=_queued_output_schema(),
)
def make_brain_ingest():
    async def brain_ingest(title: str, content: str, tags: str = "",
                           observation_type: str = "note", org: str = "") -> dict:
        """Save a note/decision/memory. QUEUED: searchable after the next
        sync cycle (~5 min), not immediately. Returns {queued, path|error}."""
        from mcpbrain.capture import write_capture
        try:
            p = write_capture(str(config.app_dir()), _capture_envelope(
                "ingest", title=title, content=content, tags=tags,
                observation_type=observation_type or "note", org=org))
            return {"queued": True, "path": str(p)}
        except (ValueError, OSError) as exc:
            return {"queued": False, "error": str(exc)}
    return brain_ingest


@tool(
    "brain_action_create",
    description=(
        "Create a new action item. "
        "QUEUED: appears in brain_actions after the next sync cycle (~5 min). "
        "Empty owner defaults to the configured install owner."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "text": {"type": "string"},
            "owner": {"type": "string", "default": ""},
            "deadline": {"type": "string", "default": ""},
            "org": {"type": "string", "default": ""},
            "project_id": {"type": "string", "default": ""},
            "area_id": {"type": "string", "default": ""},
        },
        "required": ["text"],
    },
    annotations=_append("Create an action"),
    output_schema=_queued_output_schema(),
)
def make_brain_action_create():
    async def brain_action_create(text: str, owner: str = "", deadline: str = "",
                                  org: str = "", project_id: str = "",
                                  area_id: str = "") -> dict:
        """Create an action item. QUEUED: appears after the next sync cycle
        (~5 min). Empty owner defaults to the configured install owner."""
        from mcpbrain.capture import write_capture
        try:
            p = write_capture(str(config.app_dir()), _capture_envelope(
                "action_create", text=text, owner=owner, deadline=deadline,
                org=org, project_id=project_id, area_id=area_id))
            return {"queued": True, "path": str(p)}
        except (ValueError, OSError) as exc:
            return {"queued": False, "error": str(exc)}
    return brain_action_create


@tool(
    "brain_action_update",
    description=(
        "Mark an action done or reopen it. "
        "QUEUED: applies on the next sync cycle (~5 min)."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "action_id": {"type": "integer"},
            "status": {"type": "string", "enum": ["done", "open"]},
        },
        "required": ["action_id", "status"],
    },
    # Goes through write_capture like the non-idempotent _append tools;
    # idempotence is a drain-side property (drain.py's action_update apply is a
    # set-status-by-key no-op when already in the target state), not a property
    # of the write step itself.
    annotations=_idempotent("Update an action's status"),
    output_schema=_queued_output_schema(),
)
def make_brain_action_update():
    async def brain_action_update(action_id: int, status: str) -> dict:
        """Mark an action done or reopen it ('done'|'open'). QUEUED: applies
        on the next sync cycle (~5 min)."""
        from mcpbrain.capture import write_capture
        try:
            p = write_capture(str(config.app_dir()), _capture_envelope(
                "action_update", action_id=action_id, status=status))
            return {"queued": True, "path": str(p)}
        except (ValueError, OSError) as exc:
            return {"queued": False, "error": str(exc)}
    return brain_action_update


@tool(
    "brain_decision",
    description=(
        "Record a decision. "
        "QUEUED: the daemon appends a row to state/decisions.md in your records repo "
        "and commits (one daemon cycle, ~seconds-minutes), not instantly."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "text": {"type": "string"},
            "rationale": {"type": "string", "default": ""},
            "owner": {"type": "string", "default": ""},
            "supersedes": {"type": "string", "default": ""},
            "org": {"type": "string", "default": ""},
        },
        "required": ["text"],
    },
    annotations=_append("Record a decision"),
    output_schema=_queued_output_schema(),
)
def make_brain_decision():
    async def brain_decision(text: str, rationale: str = "", owner: str = "",
                             supersedes: str = "", org: str = "") -> dict:
        """Record a decision. QUEUED: the daemon appends a row to state/decisions.md
        in your records repo and commits (one daemon cycle, ~seconds-minutes), not instantly."""
        from mcpbrain.capture import write_capture
        try:
            p = write_capture(str(config.app_dir()), _capture_envelope(
                "decision", text=text, rationale=rationale, owner=owner,
                supersedes=supersedes, org=org))
            return {"queued": True, "path": str(p)}
        except (ValueError, OSError) as exc:
            return {"queued": False, "error": str(exc)}
    return brain_decision


@tool(
    "brain_note",
    description=(
        "Record a continuity note. "
        "QUEUED: the daemon prepends a dated entry to state/hot.md in your records repo "
        "and commits (one daemon cycle), not instantly."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "text": {"type": "string"},
        },
        "required": ["text"],
    },
    annotations=_append("Record a note"),
    output_schema=_queued_output_schema(),
)
def make_brain_note():
    async def brain_note(text: str) -> dict:
        """Record a continuity note. QUEUED: the daemon prepends a dated entry to
        state/hot.md in your records repo and commits (one daemon cycle), not instantly."""
        from mcpbrain.capture import write_capture
        try:
            p = write_capture(str(config.app_dir()), _capture_envelope(
                "continuity", text=text))
            return {"queued": True, "path": str(p)}
        except (ValueError, OSError) as exc:
            return {"queued": False, "error": str(exc)}
    return brain_note


@tool(
    "brain_memory_write",
    description=(
        "Write a durable auto-memory file. "
        "QUEUED: the daemon writes memory/<slug>.md + a MEMORY.md pointer "
        "in your records repo and commits (one daemon cycle), not instantly."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "slug": {"type": "string"},
            "description": {"type": "string"},
            "body": {"type": "string"},
            "memory_type": {"type": "string", "default": "project"},
        },
        "required": ["slug", "description", "body"],
    },
    annotations=_append("Write a memory"),
    output_schema=_queued_output_schema(),
)
def make_brain_memory_write():
    async def brain_memory_write(slug: str, description: str, body: str,
                                 memory_type: str = "project") -> dict:
        """Write a durable auto-memory file. QUEUED: the daemon writes memory/<slug>.md
        + a MEMORY.md pointer in your records repo and commits (one daemon cycle), not instantly."""
        from mcpbrain.capture import write_capture
        try:
            p = write_capture(str(config.app_dir()), _capture_envelope(
                "memory", slug=slug, description=description, body=body,
                memory_type=memory_type))
            return {"queued": True, "path": str(p)}
        except (ValueError, OSError) as exc:
            return {"queued": False, "error": str(exc)}
    return brain_memory_write


def _gardener_target(home: str, payload: dict):
    """(repo, relpath, Path) for a gardener payload, or ValueError for a lane or
    filename the writers would refuse."""
    from pathlib import Path
    from mcpbrain import config as _cfg
    lane, filename = payload.get("lane"), payload.get("filename") or ""
    if lane not in ("reference", "context"):
        raise ValueError(f"unknown lane {lane!r} (expected 'reference' or 'context')")
    if "/" in filename or "\\" in filename or not filename:
        raise ValueError(f"filename must be a basename, not a path: {filename!r}")
    repo = _cfg.records_dir(home)
    rel = f"{lane}/{filename}"
    return repo, rel, Path(repo) / rel


def _gardener_role_error(store, payload: dict) -> str | None:
    if payload.get("lane") == "context" and payload.get("asserts_person_role"):
        return _verify_role_attribution(
            store, payload.get("attribution_source") or "",
            payload.get("attribution_quote") or "", payload.get("attribution_doc_id") or "")
    return None


def gardener_check(store, home: str, payload: dict) -> str:
    """Run every guard a gardener write would, without writing. Returns the
    file's current content (what an approval later must still find there).
    Raises ValueError / FileNotFoundError on a write the writer would refuse."""
    from mcpbrain import config as _cfg, records_write
    _repo, rel, target = _gardener_target(home, payload)
    err = _gardener_role_error(store, payload)
    if err:
        raise ValueError(err)
    if not target.is_file():
        raise FileNotFoundError(f"{payload['lane']} file not found: {target}")
    content = payload.get("content") or ""
    if not content.endswith("\n"):
        content += "\n"
    records_write._enforce_change_cap(target, content, _cfg.gardener_max_changed_lines(home))
    return target.read_text()


def gardener_write(store, home: str, payload: dict) -> tuple[bool, int]:
    """Write one gardener change through the role-attribution guard and the
    per-run change cap, commit it, and record an undoable `gardener_write`
    change. Returns (committed, change_log id or 0). This is what apply mode and
    an approved review both run (auto_changes.APPLY["reference"]).

    payload: {lane, filename, content, asserts_person_role?, attribution_source?,
    attribution_quote?, attribution_doc_id?}. Raises ValueError /
    FileNotFoundError / OSError / CalledProcessError like the writers do."""
    from mcpbrain import records_write, config as _cfg
    repo, rel, target = _gardener_target(home, payload)
    err = _gardener_role_error(store, payload)
    if err:
        raise ValueError(err)
    cap = _cfg.gardener_max_changed_lines(home)
    filename, content = payload["filename"], payload.get("content") or ""
    # Read before the write so the change row can carry what it replaced.
    before = target.read_text() if target.is_file() else None
    if payload["lane"] == "reference":
        committed = records_write.write_gardener_reference(
            repo, filename, content, max_changed_lines=cap)
    else:
        asserts = bool(payload.get("asserts_person_role"))
        committed = records_write.write_gardener_context(
            repo, filename, content,
            asserts_person_role=asserts,
            attribution_source=(payload.get("attribution_source") or None),
            attribution_doc_id=(payload.get("attribution_doc_id") or None),
            max_changed_lines=cap)
    if not committed:
        return False, 0
    from mcpbrain.change_undo import revert_json
    cid = store.record_change(
        "gardener_write", ref_id=rel, summary=f"Gardener updated {rel}",
        source="gardener",
        revert_ref=revert_json({"path": rel, "content": before},
                               {"path": rel, "content": target.read_text()}))
    return True, cid


@tool(
    "brain_gardener_apply",
    description=(
        "Apply a reference-gardener change to the records repo through the "
        "role-attribution guard and per-run change cap. Synchronous: in apply mode "
        "it commits immediately; in ask-first mode it runs the same guards and "
        "queues the change for the owner's review instead (queued: true). Either "
        "way the result comes back at once so the gardener gets enforcement "
        "feedback. Use only from the reference-gardener routine."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "lane": {"type": "string", "enum": ["reference", "context"],
                     "description": "'reference' (drift) or 'context' (constitution)"},
            "filename": {"type": "string", "description": "basename of an existing file in that dir"},
            "content": {"type": "string", "description": "full new file content"},
            "asserts_person_role": {"type": "boolean", "default": False,
                                    "description": "True only if assigning a role/title to a person"},
            "attribution_source": {"type": "string",
                                   "enum": ["owner_statement", "signature", "owner_confirmation"],
                                   "description": "required when asserts_person_role"},
            "attribution_quote": {"type": "string",
                                  "description": "verbatim supporting text; required for a role claim and verified against the cited source"},
            "attribution_doc_id": {"type": "string",
                                   "description": "stored chunk id the quote lives in; required for owner_statement/signature"},
        },
        "required": ["lane", "filename", "content"],
    },
    # Overwrites an existing records file with caller-supplied content and
    # git-commits it, synchronously.
    annotations=_destructive("Apply a gardener edit"),
    output_schema={
        "type": "object",
        "properties": {
            "applied": {"type": "boolean"},
            "committed": {"type": "boolean"},
            "queued": {"type": "boolean"},
            "pending_id": {"type": "integer"},
            "status": {"type": "string"},
            "error": {"type": "string"},
        },
        "required": ["applied"],
    },
)
def make_brain_gardener_apply(store):
    async def brain_gardener_apply(lane: str, filename: str, content: str,
                                   asserts_person_role: bool = False,
                                   attribution_source: str = "",
                                   attribution_quote: str = "",
                                   attribution_doc_id: str = "") -> dict:
        """Apply a reference-gardener change to the records repo, through the
        deterministic guard. The mode for reference changes
        (config.auto_change_mode(home, "reference")) decides what happens:

        - apply: write + commit synchronously; returns {"applied": True, "committed": bool}
        - ask: run every guard, then queue the change for the owner's review in
          the console; returns {"applied": False, "queued": True, "pending_id",
          "status": "queued for review ..."}
        - off: write nothing; returns {"applied": False, "error": ...}

        lane: 'reference' (drift) or 'context' (constitution). filename: basename of an
        existing file in that dir. content: full new file content.

        Person-role claims are VERIFIED, not just labelled. When asserts_person_role is
        True: attribution_source must be 'owner_statement' | 'signature' |
        'owner_confirmation', and attribution_quote (verbatim supporting text) is
        required. For owner_statement/signature, attribution_doc_id must point at a stored
        chunk and the quote is checked to actually appear in it — a fabricated or inferred
        attribution is rejected. owner_confirmation needs only the confirmed quote.
        """
        import subprocess
        from mcpbrain import auto_changes, config as _cfg
        home = str(config.app_dir())
        payload = {"lane": lane, "filename": filename, "content": content,
                   "asserts_person_role": bool(asserts_person_role),
                   "attribution_source": attribution_source,
                   "attribution_quote": attribution_quote,
                   "attribution_doc_id": attribution_doc_id}
        mode = _cfg.auto_change_mode(home, "reference")
        if mode == "off":
            return {"applied": False,
                    "error": "automatic reference and context changes are off "
                             "(console Settings > Automatic changes); nothing written"}
        try:
            if mode == "ask":
                base = gardener_check(store, home, payload)
                rel = f"{lane}/{filename}"
                pid = auto_changes.propose(store, "reference", rel, f"Update {rel}",
                                           {**payload, "base": base})
                return {"applied": False, "committed": False, "queued": True,
                        "pending_id": pid,
                        "status": "queued for review: the owner approves or declines "
                                  "it in the console"}
            committed, _cid = gardener_write(store, home, payload)
            return {"applied": True, "committed": committed}
        except (ValueError, FileNotFoundError, OSError) as exc:
            return {"applied": False, "error": str(exc)}
        except subprocess.CalledProcessError as exc:
            # The daemon is the usual records-repo writer; a concurrent commit can
            # hold .git/index.lock. Surface it cleanly so the gardener retries next
            # run rather than crashing the tool call.
            return {"applied": False, "error": f"git busy (retry next run): {exc}"}
    return brain_gardener_apply


def _verify_role_attribution(store, source: str, quote: str, doc_id: str) -> str | None:
    """Verify a person-role attribution before it is written. Returns an error string
    to reject, or None to allow. Enforces the enum (defence-in-depth — the writer
    checks too) and verifies the quote against the cited stored source."""
    from mcpbrain import records_write
    if source not in records_write._APPROVED_ATTRIBUTION_SOURCES:
        return (f"Role attribution source {source!r} is not permitted. Approved: "
                f"{sorted(records_write._APPROVED_ATTRIBUTION_SOURCES)}.")
    if source in records_write._STORE_BACKED_SOURCES:
        if not doc_id:
            return (f"attribution_doc_id is required for a {source} role claim — cite the "
                    "stored chunk that contains the supporting text")
        chunk = store.get_chunk(doc_id)
        if not chunk:
            return f"attribution_doc_id {doc_id!r} not found in the store"
        return records_write.verify_attribution_quote(quote, chunk.get("text", ""))
    # owner_confirmation: live human-in-the-loop; require the confirmed text, no store doc.
    if not quote.strip():
        return "attribution_quote (the confirmed statement) is required for owner_confirmation"
    return None


@tool(
    "brain_draft_context",
    description="Get email context for drafting a reply (subject, body, sender, voice rules, thread samples). Returns context dict to use in the draft-reply skill.",
    input_schema={"type": "object", "properties": {
        "email_id": {"type": "string", "description": "message_id from email_context"},
        "intent": {"type": "string", "description": "optional intent override"},
    }, "required": ["email_id"]},
    annotations=_ro("Gather drafting context"),
)
def make_brain_draft_context(store, home: str):
    async def brain_draft_context(email_id: str, intent: str = "", *, on_stage=None) -> dict:
        """Return context for drafting a reply (subject, body, sender, voice_rules, samples).

        email_id: message_id from email_context.
        intent: optional — 'reply' | 'acknowledge' | 'decline' | 'decide' | 'inform'.
        Returns context dict or {"error": "email not found"}.

        on_stage, if given, is awaited with a stage name as draft_context moves
        through email lookup -> voice rules -> samples -> (optional) critique.
        Optional and keyword-only so every existing caller is unaffected.
        """
        from mcpbrain import draft as _draft
        return await _draft.draft_context(store, home, email_id, intent=intent, on_stage=on_stage)
    return brain_draft_context


@tool(
    "brain_draft_save",
    description="Persist a completed draft to draft history. Call after the Cowork draft-reply skill has finished. Returns draft_record_id.",
    input_schema={"type": "object", "properties": {
        "email_id": {"type": "string"},
        "thread_id": {"type": "string"},
        "intent": {"type": "string"},
        "final_draft": {"type": "string", "description": "The finished draft text to save"},
        "parent_draft_id": {"type": "integer", "description": "optional: id of prior draft being replaced"},
    }, "required": ["email_id", "thread_id", "intent", "final_draft"]},
    annotations=_append("Save a draft"),
    # The `error` branch omits draft_record_id (see make_brain_draft_save), so
    # unlike the other envelopes this schema marks NO field required -- a
    # `required: ["draft_record_id"]` would reject the tool's own error responses.
    output_schema={
        "type": "object",
        "properties": {
            "draft_record_id": {"type": "integer"},
            "error": {"type": "string"},
        },
    },
)
def make_brain_draft_save(store, home: str):
    async def brain_draft_save(email_id: str, thread_id: str, intent: str,
                                final_draft: str, parent_draft_id: int | None = None) -> dict:
        """Persist a completed draft to draft history.

        Call after the Cowork skill has finished drafting.
        Returns {"draft_record_id": <id>} or {"error": ...}.
        """
        try:
            record_id = store.save_draft(
                email_id=email_id, thread_id=thread_id, intent=intent,
                audience_tier="", draft_text=final_draft, critique="",
                voice_issues=[], samples_used=0, model="cowork",
                parent_draft_id=parent_draft_id,
            )
            return {"draft_record_id": record_id}
        except Exception as exc:
            _log.exception("brain_draft_save failed for email_id=%r", email_id)
            return {"error": str(exc)}
    return brain_draft_save


# --- Autonomous-loop tools (host-native; VM-proof) --------------------------
# The Cowork enrich + meeting-packs scheduled tasks must reach the host's app
# data and store. Per the Cowork desktop architecture, shell commands and curl
# run in an isolated VM, but local plugin MCP servers run natively on the host —
# so these tools are the reliable channel. The enrich tools are pure file I/O on
# the app-data dir (mirroring brain_ingest); the meeting tools wrap the store +
# dashboard the control API also uses.

_ENRICH_RULES_CACHE = None


def _enrich_rules() -> str:
    """The canonical extraction rules — the SHARED-EXTRACTION-RULES block of the
    bundled ``enrich_prompt.md`` (shipped inside the wheel). brain_enrich_pull
    returns this so the response is self-contained: the enrichment caller needs
    no plugin/skill file and no source repo to know the extraction protocol.
    Returns '' if the bundled file is somehow missing (never raises)."""
    global _ENRICH_RULES_CACHE
    if _ENRICH_RULES_CACHE is not None:
        return _ENRICH_RULES_CACHE
    from pathlib import Path
    begin, end = "<!-- SHARED-EXTRACTION-RULES:BEGIN -->", "<!-- SHARED-EXTRACTION-RULES:END -->"
    try:
        text = (Path(__file__).parent / "enrich_prompt.md").read_text()
        _ENRICH_RULES_CACHE = text[text.index(begin) + len(begin):text.index(end)].strip()
    except (OSError, ValueError):
        _ENRICH_RULES_CACHE = ""
    return _ENRICH_RULES_CACHE


# Section titles in enrich_prompt.md, keyed to what each unit kind needs. The
# prompt is NOT rewritten — it is split on its existing "## " headings.
_RULES_COMMON = ("The extraction envelope", "Using the standing context")
_RULES_THREAD = ("Entity and relation discipline", "Drive document mode",
                 "Thread-mode rules")
_RULES_BLOCK = {
    "merge_review": "Merge-review rules",
    "org_merge_review": "Org merge-review rules (curator only)",
    "review_orphan": "Orphan-entity review rules",
    "review_missing_org": "Missing-org review rules",
    "review_ownerless": "Ownerless-action review rules",
    "review_org": "Org-hygiene review rules",
    "synthesis": "Thread-synthesis rules",
    "profile_synthesis": "Profile-synthesis rules",
    "community_synthesis": "Community-synthesis rules",
    "memory_distil": "Memory-distil rules",
    "profile_audit": "Profile-audit rules",
}


def _rules_sections() -> dict:
    """Split the canonical rules on their '## ' headings. Cached."""
    global _RULES_SECTIONS_CACHE
    try:
        return _RULES_SECTIONS_CACHE
    except NameError:
        pass
    out = {}
    for chunk in re.split(r"\n(?=## )", _enrich_rules()):
        line = chunk.split("\n", 1)[0]
        if line.startswith("## "):
            out[line[3:].strip()] = chunk.rstrip()
    _RULES_SECTIONS_CACHE = out
    return out


def _enrich_rules_for(kind: str, block: str | None = None) -> str:
    """Only the rule sections this unit kind needs.

    A thread unit does not need the 11 block protocols (~12.1KB of 24,554), and
    850 of 868 live units are threads. The drainer's system-prompt copy stays
    WHOLE — it handles every kind and its prefix is cached across the pool — so
    bin/sync_agents.py is unaffected.
    """
    sections = _rules_sections()
    wanted = list(_RULES_COMMON)
    if kind == "block":
        title = _RULES_BLOCK.get(block or "")
        if title:
            wanted.append(title)
    else:
        wanted.extend(_RULES_THREAD)
    return "\n\n".join(sections[t] for t in wanted if t in sections)


def enrich_rules_reserve() -> int:
    """Max serialized rules length across every unit kind.

    prepare's packing budget subtracts this. It was a stale 11_000 literal while
    the real block is 24,554 chars, which is why EVERY live unit exceeded
    unit_pull_cap on the with_rules=True path. Derived, never hardcoded.
    """
    from mcpbrain.enrich_blocks import UNIT_BLOCKS
    return max([len(_enrich_rules_for("thread"))]
               + [len(_enrich_rules_for("block", b)) for b in UNIT_BLOCKS])


# The RESPONSE consumer limit. A pull result above ~50KB is persisted by
# Claude Code to a file the caller must Read back, which defeats the
# flat-context fan-out. prepare.write_units' packing budget targets
# min(pull_cap, this) (see pull_soft_limit()) so a with_rules=True pull lands
# under it by construction; this trim stays as a defensive fallback for
# anything that still lands over it (a pre-fix unit still in the queue, a
# config override), not the primary mechanism.
_PULL_SOFT_LIMIT = 50_000


def pull_soft_limit() -> int:
    """The response consumer limit, for prepare.py's packing budget to target.

    A function, not a raw import of the private constant, matching
    enrich_rules_reserve()'s crossing pattern — so prepare.py has one call
    site to update if this ever needs to be config-derived instead of fixed.
    """
    return _PULL_SOFT_LIMIT


_ROUTINES = ("enrich", "meeting-packs", "gardener", "reference-gardener")


def _routine_instructions(name: str) -> str | None:
    """The bundled protocol markdown for a recurring routine, served via MCP so a
    scheduled task is self-contained — no plugin command/skill resolution (which the
    Cowork/scheduled-task runtime does not reliably do) and no source repo. Returns
    None for an unknown name. The name is validated against a fixed allowlist, so
    there is no path traversal."""
    if name not in _ROUTINES:
        return None
    from pathlib import Path
    try:
        return (Path(__file__).parent / "routines" / f"{name}.md").read_text()
    except OSError:
        return None


# brain_routine, like brain_read, has no factory -- on_call_tool calls
# _routine_instructions directly -- so it declares itself here, beside that
# function and in its advertised position. It deliberately declares NO
# output_schema: it carries routine markdown, and structured_content ships
# ALONGSIDE content, so declaring one would double one of the two largest
# payloads in the surface for a consumer that reads prose, not JSON.
# brain_owner_context is dispatched inline in on_call_tool (plain file reads,
# no Store), so like brain_read it declares itself here.
declare(
    "brain_owner_context",
    description=(
        "Read the owner's standing context: identity, voice rules, preferences and "
        "decisions, returned in full, plus a list of further files (reference/*, "
        "MEMORY.md, CLAUDE.md) you can fetch by passing name. Call this BEFORE "
        "writing anything for the owner (emails, documents, slides, any "
        "deliverable) and apply the voice rules to it. Works in every client; "
        "you do not need the @-resources attached."
    ),
    input_schema={"type": "object", "properties": {
        "name": {"type": "string",
                 "description": "one file to fetch, e.g. 'reference/projects.md'; "
                                "omit for identity, voice, preferences and decisions"},
    }},
    annotations=_ro("Read owner context"),
)


declare(
    "brain_routine",
    description="Return the full instructions for a recurring mcpbrain routine, to follow verbatim. Use this as the FIRST step of a scheduled task: call it, then do exactly what it returns. name is one of: enrich, meeting-packs, gardener, reference-gardener. Self-contained — do not look for a skill or command or read files.",
    input_schema={"type": "object", "properties": {
        "name": {"type": "string", "enum": list(_ROUTINES),
                 "description": "the routine to run"},
    }, "required": ["name"]},
    annotations=_ro("Get routine instructions"),
)


_LEASE_TTL_S = 15 * 60  # a claimed unit is re-listable after this (covers crashed subagents)
_UNITS_BATCH_DEFAULT = 30  # max units handed out (and claimed) per brain_enrich_units call


def _units_batch() -> int:
    """Max ready units returned — and claimed — per brain_enrich_units call.

    Without a cap, one call globs and leases the WHOLE queue, so any overlapping
    caller (the hourly cycle running alongside the backfill loop, or the next
    wave within a run) gets {"empty": true} until the 15-min lease expires. Cap
    each call to a wave's worth so callers share the queue wave-by-wave instead.
    Override with MCPBRAIN_ENRICH_UNITS_BATCH.
    """
    import os
    try:
        return max(1, int(os.environ.get("MCPBRAIN_ENRICH_UNITS_BATCH", _UNITS_BATCH_DEFAULT)))
    except (TypeError, ValueError):
        return _UNITS_BATCH_DEFAULT


def _units_dir(home):
    from pathlib import Path
    return Path(home) / "enrich_queue" / "units"


def _claims_dir(home):
    from pathlib import Path
    return Path(home) / "enrich_queue" / "claims"


# One enrich-batch drainer takes at most this many units. The cap used to live
# only in the drainer's prompt, and drainers overran it (2026-12 reports: some
# claimed and pushed more than 5). brain_enrich_claim now enforces it per
# drainer token: the first claim mints a token, later claims pass it back, and
# the claim after the cap answers {"empty": true, "cap_reached": true}.
_DRAINER_CAP = 5


def _drainers_dir(home):
    from pathlib import Path
    return Path(home) / "enrich_queue" / "drainers"


def _clean_drainer(token) -> str:
    """A drainer token as a safe file name, or '' when unusable."""
    import re
    t = str(token or "").strip()
    return t if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", t) else ""


def _drainer_count(home, token: str, now: float) -> int:
    """Units this drainer has claimed while its ledger is live (one lease TTL
    since its last claim); 0 for an unknown or expired token."""
    f = _drainers_dir(home) / token
    try:
        if now - f.stat().st_mtime >= _LEASE_TTL_S:
            return 0
        return int(f.read_text().strip() or 0)
    except (OSError, ValueError):
        return 0


def _drainer_record(home, token: str, count: int, now: float) -> None:
    """Write the drainer's claim count and prune ledgers past the lease TTL."""
    d = _drainers_dir(home)
    try:
        d.mkdir(parents=True, exist_ok=True)
        (d / token).write_text(str(count))
        for f in d.iterdir():
            try:
                if now - f.stat().st_mtime >= _LEASE_TTL_S:
                    f.unlink()
            except OSError:
                pass
    except OSError:
        pass


def _lease_is_live(claim_path, now: float) -> bool:
    """True iff claim_path exists and its lease has not expired."""
    try:
        return claim_path.exists() and now - claim_path.stat().st_mtime < _LEASE_TTL_S
    except OSError:
        return False


def _atomic_claim(claims_dir, uid: str, now: float) -> bool:
    """Acquire uid's lease atomically. Returns True iff acquired.

    Exclusive create (O_CREAT|O_EXCL) is atomic across processes on the local
    store, so two concurrent drainers can never both take the same fresh lease.
    A stale lease (>= _LEASE_TTL_S old — crashed worker) is reclaimed via utime;
    that reclaim is the one non-atomic window (two workers could both reclaim the
    same stale lease → an idempotent double-apply downstream, never corruption).
    """
    import os
    try:
        claims_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        return False
    claim = claims_dir / uid
    try:
        fd = os.open(str(claim), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        os.close(fd)
        return True
    except FileExistsError:
        try:
            if now - claim.stat().st_mtime >= _LEASE_TTL_S:
                os.utime(str(claim), (now, now))
                return True
        except OSError:
            pass
        return False
    except OSError:
        return False


def _unit_payload(home, d: dict, unit_id: str, with_rules: bool) -> dict:
    """Build the pull/claim response body from a parsed unit dict `d`.

    Rules (byte-stable) lead when included, then context, so a general-purpose
    caller's serialized prefix stays cacheable; variable per-unit fields trail.
    """
    import json as _json
    # The unit carries its own scoped context (prepare.write_units). This keeps
    # _unit_payload pure file I/O — no store access on the claim hot path — and
    # is why context.json no longer exists. A pre-migration unit has no context
    # key and degrades to {}; the queue is rebuilt, so that is transitional only.
    ctx = d.get("context") or {}
    out = {}
    if with_rules:
        out["rules"] = _enrich_rules_for(d.get("kind"), d.get("block"))
    out["context"] = ctx
    out["kind"] = d.get("kind")
    out["unit_id"] = unit_id
    if d.get("kind") == "block":
        out["block"] = d.get("block")
        out["items"] = d.get("items") or []
    else:
        out["threads"] = d.get("threads") or []
    if len(_json.dumps(out)) > _PULL_SOFT_LIMIT:
        # Trim from the WEAKEST end (the list is already relevance-ranked by
        # prepare._scoped_known_people) rather than dropping known_people
        # wholesale, which starved exactly the largest units.
        kp = list(ctx.get("known_people") or [])
        while kp and len(_json.dumps(out)) > _PULL_SOFT_LIMIT:
            kp.pop()
            out["context"] = {**ctx, "known_people": kp}
        if len(_json.dumps(out)) > _PULL_SOFT_LIMIT:
            # known_people is now empty and the payload is STILL over the
            # soft limit -- the work content itself is the overflow, not
            # anything this trim can address. Silent otherwise: an operator
            # has no way to know a unit is shipping over budget.
            _log.warning("_unit_payload: unit %s exceeds _PULL_SOFT_LIMIT "
                        "(%d bytes) even with known_people emptied",
                        unit_id, len(_json.dumps(out)))
    return out


# The claim-time attempt bump was REMOVED (2026-09-01). Do not reintroduce it
# without a SEPARATE counter.
#
# Intent was to bound a unit no drainer can process: such a unit never reaches
# brain_enrich_push, so drain._give_up_or_bump -- which is the only thing that
# consumes chunks at _EMPTY_ATTEMPT_CAP -- never fires for it. Two things were
# wrong with doing that here.
#
# 1. It terminated nothing. The claim path bumped the counter and discarded the
#    return value; only the PUSH path acts on the cap. Live evidence: 108
#    unenriched chunks sat at or past the cap of 3, one at 91, none consumed.
#
# 2. Making it act on the cap would have been far worse than leaving it inert.
#    The bump hits every chunk of every thread in the claimed unit, not the
#    thread that failed -- and post-W1 a unit packs a median of 14 threads. So
#    "3 claims" would have marked ~14 threads of real, never-extracted content
#    as enriched. The chunks that accrued 39 and 91 attempts are a 9-message
#    board thread and four calendar events, all with no logged failure at all:
#    the counter was recording "a unit containing this chunk was handed out",
#    not "this extraction failed".
#
# The failure it targeted is now prevented at the source instead:
# prepare._split_message_at_seams splits an over-long message losslessly at
# chunk boundaries, and W3 cold-marks the saved web pages that produced the one
# genuinely unprocessable unit (4.95MB). Residual gap, accepted and known: a
# document with a GAP in its chunk sequence falls back to ship-whole and is not
# size-bounded (currently one unit at 142,666 bytes -- large but well within a
# drainer's context). Bounding that belongs in prepare, where the unit is built,
# not in a counter the push path also depends on.


@tool(
    "brain_enrich_units",
    description="List ready enrichment work units (descriptors only — unit_id, kind, block, count; NO payloads, so the caller stays context-flat) and claim each with a short lease. Recipe: call this, then for each unit_id, brain_enrich_pull(unit_id) to fetch its payload, extract, and brain_enrich_push(unit_id, …) to write the result. Returns {\"empty\": true} when the queue is dry. Loop it (with brain_enrich_advance) to drain a backlog.",
    input_schema={"type": "object", "properties": {}},
    annotations=_lease("Lease a batch of work units"),
)
def make_brain_enrich_units(home: str):
    async def brain_enrich_units() -> dict:
        """List up to a wave's worth of ready work units and CLAIM each with a short
        lease. Returns descriptors only — `unit_id`, `kind`, `block`, `count` — NO
        payloads, so the caller stays context-flat. A caller pulls each unit's payload
        with brain_enrich_pull(unit_id), extracts it, and pushes the result with
        brain_enrich_push(unit_id, …). At most `_units_batch()` units are returned per
        call (the rest stay unclaimed for the next call / an overlapping caller), so no
        single call leases the whole queue. Units claimed within the lease are skipped,
        so overlapping runs and the backfill loop never re-hand-out in-flight work; a
        stale claim (crashed subagent) becomes re-listable. Call again for the next
        wave; returns {"empty": true} when no unclaimed units remain."""
        import json as _json
        import time as _time
        try:
            files = sorted(_units_dir(home).glob("*.json"))
        except OSError:
            return {"empty": True}
        claims = _claims_dir(home)
        batch = _units_batch()
        ready, now = [], _time.time()
        for f in files:
            uid = f.stem
            if _lease_is_live(claims / uid, now):
                continue                              # still leased to another worker
            try:
                d = _json.loads(f.read_text())
            except (OSError, ValueError):
                continue                              # skip a half-written/garbage unit
            if not _atomic_claim(claims, uid, now):
                continue                              # lost the race to another caller
            ready.append({"unit_id": uid, "kind": d.get("kind"), "block": d.get("block"),
                          "count": len(d.get("threads") or d.get("items") or [])})
            if len(ready) >= batch:
                break
        return {"units": ready} if ready else {"empty": True}
    return brain_enrich_units


@tool(
    "brain_enrich_pull",
    description="Fetch one work unit's payload by unit_id (from brain_enrich_units), with a `rules` field carrying the FULL extraction protocol to follow (envelope schema, entity/relation/merge rules) and the standing `context`. A `kind` \"thread\" unit returns `threads`; a `kind` \"block\" unit returns `block` + `items`. Returns {\"empty\": true} if the unit is gone. Follow `rules` from this response; do not read skill files or source.",
    input_schema={"type": "object", "properties": {
        "unit_id": {"type": "string",
                    "description": "the unit to fetch (from brain_enrich_units)"},
        "with_rules": {"type": "boolean",
                       "description": "include the full extraction rules in the "
                                      "response (default true). enrich-batch workers "
                                      "pass false — they already carry the rules in "
                                      "their cached system prompt, so re-sending here "
                                      "would pay for them twice."},
    }, "required": ["unit_id"]},
    annotations=_ro("Pull a named unit's payload"),
    # NO output_schema, deliberately: the response carries the ~11.5KB rules blob,
    # and structured_content would ship a second copy alongside `content`.
)
def make_brain_enrich_pull(home: str):
    async def brain_enrich_pull(unit_id: str, with_rules: bool = True) -> dict:
        """Return one work unit's payload (from brain_enrich_units) with the current
        context attached, or {"empty": true} if the unit is gone. A `kind` "thread"
        unit returns `threads`; a `kind` "block" unit returns `block` + `items`.

        `with_rules` (default True) attaches the FULL extraction protocol so a
        general-purpose caller is self-contained (no plugin/skill file or source
        repo). The `enrich-batch` subagent passes ``with_rules=False``: it already
        carries the rules in its SYSTEM PROMPT (kept byte-identical to `_enrich_rules`
        by test_enrich_agent_rules_in_sync), so every sibling subagent shares one
        cacheable prefix — re-sending the rules here, in the uncached tool result,
        would pay for them a second time and defeat the caching."""
        import json as _json
        if not unit_id:
            return {"empty": True}
        try:
            d = _json.loads((_units_dir(home) / f"{unit_id}.json").read_text())
        except (OSError, ValueError):
            return {"empty": True}
        return _unit_payload(home, d, unit_id, with_rules)
    return brain_enrich_pull


# The optional answer blocks brain_enrich_pull may ask for, beyond extractions +
# merge_answers (_PUSH_BLOCKS, imported at module top). Each is drained
# by the daemon from the inbox object under this exact key (see drain.py
# BLOCK_DRAINERS + synthesise_threads). Without forwarding them, the
# synthesis/profile/community/memory/audit/review/curator work the batch
# requested is silently dropped on the MCP path.

def push_input_schema() -> dict:
    """brain_enrich_push's inputSchema, with one property per push block.

    Generated from _PUSH_BLOCKS rather than hand-listed so a block can never be
    added to the registry and forgotten here — an undeclared key is one the MCP
    client is not allowed to send, which makes its drainer unreachable.
    merge_answers stays explicit: it is the only block whose answer key differs
    from its unit key (merge_review).
    """
    return {"type": "object", "properties": {
        "unit_id": {"type": "string",
                    "description": "the unit you pulled (writes enrich_inbox/<unit_id>.json)"},
        "extractions": {"type": "array", "items": {"type": "object"},
                        "description": "one extraction object per thread (thread unit)"},
        "merge_answers": {"type": "array", "items": {"type": "object"},
                          "description": "answers for a merge_review block unit"},
        **{_k: {"type": "array", "items": {"type": "object"},
                "description": f"answers for a {_k} block unit"}
           for _k in _PUSH_BLOCKS},
    }, "required": ["unit_id"]}


@tool(
    "brain_enrich_push",
    description=(
        "Submit a unit's enrichment result by unit_id → enrich_inbox/<unit_id>.json; "
        "the daemon applies it, marks chunks enriched, and deletes the unit. Pass "
        "`extractions` (one per thread, for a thread unit) and/or the block answer "
        "field for a block unit: merge_answers (merge_review), or the block's own "
        "name for " + ", ".join(_PUSH_BLOCKS) + "."
    ),
    # GENERATED, never inlined: a new push block must reach both the advertised
    # schema and the validator from the one registry (see push_input_schema).
    # Evaluated once at import, which is safe because push_input_schema() is pure --
    # it reads only the module-level _PUSH_BLOCKS tuple and touches no config or
    # filesystem, so there is nothing for a later config change to invalidate.
    input_schema=push_input_schema(),
    annotations=_idempotent("Push extractions for a unit"),
    # atomic tmp.replace(target) keyed on unit_id, so a repeat is a no-op
    output_schema={
        "type": "object",
        "properties": {
            "written": {"type": "boolean"},
            "path": {"type": "string"},
            "error": {"type": "string"},
        },
        "required": ["written"],
    },
)
def _unknown_thread_ids(home, unit_id: str, extractions: list):
    """(valid_ids, bad_ids) when a thread unit's extractions name a thread_id
    the unit does not hold; None when all match or the unit can't be read."""
    import json as _json
    try:
        d = _json.loads((_units_dir(home) / f"{unit_id}.json").read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(d, dict) or d.get("kind") != "thread":
        return None
    valid = [str(t.get("thread_id")) for t in d.get("threads") or []
             if isinstance(t, dict) and t.get("thread_id") is not None]
    if not valid:
        return None
    bad = sorted({str(e["thread_id"]) for e in extractions
                  if isinstance(e, dict) and e.get("thread_id") is not None
                  and str(e["thread_id"]) not in valid})
    return (valid, bad) if bad else None


def make_brain_enrich_push(home: str):
    async def brain_enrich_push(unit_id: str = "", extractions: list | None = None,
                                merge_answers: list | None = None,
                                **blocks) -> dict:
        """Write a unit's enrichment result to enrich_inbox/<unit_id>.json for the
        daemon to drain (it applies the result, marks chunks enriched, and deletes the
        unit). Besides `extractions` and `merge_answers`, accepts the optional answer
        blocks — the synthesis/profile/community/memory/audit families and the
        review/curator families (see enrich_blocks.PUSH_BLOCKS) — and forwards
        each. Returns {"written": bool, path|error}.

        Schema rules:
          - `extractions` must be a list when provided; passing a non-list (string,
            dict, number) is rejected with a clear error so a subagent that narrates
            its result instead of producing a proper tool call is caught at the
            boundary rather than silently consuming the unit with zero extractions.
          - `extractions` may be None/omitted ONLY for block units that carry their
            answer in a block field (merge_answers or any enrich_blocks.PUSH_BLOCKS
            key).  A push with no
            extractions AND no block answers is rejected — it indicates a derailed
            subagent that produced prose instead of a real extraction payload.
        """
        import json as _json
        from pathlib import Path
        if not unit_id:
            return {"written": False, "error": "unit_id required"}
        # Type check before the or-coercion so a dict/string/number is never silently
        # treated as an empty list.  extractions=None is handled separately below.
        if extractions is not None and not isinstance(extractions, list):
            return {"written": False, "error": "extractions must be a list"}
        # A push with extractions=None/missing is only valid for block units — when at
        # least one block-answer field carries the real payload.  Without block answers
        # a missing extractions means the subagent derailed (produced prose, timed out,
        # or skipped the tool call entirely) and must not silently drain the unit.
        has_block_answer = (merge_answers is not None and merge_answers != []) or any(
            blocks.get(k) for k in _PUSH_BLOCKS
        )
        if extractions is None and not has_block_answer:
            return {"written": False,
                    "error": "extractions is required for thread units (must be a list of "
                             "extraction objects); omit or pass [] only for block units that "
                             "provide a block-answer field (merge_answers, synthesis, etc.)"}
        # An empty extractions list with no block answers is also invalid for thread units —
        # it would silently drain the unit with zero extractions applied, the same failure
        # mode as the coercion bug.  Only block units legitimately push with no extractions.
        if extractions == [] and not has_block_answer:
            return {"written": False,
                    "error": "extractions must be a non-empty list for thread units; "
                             "pass merge_answers/synthesis for block units"}
        extractions = extractions if extractions is not None else []
        # The drain deletes a unit's file once it has applied the result, so a
        # push for a unit that is no longer queued is a second push of work
        # already done (2026-12: drainers pushed the same unit twice). Writing
        # it would re-apply the same result next cycle. Refuse it, saying the
        # work is done, so the drainer moves on instead of retrying. A re-push
        # BEFORE the drain (to fix a refused push) still overwrites, as before.
        if not (_units_dir(home) / f"{unit_id}.json").exists():
            return {"written": False, "already_applied": True,
                    "error": f"unit {unit_id} is no longer queued: its result was "
                             "already applied (or the unit_id is wrong). Do not "
                             "push it again; claim the next unit."}
        # A thread_id the unit does not contain (a drainer typo: a stray trailing
        # "-", a doubled suffix) used to be accepted here and only caught in the
        # drain, which skips it and spends one of the unit's attempts. Reject it
        # now, while the drainer can still fix it, naming the real ids. Only when
        # the unit file is still on disk: a missing one says nothing about the
        # ids, and the drain's own guard still covers that case.
        bad_ids = _unknown_thread_ids(home, unit_id, extractions)
        if bad_ids:
            valid, bad = bad_ids
            return {"written": False,
                    "error": f"extraction thread_id(s) {bad} are not in unit "
                             f"{unit_id}; its thread_ids are {valid}. Copy them "
                             "exactly and push again."}
        try:
            inbox = Path(home) / "enrich_inbox"
            inbox.mkdir(parents=True, exist_ok=True)
            payload = {"unit_id": unit_id, "extractions": extractions,
                       "merge_answers": merge_answers or []}
            for _k in _PUSH_BLOCKS:
                if blocks.get(_k):
                    payload[_k] = blocks[_k]
            target = inbox / f"{unit_id}.json"
            tmp = inbox / f".{unit_id}.json.tmp"
            tmp.write_text(_json.dumps(payload, ensure_ascii=False))
            tmp.replace(target)  # atomic; the daemon never sees a half-written file
            return {"written": True, "path": str(target)}
        except (OSError, ValueError) as exc:
            return {"written": False, "error": str(exc)}
    return brain_enrich_push


@tool(
    "brain_enrich_advance",
    description="Nudge the daemon to apply pushed unit results and produce the next units immediately (instead of waiting for its normal cycle). Use between backfill rounds, then call brain_enrich_units again.",
    input_schema={"type": "object", "properties": {}},
    # Triggers an unbounded daemon drain+prepare cycle: the widest blast radius
    # of any tool. open_world_hint stays False -- this call itself only hits
    # the loopback control API; it's the *daemon* that then reaches Google,
    # one indirection away from this tool, which is deliberately not counted
    # as this tool's own open-world reach.
    annotations=_destructive("Wake the daemon to drain"),
    output_schema={
        "type": "object",
        "properties": {"woken": {"type": "boolean"}, "error": {"type": "string"}},
    },
)
def make_brain_enrich_advance(home: str):
    async def brain_enrich_advance() -> dict:
        """Nudge the daemon to run an immediate drain + prepare cycle, so newly
        enriched units are applied and the next units are produced in seconds instead
        of after the normal interval. Use between backfill rounds, then call
        brain_enrich_units again. Returns {"woken": true} or {"error": ...} when the
        daemon isn't reachable."""
        from mcpbrain.control_client import ControlClient, DaemonUnavailable
        try:
            return ControlClient(home).sync_now()
        except DaemonUnavailable as exc:
            return {"error": f"daemon not reachable: {exc}"}
    return brain_enrich_advance


# brain_enrich_claim is declared BEFORE brain_enrich_pending because
# registration order is the order tools/list advertises, and the surface
# 0.7.113 verified live has claim ahead of pending. Do not reorder these two
# functions without expecting test_advertised_order_is_registration_order to
# say so.
@tool(
    "brain_enrich_claim",
    description="Atomically lease ONE enrichment unit and return its payload (kind + threads/items + context) in a single call — units+pull folded. For the enrich-batch drain loop: call it, extract per your system-prompt rules, brain_enrich_push, and repeat until it returns {\"empty\": true}. The first claim returns a `drainer` token: pass it back as drainer=<token> on every later claim; after 5 units that drainer gets {\"empty\": true, \"cap_reached\": true}. Concurrent drainers never get the same unit. Rules are omitted by default (they're in your prompt); pass with_rules=true only for a self-contained caller.",
    input_schema={"type": "object", "properties": {
        "with_rules": {"type": "boolean",
                       "description": "inline the full extraction rules (default false; "
                                      "enrich-batch workers carry them in their prompt)"},
        "drainer": {"type": "string",
                    "description": "the `drainer` token your first claim returned; "
                                   "omit it on your first claim only"},
    }},
    annotations=_lease("Claim one work unit"),
)
def make_brain_enrich_claim(home: str):
    async def brain_enrich_claim(with_rules: bool = False, drainer: str = "") -> dict:
        """Atomically lease ONE ready unit and return its payload (units + pull,
        folded into a single call), or {"empty": true} when none is claimable.

        For the enrich-batch drain loop: each drainer calls this repeatedly.
        with_rules defaults False — the subagent carries the rules in its cached
        system prompt; a general-purpose caller may pass True to inline them.
        Lease acquisition is atomic (see _atomic_claim), so N concurrent drainers
        never take the same unit.

        Every payload carries `drainer`: the token this caller passes back on
        its next claim. A claim with no (or an unknown) token starts a new
        drainer. Once a drainer has taken _DRAINER_CAP units the next claim
        answers {"empty": true, "cap_reached": true} without leasing, so the
        prompt's "stop on empty" ends it. One drainer is one sequential agent,
        so its ledger needs no lock.
        """
        import json as _json
        import secrets as _secrets
        import time as _time
        claims, now = _claims_dir(home), _time.time()
        token = _clean_drainer(drainer)
        taken = _drainer_count(home, token, now) if token else 0
        if token and taken >= _DRAINER_CAP:
            return {"empty": True, "cap_reached": True, "drainer": token,
                    "note": f"This drainer has taken its {_DRAINER_CAP} units. Stop now; "
                            "the coordinator starts another drainer if work remains."}
        if not token:
            token = _secrets.token_hex(4)
        try:
            files = sorted(_units_dir(home).glob("*.json"))
        except OSError:
            return {"empty": True}
        for f in files:
            uid = f.stem
            if _lease_is_live(claims / uid, now):
                continue
            try:
                d = _json.loads(f.read_text())
            except (OSError, ValueError):
                continue                              # skip garbage without leasing
            if not _atomic_claim(claims, uid, now):
                continue                              # lost the race; try the next
            _drainer_record(home, token, taken + 1, now)
            out = _unit_payload(home, d, uid, with_rules)
            out["drainer"] = token
            return out
        return {"empty": True}
    return brain_enrich_claim


@tool(
    "brain_enrich_pending",
    description="Count enrichment units still waiting (not under a live lease), WITHOUT claiming any. The coordinator calls this to decide whether to spawn another drainer wave: {\"pending\": N}. pending==0 means the queue is drained.",
    input_schema={"type": "object", "properties": {}},
    annotations=_ro("Count pending units"),
    output_schema={
        "type": "object",
        "properties": {"pending": {"type": "integer"}},
        "required": ["pending"],
    },
)
def make_brain_enrich_pending(home: str):
    async def brain_enrich_pending() -> dict:
        """Count enrichment units not under a live lease, WITHOUT claiming any.

        The coordinator calls this to decide whether to spawn another drainer
        wave — keeping done-ness a function of queue state, never reply text.
        Drainers self-serve work via brain_enrich_claim; this only observes.
        """
        import time as _time
        claims, now = _claims_dir(home), _time.time()
        try:
            files = sorted(_units_dir(home).glob("*.json"))
        except OSError:
            return {"pending": 0}
        n = sum(1 for f in files if not _lease_is_live(claims / f.stem, now))
        return {"pending": n}
    return brain_enrich_pending


@tool(
    "brain_meetings_today",
    description="Today's calendar events, each with has_pack. Use in the meeting-packs task instead of curl /api/dashboard/today.",
    input_schema={"type": "object", "properties": {}},
    # NOT _ro(): dashboard.calendar_today(home) calls
    # auth.build_google_services(...) and a live Calendar events().list(...)
    # in-process, synchronously, as part of this call. Keep open_world_hint
    # True here even though the tool is otherwise a plain, idempotent read —
    # do not "tidy" this back to _ro() / False.
    annotations=ToolAnnotations(
        title="Today's meetings", read_only_hint=True, destructive_hint=False,
        idempotent_hint=True, open_world_hint=True,
    ),
)
def make_brain_meetings_today(store, home: str):
    async def brain_meetings_today() -> list:
        """Today's calendar events, each annotated with has_pack. Same data the
        meeting-packs task used to read via curl /api/dashboard/today."""
        from mcpbrain import dashboard
        try:
            return dashboard.annotate_meeting_packs(store, dashboard.calendar_today(home))
        except Exception as exc:  # noqa: BLE001
            _log.exception("brain_meetings_today failed")
            return [{"error": str(exc)}]
    return brain_meetings_today


@tool(
    "brain_meeting_pack_get",
    description="Get the stored meeting pack for an event (incl. context_hash for change detection), or {\"found\": false}.",
    input_schema={"type": "object", "properties": {
        "event_id": {"type": "string"},
    }, "required": ["event_id"]},
    annotations=_ro("Get a meeting pack"),
)
def make_brain_meeting_pack_get(store):
    async def brain_meeting_pack_get(event_id: str) -> dict:
        """Return the stored pack for event_id (incl. context_hash), or
        {"found": false} when none exists."""
        try:
            return store.get_meeting_pack(event_id) or {"found": False}
        except Exception as exc:  # noqa: BLE001
            _log.exception("brain_meeting_pack_get failed")
            return {"found": False, "error": str(exc)}
    return brain_meeting_pack_get


@tool(
    "brain_meeting_pack_upsert",
    description="Create or update a meeting pack. Always pass context_hash so the next hourly run can skip it when unchanged.",
    input_schema={"type": "object", "properties": {
        "event_id": {"type": "string"},
        "event_title": {"type": "string"},
        "event_date": {"type": "string", "description": "YYYY-MM-DD"},
        "pack_text": {"type": "string", "description": "the markdown pack"},
        "attendees": {"type": "array", "items": {"type": "string"}},
        "context_hash": {"type": "string", "description": "fingerprint of the pack's inputs"},
    }, "required": ["event_id", "event_title", "event_date", "pack_text"]},
    annotations=_idempotent("Upsert a meeting pack"),
    output_schema={
        "type": "object",
        "properties": {"ok": {"type": "boolean"}, "error": {"type": "string"}},
        "required": ["ok"],
    },
)
def make_brain_meeting_pack_upsert(store):
    async def brain_meeting_pack_upsert(event_id: str, event_title: str,
                                        event_date: str, pack_text: str,
                                        attendees: list | None = None,
                                        context_hash: str = "",
                                        cowork_session: str = "meeting-packs") -> dict:
        """Create or update a meeting pack, storing context_hash so the next
        hourly run can skip it when unchanged. Returns {"ok": bool, error?}."""
        if not event_id:
            return {"ok": False, "error": "event_id required"}
        try:
            store.upsert_meeting_pack(
                event_id=event_id, event_title=event_title, event_date=event_date,
                pack_text=pack_text, attendees=attendees or [],
                cowork_session=cowork_session, context_hash=context_hash)
            return {"ok": True}
        except Exception as exc:  # noqa: BLE001
            _log.exception("brain_meeting_pack_upsert failed")
            return {"ok": False, "error": str(exc)}
    return brain_meeting_pack_upsert
