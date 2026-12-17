"""What a search hit is, and whole-document / whole-thread reads.

A recall hit is one chunk: ~2k chars cut out of a file or an email. Two things
make it usable as a pointer to the real source:

* `describe` / `attach_sources` -- a compact identity block per hit ("source"):
  kind (email / file / event / meeting / note / digest), title or subject,
  ISO date, sender or file name + Drive link, the thread / file id, and the
  enrichment summary when there is one: the thread's (thread_context) for an
  email / digest / calendar event, the document's own (email_context, keyed
  by the file_id / note_id apply writes as the lead message id) for a Drive
  file or a note. Built from the metadata the ranker already fetched; each
  summary family is ONE batched pooled query per hit list. Ranking is
  untouched: this runs after hybrid_search has cut the list. Meetings never
  get a summary (anarlog output is not routed anywhere new).

* `read_scoped` -- brain_read scope="document" (every chunk of the file, note,
  event or email message, in order, with chunk-overlap removed) and
  scope="thread" (every message of the Gmail thread, oldest first, each with
  its own From / To / Date / Subject header and attachment names). Paged by
  max_chars + offset so a 2,000-chunk spreadsheet cannot flood a context.

Privacy boundary: a thread read only ever reads `gmail-` chunks (Store
.scope_chunks), so a meeting (anarlog-) chunk or a synthetic `enriched-`
digest can never be pulled into it; the thread summary is returned as a
labelled field, never mixed into the messages' text.
"""
from __future__ import annotations

import email.utils
import json
import re

TITLE_MAX = 200
FROM_MAX = 120
SUMMARY_MAX = 300
READ_MAX_CHARS_DEFAULT = 40_000
READ_MAX_CHARS_MIN = 1_000
READ_MAX_CHARS_MAX = 200_000
SCOPES = ("chunk", "document", "thread")

_KIND_BY_PREFIX = (
    ("gmail-", "email"),
    ("gdrive-", "file"),
    ("cal-", "event"),
    ("anarlog-", "meeting"),
    ("note-", "note"),
    ("enriched-", "digest"),
    ("community:", "community"),
)


def _meta(m) -> dict:
    if isinstance(m, str):
        try:
            m = json.loads(m)
        except Exception:  # noqa: BLE001 -- malformed metadata is not fatal
            return {}
    return m if isinstance(m, dict) else {}


def _clip(value, n: int) -> str:
    s = " ".join(str(value or "").split())
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


def kind_of(doc_id: str) -> str:
    for prefix, kind in _KIND_BY_PREFIX:
        if doc_id.startswith(prefix):
            return kind
    return "other"


def iso_date(value) -> str:
    """An RFC 2822 mail date -> ISO 8601 (keeping its own UTC offset); an
    already-ISO value (Drive `modified`, calendar `start`, note `captured_at`)
    passes through. Unparseable -> ""."""
    s = str(value or "").strip()
    if not s:
        return ""
    if re.match(r"^\d{4}-\d{2}-\d{2}", s):
        return s[:25]
    try:
        dt = email.utils.parsedate_to_datetime(s)
    except (TypeError, ValueError, IndexError):
        return ""
    return dt.isoformat() if dt else ""


def drive_link(file_id: str) -> str:
    # /open?id= resolves every Drive type (Docs, Sheets, PDFs, uploads).
    return f"https://drive.google.com/open?id={file_id}"


def describe(doc_id: str, metadata) -> dict:
    """The identity block for one chunk, from its own metadata. No store I/O.
    Empty fields are omitted, so the block stays small."""
    meta = _meta(metadata)
    kind = kind_of(doc_id or "")
    src: dict = {"kind": kind}
    if kind == "email":
        src["title"] = _clip(meta.get("subject"), TITLE_MAX)
        src["from"] = _clip(meta.get("sender"), FROM_MAX)
        src["date"] = iso_date(meta.get("date"))
        src["thread_id"] = meta.get("thread_id") or ""
        src["message_id"] = meta.get("message_id") or ""
        if meta.get("attachment_name"):
            src["attachment"] = _clip(meta.get("attachment_name"), TITLE_MAX)
    elif kind == "file":
        fid = meta.get("file_id") or ""
        name = _clip(meta.get("file_name"), TITLE_MAX)
        src["title"] = name
        src["file_name"] = name
        src["date"] = iso_date(meta.get("modified"))
        src["file_id"] = fid
        if fid:
            src["link"] = drive_link(fid)
        if meta.get("folder_path"):
            src["folder"] = _clip(meta.get("folder_path"), TITLE_MAX)
    elif kind == "event":
        src["title"] = _clip(meta.get("summary"), TITLE_MAX)
        src["date"] = iso_date(meta.get("start"))
        src["event_id"] = meta.get("event_id") or ""
    elif kind == "meeting":
        src["title"] = _clip(meta.get("meeting_title"), TITLE_MAX)
        src["date"] = iso_date(meta.get("started_at"))
        src["session_id"] = meta.get("session_id") or ""
    elif kind == "note":
        src["title"] = _clip(meta.get("title"), TITLE_MAX)
        src["date"] = iso_date(meta.get("captured_at"))
        src["note_id"] = meta.get("note_id") or ""
    elif kind == "digest":
        src["title"] = _clip(meta.get("subject"), TITLE_MAX)
        src["date"] = iso_date(meta.get("date_iso") or meta.get("date"))
        src["thread_id"] = meta.get("thread_id") or ""
    total = meta.get("chunk_total")
    if isinstance(total, int) and total > 1:
        src["parts"] = total
    return {k: v for k, v in src.items() if v not in ("", None)}


def _summary_key(src: dict) -> str:
    """thread_context key: the Gmail thread, or the `cal-` event."""
    if src.get("kind") in ("file", "note", "meeting"):
        return ""
    if src.get("thread_id"):
        return src["thread_id"]
    if src.get("kind") == "event" and src.get("event_id"):
        return f"cal-{src['event_id']}"
    return ""


def _doc_key(src: dict) -> str:
    """email_context key for a non-thread document: the Drive file_id or the
    note_id (thread_enrich._chunk_key's lead message id for that document).
    Never a meeting."""
    if src.get("kind") == "file":
        return src.get("file_id") or ""
    if src.get("kind") == "note":
        return src.get("note_id") or ""
    return ""


def _pick_summary(row: dict | None) -> str:
    if not row:
        return ""
    return _clip(row.get("contextual_summary") or row.get("summary"), SUMMARY_MAX)


def _add_summaries(store, srcs) -> None:
    """Set `summary` on each identity block in place: one thread_context query
    and (only when a file / note is present) one email_context query. A
    failing lookup leaves the blocks without a summary -- garnish, never a
    reason to fail recall or a read."""
    srcs = list(srcs)
    tkeys = [_summary_key(s) for s in srcs]
    dkeys = [_doc_key(s) for s in srcs]
    threads: dict = {}
    docs: dict = {}
    try:
        if any(tkeys):
            threads = store.thread_summaries(tkeys)
        if any(dkeys):
            docs = store.doc_summaries(dkeys)
    except Exception:  # noqa: BLE001 -- a summary is garnish
        return
    for src, tk, dk in zip(srcs, tkeys, dkeys):
        summary = _pick_summary(docs.get(dk) if dk else threads.get(tk) if tk else None)
        if summary:
            src["summary"] = summary


def sources_for(store, hits: list[dict]) -> dict[str, dict]:
    """{doc_id: identity block} for ranked hits that still carry `metadata`
    (hybrid_search / route output). Summaries are batched for the list."""
    out: dict[str, dict] = {}
    for h in hits:
        d = h.get("doc_id")
        if d and d not in out:
            out[d] = describe(d, h.get("metadata"))
    if out:
        _add_summaries(store, out.values())
    return out


def attach_sources(results: list[dict], sources: dict[str, dict]) -> list[dict]:
    """Add `source` to each result dict by doc_id (doc_id/score/text untouched)."""
    for r in results:
        src = sources.get(r.get("doc_id"))
        if src:
            r["source"] = src
    return results


# --- whole-document / whole-thread reads -----------------------------------

_MIN_OVERLAP_WORDS = 8
_MAX_OVERLAP_WORDS = 160


def _strip_overlap(prev: str, nxt: str) -> str:
    """`nxt` without the leading words it repeats from the end of `prev`.

    chunk_text seeds a word-split chunk with up to `overlap` (50) words of the
    previous one; rejoining the pieces verbatim would print those words twice.
    Only an exact run of >= 8 whitespace-separated words that is BOTH a suffix
    of `prev` and a prefix of `nxt` is removed, so ordinary text (and lossless
    note pieces, which never overlap) passes through unchanged."""
    prev_words = prev.split()
    if len(prev_words) < _MIN_OVERLAP_WORDS:
        return nxt
    matches = []
    for m in re.finditer(r"\S+", nxt):
        matches.append(m)
        if len(matches) >= _MAX_OVERLAP_WORDS:
            break
    head = [m.group() for m in matches]
    for k in range(min(len(head), len(prev_words)), _MIN_OVERLAP_WORDS - 1, -1):
        if head[:k] == prev_words[-k:]:
            return nxt[matches[k - 1].end():].lstrip()
    return nxt


def _join_chunks(texts: list[str], sep: str = "\n\n") -> str:
    parts: list[str] = []
    prev = ""
    for t in texts:
        t = t or ""
        if prev and sep:
            t = _strip_overlap(prev, t)
        if t:
            parts.append(t)
        prev = t or prev
    return sep.join(parts)


def _idx(c: dict) -> int:
    try:
        return int((c.get("metadata") or {}).get("chunk_index") or 0)
    except (TypeError, ValueError):
        return 0


def _att_index(doc_id: str) -> int:
    m = re.search(r"-att-(\d+)-\d+$", doc_id)
    return int(m.group(1)) if m else -1


def _attachment_list(chunks: list[dict]) -> list[dict]:
    seen: dict[int, dict] = {}
    for c in chunks:
        if "-att-" not in c["doc_id"]:
            continue
        i = _att_index(c["doc_id"])
        if i in seen:
            continue
        meta = c.get("metadata") or {}
        seen[i] = {"name": _clip(meta.get("attachment_name") or "attachment", TITLE_MAX),
                   "doc_id": re.sub(r"-\d+$", "-0", c["doc_id"])}
    return [seen[i] for i in sorted(seen)]


def _message_header(meta: dict, attachments: list[dict]) -> str:
    lines = [f"From: {_clip(meta.get('sender'), FROM_MAX)}"]
    if meta.get("to"):
        lines.append(f"To: {_clip(meta.get('to'), 300)}")
    if meta.get("cc"):
        lines.append(f"Cc: {_clip(meta.get('cc'), 300)}")
    lines.append(f"Date: {iso_date(meta.get('date')) or meta.get('date') or ''}")
    lines.append(f"Subject: {_clip(meta.get('subject'), TITLE_MAX)}")
    if "DRAFT" in str(meta.get("labels") or "").split(","):
        lines.append("Status: draft (not sent)")
    if attachments:
        names = "; ".join(f"{a['name']} [{a['doc_id']}]" for a in attachments)
        lines.append(f"Attachments: {names}")
    return "\n".join(lines)


def _message_bodies(chunks: list[dict]) -> str:
    bodies = sorted((c for c in chunks if "-att-" not in c["doc_id"]), key=_idx)
    return _join_chunks([c["text"] for c in bodies])


def _document(store, doc_id: str, meta: dict, anchor: dict):
    """(source_fields, full_text, parts) for scope="document"."""
    kind = kind_of(doc_id)
    if kind == "file" and meta.get("file_id"):
        chunks = sorted(store.scope_chunks("file", meta["file_id"]), key=_idx)
        return _join_chunks([c["text"] for c in chunks]), len(chunks)
    if kind == "email" and meta.get("message_id"):
        chunks = store.scope_chunks("message", meta["message_id"])
        if "-att-" in doc_id:
            # An attachment is its own document (a file that arrived by mail).
            prefix = re.sub(r"-\d+$", "-", doc_id)
            own = sorted((c for c in chunks if c["doc_id"].startswith(prefix)), key=_idx)
            return _join_chunks([c["text"] for c in own]), len(own)
        header = _message_header(meta, _attachment_list(chunks))
        body = _message_bodies(chunks)
        n = sum(1 for c in chunks if "-att-" not in c["doc_id"])
        return header + "\n\n" + body, n
    if kind == "event" and meta.get("event_id"):
        chunks = sorted(store.scope_chunks("event", meta["event_id"]), key=_idx)
        return _join_chunks([c["text"] for c in chunks]), len(chunks)
    if kind == "meeting" and meta.get("session_id"):
        chunks = sorted(store.scope_chunks("session", meta["session_id"]), key=_idx)
        return _join_chunks([c["text"] for c in chunks]), len(chunks)
    if kind == "note" and meta.get("note_id"):
        chunks = sorted(store.scope_chunks("note", meta["note_id"]), key=_idx)
        if chunks:
            # split_lossless pieces carry their own separators: rejoin with ""
            # (Store.note_chunks' rule), so the note comes back byte-for-byte.
            lossless = (chunks[0].get("metadata") or {}).get("split") == "lossless"
            return (_join_chunks([c["text"] for c in chunks], "" if lossless else "\n\n"),
                    len(chunks))
    # A digest, a single-piece note, anything else: the chunk is the document.
    return anchor.get("text") or "", 1


def _thread(store, meta: dict):
    """(full_text, message_count) for scope="thread": every Gmail message of
    the thread, oldest first. Superseded draft versions are skipped (as recall
    skips them)."""
    chunks = store.scope_chunks("thread", meta["thread_id"], attachment_text=False)
    by_msg: dict[str, list[dict]] = {}
    for c in chunks:
        m = c.get("metadata") or {}
        if m.get("superseded"):
            continue
        by_msg.setdefault(m.get("message_id") or c["doc_id"], []).append(c)

    def _when(item):
        mid, cs = item
        try:
            dt = email.utils.parsedate_to_datetime((cs[0].get("metadata") or {}).get("date"))
            ts = dt.timestamp()
        except (TypeError, ValueError, IndexError, AttributeError):
            ts = float("inf")
        return (ts, mid)

    ordered = sorted(by_msg.items(), key=_when)
    blocks = []
    n = len(ordered)
    for i, (_mid, cs) in enumerate(ordered, 1):
        body_meta = next((c["metadata"] for c in cs if "-att-" not in c["doc_id"]),
                         cs[0].get("metadata") or {})
        header = _message_header(body_meta, _attachment_list(cs))
        body = _message_bodies(cs) or "(no body text; attachments only)"
        blocks.append(f"=== Message {i} of {n} ===\n{header}\n\n{body}")
    return "\n\n".join(blocks), n


def _page(full: str, offset: int, max_chars: int) -> tuple[str, int, int | None]:
    total = len(full)
    start = min(max(0, offset), total)
    end = min(start + max_chars, total)
    if end < total:
        # Prefer to break at a line (else a word) in the page's last fifth, so
        # a page does not end mid-word; next_offset resumes exactly there.
        floor = start + int(max_chars * 0.8)
        cut = full.rfind("\n", floor, end)
        if cut < 0:
            cut = full.rfind(" ", floor, end)
        if cut >= 0:
            end = cut + 1
    return full[start:end], start, (end if end < total else None)


def read_scoped(store, doc_id: str, scope: str, *, max_chars: int | None = None,
                offset: int = 0) -> dict | None:
    """brain_read scope="document" / "thread". None when doc_id is unknown
    (the same contract as a chunk read); {"error": ...} when the scope does
    not apply to that kind of source."""
    if scope not in ("document", "thread"):
        return {"error": f"unknown scope {scope!r}; use one of {', '.join(SCOPES)}"}
    anchor = store._read_chunk(doc_id)
    if anchor is None:
        return None
    real_id = anchor.get("doc_id") or doc_id
    meta = _meta(anchor.get("metadata"))
    src = describe(real_id, meta)
    src.pop("parts", None)
    kind = src["kind"]
    out: dict = {"doc_id": doc_id, "scope": scope}

    if scope == "thread":
        tid = meta.get("thread_id") or ""
        if kind not in ("email", "digest") or not tid or tid.startswith("cal-"):
            return {"doc_id": doc_id, "scope": scope,
                    "error": f"scope='thread' applies to Gmail email; this is a {kind}. "
                             "Use scope='document' for the whole source."}
        full, n = _thread(store, meta)
        if not n:
            return {"doc_id": doc_id, "scope": scope,
                    "error": "no Gmail messages are stored for this thread. "
                             "Use scope='document' for the whole source."}
        src = {"kind": "thread", "thread_id": tid,
               "title": src.get("title") or ""}
        threads = store.thread_summaries([tid])
        summary = _pick_summary(threads.get(tid))
        if summary:
            src["summary"] = summary   # enrichment output, never mixed into text
        out["messages"] = n
    else:
        full, n = _document(store, real_id, meta, anchor)
        out["parts"] = n
        _add_summaries(store, [src])   # enrichment output, never mixed into text

    mc = READ_MAX_CHARS_DEFAULT if max_chars is None else int(max_chars)
    mc = max(READ_MAX_CHARS_MIN, min(mc, READ_MAX_CHARS_MAX))
    text, start, next_offset = _page(full, int(offset or 0), mc)
    out["source"] = {k: v for k, v in src.items() if v not in ("", None)}
    # An explicit read is the owner's request, so a sensitive source is served,
    # but flagged: the session capture keys on the flag (sensitivity.py).
    try:
        if store.sensitive_doc_ids([real_id]):
            from mcpbrain.sensitivity import SOURCE_FLAG
            out["source"][SOURCE_FLAG] = True
    except Exception:  # noqa: BLE001 — the flag is a marker, not a gate
        pass
    out.update({"offset": start, "next_offset": next_offset,
                "total_chars": len(full), "text": text})
    return out
