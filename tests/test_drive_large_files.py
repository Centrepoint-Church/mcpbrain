"""Large Drive files are spooled to disk and read with flat memory; extracted
text is capped per file (recorded, not silent); only a >1 GB listed size is
skipped, and a skip never deletes what is already indexed.

The fake Drive here answers googleapiclient's real MediaIoBaseDownload with
ranged GETs, so the production download loop runs end to end."""
import csv
import io
import os
import re
import tempfile
import tracemalloc

import httplib2
import openpyxl
import pymupdf
import pytest
from docx import Document
from googleapiclient.http import HttpRequest

from mcpbrain.store import Store
from mcpbrain.sync import drive, extractors, tabular
from mcpbrain.sync.blocks import to_text
from mcpbrain.sync.tabular import normalise_rows

PDF = "application/pdf"
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
XLS = "application/vnd.ms-excel"
FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures")


class _Http:
    """Answers MediaIoBaseDownload's ranged GETs from `data`."""

    def __init__(self, data, fail_after=None):
        self.data, self.calls, self.fail_after = data, 0, fail_after

    def request(self, uri, method="GET", headers=None, **kw):
        self.calls += 1
        if self.fail_after is not None and self.calls > self.fail_after:
            raise RuntimeError("simulated drop mid-download")
        m = re.match(r"bytes=(\d+)-(\d+)", (headers or {}).get("range", ""))
        first, last = (int(m.group(1)), int(m.group(2))) if m else (0, len(self.data) - 1)
        body = self.data[first:last + 1]
        return httplib2.Response({
            "status": 206,
            "content-range": f"bytes {first}-{first + len(body) - 1}/{len(self.data)}",
        }), body


class _Drive:
    """files().get_media returns a REAL HttpRequest over a fake transport;
    files().get returns `meta` (for handle_drive_item)."""

    def __init__(self, data, meta=None, fail_after=None):
        self.http = _Http(data, fail_after)
        self.meta, self.get_media_calls = meta, 0

    def files(self):
        return self

    def get_media(self, fileId, supportsAllDrives=True):
        assert supportsAllDrives is True
        self.get_media_calls += 1
        return HttpRequest(self.http, lambda resp, content: content,
                           f"https://drive.example/{fileId}?alt=media",
                           method="GET", headers={})

    def get(self, **kw):
        meta = self.meta

        class _R:
            def execute(self, num_retries=0):
                return meta
        return _R()


class _Bytes:
    """The old in-memory shape: get_media().execute() -> bytes."""

    def __init__(self, data):
        self.data = data

    def files(self):
        return self

    def get_media(self, fileId, supportsAllDrives=True):
        data = self.data

        class _R:
            def execute(self, num_retries=0):
                return data
        return _R()


@pytest.fixture
def spool_dir(tmp_path, monkeypatch):
    """Point the temp area at a private dir so leftovers are visible."""
    d = tmp_path / "spool"
    d.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(d))
    return d


@pytest.fixture
def small_chunks(monkeypatch):
    monkeypatch.setattr(drive, "_DOWNLOAD_CHUNK_BYTES", 256 * 1024)


def _meta(mime, name="f", size=None):
    m = {"id": "f1", "name": name, "mimeType": mime, "modifiedTime": "2026-01-01T00:00:00Z"}
    if size is not None:
        m["size"] = str(size)
    return m


def _pdf_bytes(pages=12):
    doc = pymupdf.open()
    for p in range(pages):
        pg = doc.new_page()
        pg.insert_text((72, 72), f"Section {p}", fontsize=18)
        for k in range(20):
            pg.insert_text((72, 110 + 14 * k), f"Line {p}.{k} for Northgate Trust", fontsize=10)
    return doc.tobytes()


def _xlsx_bytes(rows=400):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Ledger"
    ws.append(["Date", "Item", "Amount"])
    for i in range(rows):
        if i % 37 == 0:
            ws.append([])
            continue
        ws.append([f"2026-01-{i % 28 + 1:02d}", f"Item {i}", i * 1.25])
    ws.cell(row=4, column=20, value="phantom")
    wb.create_sheet("Tiny").append(["only"])
    b = io.BytesIO()
    wb.save(b)
    return b.getvalue()


def _docx_bytes(paras=60):
    d = Document()
    d.add_heading("Budget", 1)
    for i in range(paras):
        d.add_paragraph(f"Paragraph {i} " * 8)
    b = io.BytesIO()
    d.save(b)
    return b.getvalue()


def _chunks(meta, content):
    return [(c.doc_id, c.text, c.metadata) for c in drive.normalise_drive(
        meta, content.text, tables=content.tables, blocks=content.blocks,
        truncated=content.truncated)]


# --- identical output for normal files -------------------------------------

@pytest.mark.parametrize("mime,data", [
    (PDF, _pdf_bytes()),
    (XLSX, _xlsx_bytes()),
    (DOCX, _docx_bytes()),
    ("text/csv", b"\xef\xbb\xbfName,Note\r\nDana Okafor,\"two\nlines\"\r\n\r\n"
                 b"Marcus Reyes,bad \xff bytes\n,\n\"quoted\rcr\",x\n" * 50),
    ("text/tab-separated-values", b"A\tB\n" + b"".join(b"%d\tx\n" % i for i in range(300))),
    ("text/plain", b"one\r\n\r\ntwo\rthree\n\xff\xfe" * 200),
    ("text/html", b"<p>Hello &amp; world</p>\n" * 300),
], ids=["pdf", "xlsx", "docx", "csv", "tsv", "txt", "html"])
def test_streamed_download_extracts_exactly_what_bytes_did(mime, data, spool_dir,
                                                           small_chunks):
    meta = _meta(mime, name="sample")
    streamed = drive.fetch_content(_Drive(data), meta)
    in_memory = drive.fetch_content(_Bytes(data), meta)
    assert _chunks(meta, streamed) == _chunks(meta, in_memory)
    assert not streamed.truncated
    assert list(spool_dir.iterdir()) == []


def test_xls_from_a_path_matches_bytes():
    for name in ("legacy_budget.xls", "legacy_budget_typed.xls"):
        path = os.path.join(FIXTURES, name)
        data = open(path, "rb").read()
        assert (extractors.extract_tables_from_xls(path, char_budget=2_000_000)
                == extractors.extract_tables_from_xls(data, char_budget=2_000_000))


def test_pdf_from_a_path_matches_bytes(tmp_path):
    data = _pdf_bytes()
    p = tmp_path / "a.pdf"
    p.write_bytes(data)
    from mcpbrain.sync.extract_pdf import extract_blocks_from_pdf
    assert extract_blocks_from_pdf(str(p)) == extract_blocks_from_pdf(data)


def test_download_runs_in_ranged_chunks(spool_dir, monkeypatch):
    monkeypatch.setattr(drive, "_DOWNLOAD_CHUNK_BYTES", 32 * 1024)
    data = _pdf_bytes(pages=40)
    svc = _Drive(data)
    drive.fetch_content(svc, _meta(PDF))
    assert svc.http.calls == -(-len(data) // (32 * 1024)) > 1


# --- the streaming table reader --------------------------------------------

def _grid(seed, rows=300, cols=12):
    import random
    rnd = random.Random(seed)
    out = []
    for r in range(rows):
        if rnd.random() < 0.05:
            out.append([""] * rnd.randint(0, cols))
            continue
        row = [("v%d" % rnd.randint(0, 99999) if rnd.random() < 0.7 else "")
               for _ in range(rnd.randint(1, cols))]
        if rnd.random() < 0.01:
            row += [""] * 20 + ["phantom"]
        out.append(row)
    return out


@pytest.mark.parametrize("seed", range(12))
@pytest.mark.parametrize("budget", [50, 2_000, 10**9])
def test_two_pass_table_read_equals_whole_sheet_read(seed, budget):
    grid = _grid(seed, rows=[3, 300][seed % 2])
    rows = normalise_rows(grid)
    whole = tabular._budget_table("S", rows, budget, "sheet")
    streamed = tabular.tables_from_rows(lambda: iter(grid), sheet="S",
                                        char_budget=budget, spill_chars=0)
    assert streamed == whole


def test_two_pass_handles_the_no_supported_column_fallback():
    grid = [["a"], ["", "b"], ["", "", "c"]]   # no column reaches support 2
    assert (tabular.tables_from_rows(lambda: iter(grid), sheet="S", char_budget=99,
                                     spill_chars=0)
            == tabular._budget_table("S", normalise_rows(grid), 99, "sheet"))


# --- flat memory -------------------------------------------------------------

def _peak(fn):
    tracemalloc.start()
    try:
        out = fn()
        return tracemalloc.get_traced_memory()[1], out
    finally:
        tracemalloc.stop()


def _csv_export(rows):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["id", "name", "desc", "amount"])
    for i in range(rows):
        w.writerow([i, f"Name {i}", "lorem ipsum dolor sit amet", i * 3])
    return buf.getvalue().encode()


def test_large_csv_is_read_with_flat_memory(spool_dir, small_chunks, monkeypatch):
    """Peak traced memory stays put while the file grows 4x, and is a fraction
    of the file; decoding it whole (the old path) costs more than the file."""
    monkeypatch.setattr("mcpbrain.config.sheet_char_budget", lambda home: 50_000)
    meta = _meta("text/csv", name="export.csv")
    small, big = _csv_export(25_000), _csv_export(100_000)        # ~1.2 / ~5 MB

    peak_small, _ = _peak(lambda: drive.fetch_content(_Drive(small), meta))
    peak_big, got = _peak(lambda: drive.fetch_content(_Drive(big), meta))
    old_big, _ = _peak(lambda: tabular.tables_from_csv(
        big.decode("utf-8", errors="replace"), sheet="export.csv", char_budget=50_000))

    assert peak_big < 1.3 * peak_small
    assert peak_big < len(big) / 2 < old_big
    t = got.tables[0]
    assert t.truncated and t.rows_total == 100_000


def _xlsx_export(tmp_path, rows):
    wb = openpyxl.Workbook(write_only=True)
    ws = wb.create_sheet("Big")
    ws.append(["id", "name", "desc", "amount"])
    for i in range(rows):
        ws.append([i, f"Name {i}", "lorem ipsum dolor sit amet", i * 3])
    p = tmp_path / f"big{rows}.xlsx"
    wb.save(p)
    return p.read_bytes()


def test_large_xlsx_is_read_with_flat_memory(spool_dir, small_chunks, monkeypatch, tmp_path):
    """Rows past the budget are counted, never held. openpyxl still loads the
    workbook's shared-strings table whole (here every name is unique, so it
    grows with the file); that is the remaining non-flat part."""
    monkeypatch.setattr("mcpbrain.config.sheet_char_budget", lambda home: 20_000)
    big = _xlsx_export(tmp_path, 16_000)

    peak_big, got = _peak(lambda: drive.fetch_content(_Drive(big), _meta(XLSX)))
    old_big, _ = _peak(lambda: _old_xlsx(big, 20_000))

    assert peak_big * 2 < old_big
    t = got.tables[0]
    assert t.truncated and t.rows_total == 16_000


def _old_xlsx(data, budget):
    """The pre-streaming read: the whole sheet as one grid, then normalised."""
    wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    raw = [[str(c) if c is not None else "" for c in row]
           for row in wb["Big"].iter_rows(values_only=True)]
    wb.close()
    return tabular._budget_table("Big", normalise_rows(raw), budget, "sheet")


# --- the per-file text cap ---------------------------------------------------

def test_text_over_the_cap_is_cut_and_recorded(spool_dir, monkeypatch):
    monkeypatch.setattr(drive, "FILE_TEXT_CAP", 1_000)
    meta = _meta("text/plain", name="notes.txt")
    report: dict = {}
    content = drive.fetch_content(_Drive(("word " * 2_000).encode()), meta, report=report)
    assert content.truncated and len(content.text) == 1_000 and not content.partial
    assert report == {("text_truncated", "text/plain"): 1}
    chunks = drive.normalise_drive(meta, content.text, truncated=True)
    assert chunks[-1].metadata["text_truncated"] is True
    assert chunks[-1].metadata["text_cap_chars"] == 1_000
    assert all("text_truncated" not in c.metadata for c in chunks[:-1])


def test_text_at_the_cap_is_not_truncated(spool_dir, monkeypatch):
    monkeypatch.setattr(drive, "FILE_TEXT_CAP", 1_000)
    report: dict = {}
    content = drive.fetch_content(_Drive(b"x" * 1_000), _meta("text/plain"), report=report)
    assert not content.truncated and len(content.text) == 1_000 and report == {}


def test_block_documents_are_cut_at_the_cap(spool_dir, monkeypatch):
    monkeypatch.setattr(drive, "FILE_TEXT_CAP", 500)
    report: dict = {}
    content = drive.fetch_content(_Drive(_docx_bytes()), _meta(DOCX), report=report)
    assert content.truncated and not content.partial
    assert len(content.text) <= 500 and content.text.startswith("Budget")
    assert report == {("text_truncated", DOCX): 1}


def test_pdf_stops_reading_pages_past_the_read_limit(monkeypatch, tmp_path):
    from mcpbrain.sync.blocks import CappedBlocks
    from mcpbrain.sync.extract_pdf import extract_blocks_from_pdf
    p = tmp_path / "a.pdf"
    p.write_bytes(_pdf_bytes(pages=30))
    blocks = extract_blocks_from_pdf(str(p), max_read_chars=2_000)
    whole = extract_blocks_from_pdf(str(p))
    assert isinstance(blocks, CappedBlocks) and extractors.is_capped(blocks)
    assert 0 < len(to_text(blocks)) < len(to_text(whole))
    assert not extractors.is_capped(whole)


def test_workbook_cap_spans_sheets(spool_dir, monkeypatch):
    monkeypatch.setattr(drive, "FILE_TEXT_CAP", 3_000)
    wb = openpyxl.Workbook()
    for s in range(4):
        ws = wb.active if s == 0 else wb.create_sheet()
        ws.title = f"S{s}"
        ws.append(["a", "b"])
        for i in range(100):
            ws.append([f"value {i}", i])
    b = io.BytesIO()
    wb.save(b)
    report: dict = {}
    content = drive.fetch_content(_Drive(b.getvalue()), _meta(XLSX), report=report)
    assert content.truncated and not content.partial
    assert sum(len(c) + 1 for t in content.tables for r in [t.header, *t.rows]
               for c in r) <= 3_000
    assert len(content.tables) < 4 or content.tables[-1].truncated
    assert report == {("text_truncated", XLSX): 1}


# --- the 1 GB safety limit and what a skip must not do -------------------------

def test_listed_size_over_the_limit_is_skipped_without_downloading(spool_dir):
    svc = _Drive(b"%PDF")
    report: dict = {}
    got = drive.fetch_content(svc, _meta(PDF, size=(1 << 30) + 1), report=report)
    assert got is None and svc.get_media_calls == 0
    assert report == {("too_large", PDF): 1}


def test_unsupported_types_keep_their_own_skip_reason(spool_dir):
    report: dict = {}
    assert drive.fetch_content(_Drive(b""), _meta("video/mp4", size=5 << 30),
                               report=report) is None
    assert report == {("unsupported_mime", "video/mp4"): 1}


def test_download_past_the_limit_is_stopped(spool_dir, small_chunks, monkeypatch):
    monkeypatch.setattr(drive, "MAX_DOWNLOAD_BYTES", 300 * 1024)
    data = b"x" * (2 * 1024 * 1024)
    svc = _Drive(data)
    report: dict = {}
    assert drive.fetch_content(svc, _meta("text/plain"), report=report) is None
    assert report == {("too_large", "text/plain"): 1}
    assert svc.http.calls <= 2
    assert list(spool_dir.iterdir()) == []


def test_a_too_large_skip_keeps_existing_chunks(tmp_path, spool_dir):
    store = Store(tmp_path / "b.sqlite3", dim=4)
    store.init()
    meta = _meta(PDF, name="r.pdf")
    content = drive.fetch_content(_Drive(_pdf_bytes()), meta)
    chunks = drive.normalise_drive(meta, content.text, blocks=content.blocks)
    drive.upsert_file_chunks(store, chunks, file_id="f1")
    before = store.doc_ids_for_file("f1")
    assert before

    grown = {**meta, "size": str((1 << 30) + 1), "modifiedTime": "2026-02-01T00:00:00Z"}
    drive.handle_drive_item(_Drive(b"", meta=grown), store,
                            {"ref_id": "f1", "event": "upsert"}, report={})
    assert store.doc_ids_for_file("f1") == before


# --- temp files never outlive the fetch ------------------------------------

def test_temp_file_removed_when_the_extractor_raises(spool_dir, monkeypatch):
    def boom(_path):
        assert os.path.exists(_path)
        raise RuntimeError("extractor blew up")
    monkeypatch.setitem(drive._DOWNLOAD_BLOCKS, PDF, boom)
    with pytest.raises(RuntimeError):
        drive.fetch_content(_Drive(_pdf_bytes()), _meta(PDF))
    assert list(spool_dir.iterdir()) == []


def test_temp_file_removed_when_the_download_fails(spool_dir, small_chunks):
    data = b"y" * (1024 * 1024)
    with pytest.raises(RuntimeError, match="simulated drop"):
        drive.fetch_content(_Drive(data, fail_after=1), _meta("text/plain"))
    assert list(spool_dir.iterdir()) == []


def test_sweep_orphan_downloads_removes_only_stale_drive_temp_files(tmp_path):
    """A daemon killed mid-download skips _spooled's finally; the sweep the
    daemon runs beside the snapshot sweep removes those files once stale."""
    import os
    import time as _time

    from mcpbrain.sync.drive import sweep_orphan_downloads

    old = tmp_path / "mcpbrain-drive-abc.pdf"
    fresh = tmp_path / "mcpbrain-drive-def.xlsx"
    other = tmp_path / "mcpbrain-snap-xyz"
    unrelated = tmp_path / "someone-else.pdf"
    for f in (old, fresh, unrelated):
        f.write_bytes(b"x")
    other.mkdir()
    past = _time.time() - 7200
    for f in (old, unrelated, other):
        os.utime(f, (past, past))

    assert sweep_orphan_downloads(tmp_path, max_age_s=3600) == 1
    assert not old.exists()
    assert fresh.exists() and unrelated.exists() and other.exists()
    assert sweep_orphan_downloads(tmp_path / "missing", max_age_s=3600) == 0
