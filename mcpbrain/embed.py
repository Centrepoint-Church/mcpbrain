import sys
import threading

_BGE_Q = "Represent this sentence for searching relevant passages: "
_ORG_SENTINELS = frozenset(("unknown", "external", ""))

_EMBEDDER_DIMS = {"bge-small": 384}


def embedder_dim(kind: str = "bge-small") -> int:
    """Return the vector dimension for an embedder *kind* without loading it.

    The daemon needs the dim to open the Store, but loading the ONNX model just
    to read a constant would force onnxruntime at startup — the exact thing the
    lazy-embedder work removes. Keep this a pure dict lookup (no fastembed import).
    """
    try:
        return _EMBEDDER_DIMS[kind]
    except KeyError:
        raise ValueError(f"unknown embedder {kind!r}")


# ---------------------------------------------------------------------------
# Contextual prefix — prepended to PASSAGES only, never to queries.
# Ported from the main server's src/embedder.py (lines 99-164).
# Adds provenance text so the passage embedding carries source context.
# The query path (embed_query / _BGE_Q instruction) is NOT touched here.
# ---------------------------------------------------------------------------

# The BGE window is 512 tokens ~ 2,000 characters. Defined here (not in index.py)
# so embed_chunk_passages can default to it without a circular import;
# index.EMBED_WINDOW_CHARS re-exports it.
EMBED_WINDOW_CHARS = 2000
_MIN_PIECE_CHARS = 200


def passage_over_window(text: str, metadata, *, use_prefix: bool,
                        window: int = EMBED_WINDOW_CHARS) -> bool:
    """True when the passage this chunk is embedded as -- `contextual_prefix(
    metadata) + text` when use_prefix, else the raw text -- is longer than
    `window`. The ONE measure of "over the window": the embedder splits on it,
    the heal resets on it, doctor counts on it and a cache import re-embeds on
    it, so they cannot disagree about which chunks are oversize."""
    plen = len(contextual_prefix(metadata if isinstance(metadata, dict) else {})) \
        if use_prefix else 0
    return len(text) + plen > window


def _even_pieces(text: str, budget: int) -> list[str]:
    """Split `text` losslessly into the fewest pieces of at most `budget` chars,
    as evenly sized as the lossless break points allow.

    A greedy `split_lossless(text, budget)` makes a just-over-budget text one
    full piece plus a tiny tail; averaged, that tail (mostly prefix) would get
    half the vector. So aim for n = ceil(len/budget) pieces and use the
    SMALLEST per-piece cap in [ceil(len/n), budget] that still yields n pieces
    (a lossless boundary can push the count up at a tight cap). If no cap does,
    the break points force more pieces: try n + 1. Every piece is <= budget,
    because split_lossless never exceeds its cap."""
    from mcpbrain.chunking import split_lossless
    n = max(1, -(-len(text) // budget))
    while True:
        lo, hi = -(-len(text) // n), budget
        if lo > hi:
            return split_lossless(text, budget)
        if len(split_lossless(text, hi)) > n:
            n += 1
            continue
        while lo < hi:  # smallest cap still giving <= n pieces
            mid = (lo + hi) // 2
            if len(split_lossless(text, mid)) <= n:
                hi = mid
            else:
                lo = mid + 1
        return split_lossless(text, hi)


def _plan_passages(text: str, prefix: str, window: int) -> tuple[list[str], list[int]]:
    """(passages, weights) covering one chunk. Every passage is <= window chars
    and carries the prefix; each weight is the length of the chunk TEXT in that
    passage, so the mean is weighted by how much of the chunk each one holds.
    A chunk that fits is a single `prefix + text` passage."""
    if len(prefix) + len(text) <= window:
        return [prefix + text], [max(1, len(text))]
    # Never let a long prefix starve the text of its window share.
    prefix = prefix[:max(0, min(len(prefix), window - _MIN_PIECE_CHARS))]
    pieces = _even_pieces(text, window - len(prefix)) or [""]
    return [prefix + p for p in pieces], [max(1, len(p)) for p in pieces]


def embed_chunk_passages(embedder, items, *, use_prefix: bool,
                         window: int = EMBED_WINDOW_CHARS) -> list:
    """One unit vector per `(text, metadata)` item, with no truncated tail.

    A chunk whose prefixed text exceeds the model window is split losslessly
    into evenly sized pieces that each fit the window, each carrying the
    prefix; the chunk's vector is the mean of its piece vectors weighted by
    each piece's text length, L2-normalised. All passages of the batch go to
    the embedder in ONE `embed_passages` call. Chunks that fit return the
    embedder's vector unchanged."""
    plans = [_plan_passages(text, contextual_prefix(md) if use_prefix else "", window)
             for text, md in items]
    flat = [p for passages, _ in plans for p in passages]
    vectors = embedder.embed_passages(flat) if flat else []
    out, i = [], 0
    for passages, weights in plans:
        vs = vectors[i:i + len(passages)]
        i += len(passages)
        if len(vs) == 1:
            out.append(vs[0])
            continue
        n, total = len(vs[0]), float(sum(weights))
        mean = [sum(w * float(v[k]) for v, w in zip(vs, weights)) / total
                for k in range(n)]
        norm = sum(x * x for x in mean) ** 0.5
        out.append([x / norm for x in mean] if norm else mean)
    return out


def contextual_prefix(metadata: dict) -> str:
    """Return a provenance prefix for a passage chunk, e.g. '[Context: Email from ..., re: ...] '.

    Returns "" when metadata is empty, the source_type is unknown, or no
    meaningful parts can be assembled. The prefix is PASSAGE-ONLY — it must
    never be applied to the query side.
    """
    source = metadata.get("source_type", "")
    parts: list[str] = []

    if source == "gmail":
        sender = metadata.get("sender", "")
        date_raw = str(metadata.get("date") or "")[:10]
        subject = metadata.get("subject", "")
        org = metadata.get("org", "")
        if sender:
            parts.append(f"Email from {sender}")
        if date_raw:
            parts.append(f"on {date_raw}")
        if subject:
            parts.append(f"re: {subject}")
        if org and org not in _ORG_SENTINELS:
            parts.append(f"({org})")

    elif source == "gdrive":
        fname = metadata.get("file_name", "")
        folder = metadata.get("folder_path", "")
        modified = str(metadata.get("modified") or "")[:10]
        org = metadata.get("org", "")
        if fname:
            parts.append(f"Document: {fname}")
        if folder:
            parts.append(f"in {folder}")
        if modified:
            parts.append(f"last updated {modified}")
        if org and org not in _ORG_SENTINELS:
            parts.append(f"({org})")

    elif source == "calendar":
        summary = metadata.get("summary", "")
        start = str(metadata.get("start") or "")[:10]
        location = metadata.get("location", "")
        if summary:
            parts.append(f"Event: {summary}")
        if start:
            parts.append(f"on {start}")
        if location:
            parts.append(f"at {location}")

    elif source == "anarlog":
        # A mid-meeting chunk carries none of its own provenance: a transcript
        # slice or the third page of a summary names neither the meeting nor
        # the date, which is exactly the headline query shape ("what did we
        # decide at the Northgate Trust staff meeting"). Stamped at write time into both
        # the vector and the FTS text, same as every other source here.
        title = metadata.get("meeting_title", "")
        started = str(metadata.get("started_at") or "")[:10]
        subtype = metadata.get("content_subtype", "")
        if title:
            parts.append(f"Meeting: {title}")
        if started:
            parts.append(f"on {started}")
        if subtype:
            parts.append(f"({subtype})")

    # gmail_enriched, notion, session_notes, local_file branches are not
    # emitted by this product's sync layer and are intentionally omitted.
    # Add them here if new source_types are introduced.

    # Block-rendered chunks (2026-09-24 extraction-fidelity) carry the heading
    # path they sit under; a mid-document chunk otherwise names no section.
    # Source-agnostic: Drive files and email attachments both stamp it.
    trail = metadata.get("heading_trail", "")
    if trail:
        parts.append(f"section {trail}")

    if not parts:
        return ""
    return "[Context: " + ", ".join(parts) + "] "


def _model_cache_dir() -> str:
    """Persistent cache dir for fastembed model weights.

    fastembed otherwise defaults to ``tempfile.gettempdir()/fastembed_cache``
    (``/tmp`` or ``/var/folders/.../T`` on macOS), which the OS purges on reboot
    and periodically. When the cached ``model_optimized.onnx`` is wiped the
    embedder fails to load and ``mcpbrain mcp-server`` dies at startup. Cache the
    weights under the persistent app dir (beside ``brain.sqlite3``) instead.

    Honors ``FASTEMBED_CACHE_PATH`` as an explicit override when set.
    """
    import os
    from mcpbrain.config import app_dir
    return os.environ.get("FASTEMBED_CACHE_PATH") or str(app_dir() / "models")


def model_weights_cached() -> bool:
    """True when the local embedding model weights are present on disk.

    Cheap and offline — globs the persistent cache dir (see ``_model_cache_dir``)
    for the ``.onnx`` weights without loading onnxruntime. ``mcpbrain doctor``
    uses this to catch a wiped/missing cache before it surfaces to the user as a
    server-startup crash (``onnxruntime ... NO_SUCHFILE`` → "unable to connect to
    the MCP server").
    """
    from pathlib import Path
    d = Path(_model_cache_dir())
    return d.is_dir() and any(d.rglob("*.onnx"))


# Passages per ONNX Run. fastembed defaults to 256, and one Run's activations
# grow with batch x seq_len^2 (attention), so a single 256-passage call of
# window-sized text (a reflowed document, a consolidation pass) peaked at
# ~4 GB. ONNX Runtime's CPU arena keeps its high-water mark for the life of the
# process, so that one call left the daemon at ~3 GB physical footprint
# forever (measured 2026-12-14: 2.98 GB, peak 4.0 GB, 9 days up). Measured on
# the installed 0.7.152 stack, footprint after 3 x 256 window-sized passages
# (model alone ~190 MB): batch 256 -> 4124 MB, 32 -> 639 MB, 16 -> 391 MB.
# Throughput is the same (64 passages: 7.9 s at batch 16 and at 64).
# Keep the arena ON: switching it off left 2.6 GB (batch 256) / 985 MB
# (batch 32) in macOS malloc and ran slower. Callers may pass any number of
# texts; this caps what one Run sees.
PASSAGE_BATCH = 16

# One bulk ONNX Run at a time (see embed_passages). Measured with 3 threads
# each embedding 3 x 32 window-sized passages while a 4th thread ran
# embed_query every 0.3 s (two runs each): ungated footprint 896/920 MB,
# query p50 73/56 ms, p95 211/160 ms, bulk 40 s; gated 392/407 MB, query p50
# 30/24 ms, p95 68/57 ms, bulk 37/32 s. One Run at a time already uses every
# core, so the gate costs no throughput and leaves recall more CPU.
_BULK_GATE = threading.BoundedSemaphore(1)
# A slice whose longest text is at most this many chars (~128 tokens) skips
# the gate: its activations are a few MB.
SMALL_PASSAGE_CHARS = 512


class _LocalEmbedder:
    def __init__(self, model_name: str, dim: int, query_prefix: str):
        import os as _os
        # Leave the control plane schedulable. Unconfigured, ORT affinitises
        # intra-op threads across every physical core (measured 425% CPU on a
        # 10-core box) and /api/recall starves behind embedding.
        #
        # This is a BEST-EFFORT setting, not a guarantee: OpenMP reads
        # OMP_NUM_THREADS once, the first time its runtime initialises within
        # the process (typically on first import of onnxruntime, which links
        # against it), and ignores later writes to os.environ. If something
        # already imported fastembed/onnxruntime earlier in this process (e.g.
        # a test importing both, or a future caller warming the model before
        # this constructor runs), OpenMP has already read whatever was in the
        # environment at that point and this assignment is a silent no-op —
        # there is no supported way to change it after the fact short of not
        # spawning OpenMP's thread pool at all. Only set it pre-import.
        #
        # MUST run BEFORE `from fastembed import TextEmbedding` below: that
        # import statement is itself what inserts "fastembed"/"onnxruntime"
        # into sys.modules the first time it runs (a fresh import IS a
        # sys.modules mutation, not just a name lookup). Checking sys.modules
        # AFTER that import — an earlier version of this code did exactly that
        # — always finds both already present, so the guard's condition is
        # always False and the assignment silently never happens. See
        # tests/test_embed_locking.py's ordering regression test.
        if ("fastembed" not in sys.modules and "onnxruntime" not in sys.modules
                and not _os.environ.get("OMP_NUM_THREADS")):
            _os.environ["OMP_NUM_THREADS"] = "1"
        from fastembed import TextEmbedding          # lazy: keep import-time light
        cpu = _os.cpu_count() or 4
        threads = max(1, cpu - 2)
        self._model = TextEmbedding(model_name=model_name, cache_dir=_model_cache_dir(), threads=threads)
        self.dim = dim
        self._qp = query_prefix
        # No self._lock here: an earlier version of this class held a lock
        # across embed_passages/embed_query to serialise access to the model,
        # which is exactly the bug this class was fixed to remove (it put
        # /api/recall's embed_query behind a bulk embed_passages batch). There
        # is nothing left inside this class for a lock to guard — construction
        # is single-flight at the get_embedder level (_BUILD_LOCK, below), and
        # ONNX Runtime + the tokenizer support concurrent calls. Tests that
        # build an instance via __new__ (bypassing __init__) set their own
        # `_lock` attribute for historical-shape compatibility; that has no
        # effect on behaviour since embed_passages/embed_query never read it.

    def embed_passages(self, texts: list[str]) -> list[list[float]]:
        # batch_size bounds the ONNX working set (see PASSAGE_BATCH); callers
        # may hand over any number of texts in one call.
        #
        # ONNX Runtime sessions support concurrent Run() calls from multiple
        # threads on one session (this is the documented, supported usage for
        # serving), and fastembed's own per-call state (the batch/tokenize
        # loop) lives in local variables, not on self — nothing here mutates
        # shared instance state. Holding a lock across the call would
        # re-serialise embed_query behind a bulk embed_passages batch, putting
        # recall behind ingest — the exact regression this class exists to
        # avoid. See tests/test_embed_locking.py.
        #
        # _BULK_GATE is NOT that lock: embed_query never takes it. It admits
        # one window-sized ONNX Run at a time across bulk callers, because the
        # CPU arena grows to the SUM of concurrent Runs' working sets and keeps
        # it. It is taken per PASSAGE_BATCH slice, never across a whole call,
        # so a waiter waits for at most one in-flight slice, and nothing else
        # is acquired while it is held (no deadlock with the store's bulk lock
        # or a write transaction a caller may hold). Short-text slices (action
        # titles from dedupe, which embeds inside apply's write transaction)
        # skip it: their working set is a few MB.
        texts = list(texts)
        out: list[list[float]] = []
        for i in range(0, len(texts), PASSAGE_BATCH):
            part = texts[i:i + PASSAGE_BATCH]
            if max(map(len, part)) <= SMALL_PASSAGE_CHARS:
                vecs = list(self._model.embed(part, batch_size=PASSAGE_BATCH))
            else:
                with _BULK_GATE:
                    vecs = list(self._model.embed(part, batch_size=PASSAGE_BATCH))
            out.extend(list(map(float, v)) for v in vecs)
        return out

    def embed_query(self, text: str) -> list[float]:
        return list(map(float, next(self._model.query_embed([self._qp + text]))))


# Guards the ONE-TIME construction of a given `kind`'s _LocalEmbedder (loading
# the ONNX model from disk, or downloading it, can take from seconds to
# minutes). functools.lru_cache does NOT serialise concurrent misses — verified
# empirically: N threads racing a cache miss each fully execute the wrapped
# call, and the cache silently ends up holding whichever result was stored
# last. For a fresh install that means two threads calling get_embedder()
# concurrently would each build their own ONNX session AND each write the same
# on-disk fastembed cache files. This module keeps its own dict + lock instead,
# with a double-checked-locking fast path (a plain dict read, no lock) once a
# kind is built — the same shape as Daemon._embedder_bounded's fast path.
_EMBEDDER_CACHE: dict[str, "_LocalEmbedder"] = {}
_BUILD_LOCK = threading.Lock()


def get_embedder(kind: str = "bge-small"):
    # Memoised: the embedder holds an immutable ONNX model (a few seconds to load
    # from disk), and every caller wants the same weights for a given `kind`.
    # Loading once per process — instead of on every call — is a big speedup for
    # the daemon and especially the test suite, with no behavioural change (the
    # model is stateless). An unknown kind is never cached, so it still raises
    # every time.
    cached = _EMBEDDER_CACHE.get(kind)
    if cached is not None:
        return cached
    with _BUILD_LOCK:
        cached = _EMBEDDER_CACHE.get(kind)
        if cached is not None:
            return cached
        if kind != "bge-small":
            raise ValueError(f"unknown embedder {kind!r}")
        embedder = _LocalEmbedder("BAAI/bge-small-en-v1.5", 384, _BGE_Q)
        _EMBEDDER_CACHE[kind] = embedder
        return embedder
