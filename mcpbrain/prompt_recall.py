"""UserPromptSubmit hook: inject brain recall as optional context per prompt.

Runs once per user prompt. Reads the prompt from the hook JSON on stdin, asks
the warm daemon for a few semantically-relevant snippets over the loopback
control API, and emits them as `additionalContext`. Default ON (config flag
`prompt_recall`), but fail-open in every direction: a missing flag, a slow or
down daemon, a trivial prompt, or no good hits all resolve to empty output and
exit 0. The warm case (~0.2-0.4s) is never noticeable; a cold call (first hit
after the daemon's been idle — see _TIMEOUT_S/_CORE_TIMEOUT_S) can add up to a
few seconds before giving up rather than silently dropping real context.

The embedder is far too slow to load per prompt, so this never opens its own
store/embedder; it always goes through the daemon, which holds both.

Relevance note: hybrid_search's score is intra-query (the top hit is ~1.0), so
the relative floor here trims the weak tail but cannot by itself suppress an
off-topic prompt — there is always a "top" hit. The optional-framing header is
the safeguard for that case (and the planned follow-up is an absolute
vector-distance gate). See the design + plan docs in docs/superpowers/specs/.
"""
from __future__ import annotations

import json
import re
import sys
import time
import urllib.request
from pathlib import Path

from mcpbrain import config

_LIMIT = 4              # max hits requested from the daemon
_KEEP = 3              # max hits actually injected
_SNIPPET = 200         # max chars per injected snippet
_MAX_TOTAL = 1200      # hard cap on total injected chars
_LABEL_MAX = 100       # max chars of the "(kind · date · title)" label per hit
_EXPANDED_MAX_TOTAL = 4000   # daemon-side expand_hits char_budget default (see config.expand_params)
_TIMEOUT_S = 3.0       # fail-open latency budget for the loopback call. Was 1.2s,
                       # but a cold daemon call (first hit after ~45s+ idle — the
                       # normal gap between a user reading a reply and typing the
                       # next prompt) measured 1.5-2.6s live, i.e. it was silently
                       # timing out on a realistic share of prompts. Raised with
                       # buffer above the observed worst case; costs nothing on the
                       # warm case (~0.2-0.4s), only extends how long a genuinely
                       # dead daemon gets before the hook gives up.
_CORE_TIMEOUT_S = 2.0  # fail-open budget for /api/core. Was 0.5s; a cold call
                       # measured 1.3s live — same idle-daemon cause as _TIMEOUT_S.
_MIN_PROMPT = 12       # skip trivially short prompts
_REL_FLOOR = 0.55      # keep hits scoring >= this fraction of the top hit
_SEEN_TTL_S = 86400    # prune per-session seen-files older than a day

# Quote-back accept signal (S2/S4/S5): a recall counts as 'used' when the
# distinctive words of an injected snippet later reappear in the assistant's
# response — i.e. the recalled content actually flowed into the answer. This is
# a deterministic behavioural check on the transcript, not the model grading
# itself, and it only ever evaluates snippets we actually injected.
_QB_MIN_TOKENS = 5         # snippet needs this many distinctive tokens to score
_QB_THRESHOLD = 0.6        # fraction of snippet tokens that must reappear
_QB_ASSISTANT_TURNS = 2    # most-recent assistant turns to scan
_QB_MAX_CHARS = 8000       # cap on assistant text scanned per fire
_WORD_RE = re.compile(r"[a-z0-9]{4,}")

_HEADER = "## From your brain (possibly relevant — ignore if off-topic)"
_CORE_HEADER = "## Core context (always)"


def _worth_recalling(prompt: str) -> bool:
    """True for substantive prompts worth a recall. Slash commands and very
    short prompts (acks like 'yes', 'go on') never benefit and only add noise."""
    p = (prompt or "").strip()
    if len(p) < _MIN_PROMPT:
        return False
    if p.startswith("/"):
        return False
    return True


def _recall(home: str, query: str) -> list[dict]:
    """POST the prompt to the daemon's /api/recall; return hits or [] on any
    failure (daemon down, timeout, parse). Mirrors session_hooks._open_actions."""
    try:
        port = (Path(home) / "control_port").read_text().strip()
        token = (Path(home) / "control_token").read_text().strip()
    except OSError:
        return []
    expand = config.retrieval_expand_enabled(home)
    payload = json.dumps({"query": query, "limit": _LIMIT, "expand": expand}).encode()
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/recall",
        data=payload, method="POST",
        headers={"Authorization": f"Bearer {token}",
                 "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT_S) as r:  # noqa: S310 loopback only
            data = json.loads(r.read() or b"{}")
    except Exception:  # noqa: BLE001 — recall failure must be invisible to the prompt
        return []
    return (data or {}).get("results") or []


def _seen_path(home: str, session_id: str) -> Path:
    safe = "".join(c for c in (session_id or "x") if c.isalnum() or c in "-_")[:64] or "x"
    return Path(home) / "recall_seen" / f"{safe}.json"


def _load_seen(home: str, session_id: str, *, now: float) -> tuple[dict, Path]:
    """Return (session recall state, this session's seen-file).

    State = {"injected": {doc_id: snippet_text}, "used": [doc_ids credited]}.
    `injected` records what was actually shown (so quote-back only ever scores
    real injections) and doubles as the dedup set; `used` is the idempotency
    guard so a quoted doc is credited once. Legacy files (a bare list of ids)
    are upgraded in place. Prunes sibling seen-files older than _SEEN_TTL_S so
    the directory is self-cleaning and needs no SessionEnd coupling.
    """
    d = Path(home) / "recall_seen"
    path = _seen_path(home, session_id)
    state: dict = {"injected": {}, "used": []}
    try:
        files = list(d.glob("*.json"))
    except OSError:
        return state, path
    for f in files:
        try:
            stale = now - f.stat().st_mtime > _SEEN_TTL_S
        except OSError:
            continue
        if stale:
            try:
                f.unlink()
            except OSError:
                pass
            continue
        if f == path:
            try:
                raw = json.loads(f.read_text())
            except (OSError, ValueError):
                raw = None
            if isinstance(raw, dict):
                inj = raw.get("injected") or {}
                state["injected"] = inj if isinstance(inj, dict) else {}
                used = raw.get("used") or []
                state["used"] = list(used) if isinstance(used, list) else []
            elif isinstance(raw, list):  # legacy: bare id list, no snippet text
                state["injected"] = {i: "" for i in raw if i}
    return state, path


def _save_seen(path: Path, state: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "injected": {k: v for k, v in (state.get("injected") or {}).items() if k},
            "used": sorted(set(state.get("used") or [])),
        }))
    except OSError:
        pass


def _tokens(text: str) -> set:
    """Distinctive lowercase word tokens (len>=4) used for overlap scoring."""
    return set(_WORD_RE.findall((text or "").lower()))


def _overlap(snippet: str, response_tokens: set) -> float:
    """Containment of a snippet's distinctive tokens in the response token set.

    Returns 0.0 for snippets with too few distinctive tokens to judge reliably.
    """
    st = _tokens(snippet)
    if len(st) < _QB_MIN_TOKENS:
        return 0.0
    return len(st & response_tokens) / len(st)


def _recent_assistant_text(transcript_path: str) -> str:
    """Concatenate the last _QB_ASSISTANT_TURNS assistant text turns from the
    Claude Code transcript JSONL. Returns '' on any failure (fail-open)."""
    if not transcript_path:
        return ""
    try:
        lines = Path(transcript_path).read_text(errors="ignore").splitlines()
    except OSError:
        return ""
    texts: list[str] = []
    for line in reversed(lines):
        if len(texts) >= _QB_ASSISTANT_TURNS:
            break
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if ev.get("type") != "assistant":
            continue
        content = (ev.get("message") or {}).get("content")
        if isinstance(content, list):
            parts = [b.get("text", "") for b in content
                     if isinstance(b, dict) and b.get("type") == "text"]
            joined = " ".join(p for p in parts if p)
        elif isinstance(content, str):
            joined = content
        else:
            joined = ""
        if joined.strip():
            texts.append(joined)
    return " ".join(texts)[:_QB_MAX_CHARS]


def _is_scheduled_task_session(transcript_path: str) -> bool:
    """True when this transcript belongs to an automated scheduled-task run.

    Claude Code wraps a scheduled task's prompt in a <scheduled-task ...> block,
    so the first user turn identifies it. Fail-open (False) on any read problem:
    treating a human session as automated would silently drop real signal, which
    is worse than the reverse.
    """
    if not transcript_path:
        return False
    try:
        for line in Path(transcript_path).read_text(errors="ignore").splitlines()[:40]:
            if "<scheduled-task" in line:
                return True
    except OSError:
        return False
    return False


def _score_bucket(score: float) -> str:
    """Overlap score -> a coarse bucket label, e.g. 0.07 -> 'qb00', 0.42 -> 'qb40'."""
    return f"qb{min(int(score * 10) * 10, 90):02d}"


def _detect_quoteback(home: str, transcript_path: str, state: dict,
                      session_id: str) -> tuple[list, str, list]:
    """Credit injected docs whose content reappears in the assistant's recent
    response. Mutates state['used'].

    Returns (newly_credited, bucket_label, bucket_doc_ids).

    Two things changed after the 2026-08-26 audit found this signal had produced
    12 events ever and none since 2026-06-24:

    * **Automated runs no longer credit.** A scheduled task quoting its own
      prompt boilerplate is not a human using recalled context, and crediting it
      would feed exactly that noise to the bandit (S4) and lessons (S5) writers
      that consume this signal.
    * **The score distribution is reported even when nothing clears the bar.**
      `_QB_THRESHOLD` (0.6) asks for 60% of a 200-char snippet's distinctive
      tokens to reappear, i.e. near-verbatim quoting; measured scores on the
      sessions available at audit time topped out at 0.15. That sample was too
      small and too skewed to automated runs to set a new threshold from, so
      rather than guess a number this records the observed bucket per fire
      (`qb00`, `qb10`, …) through the existing recall-feedback path. Once real
      human-session buckets accumulate, the threshold can be set from data.
    """
    injected = state.get("injected") or {}
    already = set(state.get("used") or [])
    candidates = {d: t for d, t in injected.items() if d not in already and t}
    if not candidates:
        return [], "", []
    response_tokens = _tokens(_recent_assistant_text(transcript_path))
    if not response_tokens:
        return [], "", []

    scores = {d: _overlap(text, response_tokens) for d, text in candidates.items()}
    best_doc = max(scores, key=lambda d: scores[d])
    bucket, bucket_ids = _score_bucket(scores[best_doc]), [best_doc]

    if _is_scheduled_task_session(transcript_path):
        return [], bucket, bucket_ids

    newly = [d for d, s in scores.items() if s >= _QB_THRESHOLD]
    if newly:
        state["used"] = sorted(already | set(newly))
    return newly, bucket, bucket_ids


def _label(source) -> str:
    """A short "(kind · date · title — sender)" tag for one hit, from the
    daemon's `source` block, capped at _LABEL_MAX chars so injection stays
    bounded. "" when the hit carries no source."""
    if not isinstance(source, dict):
        return ""
    bits = [str(source.get("kind") or "")]
    date = str(source.get("date") or "")[:10]
    if date:
        bits.append(date)
    title = " ".join(str(source.get("title") or "").split())
    if title:
        bits.append(title)
    label = " · ".join(b for b in bits if b)
    sender = " ".join(str(source.get("from") or "").split())
    if sender:
        label += f" — {sender}"
    if len(label) > _LABEL_MAX:
        label = label[: _LABEL_MAX - 1].rstrip() + "…"
    return label


def _format_context(results: list[dict], seen: set, *, expanded: bool = False) -> tuple[str, dict]:
    """Filter, de-dup and cap recall hits into an injectable block.

    Keeps hits within _REL_FLOOR of the top score (intra-query, so the top is
    ~1.0 — this trims the weak tail, it does NOT suppress off-topic prompts),
    drops doc_ids already injected this session, caps count/snippet/total chars.
    Returns ("", {}) when nothing survives, else (block, {doc_id: snippet}).
    The snippet map is persisted so quote-back can later score what was shown.

    When `expanded` is True (the daemon stitched richer parent context via
    `expand_hits`), NO truncation is re-applied here at all — not per-item
    chars, not a running total-char cap, and not the `_KEEP` count cap.
    `expand_hits` already selected the set within its own `char_budget` (first
    parent included, before ordering) and `max_parents`, then `_head_tail`-
    ordered it; any truncation applied AFTER that ordering — including a count
    cap — can drop whichever parent(s) land last in the reordered sequence
    (typically the 2nd-best, or worse whenever more than a few small parents
    all fit the budget). So for the expanded path only relevance floor and
    dedup still apply; the already-bounded, already-ordered set is trusted
    and emitted in full. The flat path (`expanded=False`) is unchanged:
    `_KEEP`, `_SNIPPET`, and `_MAX_TOTAL` all still apply.
    """
    if not results:
        return "", {}
    top = max((float(r.get("score") or 0.0) for r in results), default=0.0)
    floor = top * _REL_FLOOR
    lines: list[str] = []
    injected: dict = {}
    total = 0
    for r in results:
        if not expanded and len(lines) >= _KEEP:
            break
        doc_id = r.get("doc_id")
        if doc_id in seen:
            continue
        if float(r.get("score") or 0.0) < floor:
            continue
        if expanded:
            snippet = (r.get("text") or "").strip()
        else:
            snippet = " ".join((r.get("text") or "").split())[:_SNIPPET].strip()
        if not snippet:
            continue
        label = _label(r.get("source"))
        line = f"- ({label}) {snippet}" if label else f"- {snippet}"
        if not expanded:
            if total + len(line) > _MAX_TOTAL:
                break
            total += len(line)
        lines.append(line)
        # The SNIPPET (not the label) is what quote-back scores later.
        injected[doc_id] = snippet
    if not lines:
        return "", {}
    return _HEADER + "\n" + "\n".join(lines), injected


def _record_used(home: str, doc_ids: list, session_id: str,
                 *, event: str = "used") -> None:
    """Fire-and-forget POST of a recall-feedback event. Best-effort.

    `event` defaults to the 'used' accept signal; the quote-back path also
    uses it to record score buckets (qb00/qb10/…) for threshold calibration."""
    try:
        port = (Path(home) / "control_port").read_text().strip()
        token = (Path(home) / "control_token").read_text().strip()
        payload = json.dumps({"doc_ids": doc_ids, "event": event,
                              "session_id": session_id}).encode()
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/recall-feedback",
            data=payload, method="POST",
            headers={"Authorization": f"Bearer {token}",
                     "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=_TIMEOUT_S):  # noqa: S310 loopback only
            pass
    except Exception:  # noqa: BLE001 — feedback must never disrupt a prompt
        pass


def _get_core_block(home: str) -> str:
    """Return the always-injected core block from the daemon via /api/core.

    Calls a dedicated lightweight endpoint that reads core-tier chunks from the
    store. Returns '' on any failure (daemon down, not yet configured, etc.).
    """
    try:
        from pathlib import Path as _Path
        import json as _json
        import urllib.request as _ur
        port = (_Path(home) / "control_port").read_text().strip()
        token = (_Path(home) / "control_token").read_text().strip()
        req = _ur.Request(
            f"http://127.0.0.1:{port}/api/core",
            method="GET",
            headers={"Authorization": f"Bearer {token}"},
        )
        with _ur.urlopen(req, timeout=_CORE_TIMEOUT_S) as r:  # noqa: S310 loopback only
            data = _json.loads(r.read() or b"{}")
        return (data or {}).get("core_block") or ""
    except Exception:  # noqa: BLE001 — core block failure must be invisible
        return ""


def user_prompt_submit(home: str, stdin=None, out=None, *, now=None) -> None:
    stdin = stdin or sys.stdin
    out = out or sys.stdout
    if not config.prompt_recall_enabled(home):
        return  # flag off -> instant no-op: no stdin read, no I/O
    try:
        hook = json.loads(stdin.read() or "{}")
    except (ValueError, OSError):
        return
    prompt = (hook.get("prompt") or "").strip()
    if not _worth_recalling(prompt):
        return
    now = now if now is not None else time.time()
    session_id = hook.get("session_id") or "x"
    state, seen_path = _load_seen(home, session_id, now=now)

    # Accept signal (S2/S4/S5 keystone): credit any earlier-injected snippet whose
    # distinctive words have since reappeared in the assistant's response — the
    # recall actually flowed into the answer. A deterministic behavioural check on
    # the transcript (not the model grading itself); only scores docs we injected.
    # This is the real positive signal the bandit (S4) and lessons (S5) consume.
    if config.feedback_enabled(home):
        newly_used, qb_bucket, qb_ids = _detect_quoteback(
            home, hook.get("transcript_path") or "", state, session_id)
        if newly_used:
            _record_used(home, newly_used, session_id)
        elif qb_bucket and qb_ids:
            # No credit this fire — record where the best candidate actually
            # landed, so the threshold can eventually be set from measured data
            # instead of guessed. One row per fire, not per candidate.
            _record_used(home, qb_ids, session_id, event=qb_bucket)

    results = _recall(home, prompt)
    seen = set(state.get("injected") or {})

    # B2: prepend always-injected core block (tiered_memory flag guards internally)
    core_block = _get_core_block(home)

    expanded = config.retrieval_expand_enabled(home)
    block, injected = _format_context(results, seen, expanded=expanded)

    # Build final context: core block first (always fresh), then recall hits
    parts = [p for p in (core_block, block) if p]
    if not parts:
        # Still persist any quote-back credit recorded above.
        if injected or state.get("used"):
            _save_seen(seen_path, state)
        return

    state.setdefault("injected", {}).update(injected)
    _save_seen(seen_path, state)
    out.write(json.dumps({"hookSpecificOutput": {
        "hookEventName": "UserPromptSubmit",
        "additionalContext": "\n\n".join(parts)}}))


def user_prompt_submit_main(argv=None) -> int:
    user_prompt_submit(str(config.app_dir()))
    return 0
