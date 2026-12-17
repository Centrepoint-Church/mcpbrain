"""Sensitive sources: HR, legal and safeguarding mail and files.

A sensitive source stays in the index and is found when the owner asks for it
(brain_search with include_sensitive, brain_read), but nothing reads it
automatically: prompt recall never injects it, enrichment drainers never see
it, consolidation and the salience LLM skip it, it never backs an org-graph
contribution and the shared-drive ingest cache never publishes it.

Sensitivity is a property of a whole source (source_class.source_key: a Gmail
thread, a Drive file, a note), not of one chunk: a reply inside an HR thread is
as sensitive as the message that started it, and every later message in that
thread inherits the mark.

Rules are the owner's, in config (`sensitive.*`, all default empty):
  - senders:        addresses or domains; a thread is sensitive when any of its
                    messages is from, to or cc one of them
  - gmail_labels:   label names; read from Gmail itself each refresh, so a
                    label applied after the mail was indexed still counts
  - drive_folders:  Drive folder paths; a file at or under one is sensitive
A session note is also marked when its transcript shows a sensitive search
result was served (session_hooks), so text the owner read deliberately cannot
come back through recall of the session.

`refresh` keeps the `sensitive_sources` table and its `chunks.sensitive`
projection current. It runs every daemon cycle after sync and before the
enrichment producer: an incremental pass over new chunks, a full recompute when
the rules change, and the Gmail label lookup at most hourly.
"""
from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import getaddresses

from mcpbrain.source_class import source_key

log = logging.getLogger(__name__)

WATERMARK_META_KEY = "sensitive_scan_rowid"
FINGERPRINT_META_KEY = "sensitive_rules_fingerprint"
LABELS_AT_META_KEY = "sensitive_labels_checked_at"
LABEL_REFRESH_S = 3600.0
LABEL_PAGE_CAP = 50          # 50 pages x 500 threads per label per refresh

SESSION_RULE = "session"
# The marker a served sensitive hit carries in its `source` block. The session
# capture looks for it in the transcript (see session_hooks).
SOURCE_FLAG = "sensitive"


def _norm_list(vals) -> list[str]:
    if not isinstance(vals, list):
        return []
    return [str(v).strip() for v in vals if str(v).strip()]


def config_block(home) -> dict:
    from mcpbrain import config
    block = config.read_config(home).get("sensitive") or {}
    return block if isinstance(block, dict) else {}


@dataclass(frozen=True)
class Rules:
    addresses: frozenset = frozenset()
    domains: tuple = ()
    folders: tuple = ()
    labels: tuple = ()          # names, as typed

    @classmethod
    def from_config(cls, home) -> "Rules":
        block = config_block(home)
        addresses, domains = set(), []
        for s in _norm_list(block.get("senders")):
            s = s.lower()
            if "@" in s and not s.startswith("@"):
                addresses.add(s)
            else:
                domains.append(s.lstrip("@"))
        folders = tuple(f.strip("/") for f in _norm_list(block.get("drive_folders"))
                        if f.strip("/"))
        return cls(frozenset(addresses), tuple(domains), folders,
                   tuple(_norm_list(block.get("gmail_labels"))))

    def __bool__(self) -> bool:
        return bool(self.addresses or self.domains or self.folders or self.labels)

    def fingerprint(self) -> str:
        """Changes whenever a metadata rule changes (labels are re-read from
        Gmail on their own clock, so they are not part of it)."""
        body = json.dumps([sorted(self.addresses), sorted(self.domains),
                           sorted(self.folders)])
        return hashlib.sha256(body.encode()).hexdigest()[:16]


def _participants(meta: dict) -> list[str]:
    raw = [str(meta.get(k) or "") for k in ("sender", "to", "cc")]
    return [a.strip().lower() for _, a in getaddresses(raw) if a.strip()]


def match(meta: dict, rules: Rules) -> str | None:
    """The metadata rule this chunk matches, as a stored rule string, or None.
    Labels are not matched here (see refresh_labels)."""
    meta = meta if isinstance(meta, dict) else {}
    if rules.addresses or rules.domains:
        for addr in _participants(meta):
            if addr in rules.addresses:
                return f"sender:{addr}"
            host = addr.rsplit("@", 1)[-1]
            for d in rules.domains:
                if host == d or host.endswith("." + d):
                    return f"sender:{d}"
    if rules.folders:
        path = str(meta.get("folder_path") or "").strip().strip("/")
        if path:
            for f in rules.folders:
                if path == f or path.startswith(f + "/"):
                    return f"folder:{f}"
    return None


def _is_metadata_rule(rule: str) -> bool:
    return rule.startswith("sender:") or rule.startswith("folder:")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _labels_due(store, rules: Rules, now) -> bool:
    """A label lookup is due when the label list changed, when label marks
    must be cleared, or LABEL_REFRESH_S after the last lookup."""
    try:
        last = json.loads(store.get_meta(LABELS_AT_META_KEY) or "{}")
    except ValueError:
        last = {}
    if not isinstance(last, dict):
        last = {}
    if sorted(last.get("labels") or []) != sorted(rules.labels):
        return True
    if not rules.labels:
        return False
    try:
        at = datetime.fromisoformat(last.get("at") or "")
    except ValueError:
        return True
    return (now - at).total_seconds() >= LABEL_REFRESH_S


def refresh_labels(store, gmail_service, rules: Rules, *, now=None) -> dict | None:
    """Mark every Gmail thread carrying one of the owner's sensitive labels,
    asking Gmail itself (labels change after ingest, and the history sync only
    sees new messages). Returns {label: threads}, or None when not due.
    Replaces every label mark, so a label removed from config, or taken off a
    thread in Gmail, un-marks its threads. Raises on a Gmail failure (the
    caller keeps the old marks)."""
    now = now or _now()
    if not _labels_due(store, rules, now):
        return None
    found: dict[str, str] = {}
    counts: dict[str, int] = {}
    for name in rules.labels:
        token, pages, n = None, 0, 0
        while pages < LABEL_PAGE_CAP:
            kw = {"userId": "me", "q": f'label:"{name}"', "maxResults": 500,
                  "includeSpamTrash": False}
            if token:
                kw["pageToken"] = token
            resp = gmail_service.users().threads().list(**kw).execute(num_retries=5)
            for t in resp.get("threads") or []:
                if t.get("id"):
                    found.setdefault(t["id"], f"label:{name}")
                    n += 1
            token, pages = resp.get("nextPageToken"), pages + 1
            if not token:
                break
        counts[name] = n
    store.set_sensitive_keys(found, replace_rules=lambda r: r.startswith("label:"))
    store.set_meta(LABELS_AT_META_KEY, json.dumps(
        {"at": now.isoformat(), "labels": sorted(rules.labels)}))
    return counts


def refresh(store, home, *, gmail_service=None, bulk_section=None, now=None) -> dict:
    """Bring `sensitive_sources` and `chunks.sensitive` up to date.

    Full recompute when the metadata rules changed since the last run (or on
    the first run); otherwise only chunks added since the watermark are
    classified. Either way every chunk of every marked source ends up flagged,
    so an old message in a thread that just became sensitive is caught too.
    Never raises into the cycle: a failure logs and returns {"error": ...}.
    """
    from contextlib import nullcontext
    section = bulk_section or nullcontext
    rules = Rules.from_config(home)
    summary: dict = {}
    try:
        fp = rules.fingerprint()
        full = store.get_meta(FINGERPRINT_META_KEY) != fp
        start = 0 if full else int(store.get_meta(WATERMARK_META_KEY) or 0)
        top = store.max_chunk_rowid()
        found: dict[str, str] = {}               # source key -> matched rule
        scanned: dict[str, list] = {}            # source key -> new doc_ids
        if rules or not full:
            for rowid, doc_id, meta in store.iter_chunk_meta(after_rowid=start):
                if rowid > top:
                    break
                key = source_key(doc_id, meta)
                scanned.setdefault(key, []).append(doc_id)
                rule = match(meta, rules) if rules else None
                if rule:
                    found.setdefault(key, rule)
        if full:
            store.set_sensitive_keys(found, replace_rules=_is_metadata_rule)
        elif found:
            store.set_sensitive_keys(found)
        relabelled = False
        if gmail_service is not None:
            try:
                counts = refresh_labels(store, gmail_service, rules, now=now)
                if counts is not None:
                    summary["labels"], relabelled = counts, True
            except Exception as exc:  # noqa: BLE001 — a Gmail failure keeps the old marks
                log.warning("sensitivity: Gmail label lookup failed: %s", exc)
                summary["labels_error"] = str(exc)
        keys = store.sensitive_keys()
        if full or relabelled:
            on = store.doc_ids_for_source_keys(keys)
            with section():
                summary.update(store.project_sensitive(on, full=True))
        else:
            # New chunks of already-marked sources, plus every chunk of a
            # source first marked this pass.
            on = {d for k, ds in scanned.items() if k in keys for d in ds}
            on |= store.doc_ids_for_source_keys(found)
            if on:
                with section():
                    summary.update(store.project_sensitive(on, full=False))
        store.set_meta(WATERMARK_META_KEY, str(top))
        store.set_meta(FINGERPRINT_META_KEY, fp)
        summary.update({"full": full, "sources": len(keys)})
        return summary
    except Exception as exc:  # noqa: BLE001 — never break the cycle
        log.warning("sensitivity refresh failed: %s", exc, exc_info=True)
        return {"error": str(exc)}


def mark_source(store, key: str, rule: str) -> int:
    """Mark one source sensitive now (and flag its chunks). Used for session
    notes that served sensitive hits."""
    if not key:
        return 0
    store.set_sensitive_keys({key: rule})
    on = store.doc_ids_for_source_keys([key])
    return store.project_sensitive(on, full=False).get("marked", 0)
