"""Google Drive delta sync via the Changes API.

Implements bootstrap (getStartPageToken) + incremental delta (changes.list).
Content fetch covers:
  - Google Docs / Slides  → export as DOCX / PPTX → block extractors
                            (fallback on export-size error: Markdown/plain text)
  - Google Sheets         → export as text/csv
  - text/plain, text/markdown, text/csv → get_media
  - application/pdf       → get_media + pymupdf extraction (OCR optional via tesseract)
  - application/vnd.openxmlformats-officedocument.wordprocessingml.document → get_media + python-docx
  - application/vnd.openxmlformats-officedocument.spreadsheetml.sheet → get_media + openpyxl
  - application/vnd.ms-excel (legacy .xls) → get_media + xlrd (A2)
  - message/rfc822 (.eml) → get_media + stdlib email (A2)
  - text/tab-separated-values, application/csv, application/rtf,
    application/json, text/html → get_media

Images, audio, video and anything else not in the routing tables below are
skipped (fetch_content returns None) — but the skip is now RECORDED rather than
silent (B7); see `_note_skip` / `flush_skip_report`.

Downloads are spooled to a temp file in ranged chunks and extractors read the
path, so memory follows the extracted text, not the file. Text is capped per
file (FILE_TEXT_CAP, recorded as `text_truncated`); only a file over
MAX_DOWNLOAD_BYTES is skipped (`too_large`), and a skip writes nothing, so it
never deletes chunks already indexed.

The cursor-advance-after-durable-write guarantee is maintained by collecting
all pending (file_meta, Content, folder) triples across pages before writing
anything to the store, then advancing the cursor only after all upserts
complete.
"""

import csv
import hashlib
import logging
import os
import tempfile
import threading
import time
import uuid
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass

from googleapiclient.errors import HttpError

from mcpbrain import config
from mcpbrain.chunking import (
    CHUNKER_VERSION,
    SPLIT_VERSION,
    chunk_text,
    content_hash,
    has_content,
)
from mcpbrain.org_contracts import DRIVE_ID_META_KEY
from mcpbrain.sync import blocks as blocks_mod
from mcpbrain.sync import ingest_report, tabular
from mcpbrain.sync.normalise import Chunk
from mcpbrain.sync.extractors import (
    extract_blocks_from_docx,
    extract_blocks_from_pdf,
    extract_blocks_from_pptx,
    extract_blocks_from_rtf,
    extract_tables_from_xls,
    extract_tables_from_xlsx,
    extract_text_from_eml,
    is_capped,
    is_partial,
)
from mcpbrain.sync.tabular import Table

log = logging.getLogger(__name__)

_NUM_RETRIES = 5  # see mcpbrain.backup._NUM_RETRIES for the full rationale


# ---------------------------------------------------------------------------
# MIME routing tables
# ---------------------------------------------------------------------------

_DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
_PPTX = "application/vnd.openxmlformats-officedocument.presentationml.presentation"

# Google Docs/Slides export as DOCX/PPTX so they share the structure-preserving
# DOCX/PPTX extractors (2026-09-24 extraction-fidelity). Drive caps exports at
# 10 MB; on that error the chain falls back (Docs: Markdown then plain text;
# Slides: plain text) so no file that ingested before stops ingesting.
_EXPORT = {
    "application/vnd.google-apps.spreadsheet": "text/csv",
}
_EXPORT_BLOCKS = {
    "application/vnd.google-apps.document": (
        (_DOCX, extract_blocks_from_docx), ("text/markdown", None), ("text/plain", None)),
    "application/vnd.google-apps.presentation": (
        (_PPTX, extract_blocks_from_pptx), ("text/plain", None)),
}
# ---------------------------------------------------------------------------
# Large files: spool to disk, cap the TEXT, refuse only the absurd
# ---------------------------------------------------------------------------

# Extracted text kept per file. Chosen from the live store (2026-12-14, 14,532
# Drive files / 148,747 chunks): median 2.7K chars, p99 223K, p99.9 950K, the
# largest file 3.83M chars (2,483 chunks). 5M sits ~30% above that largest
# file, so no file indexed today loses a character, while one runaway export
# stops at ~3,000 chunks instead of flooding search. Measured on stored chunk
# text, which is never shorter than the extracted text it came from.
FILE_TEXT_CAP = 5_000_000

# The PDF reader stops turning pages once the raw text layer passes this; the
# exact cut is made on the extracted blocks (`_cap_blocks`). Twice the cap so a
# PDF whose text layer is whitespace-heavy but whose blocks fit is read whole.
_PDF_READ_CHARS = 2 * FILE_TEXT_CAP

# A listed `size` above this is not downloaded at all (`too_large` skip). Only
# a safety limit: everything below it is read with flat memory.
MAX_DOWNLOAD_BYTES = 1 << 30

# Bytes per ranged GET. MediaIoBaseDownload's default (100 MB) would hold a
# 100 MB response body in memory per chunk.
_DOWNLOAD_CHUNK_BYTES = 8 * 1024 * 1024


class _TooLarge(Exception):
    """The file is past MAX_DOWNLOAD_BYTES (listed, or found while downloading)."""


def _download(request, fh) -> None:
    """Stream one get_media request into the open binary file `fh`.

    A real googleapiclient HttpRequest goes through MediaIoBaseDownload in
    `_DOWNLOAD_CHUNK_BYTES` ranged GETs, so the file is never in memory whole;
    the transfer stops once it passes MAX_DOWNLOAD_BYTES (a missing or stale
    listed size cannot slip a huge file through). Anything else answering only
    `execute()` (the mock services the sync tests use) is written in one go."""
    from googleapiclient.http import HttpRequest, MediaIoBaseDownload
    if not isinstance(request, HttpRequest):
        fh.write(_as_bytes(request.execute(num_retries=_NUM_RETRIES)))
        return
    downloader = MediaIoBaseDownload(fh, request, chunksize=_DOWNLOAD_CHUNK_BYTES)
    done = False
    while not done:
        status, done = downloader.next_chunk(num_retries=_NUM_RETRIES)
        total = getattr(status, "total_size", None) or 0
        if total > MAX_DOWNLOAD_BYTES or fh.tell() > MAX_DOWNLOAD_BYTES:
            raise _TooLarge(f"{max(total, fh.tell())} bytes")


# openpyxl refuses a path whose extension it does not know, so the temp file
# carries the format's own.
_SPOOL_SUFFIX = {
    "application/pdf": ".pdf",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "application/vnd.ms-excel": ".xls",
    _DOCX: ".docx",
    _PPTX: ".pptx",
}


@contextmanager
def _spooled(service, fid: str, mime: str = ""):
    """Download a Drive file to a private temp file; yield its path; always
    delete it. Extractors read the path lazily instead of the bytes."""
    fd, path = tempfile.mkstemp(prefix="mcpbrain-drive-",
                                suffix=_SPOOL_SUFFIX.get(mime, ".tmp"))
    try:
        with os.fdopen(fd, "wb") as fh:
            _download(service.files().get_media(fileId=fid, supportsAllDrives=True), fh)
        yield path
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def sweep_orphan_downloads(parent, *, max_age_s: float) -> int:
    """Remove stale `mcpbrain-drive-*` download files directly under `parent`.

    _spooled deletes its file in a `finally`, which cannot run when the daemon
    is killed mid-download (the watchdog's os._exit). Without this, a killed
    download of a large file leaves up to ~1 GiB in the OS temp dir for good.
    Same contract as backup.sweep_orphan_snapshots: only files older than
    `max_age_s` (mtime), best-effort, never raises; returns files removed.
    """
    parent = Path(parent)
    try:
        candidates = list(parent.glob("mcpbrain-drive-*"))
    except OSError:
        return 0
    now = time.time()
    removed = 0
    for f in candidates:
        try:
            if f.is_file() and not f.is_symlink() and now - f.stat().st_mtime > max_age_s:
                f.unlink()
                removed += 1
        except OSError:
            continue
    return removed


def _read_bytes(path) -> bytes:
    with open(path, "rb") as f:
        return f.read()


def _read_text(path, limit: int | None = None) -> str:
    """The file as `bytes.decode("utf-8", errors="replace")` would give it
    (newline="" leaves line endings alone), at most `limit` characters."""
    with open(path, encoding="utf-8", errors="replace", newline="") as f:
        return f.read(-1 if limit is None else limit)


def _text_is_blank(path) -> bool:
    with open(path, encoding="utf-8", errors="replace", newline="") as f:
        while piece := f.read(1 << 20):
            if piece.strip():
                return False
    return True


def _csv_rows(path, delimiter: str):
    """Rows of a downloaded CSV/TSV, parsed exactly as
    csv.reader(io.StringIO(<decoded text>)) did: StringIO's newline="\n"
    splits lines only at \n and translates nothing."""
    with open(path, encoding="utf-8", errors="replace", newline="\n") as f:
        yield from csv.reader(f, delimiter=delimiter)


def _pdf_blocks(src) -> list:
    return extract_blocks_from_pdf(src, max_read_chars=_PDF_READ_CHARS)


def _rtf_blocks(src) -> list:
    return extract_blocks_from_rtf(src if isinstance(src, bytes) else _read_bytes(src))


def _block_len(b) -> int:
    """A block's length in blocks_mod.to_text (0: to_text skips it)."""
    if isinstance(b, blocks_mod.TableBlock):
        lines = [r for r in b.rows if any((c or "").strip() for c in r)]
        return sum(len(blocks_mod._table_line(r)) for r in lines) + max(len(lines) - 1, 0)
    return len((b.label + b.text).strip())


def _cap_blocks(blocks, cap: int):
    """(blocks, capped): `blocks` cut so to_text stays within `cap` chars.

    Whole blocks are kept while they fit; the block that crosses is cut (a
    paragraph to the room left, a table to the rows that fit). A PartialBlocks
    stays PartialBlocks -- partial must keep winning (it skips the orphan
    sweep). Blocks the extractor already cut (CappedBlocks) count as capped."""
    capped = is_capped(blocks)
    kept, used = [], 0
    for b in blocks:
        n = _block_len(b)
        if n == 0:
            kept.append(b)
            continue
        sep = 2 if used else 0
        if used + sep + n <= cap:
            kept.append(b)
            used += sep + n
            continue
        room = cap - used - sep
        capped = True
        if room > 0 and isinstance(b, blocks_mod.TableBlock):
            rows, size = [], 0
            for r in b.rows:
                line = len(blocks_mod._table_line(r)) + (1 if rows else 0)
                if size + line > room:
                    break
                rows.append(r)
                size += line
            if rows:
                kept.append(blocks_mod.TableBlock(rows, caption=b.caption))
        elif room > 0:
            kept.append(type(b)(**{**b.__dict__, "text": b.text[:room]}))
        break
    if isinstance(blocks, blocks_mod.PartialBlocks):
        return blocks_mod.PartialBlocks(kept), capped
    return (blocks_mod.CappedBlocks(kept) if capped else kept), capped


# Downloaded binaries that go through a Block extractor (sync/blocks.py). Each
# is called with the downloaded file's PATH.
_DOWNLOAD_BLOCKS = {
    "application/pdf": _pdf_blocks,
    _DOCX: extract_blocks_from_docx,
    _PPTX: extract_blocks_from_pptx,
    "application/rtf": _rtf_blocks,
}

_DOWNLOAD_TEXT = {"text/plain", "text/markdown", "text/csv",
                  "application/csv", "text/tab-separated-values",
                  "application/json", "text/html"}

_DOWNLOAD_BINARY = {
    # NOTE(Task 2 -> Task 4 handoff): extract_text_from_xlsx was replaced by
    # extract_tables_from_xlsx, which returns structured Table objects rather
    # than pre-rendered text (mcpbrain.sync.tabular) so chunk boundaries can be
    # decided by tabular.render_chunks instead of orphaning the header in
    # chunk 0 (B2). .xlsx/.xls are wired in below via fetch_content's
    # binary_tables dict instead — this dict stays text-shaped. PDF/DOCX/PPTX
    # moved to _DOWNLOAD_BLOCKS (2026-09-24).
    "message/rfc822": extract_text_from_eml,
}

# Per-MIME extraction metadata: (extraction_method, content_subtype, confidence).
# Stored on each chunk so the enrich pipeline and recall layer know what kind of
# content they are dealing with (table vs prose vs slides) and how reliable the
# text extraction is (PDFs may miss layout; scanned PDFs degrade further but
# tesseract is not tracked here — it stays at pdf_layout confidence for now).
_MIME_EXTRACTION_META: dict[str, tuple[str, str, float]] = {
    "application/pdf": ("pdf_layout", "prose", 0.95),
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ("docx", "prose", 1.0),
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ("spreadsheet", "table", 1.0),
    "application/vnd.google-apps.spreadsheet": ("spreadsheet", "table", 1.0),
    "application/vnd.google-apps.document": ("gdocs", "prose", 1.0),
    "application/vnd.google-apps.presentation": ("slides", "slides", 1.0),
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": ("slides", "slides", 1.0),
    "text/csv": ("text", "table", 1.0),
    "application/csv": ("text", "table", 1.0),
    "text/tab-separated-values": ("text", "table", 1.0),
    "text/plain": ("text", "prose", 1.0),
    "text/markdown": ("text", "prose", 1.0),
    "application/rtf": ("text", "prose", 0.9),
    "application/json": ("text", "prose", 1.0),
    "text/html": ("text", "prose", 0.9),
    "message/rfc822": ("eml", "prose", 0.95),
    "application/vnd.ms-excel": ("spreadsheet", "table", 1.0),   # legacy .xls
}

_CHANGES_FIELDS = (
    "nextPageToken,newStartPageToken,"
    "changes(fileId,removed,file(id,name,mimeType,modifiedTime,owners,"
    "md5Checksum,version,size,parents,appProperties))"
)


# ---------------------------------------------------------------------------
# Content fetch
# ---------------------------------------------------------------------------

@dataclass
class Content:
    """What one Drive file yielded. `tables` is set only for tabular MIME types,
    where the chunker needs structure rather than text (see sync/tabular.py).

    `partial` (I9) means the extractor died PARTWAY through the document and this
    is what it had so far — so the caller must not read the short result as a
    shrunk document and delete the chunks the failed extraction never reached.
    See extractors.PartialTables and upsert_file_chunks.

    `truncated` means the file's text passed FILE_TEXT_CAP and was cut there on
    purpose: complete up to the cap, so NOT partial. normalise_drive stamps it
    on the file's last chunk."""
    text: str = ""
    tables: list[Table] | None = None
    partial: bool = False
    blocks: list | None = None
    truncated: bool = False


def _export_too_large(exc) -> bool:
    """Drive's 10 MB export cap (reason `exportSizeLimitExceeded`)."""
    return ("exportSizeLimitExceeded" in str(getattr(exc, "content", b"") or "")
            or "exportSizeLimitExceeded" in str(exc))


def _as_bytes(raw) -> bytes:
    return raw if isinstance(raw, bytes) else str(raw).encode("utf-8", "replace")


def _fetch_blocks(service, file_meta: dict) -> list | None:
    """Blocks for a structure-preserving MIME, or None if the MIME isn't one.

    Downloads (_DOWNLOAD_BLOCKS) run the format's block extractor; Google
    Docs/Slides (_EXPORT_BLOCKS) export as DOCX/PPTX and share those extractors,
    falling back down the chain ONLY on the export-size error — any other
    failure raises so the queue backs the item off. A text fallback goes
    through blocks.from_text (blank-line paragraphs, '#' headings).
    """
    mime = file_meta.get("mimeType", "")
    fid = file_meta["id"]
    if mime in _DOWNLOAD_BLOCKS:
        with _spooled(service, fid, mime) as path:
            return _DOWNLOAD_BLOCKS[mime](path)
    if mime in _EXPORT_BLOCKS:
        chain = _EXPORT_BLOCKS[mime]
        for i, (target, fn) in enumerate(chain):
            try:
                # files.export takes no supportsAllDrives (see _fetch_text).
                raw = service.files().export(fileId=fid, mimeType=target
                                             ).execute(num_retries=_NUM_RETRIES)
            except Exception as exc:  # noqa: BLE001
                if _export_too_large(exc) and i < len(chain) - 1:
                    log.info("drive: %s export as %s too large; falling back", fid, target)
                    continue
                raise
            if fn is not None:
                return fn(_as_bytes(raw))
            text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw
            return blocks_mod.from_text(text)
    return None


def _fetch_text(service, file_meta: dict) -> str | None:
    """Return decoded text for supported types, else None (skip).

    Google Sheets are exported (_EXPORT); the plain-text family
    (text/plain, text/markdown, text/csv, TSV, JSON, HTML — _DOWNLOAD_TEXT)
    is fetched via get_media and decoded. .eml (_DOWNLOAD_BINARY) is fetched
    via get_media and run through its extractor. Images and other binary types
    return None. PDF/DOCX/PPTX/RTF and Google Docs/Slides never reach here:
    fetch_content routes them through _fetch_blocks first (2026-09-24).

    XLSX/XLS are deliberately NOT here: they are intercepted earlier by
    fetch_content's `binary_tables` dict and extracted as structured Tables
    (sync/tabular.py) rather than pre-rendered text, so they never reach this
    function. This docstring said otherwise for a while — see _DOWNLOAD_BINARY's
    note.

    Downloads are spooled to a temp file. A text download is read to at most
    FILE_TEXT_CAP + 1 characters, so fetch_content can tell a file AT the cap
    from one past it; exports stay in memory (Drive caps them at 10 MB).
    """
    mime = file_meta.get("mimeType", "")
    if mime in _EXPORT:
        # NB: files.export does NOT accept supportsAllDrives (unlike get/get_media/
        # list) — it is not in the Drive v3 discovery doc for export, so passing it
        # raises TypeError at call-build time. Shared-drive Google-native docs export
        # fine by fileId alone.
        raw = service.files().export(
            fileId=file_meta["id"], mimeType=_EXPORT[mime]
        ).execute(num_retries=_NUM_RETRIES)
    elif mime in _DOWNLOAD_TEXT:
        with _spooled(service, file_meta["id"]) as path:
            return _read_text(path, FILE_TEXT_CAP + 1)
    elif mime in _DOWNLOAD_BINARY:
        with _spooled(service, file_meta["id"]) as path:
            return _DOWNLOAD_BINARY[mime](_read_bytes(path))
    else:
        return None
    return raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw


def _note_skip(store, report: dict | None, kind: str, fid: str, mime: str, name: str) -> None:
    """Record one skipped file — either immediately (today's behaviour, when
    no `report` is given) or by tallying it into `report` for the caller to
    flush as one bounded summary row per `kind` at the end of a sync round.

    Important (review finding, post-Task-4-approval): `fetch_content` used to
    call `ingest_report.record_skip` — one `store.record_change` write — per
    skipped file. `change_log` is pruned to 500 rows and doubles as the
    user-facing change digest (dashboard.py's recent_changes); a Drive sync
    whose window contains a few hundred images would evict the entire genuine
    audit trail and fill the digest with `ingest_skip: image/png` noise, plus
    cost one write transaction per skip inside the (unbounded) fetch loop.
    Mirrors the reviewed `report=` pattern in sync/gmail.py + normalise.py's
    `_note`, adapted to key on (kind, mime) so the eventual summary can still
    say WHICH mimes were skipped, not just a bare count.
    """
    if report is None:
        ingest_report.record_skip(store, kind, fid, f"{mime} ({name})")
        return
    # Aggregating loses the per-file audit trail that the immediate-write branch
    # above keeps, and in production EVERY caller passes `report` — so without
    # this line it is no longer possible to tell from any record WHICH file was
    # skipped. Debug level: the point of the tally is that these can be
    # hundreds per round.
    log.debug("drive: %s skipped file %s (%s, %r)", kind, fid, mime, name)
    key = (kind, mime)
    report[key] = report.get(key, 0) + 1


def flush_skip_report(store, report: dict, *, source: str = "drive") -> None:
    """Turn one sync round's `fetch_content` skip tally into a small, bounded
    number of change_log rows — one per `kind` ('unsupported_mime',
    'extraction_empty', 'too_large' — over MAX_DOWNLOAD_BYTES, not fetched —
    and 'text_truncated' — indexed up to FILE_TEXT_CAP), with a per-mime breakdown in
    the detail string, instead of one row per skipped file. `report` is
    typically empty (nothing skipped) — then this is a no-op.

    `source` is the round's own identifier ("drive", or "drive:<driveId>" for a
    Shared Drive) and becomes the row's `ref_id`, mirroring sync/gmail.py's
    reviewed pattern of passing `source` there. An empty ref_id made the
    aggregated rows untraceable to the drive that produced them.
    """
    by_kind: dict[str, list[tuple[str, int]]] = {}
    for (kind, mime), count in report.items():
        by_kind.setdefault(kind, []).append((mime, count))
    for kind, mimes in sorted(by_kind.items()):
        detail = ", ".join(f"{mime}: {count}" for mime, count in sorted(mimes))
        ingest_report.record_skip(store, f"drive_{kind}", source, detail)


def fetch_content(service, file_meta: dict, *, store=None,
                  report: dict | None = None) -> Content | None:
    """Fetch one Drive file, and leave a durable trace when it yields nothing.

    Three outcomes, and they must stay distinguishable (B7 exists because they
    were not):
      - a Content with text or tables — ingest it;
      - a Content that is empty — a SUPPORTED type that extracted to nothing,
        i.e. a corrupt or image-only file worth investigating;
      - None — a type we never claimed to handle.

    A Content may also be `partial` (I9): the extractor died partway and this is
    what it had. Callers must pass that through to `upsert_file_chunks` so the
    orphan sweep is skipped.

    Types deliberately still unsupported, and now RECORDED rather than silently
    skipped: legacy .doc/.ppt, Apple .pages/.numbers/.keynote, .zip, and every
    image/audio/video format. Each needs a new dependency of doubtful value or a
    different pipeline; what changes here is that a sync no longer reports
    success while discarding them. (Legacy .xls and .eml WERE on that list and
    are now supported — extract_tables_from_xls / extract_text_from_eml, A2.)

    `report`, when passed (by a sync-round caller — see `flush_skip_report`),
    accumulates skips as {(kind, mime): count} instead of writing one
    change_log row per file immediately. Direct callers (tests, one-off
    lookups) that omit it keep today's immediate-write behaviour unchanged.
    """
    mime = file_meta.get("mimeType", "")
    fid = file_meta.get("id", "")
    name = file_meta.get("name", "")
    budget = config.sheet_char_budget(str(config.app_dir()))

    binary_tables = {
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet":
            extract_tables_from_xlsx,
        "application/vnd.ms-excel": extract_tables_from_xls,   # legacy .xls
    }
    downloaded = (mime in binary_tables or mime in _DOWNLOAD_BLOCKS
                  or mime in _DOWNLOAD_TEXT or mime in _DOWNLOAD_BINARY)
    if downloaded and _listed_size(file_meta) > MAX_DOWNLOAD_BYTES:
        log.warning("drive: %s (%s) lists %d bytes, over the %d-byte limit; "
                    "not downloaded", fid, mime, _listed_size(file_meta),
                    MAX_DOWNLOAD_BYTES)
        _note_skip(store, report, "too_large", fid, mime, name)
        return None
    try:
        content = _fetch_content(service, file_meta, mime, fid, name, budget,
                                 binary_tables, store, report)
    except _TooLarge as exc:
        log.warning("drive: %s (%s) passed the %d-byte limit while downloading "
                    "(%s); skipped", fid, mime, MAX_DOWNLOAD_BYTES, exc)
        _note_skip(store, report, "too_large", fid, mime, name)
        return None
    if content is not None and content.truncated:
        log.warning("drive: %s (%s, %r) passed the %d-char text cap; indexed "
                    "up to it", fid, mime, name, FILE_TEXT_CAP)
        _note_skip(store, report, "text_truncated", fid, mime, name)
    return content


def _listed_size(file_meta: dict) -> int:
    try:
        return int(file_meta.get("size") or 0)
    except (TypeError, ValueError):
        return 0


def _fetch_content(service, file_meta, mime, fid, name, budget, binary_tables,
                   store, report) -> Content | None:
    if mime in binary_tables:
        with _spooled(service, fid, mime) as path:
            tables = binary_tables[mime](path, char_budget=budget,
                                         file_char_cap=FILE_TEXT_CAP)
        if not tables:
            _note_skip(store, report, "extraction_empty", fid, mime, name)
        return Content(tables=tables, partial=is_partial(tables),
                       truncated=is_capped(tables))

    blocks = _fetch_blocks(service, file_meta)
    if blocks is not None:
        blocks, capped = _cap_blocks(blocks, FILE_TEXT_CAP)
        text = blocks_mod.to_text(blocks)
        if not text.strip():
            _note_skip(store, report, "extraction_empty", fid, mime, name)
            return Content(partial=is_partial(text))
        return Content(text=text, blocks=list(blocks), partial=is_partial(text),
                       truncated=capped)

    if mime in _DOWNLOAD_TEXT and tabular.is_tabular(mime):
        # CSV/TSV downloads parse straight off the spooled file (two streaming
        # passes past the budget -- tabular.tables_from_rows), so a huge export
        # is never one string in memory. Same tables as decoding it whole.
        delimiter = tabular.delimiter_for_mime(mime)
        sheet_budget = min(budget, FILE_TEXT_CAP)
        with _spooled(service, fid) as path:
            if _text_is_blank(path):
                _note_skip(store, report, "extraction_empty", fid, mime, name)
                return Content()
            tables = tabular.tables_from_rows(
                lambda: _csv_rows(path, delimiter), sheet=name or "Sheet1",
                char_budget=sheet_budget, label="csv sheet")
        capped = (sheet_budget < budget and any(t.truncated for t in tables))
        return Content(tables=tables, truncated=capped)

    text = _fetch_text(service, file_meta)
    if text is None:
        _note_skip(store, report, "unsupported_mime", fid, mime, name)
        return None
    if not text.strip():
        _note_skip(store, report, "extraction_empty", fid, mime, name)
        return Content(partial=is_partial(text))
    if tabular.is_tabular(mime):
        # Google Sheets export as text/csv, and CSV/TSV download verbatim — both
        # converge on the same Table shape as XLSX so there is ONE renderer. The
        # delimiter comes from the MIME (I4): TSV parsed with a comma collapsed
        # every row into one 300-char-truncated cell.
        return Content(tables=tabular.tables_from_csv(
            text, sheet=name or "Sheet1", char_budget=budget,
            delimiter=tabular.delimiter_for_mime(mime)))
    partial = is_partial(text)
    truncated = len(text) > FILE_TEXT_CAP
    if truncated:
        text = text[:FILE_TEXT_CAP]
    return Content(text=text, partial=partial, truncated=truncated)


# ---------------------------------------------------------------------------
# Normalisation
# ---------------------------------------------------------------------------

def normalise_drive(file_meta: dict, text: str, drive_id: str | None = None, *,
                    tables: list[Table] | None = None, folder: str = "",
                    blocks: list | None = None,
                    truncated: bool = False) -> list[Chunk]:
    """Convert Drive file metadata + text content (or structured `tables`) into
    indexable Chunks.

    doc_id format: gdrive-<file_id>-<chunk_index>.
    When drive_id is given (a true Shared Drive file), it is stamped into each
    chunk's metadata under DRIVE_ID_META_KEY so revocation can target it; My Drive
    / shared-with-me files pass drive_id=None and the key stays absent.

    `tables` (from fetch_content) routes through tabular.render_chunks instead
    of chunk_text — a spreadsheet is not prose, and character-splitting it
    orphans the header in chunk 0 (B2). `folder` (from folder_path) is stamped
    as metadata['folder_path'] for embed.contextual_prefix (C5).

    `blocks` (from fetch_content, for the structure-preserving MIMEs) routes
    through blocks.render: chunks carry `heading_trail` metadata and their
    source `spans` (the reflow coverage proof reads them). Every chunk carries
    `split_version`; block-extracted MIMEs also carry `extraction_version`.

    `truncated` (Content.truncated) stamps `text_truncated` and the cap on the
    LAST chunk only: that is where the text stops, and the last chunk's text
    changes whenever the file stops being cut, so the full-metadata rewrite
    clears it (patch_chunk_metadata only merges, so a flag on unchanged
    earlier chunks would outlive the truncation).
    """
    if not tables and not blocks and (not text or not text.strip()):
        return []

    fid = file_meta["id"]

    owner = ""
    owners = file_meta.get("owners") or []
    if owners:
        owner = owners[0].get("displayName", "")

    mime = file_meta.get("mimeType", "")
    extraction_method, content_subtype, confidence = _MIME_EXTRACTION_META.get(
        mime, ("text", "prose", 1.0)
    )

    base_meta = {
        "source_type": "gdrive",
        "chunker_version": CHUNKER_VERSION,
        "file_id": fid,
        "file_name": file_meta.get("name", "")[:200],
        "mime_type": mime[:100],
        "modified": file_meta.get("modifiedTime", ""),
        "owner": owner[:100],
        "extraction_method": extraction_method,
        "content_subtype": content_subtype,
        "confidence": confidence,
        "split_version": SPLIT_VERSION,
    }
    if blocks_mod.extraction_version(mime):
        base_meta["extraction_version"] = blocks_mod.extraction_version(mime)
    if drive_id:
        base_meta[DRIVE_ID_META_KEY] = drive_id
    if folder:
        base_meta["folder_path"] = folder[:300]
    # The generic "mcpbrain wrote this" marker any producer can stamp on a Drive
    # file (spec §1): source_class.classify reads it and classes the file a
    # brief — searchable, never evidence. Stamped only when it is exactly "1",
    # so an unrelated appProperties bag never reaches the metadata.
    if str((file_meta.get("appProperties") or {}).get("mcpbrain_generated")) == "1":
        base_meta["app_generated"] = "1"

    if tables:
        rendered = [(t, extra, [t]) for t, extra in tabular.render_chunks(
            tables, file_name=base_meta["file_name"], max_chars=tabular.CHUNK_CHARS)]
    elif blocks:
        rendered = [(r.text, r.meta, r.spans) for r in blocks_mod.render(blocks)]
    else:
        rendered = [(t, {}, [t]) for t in chunk_text(text)]

    kept = [(t, extra, spans) for t, extra, spans in rendered if has_content(t)]
    out = []
    for i, (chunk, extra, spans) in enumerate(kept):
        meta = {**base_meta, **extra, "chunk_index": i, "chunk_total": len(kept)}
        out.append(Chunk(doc_id=f"gdrive-{fid}-{i}", text=chunk,
                         content_hash=content_hash(chunk), metadata=meta,
                         spans=list(spans)))
    if truncated and out:
        out[-1].metadata.update(text_truncated=True, text_cap_chars=FILE_TEXT_CAP)
    return out


def folder_path(service, file_meta: dict, cache: dict) -> str:
    """The file's folder chain, e.g. 'Finance/Budgets'.

    C5: embed.contextual_prefix (default ON) reads metadata['folder_path'] and
    normalise_drive never wrote it. `cache` maps folder_id -> (name, parents) and
    is owned by the CALLER for a whole sync round, so a Drive with 5,000 files in
    40 folders costs 40 lookups, not 5,000. Any failure degrades to '' —
    provenance must never break a sync. Depth-capped at 8 and cycle-guarded,
    because Drive shortcuts can produce a loop.
    """
    names: list[str] = []
    parents = file_meta.get("parents") or []
    seen: set[str] = set()
    while parents and len(names) < 8:
        fid = parents[0]
        if fid in seen:
            break
        seen.add(fid)
        if fid not in cache:
            try:
                info = service.files().get(
                    fileId=fid, fields="id,name,parents",
                    supportsAllDrives=True).execute(num_retries=_NUM_RETRIES)
                cache[fid] = (info.get("name", ""), info.get("parents") or [])
            except Exception as exc:  # noqa: BLE001 — provenance is best-effort
                log.debug("folder_path: lookup failed for %s: %s", fid, exc)
                cache[fid] = ("", [])
        name, parents = cache[fid]
        if name:
            names.append(name)
    return "/".join(reversed(names))


def under_folders(service, file_meta: dict, cache: dict, folder_ids) -> bool:
    """True when any ancestor folder of the file is in `folder_ids`. Walks the
    same parent chain as folder_path, through the same caller-owned `cache`
    (folder_id -> (name, parents)), so it costs no extra lookups once
    folder_path has seen a folder. A failed lookup ends the walk (False):
    the caller's skip is for mcpbrain's own folders, which are resolved and
    reachable."""
    if not folder_ids:
        return False
    parents = file_meta.get("parents") or []
    seen: set[str] = set()
    while parents and len(seen) < 16:
        fid = parents[0]
        if fid in folder_ids:
            return True
        if fid in seen:
            return False
        seen.add(fid)
        if fid not in cache:
            try:
                info = service.files().get(
                    fileId=fid, fields="id,name,parents",
                    supportsAllDrives=True).execute(num_retries=_NUM_RETRIES)
                cache[fid] = (info.get("name", ""), info.get("parents") or [])
            except Exception as exc:  # noqa: BLE001
                log.debug("under_folders: lookup failed for %s: %s", fid, exc)
                cache[fid] = ("", [])
        parents = cache[fid][1]
    return False


def upsert_file_chunks(store, chunks: list[Chunk], *, file_id: str,
                       partial: bool = False) -> int:
    """Upsert one Drive file's chunks and delete the ones it no longer has.

    B5: doc_ids are positional (gdrive-<fid>-<i>) and every write path only ever
    upserted. When a document shrank from m chunks to n, indices n..m-1 survived
    — deleted paragraphs stayed searchable indefinitely and were re-fed to
    expansion as current content, with nothing able to detect it (no chunk
    recorded its document's total until C1).

    `partial=True` (I9, from Content.partial) means the extraction that produced
    `chunks` died PARTWAY through the document: the chunks it never reached are
    missing because of the failure, not because the document shrank. The orphan
    sweep is skipped entirely in that case — whatever WAS extracted is still
    written/updated, but nothing is deleted. Without this, a transient failure on
    sheet 3 of 5 permanently deleted sheets 3-5's previously-good chunks, and
    nothing re-triggers extraction for a file whose metadata never changes again.

    Returns the number of orphans deleted (0 when partial). `store.delete_chunks`
    also clears the matching vec_chunks and fts_chunks rows, so the stale text
    does not survive in either retrieval arm.

    A chunk whose text is byte-identical to what is already stored still has its
    METADATA refreshed. `store.upsert_chunk` short-circuits on an unchanged
    content_hash and writes nothing at all — text, embedding AND metadata — so
    without this a re-ingest of a file that re-chunks identically (most legacy
    prose: spec 2 changed empty/oversize emission and tabular routing, not prose
    boundaries) would never acquire `chunker_version`. Since
    `store.stale_chunker_file_ids` selects on exactly that field and orders by
    MIN(rowid), those files would stay in the stale set forever and
    `bin/repair.py reingest-stale --limit N` would re-fetch the same oldest N
    files on every run, burning Drive quota with zero progress while reporting
    success. `patch_chunk_metadata` MERGES the fresh metadata without touching
    content_hash or `embedded`, so nothing is spuriously re-queued for embedding
    and post-write flags (e.g. `expired`) on an unchanged chunk survive.
    """
    for c in chunks:
        if not store.upsert_chunk(c.doc_id, c.text, c.content_hash, c.metadata):
            store.patch_chunk_metadata(c.doc_id, **c.metadata)
    if partial:
        log.warning("drive: %s extracted only partially; skipping the orphan "
                    "sweep so previously-good chunks are not deleted", file_id)
        return 0
    written = {c.doc_id for c in chunks}
    orphans = [d for d in store.doc_ids_for_file(file_id) if d not in written]
    if orphans:
        log.info("drive: %s shrank; deleting %d orphaned chunk(s)",
                 file_id, len(orphans))
        store.delete_chunks(orphans)
    return len(orphans)


def list_shared_drives(service) -> list[dict]:
    """Every Shared Drive the user can see (paginated drives.list). Returns dicts
    with at least id + name. My Drive is NOT included — it has no shared cache."""
    out: list[dict] = []
    page_token = None
    while True:
        resp = service.drives().list(
            pageSize=100, fields="nextPageToken,drives(id,name)",
            pageToken=page_token,
        ).execute(num_retries=_NUM_RETRIES)
        out.extend(resp.get("drives", []))
        page_token = resp.get("nextPageToken")
        if not page_token:
            break
    return out


def _file_content_hash(file_meta: dict) -> str:
    """A cross-user-stable file-VERSION id, computable from Changes metadata alone
    (so the cache read path can key on it before extraction). Binary files carry a
    Drive md5Checksum; Google-native files (Docs/Sheets/Slides) do not, so we hash
    the monotonic `version` + modifiedTime, which is identical across installs.

    If BOTH md5Checksum and version/modifiedTime are missing/empty, there is no
    usable version signal at all — hashing the empty pair would produce a
    constant ("|") that never changes, meaning the file's cache entry would
    never invalidate even after the file's content changes (permanent silent
    staleness). Given this function's signature (no cache/store access, no
    way to signal "uncacheable" to callers without changing every call site),
    the safest choice is to force a perpetual cache miss instead: fold in a
    fresh random nonce so the returned hash can never match any previously
    (or subsequently) cached hash for this file, including one from a prior
    call with the exact same degenerate metadata. Callers keep working
    unchanged — they just always treat this file as changed and re-extract
    it, which is wasteful but never silently stale.
    """
    md5 = file_meta.get("md5Checksum")
    if md5:
        return md5
    version = file_meta.get("version") or ""
    modified = file_meta.get("modifiedTime") or ""
    if not version and not modified:
        fid = file_meta.get("id", "<unknown>")
        log.info(
            "drive: file %s has no md5Checksum, version, or modifiedTime — "
            "content hash cannot be computed; forcing a permanent cache miss "
            "for this file instead of a degenerate constant hash", fid,
        )
        raw = f"{fid}|uncacheable|{uuid.uuid4().hex}"
        return hashlib.sha256(raw.encode()).hexdigest()
    raw = f"{version}|{modified}"
    return hashlib.sha256(raw.encode()).hexdigest()


def _file_resume_key(fmeta: dict) -> str | None:
    """Resume-set key for one file: file id + a version signal, so an item
    EDITED mid-round (while its id is already in the resume set from an
    earlier budget-truncated call) is recognized as new work rather than
    silently skipped for the rest of the round (Critical bug found in
    adversarial review round 4: keying on bare id meant an edit between two
    calls in the same open round was permanently lost once the round closed
    and the cursor advanced past it — reproduced directly: an edited file's
    stored text stayed at its pre-edit content after the round closed).

    Deliberately does NOT reuse `_file_content_hash` here: that function's
    "no usable version signal at all" fallback folds in a fresh random nonce
    on every call (correct for ITS purpose — never serve a stale cache hit
    for a versionless file) but would be wrong here — a resume key that
    changes every call for the same unedited file would never re-match
    `resumed_ids`, blocking that file's round from ever closing at all. This
    instead degrades to plain id-only keying for that narrow edge case (no
    md5Checksum, no version, no modifiedTime) — matching the pre-fix
    behaviour for exactly that subset of files (an edit to a genuinely
    versionless file mid-round can still be missed) — because real Drive
    files overwhelmingly carry at least one of these fields.
    """
    fid = fmeta.get("id")
    if not fid:
        return None
    md5 = fmeta.get("md5Checksum")
    if md5:
        return f"{fid}|{md5}"
    version = fmeta.get("version") or ""
    modified = fmeta.get("modifiedTime") or ""
    if version or modified:
        return f"{fid}|{version}|{modified}"
    return fid


def _cache_first_extract_one(
    service, store, fleet_storage, drive_id, fmeta, pin,
    *, contextual_retrieval: bool = False, bulk_section=None,
    folder_cache: dict | None = None, report: dict | None = None,
    skip_folders=frozenset(),
) -> tuple[bool, tuple[str, str] | None]:
    """Cache-first extraction of ONE Shared-Drive file, shared by the delta-sync
    (handle_shared_drive_item) and backfill (backfill_shared_drive) loops.

    Sequence: compute the content-version hash; try the ingest cache; on a miss
    fetch the content, RE-CHECK the cache immediately before the expensive path
    (herd-race shrink, spec §A2 — another daemon may have just published while
    we were fetching), then normalise + upsert.

    `folder_cache` (C5) is a dict the CALLER owns for a whole sync round (see
    `folder_path`'s docstring) — a fresh `{}` is used when a caller doesn't
    pass one, but callers that want cross-file caching within a round (both
    real callers do) must pass their own. `report`, similarly caller-owned,
    accumulates `fetch_content`'s skip tally for the round instead of writing
    one change_log row per file — see `fetch_content`/`flush_skip_report`.

    `bulk_section` (Task 2 duty-cycle fix: a zero-arg context-manager factory,
    default `contextlib.nullcontext`) brackets ONLY the final local-extraction
    upsert loop below — NOT the two `ingest_cache.try_import` calls, the
    `fetch_content` call, or the `folder_path` lookup. Those are genuinely
    unbounded network I/O (a Drive-API cache-artifact download, a Drive export
    + PDF/DOCX extraction, and a folder-metadata lookup) that must never be
    held under `_bulk_lock` — an earlier version of this function put the
    caller's WHOLE call (including both of those) inside one bulk section,
    directly contradicting the same hoist-network-I/O-out-of-the-section
    principle already applied one function away in `backfill_drive`. The
    cache-HIT path's own write (inside `try_import` -> `_import_artifact`) is
    its own separate, already-atomic SQLite transaction that runs outside this
    advisory lock — a deliberate, small trade-off (cache hits are the common,
    fast case) rather than further restructuring `ingest_cache.try_import`
    itself.

    Returns (processed, miss):
      - processed is True when the file counted as processed — either a cache
        hit or a successful local extraction that yielded at least one chunk;
        False when skipped (unsupported/empty content, or no chunks produced).
      - miss is (file_id, content_hash) when we extracted locally and the
        caller must publish the artifact after embedding; None otherwise
        (cache hit or skip — nothing new to publish).

    A PARTIAL extraction (I9: the extractor died partway, so `content.partial`)
    is indexed locally but deliberately returns miss=None: the miss list is what
    gets published to the shared-drive ingest cache, and publishing a truncated
    document would propagate the truncation to every other install in the fleet
    keyed on a content hash that says it is complete — self-healing only when the
    file next changes. Locally it self-heals on the next sync of the same version;
    the fleet artifact would not. Same "don't do X for a partial" policy as the
    orphan-delete skip in upsert_file_chunks.

    Exceptions propagate; callers that need per-file isolation wrap the call.
    """
    from mcpbrain import ingest_cache

    if bulk_section is None:
        bulk_section = nullcontext
    if folder_cache is None:
        folder_cache = {}

    fid = fmeta["id"]
    # mcpbrain's own backup/fleet/escrow folders inside an ordinary team drive
    # (infra_drives.Layout.folders): never extracted, imported or published.
    if under_folders(service, fmeta, folder_cache, skip_folders):
        return False, None
    content_h = _file_content_hash(fmeta)
    if ingest_cache.try_import(store, fleet_storage, drive_id, fid, content_h, pin,
                               contextual_retrieval=contextual_retrieval,
                               mime=fmeta.get("mimeType", "")):
        return True, None
    if unchanged_reflow_owner(store, fmeta,
                              folder=lambda: folder_path(service, fmeta, folder_cache)):
        # Unchanged and stale: the reflow re-extracts it with carry-over and
        # records the pending publish itself once apply_reflow commits.
        return True, None
    content = fetch_content(service, fmeta, store=store, report=report)
    if content is None or (not content.text and not content.tables):
        if content is not None:
            with bulk_section():
                drop_emptied_native(store, fmeta, content, drive_id=drive_id)
        return False, None
    # Re-check right before extraction: another daemon may have just published.
    if ingest_cache.try_import(store, fleet_storage, drive_id, fid, content_h, pin,
                               contextual_retrieval=contextual_retrieval,
                               mime=fmeta.get("mimeType", "")):
        return True, None
    chunks = normalise_drive(fmeta, content.text, drive_id=drive_id,
                             tables=content.tables, blocks=content.blocks,
                             truncated=content.truncated,
                             folder=folder_path(service, fmeta, folder_cache))
    if not chunks:
        return False, None
    with bulk_section():
        upsert_file_chunks(store, chunks, file_id=fid, partial=content.partial)
    if content.partial:
        log.warning("drive: %s extracted only partially; NOT publishing it to "
                    "the ingest cache (a truncated artifact would propagate "
                    "fleet-wide under a complete-looking content hash)", fid)
        return True, None
    return True, (fid, content_h)


def _utc_now_iso() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).replace(tzinfo=None).isoformat()


def discover_drive(service, store, source: str = "drive", *, budget=None) -> int:
    """Page changes().list, enqueue each change, advance the cursor PER PAGE.

    No fetch, no export, no extraction -- discovery is listing only, which is
    why it is cheap enough to run to completion almost every cycle.

    Advancing per page is what removes the 0.7.123 livelock at the root:
    newStartPageToken arrives only on the feed's last page, so a round that
    could not reach it never advanced. nextPageToken is itself a valid resume
    point, so progress no longer requires finishing the feed.
    """
    cursor = store.get_cursor(source)
    if cursor is None:                      # bootstrap: start from the head
        tok = service.changes().getStartPageToken().execute(
            num_retries=_NUM_RETRIES)["startPageToken"]
        store.set_cursor(source, str(tok))
        return 0

    enqueued = 0
    page_token = cursor
    while True:
        if budget is not None and budget.expired():
            break
        resp = service.changes().list(
            pageToken=page_token, spaces="drive", includeRemoved=True,
            fields=_CHANGES_FIELDS).execute(num_retries=_NUM_RETRIES)

        items = []
        for ch in resp.get("changes", []):
            if ch.get("removed"):
                fid = ch.get("fileId")
                if fid:
                    items.append({"ref_id": fid, "version": "", "event": "remove",
                                  "modified_at": _utc_now_iso()})
                continue
            fmeta = ch.get("file") or {}
            fid = fmeta.get("id")
            if not fid:
                continue
            items.append({
                "ref_id": fid,
                "version": str(fmeta.get("version", "")),
                "event": "upsert",
                # NOT NULL: fall back to discovery time when Drive omits it.
                "modified_at": fmeta.get("modifiedTime") or _utc_now_iso(),
            })

        nxt = resp.get("nextPageToken")
        advance_to = nxt or resp.get("newStartPageToken") or page_token
        # THE invariant: this page's rows and this page's cursor, one commit.
        store.enqueue_and_advance(items, source=source, cursor=advance_to)
        enqueued += len(items)

        if not nxt:
            break
        page_token = nxt
    return enqueued


def discover_shared_drive(service, store, drive_id: str, source: str, *,
                          budget=None) -> int:
    """Page ONE Shared Drive's changes().list() and enqueue. Identical
    per-page cursor-advance invariant to discover_drive -- see that
    function's docstring for the mechanism and why it closes the livelock.

    `source` is the caller's `f"drive:{drive_id}"` cursor key -- passed in
    rather than computed here so discover_shared_drives (the fleet-wide
    caller) and any direct test both use the exact same key shape without
    duplicating the f-string.
    """
    cursor = store.get_cursor(source)
    if cursor is None:
        tok = service.changes().getStartPageToken(
            driveId=drive_id, supportsAllDrives=True).execute(
            num_retries=_NUM_RETRIES)["startPageToken"]
        store.set_cursor(source, str(tok))
        return 0

    enqueued = 0
    page_token = cursor
    while True:
        if budget is not None and budget.expired():
            break
        resp = service.changes().list(
            pageToken=page_token, driveId=drive_id,
            includeItemsFromAllDrives=True, supportsAllDrives=True,
            includeRemoved=True, fields=_CHANGES_FIELDS,
        ).execute(num_retries=_NUM_RETRIES)

        items = []
        for ch in resp.get("changes", []):
            if ch.get("removed"):
                fid = ch.get("fileId")
                if fid:
                    items.append({"ref_id": fid, "version": "", "event": "remove",
                                  "modified_at": _utc_now_iso()})
                continue
            fmeta = ch.get("file") or {}
            fid = fmeta.get("id")
            if not fid:
                continue
            items.append({
                "ref_id": fid,
                "version": str(fmeta.get("version", "")),
                "event": "upsert",
                "modified_at": fmeta.get("modifiedTime") or _utc_now_iso(),
            })

        nxt = resp.get("nextPageToken")
        advance_to = nxt or resp.get("newStartPageToken") or page_token
        store.enqueue_and_advance(items, source=source, cursor=advance_to)
        enqueued += len(items)
        if not nxt:
            break
        page_token = nxt
    return enqueued


def discover_shared_drives(service, store, *, pin, budget=None, exclude=()) -> dict:
    """Enumerate pinned Shared Drives and discover each. Per-drive failures
    are isolated -- one broken drive must not abort the others, exactly as
    today's sync_shared_drives. Drives in `exclude` (mcpbrain's own
    infrastructure drives, infra_drives.resolve) are never listed for changes.

    Deliberately does not run note_drive_presence/revocation -- that stays
    an unmigrated, per-cycle, full-enumeration concern (see this plan's
    Global Constraints).
    """
    drives = list_shared_drives(service)
    out = {}
    for d in drives:
        drive_id = d.get("id")
        if not drive_id or drive_id in exclude:
            continue
        source = f"drive:{drive_id}"
        try:
            out[drive_id] = discover_shared_drive(service, store, drive_id,
                                                  source, budget=budget)
        except Exception as exc:  # noqa: BLE001 — isolate one drive's failure
            log.warning("shared-drive discovery failed for %s (skipped): %s",
                       drive_id, exc)
            continue
        if budget is not None and budget.expired():
            break
    return out


_REFLOW_EPOCH = "1970-01-01T00:00:00"


def unchanged_reflow_owner(store, fmeta: dict, *, folder=None) -> bool:
    """True when the ordinary path must NOT re-chunk this file (final review
    I2): its stored chunks carry this exact Drive `modifiedTime` -- the source
    is unchanged, the event metadata-only (share/move/star) or a backfill
    re-walk -- AND they are either a reflow candidate (then `reflow:drive` is
    enqueued, epoch modified_at, so the carry-over keeps their enrichment) or
    already stamped by the reflow (gave_up/unsupported/source_gone: nothing to
    gain, and an upsert over reused positional ids would reset enrichment and
    delete the tail without invalidating its relations). A changed file
    (different modifiedTime) always takes the ordinary path.

    A stamped owner still gets the metadata refresh the ordinary path gives
    every content-unchanged file (upsert_file_chunks -> patch_chunk_metadata):
    file_name, modified and -- when `folder` (a zero-arg callable returning
    the folder chain, called only here) yields one -- folder_path. A
    rename/move is exactly the metadata-only event this path sees, and
    contextual_prefix renders both into the FTS text."""
    from mcpbrain import reflow
    fid = fmeta.get("id")
    modified = fmeta.get("modifiedTime") or ""
    if not fid or not modified:
        return False
    old = store.owner_chunks([f"gdrive-{fid}-"])
    if not old or any((r["metadata"] or {}).get("modified") != modified for r in old):
        return False
    if reflow.needs_reflow(old):
        store.enqueue_items([{"ref_id": fid, "event": "reflow",
                              "modified_at": _REFLOW_EPOCH}], source="reflow:drive")
        return True
    if not any((r["metadata"] or {}).get("reflow_skipped") for r in old):
        return False
    patch = {"file_name": (fmeta.get("name") or "")[:200], "modified": modified}
    path = folder() if folder is not None else None
    if path:
        patch["folder_path"] = path[:300]
    for r in old:
        md = r["metadata"] or {}
        if any(md.get(k) != v for k, v in patch.items()):
            store.patch_chunk_metadata(r["doc_id"], **patch)
    return True


_GOOGLE_NATIVE_PREFIX = "application/vnd.google-apps."


def _drop_file_chunks(store, fid: str, *, drive_id: str | None = None) -> list[str]:
    """Remove a file's chunks and take its actions/links with them (reason
    `source_gone`). Shared by the remove event and the emptied-native case.

    My Drive (`drive_id` None) has no per-drive scoping and invalidates even with
    no chunks left, since the file's actions/links may outlive its chunks (an
    earlier removal, a sweep). With a `drive_id` only chunks stamped with THIS
    drive are touched -- a file moved to another synced drive may already have
    been upserted there, and its chunks, actions and links belong to that copy
    now -- and nothing happens when none remain. Returns the removed doc ids."""
    doc_ids = store.doc_ids_for_file(fid)
    if drive_id is not None:
        doc_ids = [d for d in doc_ids
                   if ((store.get_chunk(d) or {}).get("metadata") or {}
                       ).get("drive_id") == drive_id]
        if not doc_ids:
            return []
    store.invalidate_sources_for_docs(
        doc_ids, source_ids=[fid, *doc_ids], file_ids=[fid], reason="source_gone")
    if doc_ids:
        store.delete_chunks(doc_ids)
    return doc_ids


def drop_emptied_native(store, fmeta: dict, content, *,
                        drive_id: str | None = None) -> bool:
    """A Google-native file whose CHANGED export is now empty (a doc whose text
    was replaced with images) must lose the stale chunks of text that no longer
    exists; otherwise they stay forever and the reflow holds the owner daily.

    Only when the export is complete (not partial), the mime is Google-native
    (a PDF/Office file that extracts empty is an extraction failure, not
    emptiness), and the stored chunks carry a different `modified` than the
    file's current modifiedTime. Returns True when it removed chunks."""
    fid = fmeta.get("id")
    modified = fmeta.get("modifiedTime") or ""
    if (content is None or content.partial or content.text or content.tables
            or not fid or not modified
            or not (fmeta.get("mimeType") or "").startswith(_GOOGLE_NATIVE_PREFIX)):
        return False
    stored = [d for d in store.doc_ids_for_file(fid)
              if drive_id is None or ((store.get_chunk(d) or {}).get("metadata")
                                      or {}).get("drive_id") == drive_id]
    if not stored or all(
            ((store.get_chunk(d) or {}).get("metadata") or {}).get("modified") == modified
            for d in stored):
        return False
    removed = _drop_file_chunks(store, fid, drive_id=drive_id)
    if drive_id is not None:
        store.clear_pending_publish(drive_id, fid)
    log.info("drive: %s changed and now exports empty; dropped %d stale chunk(s)",
             fid, len(removed))
    return bool(removed)


def handle_drive_item(service, store, item, *, folder_cache=None,
                      bulk_section=None, report=None) -> None:
    """Work one queued Drive item. Raises on failure so the loop backs it off."""
    bulk_section = bulk_section or nullcontext
    fid = item["ref_id"]
    if item["event"] == "remove":
        with bulk_section():
            _drop_file_chunks(store, fid)
        return
    fmeta = service.files().get(
        fileId=fid, supportsAllDrives=True,
        fields="id,name,mimeType,modifiedTime,version,parents,size,appProperties").execute(
            num_retries=_NUM_RETRIES)
    _fc = folder_cache if folder_cache is not None else {}
    if unchanged_reflow_owner(store, fmeta, folder=lambda: folder_path(service, fmeta, _fc)):
        return                      # the reflow owns it (or already stamped it)
    content = fetch_content(service, fmeta, store=store, report=report)
    if content is None or (not content.text and not content.tables):
        if content is not None:
            with bulk_section():
                drop_emptied_native(store, fmeta, content)
        return                      # unsupported/empty: done, nothing to write
    folder = folder_path(service, fmeta, folder_cache if folder_cache is not None else {})
    with bulk_section():
        chunks = normalise_drive(fmeta, content.text, tables=content.tables,
                                 blocks=content.blocks, truncated=content.truncated,
                                 folder=folder)
        upsert_file_chunks(store, chunks, file_id=fid, partial=content.partial)


def handle_shared_drive_item(service, store, item, *, fleet_storage, pin,
                             drive_id: str, contextual_retrieval: bool = False,
                             folder_cache: dict | None = None, report=None,
                             bulk_section=None, skip_folders=frozenset()):
    """Work one queued Shared Drive item. Raises on failure so the loop
    backs it off.

    ingest_cache.ImportDeferred (an in-flight enrichment unit names the file,
    or the reflow is halted) is not the file's failure: the row waits
    reflow_handler.DEFER_DELAY_S and returns queue.DEFER, attempts untouched.
    Counted as a failure it climbed the 24 h backoff (live, 2026-11-12) and
    showed in doctor as a failing item.

    The queue row (from discover_shared_drive) carries only ref_id/version/
    event/modified_at, not the full file metadata _cache_first_extract_one
    needs (mimeType, modifiedTime, version, owners, ...) to compute a
    content-version hash and extract -- so an upsert event re-fetches
    current metadata via files().get first, exactly as handle_drive_item
    (My Drive's equivalent) already does.

    On a cache MISS (the file's content wasn't already in the fleet cache
    and was extracted locally), records a pending-publish row rather than
    publishing inline -- publishing needs the chunk EMBEDDED first, and
    embedding is a separate step index_pending runs later in the same
    cycle. See this plan's design rationale for why that pending state must
    be durable rather than an in-memory return value.
    """
    from mcpbrain import ingest_cache
    bulk_section = bulk_section or nullcontext
    fid = item["ref_id"]
    if item["event"] == "remove":
        with bulk_section():
            _drop_file_chunks(store, fid, drive_id=drive_id)
        # Clear any durable pending-publish row for this file too (final-
        # review fix): a file can be extracted-with-a-miss in one cycle
        # (recording a shared_drive_pending_publish row) and then deleted
        # before its publish ever ran. Without this, publish_file returns
        # False forever for that stale row (its chunks are already gone, so
        # there's nothing to collect) -- it would retry every cycle,
        # permanently, for no benefit, and keep a dead content_hash in
        # future gc_superseded_batch keep-sets.
        store.clear_pending_publish(drive_id, fid)
        try:
            ingest_cache.remove_file_artifacts(fleet_storage, fid)
        except Exception as exc:  # noqa: BLE001 — artifact GC is best-effort
            log.info("drive: artifact GC skipped for removed file %s: %s", fid, exc)
        return

    fmeta = service.files().get(
        fileId=fid, supportsAllDrives=True,
        fields="id,name,mimeType,modifiedTime,version,parents,md5Checksum,size,owners,"
               "appProperties"
    ).execute(num_retries=_NUM_RETRIES)
    try:
        processed, miss = _cache_first_extract_one(
            service, store, fleet_storage, drive_id, fmeta, pin,
            contextual_retrieval=contextual_retrieval, bulk_section=bulk_section,
            folder_cache=folder_cache if folder_cache is not None else {},
            report=report, skip_folders=skip_folders)
    except ingest_cache.ImportDeferred as exc:
        from datetime import datetime, timedelta, timezone
        from mcpbrain.sync import queue
        from mcpbrain.sync.reflow_handler import DEFER_DELAY_S
        until = (datetime.now(timezone.utc).replace(tzinfo=None)
                 + timedelta(seconds=DEFER_DELAY_S)).isoformat()
        store.defer_sync_item(item.get("source", f"drive:{drive_id}"), fid, until)
        log.info("drive: %s waits %ds: %s", fid, DEFER_DELAY_S, exc)
        return queue.DEFER
    if miss is not None:
        file_id, content_hash = miss
        store.record_pending_publish(drive_id, file_id, content_hash)


def backfill_drive(service, store, modified_after: str,
                   modified_before: str | None = None,
                   max_files: int | None = None, bulk_section=None) -> int:
    """One-shot bounded backfill via files.list with a modifiedTime filter.

    Uses `fetch_content`, which now covers structured tables (.xlsx/.xls) and
    every other type wired into `_DOWNLOAD_TEXT`/`_DOWNLOAD_BINARY`; a type
    fetch_content doesn't handle is recorded as one bounded summary row per
    kind (see `flush_skip_report`) rather than silently skipped or written
    one row per file. Does NOT touch the changes cursor, so a call over an
    unchanged window re-tallies (and re-flushes) the same skips — matching
    backfill_gmail's equivalent per-call flush; still bounded, since it's one
    row per kind per call, not per file. Returns the number of files indexed.

    `modified_before` optionally caps the upper bound (RFC 3339 timestamp) so
    callers can walk a historical window without re-fetching newer files.
    Omit it for the original "everything since X" semantics.

    Already item-bounded by `max_files` (the progressive-backfill step caps
    this at `_BACKFILL_MAX_PER_SOURCE`, default 200) and touches no delta
    cursor, so no budget/checkpoint logic is needed — `bulk_section` (default
    `contextlib.nullcontext`) still brackets each file's writes.

    `folder_cache` (C5) is created once for this whole backfill call, not per
    file — see `folder_path`'s docstring.
    """
    if bulk_section is None:
        bulk_section = nullcontext
    q = f"modifiedTime > '{modified_after}'"
    if modified_before:
        q += f" and modifiedTime < '{modified_before}'"
    fields = ("nextPageToken, files(id,name,mimeType,modifiedTime,owners,parents,"
              "size,appProperties)")
    folder_cache: dict = {}
    skip_report: dict = {}
    page_token, processed = None, 0
    while True:
        params = {"q": q, "fields": fields, "pageSize": 100, "spaces": "drive"}
        if page_token:
            params["pageToken"] = page_token
        resp = service.files().list(**params).execute(num_retries=_NUM_RETRIES)
        for f in resp.get("files", []):
            if max_files is not None and processed >= max_files:
                flush_skip_report(store, skip_report)
                return processed
            if unchanged_reflow_owner(
                    store, f, folder=lambda f=f: folder_path(service, f, folder_cache)):
                continue
            content = fetch_content(service, f, store=store, report=skip_report)
            if content is None or (not content.text and not content.tables):
                continue
            chunks = normalise_drive(f, content.text, tables=content.tables,
                                     blocks=content.blocks, truncated=content.truncated,
                                     folder=folder_path(service, f, folder_cache))
            if chunks:
                with bulk_section():
                    upsert_file_chunks(store, chunks, file_id=f["id"],
                                       partial=content.partial)
                    processed += 1
        page_token = resp.get("nextPageToken")
        if not page_token:
            break
    flush_skip_report(store, skip_report)
    return processed


def backfill_shared_drive(service, store, drive_id, modified_after, *,
                          fleet_storage, pin, modified_before=None,
                          max_files=None, contextual_retrieval: bool = False,
                          bulk_section=None, skip_folders=frozenset()) -> dict:
    """One-shot bounded backfill for ONE Shared Drive (files.list, driveId-scoped),
    cache-first. Mirrors backfill_drive but adds Shared-Drive query flags, cache
    import/publish parity, and drive_id stamping. Does NOT touch the delta cursor.
    Returns {'processed', 'miss': [(file_id, content_hash)]}.

    Already item-bounded by `max_files` (default `_BACKFILL_MAX_PER_SOURCE`,
    200) and touches no cursor, so no budget/checkpoint logic is needed —
    `bulk_section` (default `contextlib.nullcontext`) still brackets each
    file's extraction+upsert.

    A file whose ingest-cache carry-over import raises ReflowOrphanError (a
    wrong remap was rolled back) or ingest_cache.ImportDeferred (an in-flight
    enrichment unit names the file) is logged and SKIPPED, not propagated:
    this loop has no queue row to back off, so one such raise used to abort
    the rest of the drive's backfill window and re-stall on the same file every
    cycle. The delta path (handle_shared_drive_item) still propagates both, so
    work_queue backs that one item off.
    """
    from mcpbrain import ingest_cache
    from mcpbrain.store import ReflowOrphanError
    # getattr: ImportDeferred is added by the ingest-cache carry-over work.
    import_deferred = getattr(ingest_cache, "ImportDeferred", None)

    if bulk_section is None:
        bulk_section = nullcontext
    # C5: owned by this whole backfill call, not per file — see folder_path's
    # docstring.
    folder_cache: dict = {}
    # Aggregated skip tally for this round — see flush_skip_report.
    skip_report: dict = {}
    q = f"modifiedTime > '{modified_after}'"
    if modified_before:
        q += f" and modifiedTime < '{modified_before}'"
    fields = ("nextPageToken, files(id,name,mimeType,modifiedTime,owners,"
              "md5Checksum,version,size,parents,appProperties)")
    page_token, processed = None, 0
    miss: list[tuple[str, str]] = []
    while True:
        params = {
            "q": q, "fields": fields, "pageSize": 100,
            "driveId": drive_id, "corpora": "drive",
            "includeItemsFromAllDrives": True, "supportsAllDrives": True,
        }
        if page_token:
            params["pageToken"] = page_token
        resp = service.files().list(**params).execute(num_retries=_NUM_RETRIES)
        for f in resp.get("files", []):
            if max_files is not None and processed >= max_files:
                flush_skip_report(store, skip_report, source=f"drive:{drive_id}")
                return {"processed": processed, "miss": miss}
            try:
                did_process, file_miss = _cache_first_extract_one(
                    service, store, fleet_storage, drive_id, f, pin,
                    contextual_retrieval=contextual_retrieval, bulk_section=bulk_section,
                    folder_cache=folder_cache, report=skip_report,
                    skip_folders=skip_folders)
            except ReflowOrphanError as exc:
                log.error("drive backfill %s: carry-over import of %s rolled back "
                          "(orphaned provenance); skipping it: %s",
                          drive_id, f.get("id"), exc)
                continue
            except Exception as exc:
                if import_deferred is not None and isinstance(exc, import_deferred):
                    log.info("drive backfill %s: %s deferred (%s); skipping it this round",
                             drive_id, f.get("id"), exc)
                    continue
                raise
            if did_process:
                processed += 1
            if file_miss:
                miss.append(file_miss)
        page_token = resp.get("nextPageToken")
        if not page_token:
            break
    flush_skip_report(store, skip_report, source=f"drive:{drive_id}")
    return {"processed": processed, "miss": miss}


def _reingest_one(service, store, fid, fields, folder_cache, report):
    """One file's fetch+normalise, run either inline (max_workers=1) or on a
    worker thread (max_workers>1). Returns (fid, outcome, payload):

    outcome is "missing" (payload None), "empty" (payload None), "failed"
    (payload None), or "ok" (payload = (chunks, partial)). Never touches the
    store — the caller writes (upsert_file_chunks) on its own thread, so DB
    access stays single-threaded regardless of how many workers fetch
    concurrently.

    "empty" vs "failed" is the difference between PERMANENT and RETRYABLE, and
    conflating them caused a live non-convergence loop: 465 `extraction_empty`
    change_log rows across 10 files in 41 minutes (~46 re-fetches each), every
    one still selected by stale_chunker_file_ids afterwards. A file that
    deterministically yields nothing (verified on the real store: genuinely
    EMPTY spreadsheets, which the new extractor correctly declines) must stop
    being selected; a 429/503/timeout must stay retryable.

    Isolation is per FILE: a 404 (deleted since it was chunked) counts as
    `missing` and its chunks are LEFT ALONE — removal is the delta sync's job,
    not the repair's — and any other failure counts as `failed`. One unreadable
    file in 9,351 must not end the run.
    """
    try:
        # Nested so a 404 here can be reported as `missing` (see above) while
        # any OTHER HttpError (403 permission-denied, 429 rate-limited, a
        # transient 500/503 — all realistic across a 9,351-file batch)
        # re-raises straight into the outer `except Exception` below, which is
        # what actually gives it per-file isolation. Review finding: this used
        # to `raise` out of a SIBLING try/except pair, which escaped the whole
        # function on the first non-404 HttpError and aborted the run instead
        # of moving on to the next file.
        try:
            fmeta = service.files().get(
                fileId=fid, fields=fields,
                supportsAllDrives=True).execute(num_retries=_NUM_RETRIES)
        except HttpError as exc:
            resp = getattr(exc, "resp", None)
            if resp is not None and resp.status == 404:
                log.info("reingest: %s no longer exists in Drive; leaving "
                         "its chunks for the delta sync's removal path", fid)
                return fid, "missing", None
            raise
        content = fetch_content(service, fmeta, store=store, report=report)
        if content is None or (not content.text and not content.tables):
            # Deterministic: the fetch succeeded and there is nothing in it.
            log.info("reingest: %s yielded no content", fid)
            return fid, "empty", None
        chunks = normalise_drive(
            fmeta, content.text, drive_id=fmeta.get("driveId"),
            tables=content.tables, blocks=content.blocks, truncated=content.truncated,
            folder=folder_path(service, fmeta, folder_cache))
        if not chunks:
            # Also deterministic: content was fetched but nothing in it survived
            # the has_content guard (an all-empty grid, a punctuation-only doc).
            return fid, "empty", None
        return fid, "ok", (chunks, content.partial)
    except Exception as exc:  # noqa: BLE001 — one file must not end the run
        log.warning("reingest: %s failed: %s", fid, exc)
        return fid, "failed", None


def reingest_files(service, store, file_ids, *, bulk_section=None,
                   report: dict | None = None, max_workers: int = 1,
                   service_factory=None) -> dict:
    """Re-fetch and re-chunk specific Drive files by id.

    The mechanism the repair needs and the sync layer lacked: ordinary delta
    sync (`discover_drive`/`handle_drive_item`) only sees files the Changes
    API reports as MODIFIED, and `backfill_drive` filters
    on modifiedTime — so a file whose bytes are unchanged but whose CHUNKING is
    out of date (455 spreadsheets clipped at row 200, 9,351 files extracted by
    the pre-per-type extractor) could never be revisited by either.

    Per file: files().get for fresh metadata -> fetch_content -> normalise_drive
    -> upsert_file_chunks, which replaces the file's chunks and deletes the ones
    it no longer has (B5). Touches NO cursor, so it cannot disturb delta sync and
    is safe to interrupt.

    Deliberately bypasses the ingest cache. A cache hit would hand back the
    artifact for this content hash, which is what we are trying to replace — and
    after the chunker_version bump the fingerprint no longer matches anyway (via
    `ingest_cache.effective_chunker_version`, which floors the fleet-distributed
    pin at the local CHUNKER_VERSION; the pin itself lags), so there is nothing
    to hit. Extraction is local and republishing happens through the normal sync
    path.

    Isolation is per FILE: a 404 (deleted since it was chunked) counts as
    `missing` and its chunks are LEFT ALONE — removal is the delta sync's job,
    not the repair's — and any other failure counts as `failed` and moves on.
    One unreadable file in 9,351 must not end the run.

    `max_workers` parallelizes the network-bound half (files().get + fetch_content)
    across a thread pool; `upsert_file_chunks` (the DB write) always runs on the
    calling thread, one file at a time, as results complete — no new write-
    concurrency risk, since SQLite serializes writes anyway. Requires
    `service_factory` (a zero-arg callable building a FRESH service) because
    googleapiclient's Resource wraps a stateful httplib2.Http that is not safe
    to share across threads; each worker thread builds and caches its own via a
    thread-local on first use, so a worker's earlier files reuse its own service
    rather than rebuilding one per call. Falls back to the single-threaded path
    (the `service` argument used directly, exactly as before) whenever
    `max_workers <= 1` or `service_factory` is None — the default, and what
    every existing caller/test still gets unchanged.

    Returns {"files": n_reingested, "missing": n, "failed": n, "orphans": n}.
    """
    if bulk_section is None:
        bulk_section = nullcontext
    # driveId is requested, and passed to normalise_drive below, because
    # upsert_chunk REPLACES a chunk's metadata wholesale rather than merging:
    # re-ingesting a shared-drive file without it would strip the chunk's
    # drive_id stamp, and `ingest_cache.purge_drive` finds content to delete on
    # access revocation via `store.doc_ids_for_drive` — i.e. by that exact
    # stamp. Re-ingested content would otherwise become invisible to revocation
    # and survive it indefinitely. My Drive / shared-with-me files have no
    # driveId; `.get` yields None and the key stays absent, as normalise_drive
    # already expects.
    fields = "id,name,mimeType,modifiedTime,owners,parents,driveId,size,appProperties"
    folder_cache: dict = {}
    summary = {"files": 0, "missing": 0, "empty": 0, "failed": 0, "orphans": 0}

    def _apply(fid, outcome, payload):
        if outcome == "missing":
            # Gone from Drive. The chunks are KEPT — removal is the delta sync's
            # job, and a 404 can be a permission change or a move rather than a
            # deletion — but the file must stop being SELECTED, or the repair
            # asks Drive about the same dead ids on every run. Measured on the
            # first real run: {'files': 8, 'missing': 14, 'empty': 10} left
            # exactly those 14 still selected, i.e. the same non-convergence
            # loop as the `empty` case reached through the other branch.
            #
            # Stamping touches only the repair's selector, not the data: if the
            # file reappears, the Changes API re-ingests it on its own terms; if
            # it is genuinely deleted, the delta sync's removal path deletes the
            # chunks.
            with bulk_section():
                for doc_id in store.doc_ids_for_file(fid):
                    store.patch_chunk_metadata(
                        doc_id, chunker_version=CHUNKER_VERSION,
                        reextract_missing=True)
            summary["missing"] += 1
        elif outcome == "empty":
            # The file was read successfully and holds nothing extractable. Stamp
            # the CURRENT chunker version onto the chunks it already has, so the
            # level-triggered selector stops returning it — otherwise every
            # `reingest-stale` run re-fetches it forever (measured live: ~46
            # times each across 10 files in 41 minutes, burning Drive quota and
            # evicting the 500-row change_log with skip noise).
            #
            # The existing chunks are KEPT: whatever the old extractor produced
            # is the best available content for a file the current one cannot
            # read. `reextract_empty` records why the stamp is there, so this is
            # auditable rather than indistinguishable from a successful pass.
            with bulk_section():
                for doc_id in store.doc_ids_for_file(fid):
                    store.patch_chunk_metadata(
                        doc_id, chunker_version=CHUNKER_VERSION,
                        reextract_empty=True)
            summary["empty"] += 1
        elif outcome == "failed":
            summary["failed"] += 1
        else:
            chunks, partial = payload
            with bulk_section():
                summary["orphans"] += upsert_file_chunks(
                    store, chunks, file_id=fid, partial=partial)
            summary["files"] += 1

    if max_workers <= 1 or service_factory is None:
        for fid in file_ids:
            _apply(*_reingest_one(service, store, fid, fields, folder_cache, report))
        return summary

    _local = threading.local()

    def _worker_service():
        if not hasattr(_local, "service"):
            _local.service = service_factory()
        return _local.service

    def _fetch(fid):
        return _reingest_one(_worker_service(), store, fid, fields, folder_cache, report)

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = [pool.submit(_fetch, fid) for fid in file_ids]
        for future in as_completed(futures):
            _apply(*future.result())
    return summary
