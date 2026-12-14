"""Binary file text extractors for Drive sync.

Handles: PDF (text layer + optional OCR), DOCX (paragraphs + tables), XLSX/XLS
(structured tables, unbounded rows within a char budget — see tabular.py),
PPTX (slide text + tables), EML (headers + body as prose). All imports are
lazy so the module loads even if a dependency is missing — failed extractions
return "" (or [] for the tabular extractors), and now always log a warning
naming the extractor and the failure (B7): a corrupt file and an unsupported
one used to be indistinguishable, both silently yielding nothing.

Scanned/image-only PDFs are OCR'd page-by-page via the standalone `tesseract`
CLI (render page → PNG → `tesseract … stdout`). This deliberately does NOT use
pymupdf's built-in get_textpage_ocr, which needs MuPDF compiled with Tesseract
integration + TESSDATA_PREFIX — the pip wheel usually isn't, so it fails on a
plain `brew install tesseract`. The CLI path works with any tesseract install.
tesseract is an optional external binary (NOT a pip dependency); if it is absent,
image-only PDFs degrade gracefully to whatever text layer exists ('' when none),
but that degradation is now logged (A5) instead of silent.
"""

import io
import logging
import os
import shutil
import subprocess
import tempfile

from mcpbrain.sync.blocks import to_text
# Structure-preserving extractors (2026-09-24) live in their own modules and are
# re-exported here. extract_pdf imports this module's OCR helpers INSIDE its
# function, so importing it at module top here does not cycle.
from mcpbrain.sync.extract_office import (  # noqa: F401  (re-export)
    extract_blocks_from_docx,
    extract_blocks_from_pptx,
)
from mcpbrain.sync.extract_pdf import extract_blocks_from_pdf  # noqa: F401
from mcpbrain.sync.rtf import extract_blocks_from_rtf  # noqa: F401
from mcpbrain.sync.tabular import Table, tables_from_rows

log = logging.getLogger(__name__)

_OCR_MIN_PAGE_CHARS = 20   # a page with fewer real chars is treated as image-only
_OCR_DPI = 200             # render resolution for OCR (quality vs speed)


# ---------------------------------------------------------------------------
# Partial-result signalling (I9)
# ---------------------------------------------------------------------------

class PartialTables(list):
    """`list[Table]` from an extraction that FAILED PARTWAY through the document.

    The multi-sheet/multi-slide extractors below deliberately keep whatever they
    had accumulated when an exception hit mid-iteration — better than nothing.
    But drive.upsert_file_chunks reads a SHORT chunk list as evidence that the
    document SHRANK and deletes the "orphaned" higher-index chunks (B5). So a
    transient failure on sheet 3 of 5 permanently deleted sheets 3-5's
    previously-good chunks, and nothing re-triggers extraction for a file whose
    metadata never changes again — a logged warning turned into irreversible
    content loss.

    A list/str SUBCLASS rather than a tuple or a wrapper dataclass: it compares
    and behaves exactly like the plain result, so every existing caller and test
    is untouched, and the one caller that needs to know asks `is_partial()`.
    """


class PartialText(str):
    """As PartialTables, for the text-returning extractors."""


def is_partial(result) -> bool:
    """True when `result` came from an extraction that died partway (see
    PartialTables). False for a complete result, and for None."""
    return isinstance(result, (PartialTables, PartialText))


class CappedTables(list):
    """`list[Table]` from a workbook whose extraction STOPPED at the per-file
    character cap (`file_char_cap`): complete up to the cap, deliberately
    nothing after it. Not partial -- the cut is deterministic, so the orphan
    sweep and the ingest cache treat it as the document's content. Drive reads
    `is_capped` to record the truncation instead of hiding it."""


def is_capped(result) -> bool:
    """True when `result` stopped at a per-file text cap (CappedTables /
    blocks.CappedBlocks)."""
    from mcpbrain.sync.blocks import CappedBlocks
    return isinstance(result, (CappedTables, CappedBlocks))


# ---------------------------------------------------------------------------
# PDF
# ---------------------------------------------------------------------------

def _is_scanned_pages(pages: list[str], chars_per_page_threshold: int = 50) -> bool:
    """The scanned/image-only decision, from already-extracted page text.

    Split out so the decision is computed ONCE per document (I7): extract_text_from_pdf
    already has every page's text and used to call is_scanned_pdf, which opened a
    SECOND pymupdf document and re-extracted all of it — doubling the cost of the
    corpus's most expensive extractor on every PDF, forever.
    """
    return _is_scanned_lengths([len(p or "") for p in pages], chars_per_page_threshold)


def _is_scanned_lengths(lengths: list[int], chars_per_page_threshold: int = 50) -> bool:
    """`_is_scanned_pages` from per-page text LENGTHS, so a large PDF's
    decision does not need every page's text held at once."""
    if not lengths:
        return False
    return (sum(lengths) / len(lengths)) < chars_per_page_threshold


def is_scanned_pdf(content_bytes: bytes, *, chars_per_page_threshold: int = 50,
                   pages: list[str] | None = None,
                   page_lengths: list[int] | None = None) -> bool:
    """True when a PDF looks scanned/image-only (avg text-layer chars/page is low).

    Mirrors ops-brain's pdf_scanned_check. Used to decide whether OCR is worth
    attempting; returns False on any open error (caller falls back to text layer).

    `pages`, when given, is the document's already-extracted per-page text: the
    decision is made from it directly and `content_bytes` is never opened (I7).
    The DECISION is identical either way — both paths reduce to
    _is_scanned_pages over the same page text. `page_lengths` (each page's
    text length) is the same decision without the text.
    """
    if page_lengths is not None:
        return _is_scanned_lengths(page_lengths, chars_per_page_threshold)
    if pages is not None:
        return _is_scanned_pages(pages, chars_per_page_threshold)
    try:
        import pymupdf
        doc = pymupdf.open(stream=content_bytes, filetype="pdf")
    except Exception as exc:
        log.debug("is_scanned_pdf: open failed: %s", exc)
        return False
    try:
        return _is_scanned_pages([page.get_text() or "" for page in doc],
                                 chars_per_page_threshold)
    except Exception as exc:
        log.debug("is_scanned_pdf: detection failed: %s", exc)
        return False
    finally:
        doc.close()


def extract_text_from_pdf(content_bytes: bytes) -> str:
    """PDF as flat text: `to_text` over the structure-preserving block extractor
    (sync/extract_pdf.py, 2026-09-24). Reading order, headings, ruled tables and
    the per-page OCR fallback all live there now; this is the flat-string view
    for callers that want text only. PartialBlocks -> PartialText."""
    return to_text(extract_blocks_from_pdf(content_bytes))


def _ocr_page(page) -> str:
    """Render one pymupdf page to PNG and OCR it via the tesseract CLI.

    Returns the recognised text, or '' on any failure (missing binary, render
    error, non-zero exit, timeout). Never raises — OCR is best-effort.
    """
    tess = _tesseract_bin()
    if not tess:
        return ""
    try:
        png = page.get_pixmap(dpi=_OCR_DPI).tobytes("png")
    except Exception as exc:
        log.debug("ocr: page render failed: %s", exc)
        return ""
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
            f.write(png)
            tmp = f.name
        proc = subprocess.run(
            [tess, tmp, "stdout", "-l", "eng"],
            capture_output=True, text=True, timeout=120,
        )
        return (proc.stdout or "").strip() if proc.returncode == 0 else ""
    except Exception as exc:
        log.debug("ocr: tesseract invocation failed: %s", exc)
        return ""
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass


# Common absolute locations checked in addition to PATH. The daemon runs under
# launchd/systemd with a MINIMAL PATH that usually excludes Homebrew, so
# shutil.which("tesseract") alone would miss a `brew install`ed binary.
_TESSERACT_FALLBACK_PATHS = (
    "/opt/homebrew/bin/tesseract",   # Apple Silicon Homebrew
    "/usr/local/bin/tesseract",      # Intel Homebrew
    "/usr/bin/tesseract",            # Linux distro packages
)

_tesseract_cache = None  # cached resolved path (str) or "" when absent


def _tesseract_bin() -> str:
    """Resolve the tesseract binary: PATH first, then known install locations.

    Returns the path, or '' if not found. Cached. The fallback paths matter
    because the daemon's launchd/systemd PATH typically omits Homebrew dirs.
    Set TESSERACT_BIN to override explicitly.
    """
    global _tesseract_cache
    # Read the global ONCE into a local, and return from that snapshot in both
    # branches. ocr.tesseract_available() busts this cache (sets it to None) to
    # force a fresh resolve, and since the OCR-setup cadence it now runs on lives
    # in the long-lived daemon alongside extraction threads, a re-read on the way
    # out could in principle return None for a path this call just resolved.
    # Measured, that interleaving is not actually reachable — the window is one
    # bytecode boundary and 300k calls under setswitchinterval(1e-9) never hit it
    # — so this is not a bug fix; it just makes the invariant local and obvious
    # rather than something a future reader has to re-derive.
    cached = _tesseract_cache
    if cached is None:
        env = os.environ.get("TESSERACT_BIN", "")
        found = env or shutil.which("tesseract") or ""
        if not found:
            for p in _TESSERACT_FALLBACK_PATHS:
                if os.path.exists(p):
                    found = p
                    break
        _tesseract_cache = found
        return found
    return cached


def _tesseract_available() -> bool:
    return bool(_tesseract_bin())


# ---------------------------------------------------------------------------
# DOCX
# ---------------------------------------------------------------------------

def extract_text_from_docx(content_bytes: bytes) -> str:
    """DOCX as flat text: `to_text` over extract_blocks_from_docx (tables in
    place, merged cells once, headers/footers and text boxes included)."""
    return to_text(extract_blocks_from_docx(content_bytes))


# ---------------------------------------------------------------------------
# XLSX / XLS (structured tables — see mcpbrain.sync.tabular)
# ---------------------------------------------------------------------------

def _table_chars(t: Table) -> int:
    return sum(len(c) + 1 for row in [t.header, *t.rows] for c in row)


def _source(src):
    """(path, bytes): exactly one is set. Extractors take either a filesystem
    path (a Drive download spooled to disk, read lazily) or the bytes."""
    if isinstance(src, (bytes, bytearray, memoryview)):
        return None, bytes(src)
    return os.fspath(src), None


def _workbook_tables(sheets, char_budget: int, file_char_cap: int | None,
                     kind: str) -> list[Table]:
    """Shared .xlsx/.xls loop. `sheets` yields (name, rows_factory).

    `file_char_cap` bounds the whole workbook: each sheet's budget is the
    smaller of `char_budget` and what the file has left, and sheets after the
    cap is spent are not read. Only a workbook whose non-empty cells exceed the
    cap is affected, and it comes back as CappedTables. None (Gmail
    attachments, which are size-capped on download) keeps the per-sheet budget
    alone."""
    tables: list[Table] = []
    used, capped = 0, False
    try:
        for name, rows_factory in sheets:
            budget = char_budget
            if file_char_cap is not None:
                left = file_char_cap - used
                if left <= 0:
                    capped = True
                    log.warning("%s: file text cap %d reached; sheets from %r on "
                                "not read", kind, file_char_cap, name)
                    break
                budget = min(char_budget, left)
            got = tables_from_rows(rows_factory, sheet=name, char_budget=budget)
            if got and got[0].truncated and budget < char_budget:
                capped = True
            tables.extend(got)
            used += sum(_table_chars(t) for t in got)
    except Exception as exc:
        log.warning("%s: extraction failed after %d sheets: %s", kind, len(tables), exc)
        return PartialTables(tables)   # I9 — see PartialTables
    return CappedTables(tables) if capped else tables


def extract_tables_from_xlsx(content_bytes, *, char_budget: int,
                             file_char_cap: int | None = None) -> list[Table]:
    """Read every sheet as a `Table`.

    Replaces extract_text_from_xlsx. Deliberately does NOT render: chunk
    boundaries are decided by tabular.render_chunks, so each chunk can repeat
    the header rather than orphaning it in chunk 0 (B2).

    `content_bytes` may be the bytes or a path. From a path openpyxl's
    read_only mode streams rows off disk, and tabular.tables_from_rows keeps
    only the budget's worth of rows, so memory stays flat however large the
    workbook. A mid-iteration failure returns the sheets read so far as
    `PartialTables` (I9) so the caller does not mistake the short result for
    a shrunk document.
    """
    path, data = _source(content_bytes)
    try:
        import openpyxl
        wb = openpyxl.load_workbook(path if path is not None else io.BytesIO(data),
                                    read_only=True, data_only=True)
    except Exception as exc:
        log.warning("xlsx: workbook open failed: %s", exc)
        return []

    def _rows(ws):
        return lambda: ([str(c) if c is not None else "" for c in row]
                        for row in ws.iter_rows(values_only=True))

    try:
        return _workbook_tables(((n, _rows(wb[n])) for n in wb.sheetnames),
                                char_budget, file_char_cap, "xlsx")
    finally:
        wb.close()


def _xls_cell_to_str(cell, datemode: int) -> str:
    """Render one xlrd cell as a string, honouring its Excel type.

    `sheet.row_values(r)` (the naive approach) returns raw Python floats for
    both numbers AND dates — a date comes back as an Excel serial number like
    45352.0, and a whole-number amount comes back as 500.0 with a spurious
    trailing '.0'. Both are real defects for "budgets, ledgers and risk
    assessments" (the stated reason this format was added at all), not
    cosmetic: a date column full of 5-digit serials is unusable, and every
    integral amount picks up a fake decimal. `cell.ctype` distinguishes them.
    """
    import xlrd

    if cell.ctype == xlrd.XL_CELL_EMPTY or cell.value in (None, ""):
        return ""
    if cell.ctype == xlrd.XL_CELL_DATE:
        try:
            dt = xlrd.xldate_as_datetime(cell.value, datemode)
        except (xlrd.XLDateError, ValueError, OverflowError) as exc:
            log.debug("xls: bad date serial %r: %s", cell.value, exc)
            return str(cell.value)
        if (dt.hour, dt.minute, dt.second, dt.microsecond) == (0, 0, 0, 0):
            return dt.date().isoformat()
        return dt.isoformat(sep=" ")
    if cell.ctype == xlrd.XL_CELL_NUMBER:
        v = cell.value
        return str(int(v)) if v == int(v) else str(v)
    if cell.ctype == xlrd.XL_CELL_BOOLEAN:
        return "TRUE" if cell.value else "FALSE"
    return str(cell.value)


def extract_tables_from_xls(content_bytes, *, char_budget: int,
                            file_char_cap: int | None = None) -> list[Table]:
    """Legacy .xls via xlrd, yielding the same `Table` shape as .xlsx.

    A2: .xls was dropped entirely. Declining a spreadsheet format is not
    defensible after B1 — budgets, ledgers and risk assessments are the
    highest-value tabular content in the corpus — and xlrd 2.0 exists precisely
    for this format (it dropped .xlsx, which openpyxl handles).

    `content_bytes` may be the bytes or a path; from a path xlrd maps the file
    and loads one sheet at a time (`on_demand`), releasing each after use.
    BIFF8 caps a sheet at 65,536 rows, so a loaded sheet is itself bounded.
    """
    path, data = _source(content_bytes)
    try:
        import xlrd
        book = (xlrd.open_workbook(path, on_demand=True) if path is not None
                else xlrd.open_workbook(file_contents=data))
    except Exception as exc:
        log.warning("xls: workbook open failed: %s", exc)
        return []

    def _sheets():
        for i in range(book.nsheets):
            sheet = book.sheet_by_index(i)
            yield sheet.name, (lambda s=sheet: (
                [_xls_cell_to_str(s.cell(r, c), book.datemode) for c in range(s.ncols)]
                for r in range(s.nrows)))
            if path is not None:
                book.unload_sheet(i)

    try:
        return _workbook_tables(_sheets(), char_budget, file_char_cap, "xls")
    finally:
        if path is not None:
            book.release_resources()


def extract_text_from_eml(content_bytes: bytes) -> str:
    """A .eml file's headers and body as prose.

    A2: .eml files in Drive were dropped. Stdlib `email` parses them with no new
    dependency. Deliberately extracted as a PROSE DOCUMENT rather than turned
    into a synthetic Gmail thread: a Drive file is not a mailbox message, and
    minting message_id/thread_id for it would put a second, unauthoritative
    identity into the same namespace the real Gmail sync owns.
    """
    try:
        from email import policy
        from email.parser import BytesParser
        msg = BytesParser(policy=policy.default).parsebytes(content_bytes)
    except Exception as exc:
        log.warning("eml: parse failed: %s", exc)
        return ""
    try:
        head = [f"{h}: {msg.get(h, '')}" for h in ("From", "To", "Cc", "Subject", "Date")
                if msg.get(h)]
        body = msg.get_body(preferencelist=("plain", "html"))
        text = body.get_content() if body is not None else ""
        if body is not None and body.get_content_type() == "text/html":
            from mcpbrain.sync.normalise import strip_html
            text = strip_html(text)
        return "\n".join(head) + "\n\n" + (text or "").strip()
    except Exception as exc:
        log.warning("eml: extraction failed: %s", exc)
        return ""


def extract_text_from_pptx(content_bytes: bytes) -> str:
    """PPTX as flat text: `to_text` over extract_blocks_from_pptx (one
    'Slide N[: title]' heading per slide, grouped shapes, tables, notes)."""
    return to_text(extract_blocks_from_pptx(content_bytes))
