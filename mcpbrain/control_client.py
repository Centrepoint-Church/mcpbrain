"""A thin client for the daemon's loopback control API.

The menu-bar tray (and any other local UI) is a separate process from the
launchd/systemd-managed daemon, so it cannot hold a Daemon object. It talks to
the daemon over the token-guarded loopback control API instead. This client
reads the ``control_port`` / ``control_token`` files the daemon writes into
MCPBRAIN_HOME and calls the API with stdlib urllib only.

Every call degrades gracefully: if the daemon is not running (no port file, or
the connection is refused) the methods raise ``DaemonUnavailable`` rather than a
raw socket error, so callers can show "daemon not running" instead of crashing.
A call that reaches the daemon and then times out waiting for it raises the
``DaemonTimeout`` subclass, so a caller that wants to say something more accurate
than "not running" can, while one that only cares "did I get an answer?" needs no
change.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from pathlib import Path

from mcpbrain.config import app_dir


class DaemonUnavailable(Exception):
    """The control API could not be reached (daemon not running / no port)."""


class DaemonTimeout(DaemonUnavailable):
    """The daemon WAS reached, but it did not answer within the call's timeout.

    A DaemonUnavailable SUBCLASS on purpose, in both directions:

    * it must stay one, because every existing caller (the tray's status/pause,
      `is_running`, `recall`, `wizard_url`) acts on exactly one bit -- "did I get
      an answer?" -- and a no-answer-in-time is a no-answer. Making this a
      sibling class would silently turn those `except DaemonUnavailable` blocks
      into uncaught raises in a menu-bar app.
    * it must be distinguishable, because the ADVICE differs. "The daemon is not
      running, run `mcpbrain doctor`" is actively wrong here: the daemon is up,
      answering other requests (the control API is threaded), and this one call
      is slow or wedged inside its handler. Two routed tools can genuinely block
      past TOOL_CALL_TIMEOUT_S: `brain_gardener_apply` shells out to git with no
      subprocess timeout, and `brain_meetings_today` makes a live Calendar call.
      Note what git actually hangs ON -- records_write._git runs only `add` and
      `commit` (no network, no push), so a stale `.git/index.lock` makes git FAIL
      FAST with CalledProcessError, which brain_gardener_apply already converts
      into `{"applied": false, "error": "git busy (retry next run)"}`. The genuine
      (low-probability) hangs are an interactive gpg-signing pinentry prompt and a
      slow/blocking repo hook. Either way this is a real operational state, not a
      theoretical one, and pointing the user at a daemon restart would send them
      chasing the wrong thing.
    """


class ToolExecutionError(Exception):
    """The daemon WAS reached and it refused or failed a tool call.

    Deliberately not a DaemonUnavailable: "the daemon is not running" is an
    environment condition a caller can explain to a user, while this is the
    remote analogue of a local handler raising. Collapsing the two would report
    a genuine daemon-side fault as an absent daemon and lose the real cause --
    the message here is the endpoint's own error text, and the daemon has
    already logged the full traceback on its side.
    """


# Statuses the control API emits BEFORE (or INSTEAD OF) reaching a tool handler.
# Every one of them means "this request never ran as a tool call", so they belong
# to DaemonUnavailable's meaning ("could not talk to the daemon") and not to
# ToolExecutionError's ("the handler ran and failed"):
#   401 -- the auth gate rejected the bearer token. Seen for real when a daemon
#          restart rewrites control_port/control_token non-atomically and a call
#          lands mid-window with the new port and the stale token.
#   403 -- the non-loopback guard.
#   404 -- no such route: version skew, e.g. an MCP server on a newer wheel
#          calling a still-old daemon that has no /api/tool yet.
#   413 -- the request body exceeded the control API's 1 MiB cap, so it was
#          refused unread.
# Note 400 is deliberately NOT here: /api/tool answers 400 for a Daemon.call_tool
# ValueError (unknown tool / arguments the two halves disagree about), which is a
# real, named, actionable refusal of the call -- a ToolExecutionError, so it is
# reported as itself instead of being disguised as an absent daemon.
_TRANSPORT_STATUSES = frozenset({401, 403, 404, 413})


class ControlClient:
    # Tool calls get their own, far longer timeout than the 5s the tray's
    # status/pause/resume calls use. Measured on the live store, brain_graph is
    # 6.3s median / 8.3s p95 and brain_draft_context can invoke a ~30s critique
    # subprocess, so the tray default would report the fleet's slowest tools as
    # an absent daemon on every call. This is a ceiling for a wedged daemon, not
    # a target.
    TOOL_CALL_TIMEOUT_S = 120.0

    def __init__(self, home=None, timeout: float = 5.0):
        self._home = app_dir() if home is None else Path(home)
        self._timeout = timeout

    # -- connection details (re-read each call: port/token change per daemon run)
    def _endpoint(self):
        port_file = self._home / "control_port"
        token_file = self._home / "control_token"
        try:
            port = int(port_file.read_text().strip())
            token = token_file.read_text().strip()
        except (OSError, ValueError) as exc:
            raise DaemonUnavailable("control port/token not found") from exc
        return f"http://127.0.0.1:{port}", token

    def _request(self, path: str, method: str = "GET", body: dict | None = None,
                 *, timeout: float | None = None, error_body: bool = False):
        """Call the control API. Raises DaemonUnavailable for anything that means
        "could not talk to the daemon".

        `error_body=True` opts INTO reading a 4xx/5xx response's JSON body and
        returning it, instead of collapsing it into DaemonUnavailable -- except
        for the _TRANSPORT_STATUSES, which stay DaemonUnavailable because they are
        raised before any handler runs. Only call_tool wants the body at all (see
        ToolExecutionError); every other method keeps the original behaviour
        untouched, because the tray's callers act on "reachable or not" and
        nothing else.
        """
        base, token = self._endpoint()
        effective_timeout = self._timeout if timeout is None else timeout
        req = urllib.request.Request(base + path, method=method)
        req.add_header("Authorization", f"Bearer {token}")
        if method == "POST":
            req.add_header("Content-Type", "application/json")
            req.data = json.dumps(body or {}).encode()
        try:
            with urllib.request.urlopen(req, timeout=effective_timeout) as resp:
                raw = resp.read()
        # HTTPError FIRST: it subclasses both URLError and OSError, so the
        # broader handler below would otherwise swallow it and its body.
        except urllib.error.HTTPError as exc:
            # Transport/auth/routing failures stay DaemonUnavailable even when the
            # caller asked for the error body: they did not come from a handler,
            # so presenting them as a tool failure would both misattribute the
            # fault and (for call_tool) turn a recoverable "daemon unreachable"
            # isError result into an uncaught raise. Checked BEFORE reading the
            # body because most of them have none -- the auth gate sends bare
            # headers, and `exc.read() or b"{}"` would parse that empty body into
            # a clean `{}` that looks exactly like a handler error with no text.
            if not error_body or exc.code in _TRANSPORT_STATUSES:
                raise DaemonUnavailable(str(exc)) from exc
            try:
                parsed = json.loads(exc.read() or b"{}")
            except (ValueError, OSError) as read_exc:
                # No readable JSON body (a truncated response, an HTML error page
                # from something that is not our daemon): the caller has nothing
                # to act on, so this is indistinguishable from not reaching the
                # daemon at all.
                raise DaemonUnavailable(str(exc)) from read_exc
            if not isinstance(parsed, dict):
                # Valid JSON, but not the {"result"/"error": ...} envelope every
                # endpoint speaks. Same conclusion: whatever answered is not the
                # control API mid-tool-call.
                raise DaemonUnavailable(f"{exc}: unexpected response body")
            return parsed
        except (urllib.error.URLError, OSError) as exc:
            # A timeout is NOT "could not reach the daemon", and it lands here by
            # accident of the type hierarchy: socket.timeout IS TimeoutError IS
            # OSError since 3.10, so the line below would report a daemon that is
            # up and merely slow (or wedged inside one handler) as an absent one.
            # See DaemonTimeout for why that misdiagnosis matters.
            #
            # Two shapes, because urllib only wraps SOME of them: a timeout
            # waiting for the response or reading the body propagates bare, while
            # one raised while urllib is still sending gets wrapped
            # (`URLError(reason=TimeoutError(...))`) by AbstractHTTPHandler.
            # Both are classified the same way, deliberately: this client only
            # ever calls 127.0.0.1, where a dead daemon refuses the connection
            # instantly (ECONNREFUSED) rather than timing out -- so a timeout at
            # any phase means something IS listening and just isn't answering.
            if isinstance(exc, TimeoutError) or isinstance(
                    getattr(exc, "reason", None), TimeoutError):
                raise DaemonTimeout(
                    f"no response from {path} within {effective_timeout:g}s") from exc
            raise DaemonUnavailable(str(exc)) from exc
        return json.loads(raw) if raw else {}

    def is_running(self) -> bool:
        try:
            self.status()
            return True
        except DaemonUnavailable:
            return False

    def status(self) -> dict:
        return self._request("/api/status")

    def recall(self, query: str, limit: int = 10, *,
               include_sensitive: bool = False) -> list[dict]:
        """Semantic search via the daemon (embeds server-side).

        Raises DaemonUnavailable / DaemonTimeout instead of returning []: an
        empty list means "nothing matched", and a daemon that never answered is
        not that. Returning [] for both made every brain_search during an
        indexing pass report "no results" for text that was in the store.

        Uses TOOL_CALL_TIMEOUT_S, not the tray's 5s: measured 2026-12-14 on the
        live store, recall took 13-24s while the daemon was embedding new
        chunks (0.7s idle), so 5s timed out every search under load.
        """
        # brain_search never drops a sensitive hit silently: by default it is
        # a text-less pointer ("stub"); include_sensitive returns it whole.
        r = self._request("/api/recall", method="POST",
                          body={"query": query, "limit": limit,
                                "sensitive": "include" if include_sensitive else "stub"},
                          timeout=self.TOOL_CALL_TIMEOUT_S)
        return r.get("results", [])

    def call_tool(self, name: str, arguments: dict, confirmation: dict | None = None):
        """Execute a Store-touching MCP tool IN the daemon and return its result.

        The thin-adapter path: the MCP server holds the protocol, the daemon
        holds the Store. Three failure modes, kept apart on purpose --
        DaemonUnavailable (not running, unreachable, or rejected before a handler
        ran: auth, routing, body cap -- which the MCP server turns into a readable
        isError result), DaemonTimeout (reached, then no answer within
        TOOL_CALL_TIMEOUT_S: a running daemon with one slow or stuck handler, so
        it needs different advice than an absent one) and ToolExecutionError (a
        handler ran and failed, or the executor refused a tool/arguments it does
        not recognise).

        `confirmation` carries a user confirmation the MCP server obtained
        (brain_graph_correct only). It travels beside the arguments, never
        inside them, so the model cannot supply one. Sent only when set, so a
        test double with a two-argument `call_tool` keeps working.

        Returns the handler's return value verbatim, including None: `"result"`
        is present in every success body, so absence -- not falsiness -- is what
        marks an error.
        """
        body = {"name": name, "arguments": arguments}
        if confirmation is not None:
            body["confirmation"] = confirmation
        r = self._request("/api/tool", method="POST", body=body,
                          timeout=self.TOOL_CALL_TIMEOUT_S, error_body=True)
        if "result" not in r:
            raise ToolExecutionError(r.get("error") or f"tool call failed: {name}")
        return r["result"]

    def pause(self) -> dict:
        return self._request("/api/pause", method="POST")

    def resume(self) -> dict:
        return self._request("/api/resume", method="POST")

    def reconnect_google(self) -> dict:
        """POST /api/auth/start (re-run the OAuth consent flow)."""
        return self._request("/api/auth/start", method="POST")

    def sync_now(self) -> dict:
        """Wake the daemon for an immediate sync->drain->prepare cycle."""
        return self._request("/api/sync-now", method="POST")

    def request_backup(self) -> dict:
        """POST /api/backup/run (back up on the daemon's next loop iteration)."""
        return self._request("/api/backup/run", method="POST", error_body=True)

    def bootstrap_baseline(self) -> dict:
        """POST /api/bootstrap-baseline — import the org snapshot + shared-drive
        ingest caches (re-runnable; idempotent daemon-side)."""
        return self._request("/api/bootstrap-baseline", method="POST")

    def entity_resources(self) -> list[dict]:
        """The top-N person/org/project entities (mcpbrain://entity/<id> resources/list)."""
        return self._request("/api/resources/entities").get("entities", [])

    def entity_resource(self, entity_id: str) -> dict | None:
        """One entity rendered as markdown ({"id", "markdown"}), or None if unknown/suppressed."""
        from urllib.parse import quote
        try:
            return self._request(f"/api/resources/entity/{quote(entity_id, safe='')}")
        except DaemonUnavailable as exc:
            if "404" in str(exc):
                return None
            raise

    def search_entities(self, q: str) -> list[dict]:
        """Wraps the existing dashboard entity search (/api/graph/search)."""
        from urllib.parse import quote
        return self._request(f"/api/graph/search?q={quote(q)}")

    def reply_needed(self, q: str) -> list[str]:
        """Message ids matching q that are still awaiting a reply (draft-reply completion)."""
        from urllib.parse import quote
        return self._request(f"/api/resources/reply-needed?q={quote(q)}").get("ids", [])

    def model_status(self) -> dict:
        return self._request("/api/model/status")

    def ensure_model(self) -> dict:
        return self._request("/api/model/ensure", method="POST")

    def wizard_url(self) -> str:
        """The local setup-page URL, or '' if the daemon is not running."""
        try:
            base, _ = self._endpoint()
        except DaemonUnavailable:
            return ""
        return base + "/"

    def dashboard_url(self) -> str:
        """The local dashboard URL, or '' if the daemon is not running."""
        try:
            base, _ = self._endpoint()
        except DaemonUnavailable:
            return ""
        return base + "/dashboard"
