"""brain_enrich_push rejects a thread_id the unit does not hold.

Seen live 2026-12-14: drainers pushed a Drive thread id with a stray trailing
"-" and one with a doubled suffix. The push was accepted, the drain then found
no chunk for it, skipped it and spent one of the unit's attempts.
"""
import asyncio
import json

from mcpbrain.tools import make_brain_enrich_push

TID = "1ACE_EvI4GdiYMlJ8ZPrmPNghu5QkJ63c35Dt_xyRXX0"


def _unit(home, kind="thread"):
    d = home / "enrich_queue" / "units"
    d.mkdir(parents=True)
    body = ({"unit_id": "u-1", "kind": "thread", "threads": [{"thread_id": TID}]}
            if kind == "thread" else
            {"unit_id": "u-1", "kind": "block", "block": "synthesis", "items": []})
    (d / "u-1.json").write_text(json.dumps(body))


def _push(home, tid):
    push = make_brain_enrich_push(str(home))
    return asyncio.run(push(unit_id="u-1", extractions=[{"thread_id": tid, "summary": "x"}]))


def test_trailing_hyphen_is_rejected_with_the_real_id(tmp_path):
    _unit(tmp_path)
    out = _push(tmp_path, TID + "-")
    assert out["written"] is False
    assert TID + "-" in out["error"] and repr([TID]) in out["error"]
    assert not (tmp_path / "enrich_inbox" / "u-1.json").exists()


def test_matching_id_is_written(tmp_path):
    _unit(tmp_path)
    assert _push(tmp_path, TID)["written"] is True
    assert (tmp_path / "enrich_inbox" / "u-1.json").exists()


def test_no_unit_file_is_refused_as_already_applied(tmp_path):
    # The drain deletes a unit once applied, so a push with no unit file is a
    # second push of finished work (see test_enrich_pool).
    out = _push(tmp_path, TID + "-")
    assert out["written"] is False and out["already_applied"] is True


def test_block_units_are_not_checked(tmp_path):
    _unit(tmp_path, kind="block")
    assert _push(tmp_path, "anything")["written"] is True
