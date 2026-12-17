"""brain_search must never report a failed recall as an empty result.

Seen live 2026-12-14: while the daemon was embedding new chunks, /api/recall
took 13-24s, the client gave up at 5s, ControlClient.recall turned that into
[], and brain_search returned [] for text that was in the store. A session
cannot tell that apart from "nothing matched", so it acted on it.

These run against a real ControlServer (real HTTP, real timeouts), not a fake
client: the defect lived in the client's exception handling.
"""
import asyncio
import json
import threading

import pytest

from mcpbrain.control_api import ControlServer
from mcpbrain.control_client import ControlClient, DaemonTimeout, DaemonUnavailable
from mcpbrain.store import Store

HIT = {"doc_id": "d-kits", "text": "annual first-aid kit servicing", "score": 1.0}


class _Daemon:
    """Serves /api/recall; blocks until `released` when slow=True."""

    def __init__(self, slow=False):
        self.slow = slow
        self.released = threading.Event()

    def search(self, q, limit, expand=False, sensitive="drop"):
        if self.slow:
            self.released.wait(30)  # bounded so a failing test cannot hang
        return [HIT]


@pytest.fixture
def daemon_srv(tmp_path):
    started = []

    def _start(daemon):
        srv = ControlServer(daemon, home=str(tmp_path))
        srv.start()
        started.append((srv, daemon))
        return srv

    yield _start
    for srv, daemon in started:
        daemon.released.set()
        srv.stop()


def test_recall_waits_past_the_tray_timeout(tmp_path, daemon_srv, monkeypatch):
    """A recall slower than the old 5s default still answers (the tray's 5s
    ControlClient default is shrunk here to prove recall does not use it)."""
    daemon = _Daemon(slow=True)
    daemon_srv(daemon)
    threading.Timer(0.6, daemon.released.set).start()
    client = ControlClient(home=tmp_path, timeout=0.2)
    assert client.recall("first aid", 3) == [HIT]


def test_recall_timeout_raises_instead_of_returning_empty(tmp_path, daemon_srv,
                                                          monkeypatch):
    monkeypatch.setattr(ControlClient, "TOOL_CALL_TIMEOUT_S", 0.3)
    daemon_srv(_Daemon(slow=True))
    with pytest.raises(DaemonTimeout):
        ControlClient(home=tmp_path).recall("first aid", 3)


def test_recall_with_no_daemon_raises(tmp_path):
    with pytest.raises(DaemonUnavailable):
        ControlClient(home=tmp_path).recall("first aid", 3)


def _search_via_dispatch(tmp_path, arguments):
    from mcp import types

    from mcpbrain.mcp_server import build_server

    store = Store(tmp_path / "b.sqlite3", dim=4)
    store.init()
    server = build_server(store, store, ControlClient(home=tmp_path), str(tmp_path))
    entry = server.get_request_handler("tools/call")
    return asyncio.run(entry.handler(
        None, types.CallToolRequestParams(name="brain_search", arguments=arguments)))


def test_dispatch_returns_hits(tmp_path, daemon_srv):
    daemon_srv(_Daemon())
    res = _search_via_dispatch(tmp_path, {"query": "first aid", "limit": 3})
    assert not res.is_error
    assert json.loads(res.content[0].text) == [HIT]


def test_dispatch_reports_a_timeout_as_an_error(tmp_path, daemon_srv, monkeypatch):
    monkeypatch.setattr(ControlClient, "TOOL_CALL_TIMEOUT_S", 0.3)
    daemon_srv(_Daemon(slow=True))
    res = _search_via_dispatch(tmp_path, {"query": "first aid", "limit": 3})
    assert res.is_error
    text = res.content[0].text
    assert "did not answer in time" in text
    assert "not an empty result" in text


def test_dispatch_reports_an_absent_daemon_as_an_error(tmp_path):
    res = _search_via_dispatch(tmp_path, {"query": "first aid", "limit": 3})
    assert res.is_error
    assert "not reachable" in res.content[0].text
