import asyncio
import json
import os
import time

from mcpbrain import mcp_server, tools


def _write_unit(home, uid, kind="thread", threads=None):
    d = home / "enrich_queue" / "units"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{uid}.json").write_text(json.dumps(
        {"kind": kind, "threads": threads or [{"thread_id": "t1", "body": "hi"}]}))


def _pending(home):
    return asyncio.run(mcp_server.make_brain_enrich_pending(str(home))())


def test_pending_counts_unleased_units_without_claiming(tmp_path):
    _write_unit(tmp_path, "u-a")
    _write_unit(tmp_path, "u-b")
    assert _pending(tmp_path) == {"pending": 2}
    # pending must NOT claim: a subsequent claim can still take both.
    claim = mcp_server.make_brain_enrich_claim(str(tmp_path))
    got = {asyncio.run(claim())["unit_id"], asyncio.run(claim())["unit_id"]}
    assert got == {"u-a", "u-b"}


def test_pending_excludes_live_leases(tmp_path):
    _write_unit(tmp_path, "u-a")
    _write_unit(tmp_path, "u-b")
    claims = tmp_path / "enrich_queue" / "claims"
    claims.mkdir(parents=True, exist_ok=True)
    (claims / "u-a").touch()  # live lease
    assert _pending(tmp_path) == {"pending": 1}


def test_claim_returns_one_unit_and_leases_it(tmp_path):
    _write_unit(tmp_path, "u-a")
    claim = mcp_server.make_brain_enrich_claim(str(tmp_path))
    out = asyncio.run(claim())
    assert out["unit_id"] == "u-a"
    assert out["kind"] == "thread" and out["threads"]
    assert "rules" not in out                       # with_rules defaults False
    assert (tmp_path / "enrich_queue" / "claims" / "u-a").exists()  # leased


def test_claim_never_hands_out_the_same_unit_twice(tmp_path):
    _write_unit(tmp_path, "u-a")
    _write_unit(tmp_path, "u-b")
    claim = mcp_server.make_brain_enrich_claim(str(tmp_path))
    first = asyncio.run(claim())["unit_id"]
    second = asyncio.run(claim())["unit_id"]
    assert {first, second} == {"u-a", "u-b"}         # distinct
    assert asyncio.run(claim()) == {"empty": True}   # drained


def test_claim_with_rules_inlines_rules(tmp_path):
    _write_unit(tmp_path, "u-a")  # kind="thread" by default
    claim = mcp_server.make_brain_enrich_claim(str(tmp_path))
    out = asyncio.run(claim(with_rules=True))
    # Only the thread-relevant rule sections, not the full block-protocol text.
    assert out.get("rules") and out["rules"] == tools._enrich_rules_for("thread")


def test_claim_reclaims_a_stale_lease(tmp_path):
    _write_unit(tmp_path, "u-a")
    claims = tmp_path / "enrich_queue" / "claims"
    claims.mkdir(parents=True, exist_ok=True)
    stale = claims / "u-a"
    stale.touch()
    old = time.time() - tools._LEASE_TTL_S - 10
    os.utime(stale, (old, old))                      # lease older than TTL
    out = asyncio.run(mcp_server.make_brain_enrich_claim(str(tmp_path))())
    assert out["unit_id"] == "u-a"                   # stale lease reclaimed


def test_claim_returns_a_drainer_token_and_caps_it(tmp_path):
    for i in range(tools._DRAINER_CAP + 2):
        _write_unit(tmp_path, f"u-{i}")
    claim = mcp_server.make_brain_enrich_claim(str(tmp_path))
    first = asyncio.run(claim())
    token = first["drainer"]
    assert token
    for _ in range(tools._DRAINER_CAP - 1):
        out = asyncio.run(claim(drainer=token))
        assert out["unit_id"] and out["drainer"] == token
    capped = asyncio.run(claim(drainer=token))
    assert capped["empty"] is True and capped["cap_reached"] is True
    # the cap leased nothing: the two remaining units are still claimable
    assert _pending(tmp_path) == {"pending": 2}
    # a new drainer (no token) is not capped by the first one's ledger
    other = asyncio.run(claim())
    assert other["unit_id"] and other["drainer"] != token


def test_drainer_ledger_expires_with_the_lease(tmp_path):
    for i in range(tools._DRAINER_CAP + 1):
        _write_unit(tmp_path, f"u-{i}")
    claim = mcp_server.make_brain_enrich_claim(str(tmp_path))
    token = asyncio.run(claim())["drainer"]
    ledger = tmp_path / "enrich_queue" / "drainers" / token
    ledger.write_text(str(tools._DRAINER_CAP))
    old = time.time() - tools._LEASE_TTL_S - 10
    os.utime(ledger, (old, old))
    assert asyncio.run(claim(drainer=token))["unit_id"]


def test_claim_ignores_an_unsafe_drainer_token(tmp_path):
    _write_unit(tmp_path, "u-a")
    out = asyncio.run(mcp_server.make_brain_enrich_claim(str(tmp_path))(
        drainer="../../etc"))
    assert out["unit_id"] == "u-a" and out["drainer"] != "../../etc"
    assert not (tmp_path / "etc").exists()


def test_push_refuses_a_unit_that_is_no_longer_queued(tmp_path):
    push = mcp_server.make_brain_enrich_push(str(tmp_path))
    out = asyncio.run(push(unit_id="u-gone",
                           extractions=[{"thread_id": "t1", "entities": []}]))
    assert out["written"] is False and out["already_applied"] is True
    assert not (tmp_path / "enrich_inbox" / "u-gone.json").exists()


def test_push_before_drain_may_overwrite(tmp_path):
    _write_unit(tmp_path, "u-a")
    push = mcp_server.make_brain_enrich_push(str(tmp_path))
    ex = [{"thread_id": "t1", "entities": []}]
    assert asyncio.run(push(unit_id="u-a", extractions=ex))["written"] is True
    assert asyncio.run(push(unit_id="u-a", extractions=ex))["written"] is True
