"""Retrieval eval harness: recall@k + MRR.

Two eval modes:

1. **Synthetic fixture** (default / always runs): builds a small deterministic
   in-process store from FIXTURE_DOCS, runs hybrid_search, and reports recall@k
   and MRR. Fast structural floor — saturates at 1.0/1.0, gates against
   regressions in fusion/scoring logic. Not a quality signal.

2. **Gold set** (optional / skips when real store unavailable): loads
   golden_retrieval_set*.yaml — hand-curated query→chunk cases against this
   install's own corpus — runs hybrid_search against the live brain.sqlite3, and
   reports recall@k and MRR. The quality signal — measures real retrieval
   performance. Skips cleanly when the real store is empty or absent (e.g. CI).

   **The gold sets are NOT in this repo.** They are tenant data: their chunk ids
   point into one organisation's own store, so a fork cannot use another's, and
   the curated queries and notes describe that organisation's real people and
   documents — which is why they were removed from this PUBLIC repo on
   2026-09-09. They live in the private tenant repo and are copied here by
   `python bin/tenant.py use ../mcpbrain-tenant`. With none present,
   load_gold_cases() returns [] and every gold-gated test skips honestly.

Runnable as a script to sweep fusion params:

    uv run python tests/eval/run_eval.py
    uv run python tests/eval/run_eval.py --rrf-k 30 --vec-weight 1.5
    uv run python tests/eval/run_eval.py --gold          # gold set, PRODUCTION path (three-axis)
    uv run python tests/eval/run_eval.py --gold --relevance-only  # baseline (diagnostic; understates MRR)
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
EVAL = HERE / "retrieval_eval.jsonl"

# The fixture corpus. doc_ids MUST match expected_doc_ids in the jsonl.
#
# Organised into TOPICAL CLUSTERS (two near-miss docs per theme) plus lexical
# collisions ("annual" appears in both the budget and staff-leave docs), so a
# query must be ranked correctly against a confusable sibling — not merely
# matched to the one obviously-relevant doc. This is what lets recall@5/MRR drop
# below 1.0 and makes the regression floor load-bearing; a topically-disjoint
# corpus scores 1.0/1.0 under any fusion params and measures nothing.
FIXTURE_DOCS = {
    # budget cluster
    "doc-budget-annual": "Annual church budget review: next financial year's ministry income, "
                         "expenditure and savings plan approved by the board.",
    "doc-budget-camp": "Youth camp budget breakdown: cost per camper, bus hire, catering and the "
                       "deposit for the campsite.",
    # roster cluster
    "doc-roster-sunday": "Sunday service volunteer roster: welcome team, kids church, worship band "
                         "and sound desk for each week.",
    "doc-roster-camp": "Camp leaders roster: which youth leaders supervise each cabin and activity "
                       "during the retreat.",
    # facilities cluster
    "doc-facilities-aircon": "Maintenance request: the air conditioning in the main auditorium is "
                             "broken and needs a technician.",
    "doc-facilities-carpark": "Facilities project: resurfacing the south car park and repainting "
                              "the line markings.",
    # camp cluster
    "doc-camp-logistics": "Youth summer camp logistics: transport timetable, cabin allocation and "
                          "the meal roster for the teenagers' retreat.",
    "doc-camp-program": "Camp program and session themes: morning devotions, afternoon activities "
                        "and evening worship for the youth retreat.",
    # staff cluster ('annual leave' collides lexically with the annual budget doc)
    "doc-staff-agenda": "Staff meeting agenda: this week's leadership team discussion items and "
                        "decisions.",
    "doc-staff-leave": "Staff leave policy: how to request annual leave, sick days and time in lieu.",
    # safeguarding cluster
    "doc-safeguard-policy": "Child safeguarding policy: background checks and working-with-children "
                            "clearances for kids ministry volunteers.",
    "doc-safeguard-incident": "Safeguarding incident report form: how to record and escalate a "
                              "child safety concern.",
    # distractors
    "doc-distract-cafe": "Cafe coffee order and the weekly grocery shopping list for the kitchen.",
    "doc-distract-newsletter": "Monthly newsletter draft: announcements, upcoming events and a "
                               "thank-you to volunteers.",
}


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def build_fixture_store(tmp_dir: Path):
    """Return (store, embedder) seeded with FIXTURE_DOCS and fully indexed."""
    from mcpbrain.embed import get_embedder
    from mcpbrain.index import index_pending
    from mcpbrain.store import Store

    emb = get_embedder("bge-small")
    store = Store(tmp_dir / "eval.sqlite3", dim=emb.dim)
    store.init()
    for doc_id, text in FIXTURE_DOCS.items():
        store.upsert_chunk(doc_id, text, _hash(text), {})
    index_pending(store, emb)
    return store, emb


def load_cases() -> list[dict]:
    return [json.loads(line) for line in EVAL.read_text().splitlines() if line.strip()]


def run_eval(store, embedder, *, k: int = 5, rrf_k: int = 60,
             vec_weight: float = 1.0, kw_weight: float = 1.0) -> dict:
    """Return {"recall_at_k": float, "mrr": float, "k": k} over the eval set."""
    from mcpbrain.retrieval import hybrid_search

    cases = load_cases()
    recalls: list[float] = []
    rrs: list[float] = []
    for case in cases:
        expected = set(case["expected_doc_ids"])
        results = hybrid_search(store, embedder, case["query"], limit=k,
                                rrf_k=rrf_k, vec_weight=vec_weight, kw_weight=kw_weight)
        retrieved = [r["doc_id"] for r in results]
        hits = set(retrieved[:k]) & expected
        recalls.append(len(hits) / len(expected) if expected else 0.0)
        rr = 0.0
        for i, doc_id in enumerate(retrieved):
            if doc_id in expected:
                rr = 1.0 / (i + 1)
                break
        rrs.append(rr)
    n = len(cases) or 1
    return {"recall_at_k": sum(recalls) / n, "mrr": sum(rrs) / n, "k": k}


def load_gold_cases() -> list[dict]:
    """Load hand-curated gold cases for this store's corpus.

    Prefers the mcpbrain-native curated set (golden_retrieval_set_mcpbrain_candidate.yaml)
    over the ops-brain remap (golden_retrieval_set.yaml). The native set has 20/20
    coverable cases and verified IDs against the live store; the ops-brain remap has
    10/30 coverable cases and is not re-seedable from this corpus.

    Returns [] when neither file exists or yaml is not installed.
    """
    native = HERE / "golden_retrieval_set_mcpbrain_candidate.yaml"
    fallback = HERE / "golden_retrieval_set.yaml"
    path = native if native.exists() else fallback
    if not path.exists():
        return []
    try:
        import yaml  # pyyaml — dev dependency
        return yaml.safe_load(path.read_text()) or []
    except Exception:
        return []


def try_open_real_store():
    """Try to open the live brain store in read-only mode.

    Returns (store, embedder) if the store exists and has data, else None.
    This is the gate for gold-set eval: skips gracefully in CI.
    """
    try:
        from mcpbrain import config
        from mcpbrain.embed import get_embedder
        from mcpbrain.store import Store, store_dim_from_path

        path = config.store_path()
        if not path.exists():
            return None
        dim = store_dim_from_path(path)
        if not dim:
            return None
        store = Store(path, dim=dim, read_only=True)
        if store.chunk_count() == 0:
            return None
        emb = get_embedder("bge-small")
        return store, emb
    except Exception:
        return None


def gold_eval(store, embedder, *, k: int = 10, search_kwargs: dict | None = None,
              search_fn=None) -> dict:
    """Run recall@k and MRR over the hand-curated gold set — coverage-aware.

    search_kwargs (optional): extra kwargs forwarded to hybrid_search — used to
    measure the B3/B5 three-axis ranker (recency_weight/importance_weight/
    decay_weight) against the relevance-only baseline (all weights 0).
    search_fn (optional): a callable(store, embedder, query, k) -> [hits] used
    instead of hybrid_search — used to measure the Q6 router/rerank pipeline.

    The gold set is shared with ops-brain and references its full corpus. mcpbrain
    may hold only a subset (e.g. mid-backfill), so a case is only *coverable* when
    at least one of its expected_chunk_ids actually exists in this store. We score
    recall/MRR over COVERED cases only — a missing chunk is a corpus-coverage gap,
    NOT a retrieval failure, and must not be averaged in as a 0 (that masks real
    quality and lets a near-zero floor pass trivially).

    Returns {recall_at_k, mrr, k, covered, total, missing} where:
      covered = cases with >=1 expected id present in the store (the scored set)
      total   = cases with any expected_chunk_ids
      missing = total - covered (coverage gap; grows the eval as backfill fills in)
    """
    import re
    from mcpbrain.retrieval import hybrid_search

    def _doc_key(chunk_id: str) -> str:
        # Group a chunk back to its document by stripping the trailing -<n> chunk
        # index (gdrive-<fileid>-3 → gdrive-<fileid>; gmail-<id>-body-0 →
        # gmail-<id>-body). Recall is measured DOCUMENT-level: retrieving any chunk
        # of the expected document is a hit. Chunk-level is too brittle here — the
        # gold ground truth is ops-brain's specific chunk, but mcpbrain re-chunks
        # independently, so "right doc, different chunk index" is a correct retrieval.
        return re.sub(r"-\d+$", "", chunk_id)

    cases = load_gold_cases()
    total = covered = 0
    recalls: list[float] = []
    rrs: list[float] = []
    for case in cases:
        expected = set(case.get("expected_chunk_ids") or [])
        if not expected:
            continue
        total += 1
        present = {d for d in expected if store.get_chunk(d) is not None}
        if not present:
            continue  # not coverable against this corpus yet — skip, don't score 0
        covered += 1
        want_docs = {_doc_key(d) for d in present}
        if search_fn is not None:
            results = search_fn(store, embedder, case.get("query", ""), k)
        else:
            results = hybrid_search(store, embedder, case.get("query", ""), limit=k,
                                    **(search_kwargs or {}))
        retrieved_docs = [_doc_key(r["doc_id"]) for r in results]
        # Document-level recall: did we surface the expected document at all?
        recalls.append(1.0 if (set(retrieved_docs[:k]) & want_docs) else 0.0)
        rr = 0.0
        for i, dk in enumerate(retrieved_docs):
            if dk in want_docs:
                rr = 1.0 / (i + 1)
                break
        rrs.append(rr)

    n = covered or 1
    return {
        "recall_at_k": sum(recalls) / n,
        "mrr": sum(rrs) / n,
        "k": k,
        "covered": covered,
        "total": total,
        "missing": total - covered,
    }


def production_search_kwargs(home=None) -> dict:
    """Search kwargs that match the PRODUCTION retrieval path (daemon.search).

    daemon.search applies the three-axis ranker weights from
    config.importance_weights and never excludes cold chunks
    (cold chunks are never excluded from recall). gold_eval called with NO search_kwargs
    measures the relevance-only RRF baseline (all weights 0) — which is NOT what
    any user experiences and materially understates MRR (~0.28 baseline vs ~0.56
    production on the live store). --gold and the migration gate must pass these
    so they measure real production quality, not the misleading baseline.

    Honours importance_recall exactly as daemon.search does: when it is off,
    the three axes are not applied, so all weights are 0.
    """
    from mcpbrain import config
    if home is None:
        home = str(config.app_dir())
    if config.importance_recall_enabled(home):
        weights = config.importance_weights(home)
    else:
        weights = {"recency_weight": 0.0, "importance_weight": 0.0,
                   "decay_weight": 0.0, "recency_alpha": 0.01}
    return {"exclude_cold": False,
            "collapse_documents": config.retrieval_collapse_documents_enabled(home),
            **weights}


def main() -> None:
    import tempfile

    ap = argparse.ArgumentParser()
    ap.add_argument("--k", type=int, default=5)
    ap.add_argument("--rrf-k", type=int, default=60)
    ap.add_argument("--vec-weight", type=float, default=1.0)
    ap.add_argument("--kw-weight", type=float, default=1.0)
    ap.add_argument("--gold", action="store_true",
                    help="Run gold set eval against the real brain store (requires populated store)")
    ap.add_argument("--relevance-only", action="store_true",
                    help="Gold eval: measure the relevance-only RRF baseline instead of the "
                         "production three-axis path. Diagnostic only — this understates MRR "
                         "and is NOT what users experience; the default --gold path is production.")
    ap.add_argument("--vec-matrix", action="store_true",
                    help="Gold eval: answer vector KNN from the daemon's in-memory matrix "
                         "(Store.enable_vec_matrix) instead of the vec0 scan. Results must be "
                         "identical; needs a store whose init() created the vec change log.")
    args = ap.parse_args()

    if args.gold:
        result = try_open_real_store()
        if result is None:
            print("Gold set eval: real store unavailable or empty — skipped")
            return
        store, emb = result
        if args.vec_matrix:
            store.enable_vec_matrix()
            store._vmatrix.build_now()
        if args.relevance_only:
            m = gold_eval(store, emb, k=args.k)
            label = "relevance-only baseline — NOT production"
        else:
            m = gold_eval(store, emb, k=args.k, search_kwargs=production_search_kwargs())
            label = "production path"
        if m["total"] == 0:
            print("Gold set eval: no cases loaded (gold set yaml missing?)")
        elif m["covered"] == 0:
            print(f"Gold set eval: 0/{m['total']} cases coverable against this corpus "
                  f"(expected chunks not yet indexed — re-run after backfill).")
        else:
            print(f"Gold set ({label}): recall@{m['k']}={m['recall_at_k']:.3f}  MRR={m['mrr']:.3f}  "
                  f"(covered {m['covered']}/{m['total']} cases; {m['missing']} not yet in corpus)")
            if args.vec_matrix:
                print(f"  vec matrix: {store._vmatrix.stats}")
        return

    with tempfile.TemporaryDirectory() as td:
        store, emb = build_fixture_store(Path(td))
        m = run_eval(store, emb, k=args.k, rrf_k=args.rrf_k,
                     vec_weight=args.vec_weight, kw_weight=args.kw_weight)
        print(f"recall@{m['k']}={m['recall_at_k']:.3f}  MRR={m['mrr']:.3f}  "
              f"(rrf_k={args.rrf_k}, vec_weight={args.vec_weight}, kw_weight={args.kw_weight})")


if __name__ == "__main__":
    main()
