"""PDF -> Blocks: reading order (sort=True), headings by font size, ruled
tables via find_tables(), scanned pages via the tesseract fallback in
extractors (imported lazily: extractors re-exports this module).

Any change to the Blocks this returns changes chunk text for every PDF owner,
so it must come with a bump of EXTRACTION_VERSIONS["application/pdf"]."""

import logging
from collections import Counter

from mcpbrain.sync.blocks import (
    CappedBlocks,
    Heading,
    Paragraph,
    PartialBlocks,
    TableBlock,
)

log = logging.getLogger(__name__)

_HEADING_RATIO = 1.2       # span size >= 1.2x the body size reads as a heading
_HEADING_MAX_CHARS = 200


def _split_ocr_paragraphs(text: str) -> list:
    """OCR text -> Paragraphs, split on blank lines.

    Deliberately not blocks.from_text: this blank-line split is what
    extraction_version 1 shipped for OCR pages, and switching would change
    OCR chunk text fleet-wide (that needs an EXTRACTION_VERSIONS bump).
    """
    return [Paragraph(p.strip()) for p in text.split("\n\n") if p.strip()]


def _page_blocks(page):
    """(y0, item) pairs for one page in reading order, plus span sizes
    weighted by character count (for the document's body size).

    `item` is either a TableBlock or a ("_text", text, max_size) tuple to be
    classified as Heading/Paragraph once the document's body size is known
    (the body size is a whole-document statistic, so classification can't
    happen per-page).
    """
    import pymupdf

    tables = []
    try:
        for t in page.find_tables().tables:
            rows = [[("" if c is None else str(c)).strip() for c in r] for r in t.extract()]
            if rows:
                tables.append((pymupdf.Rect(t.bbox), TableBlock(rows)))
    except Exception as exc:  # noqa: BLE001 — table detection is best-effort
        log.debug("pdf: find_tables failed on page %s: %s", page.number, exc)

    out: list = []
    sizes: list = []
    d = page.get_text("dict", sort=True)
    for blk in d.get("blocks", []):
        if blk.get("type") != 0:
            continue
        x0, y0, x1, y1 = blk["bbox"]
        cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
        if any(r.x0 <= cx <= r.x1 and r.y0 <= cy <= r.y1 for r, _ in tables):
            continue  # text belongs to a table; find_tables owns it
        lines, max_size = [], 0.0
        for ln in blk.get("lines", []):
            txt = "".join(s.get("text", "") for s in ln.get("spans", []))
            for s in ln.get("spans", []):
                n = len(s.get("text", "").strip())
                sizes.extend([float(s.get("size", 0))] * max(n, 0))
                max_size = max(max_size, float(s.get("size", 0)))
            if txt.strip():
                lines.append(txt.rstrip())
        if lines:
            out.append((y0, ("_text", "\n".join(lines), max_size)))
    for r, tb in tables:
        out.append((r.y0, tb))
    out.sort(key=lambda p: p[0])
    return out, sizes


def _weighted_median(counts: Counter):
    """`sorted(values)[len(values) // 2]` for the multiset `counts`, without
    materialising one list entry per character of the document."""
    n = sum(counts.values())
    if not n:
        return 0.0
    target, seen = n // 2, 0
    for size in sorted(counts):
        seen += counts[size]
        if seen > target:
            return size
    return 0.0  # unreachable


def _release_page_resources(pymupdf) -> None:
    """Empty MuPDF's resource store after each page. It otherwise keeps every
    page's decoded images and fonts up to its 256 MB default, so a large PDF
    held ~280 MB whatever its text (measured: a 369 MB image-heavy PDF peaked
    at 332 MB RSS without this, 77 MB with it; a 45-page real PDF took the
    same time either way). Only a cache: output is unchanged."""
    try:
        pymupdf.TOOLS.store_shrink(100)
    except Exception as exc:  # noqa: BLE001 — a cache trim must never fail extraction
        log.debug("pdf: store_shrink failed: %s", exc)


def extract_blocks_from_pdf(content_bytes, *, max_read_chars: int | None = None) -> list:
    """PDF -> Blocks in reading order (`sort=True`), headings by font size,
    ruled tables via find_tables(). Scanned pages keep the tesseract fallback
    and become Paragraphs (OCR text split on blank lines). [] on open
    failure; blocks.PartialBlocks if extraction died partway.

    `content_bytes` may be the bytes or a filesystem path; MuPDF reads a path
    lazily, page by page, so a large Drive PDF is never held whole. Only page
    LENGTHS are kept for the scanned decision and font sizes are counted, not
    listed, so memory follows the extracted text, not the file.

    `max_read_chars` (None: unbounded) stops reading pages once the text layer
    read so far exceeds it; the result is then blocks.CappedBlocks. The caller
    trims to its exact cap: this only bounds the work, and is set well above
    that cap so a document under the cap is always read whole.
    """
    # Imported inside the function: extractors.py will later re-export this
    # module, so a top-level import here would cycle.
    from mcpbrain.sync.extractors import (
        _OCR_MIN_PAGE_CHARS,
        _ocr_page,
        _source,
        _tesseract_available,
        is_scanned_pdf,
    )

    try:
        import pymupdf
        path, data = _source(content_bytes)
        doc = (pymupdf.open(path, filetype="pdf") if path is not None
               else pymupdf.open(stream=data, filetype="pdf"))
    except Exception as exc:
        log.warning("pdf: open failed: %s", exc)
        return []

    out: list = []
    capped = False
    try:
        # (length, stripped length) per page: the scanned decision and the
        # per-page OCR test need nothing else from the text layer.
        lengths: list = []
        read = 0
        for page in doc:
            t = page.get_text()
            _release_page_resources(pymupdf)
            lengths.append((len(t), len(t.strip())))
            read += len(t)
            if max_read_chars is not None and read > max_read_chars:
                capped = True
                break
        scanned = is_scanned_pdf(content_bytes, page_lengths=[n for n, _ in lengths])
        if scanned and not _tesseract_available():
            log.warning(
                "pdf: looks scanned (%d pages, %d text chars) and tesseract is "
                "unavailable — returning the text layer only",
                len(lengths), sum(n for n, _ in lengths),
            )
        if capped:
            log.warning("pdf: text layer passed %d chars by page %d of %d; "
                        "the rest is not read", max_read_chars, len(lengths),
                        doc.page_count)
        per_page: list = []
        all_sizes: Counter = Counter()
        for i in range(len(lengths)):
            page = doc[i]
            if (scanned
                    and lengths[i][1] < _OCR_MIN_PAGE_CHARS
                    and _tesseract_available()):
                ocr = _ocr_page(page)
                _release_page_resources(pymupdf)
                if not ocr:
                    log.warning("pdf: OCR produced nothing for page %d", i + 1)
                per_page.append([(0.0, b) for b in _split_ocr_paragraphs(ocr or "")])
                continue
            items, sizes = _page_blocks(page)
            _release_page_resources(pymupdf)
            per_page.append(items)
            all_sizes.update(sizes)

        body = _weighted_median(all_sizes)
        heading_sizes = sorted(
            {
                round(b[2], 1)
                for items in per_page
                for _, b in items
                if isinstance(b, tuple) and body and b[2] >= body * _HEADING_RATIO
            },
            reverse=True,
        )
        for items in per_page:
            for _, b in items:
                if isinstance(b, tuple):
                    _, text, size = b
                    if (body and size >= body * _HEADING_RATIO
                            and len(text) <= _HEADING_MAX_CHARS and "\n" not in text.strip()):
                        level = (heading_sizes.index(round(size, 1)) + 1
                                 if round(size, 1) in heading_sizes else 1)
                        out.append(Heading(min(level, 6), text.strip()))
                    else:
                        out.append(Paragraph(text))
                else:
                    out.append(b)
        return CappedBlocks(out) if capped else out
    except Exception as exc:
        log.warning("pdf: extraction failed after %d blocks: %s", len(out), exc)
        return PartialBlocks(out) if out else []
    finally:
        doc.close()
