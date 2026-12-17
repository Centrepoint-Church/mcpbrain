"""embed_passages caps the passages one ONNX Run sees.

fastembed defaults to batch_size=256; one such Run of window-sized text grew
ONNX Runtime's CPU arena to ~4 GB, which it never gives back. The cap must hold
however many texts a caller passes, and batching must not change the vectors.
"""
import math

from mcpbrain import embed
from mcpbrain.embed import PASSAGE_BATCH, get_embedder


def _cos(a, b):
    dot = sum(x * y for x, y in zip(a, b))
    return dot / (math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b)))


def test_cap_is_small():
    assert 1 <= PASSAGE_BATCH <= 32


def test_every_onnx_run_sees_at_most_the_cap(monkeypatch):
    e = get_embedder("bge-small")
    inner = e._model.model                      # fastembed's OnnxTextEmbedding
    seen = []
    real = inner.onnx_embed

    def spy(documents, **kw):
        # fastembed < 0.10 passes the raw texts; 0.10 passes a pre-tokenised
        # TokenBatch (no len(), one entry per text in `lengths`). The fleet
        # resolves whichever is newest, so count both.
        rows = documents.lengths if hasattr(documents, "lengths") else documents
        seen.append(len(rows))
        return real(documents, **kw)

    monkeypatch.setattr(inner, "onnx_embed", spy)
    n = PASSAGE_BATCH * 3 + 5
    out = e.embed_passages([f"budget review item {i} for the volunteer roster"
                            for i in range(n)])
    assert len(out) == n
    assert seen and max(seen) <= PASSAGE_BATCH
    assert sum(seen) == n


def test_batched_vectors_match_one_at_a_time():
    e = get_embedder("bge-small")
    texts = ["short note", "the building lease renewal is due in March " * 30,
             "insurance", "quarterly finance meeting moved to Thursday " * 8] * 6
    together = e.embed_passages(texts)
    for t, v in zip(texts, together):
        assert _cos(v, e.embed_passages([t])[0]) > 0.9999


def test_module_constant_is_what_embed_passages_passes():
    calls = []

    class _Model:
        def embed(self, texts, batch_size=256):
            calls.append(batch_size)
            return [[0.0] * 4 for _ in texts]

    emb = embed._LocalEmbedder.__new__(embed._LocalEmbedder)
    emb._model = _Model()
    emb.embed_passages(["x"] * 100)
    assert calls and set(calls) == {PASSAGE_BATCH}


def _gated_fake(sleep=0.05):
    import threading
    import time
    state = {"active": 0, "max": 0, "lock": threading.Lock()}

    class _Model:
        def embed(self, texts, batch_size=256):
            with state["lock"]:
                state["active"] += 1
                state["max"] = max(state["max"], state["active"])
            time.sleep(sleep)
            with state["lock"]:
                state["active"] -= 1
            return [[1.0, 0.0, 0.0, 0.0] for _ in texts]

        def query_embed(self, texts):
            return iter([[0.0, 1.0, 0.0, 0.0]])

    emb = embed._LocalEmbedder.__new__(embed._LocalEmbedder)
    emb._model, emb.dim, emb._qp = _Model(), 4, ""
    return emb, state


def test_window_sized_bulk_runs_do_not_overlap_across_threads():
    import threading
    emb, state = _gated_fake()
    long = "x" * (embed.SMALL_PASSAGE_CHARS + 1)
    ts = [threading.Thread(target=lambda: emb.embed_passages([long] * (PASSAGE_BATCH * 2)))
          for _ in range(3)]
    [t.start() for t in ts]
    [t.join(timeout=30) for t in ts]
    assert state["max"] == 1


def test_short_text_slices_skip_the_gate():
    import threading
    emb, state = _gated_fake()
    ts = [threading.Thread(target=lambda: emb.embed_passages(["short title"] * 4))
          for _ in range(3)]
    [t.start() for t in ts]
    [t.join(timeout=30) for t in ts]
    assert state["max"] > 1


def test_embed_query_never_waits_on_the_bulk_gate():
    import threading
    import time
    emb, _ = _gated_fake()
    with embed._BULK_GATE:                      # a bulk slice is in flight
        done = threading.Event()
        threading.Thread(target=lambda: (emb.embed_query("q"), done.set())).start()
        assert done.wait(2.0), "embed_query blocked behind the bulk gate"
        # and a window-sized bulk call does wait
        started = time.monotonic()
        t = threading.Thread(target=lambda: emb.embed_passages(
            ["y" * (embed.SMALL_PASSAGE_CHARS + 1)]))
        t.start()
        t.join(timeout=0.3)
        assert t.is_alive() and time.monotonic() - started >= 0.3
    t.join(timeout=5)
    assert not t.is_alive()


def test_gate_is_released_when_the_model_raises():
    class _Boom:
        def embed(self, texts, batch_size=256):
            raise RuntimeError("onnx failed")

    emb = embed._LocalEmbedder.__new__(embed._LocalEmbedder)
    emb._model = _Boom()
    import pytest  # noqa: PLC0415
    with pytest.raises(RuntimeError):
        emb.embed_passages(["z" * (embed.SMALL_PASSAGE_CHARS + 1)])
    assert embed._BULK_GATE.acquire(blocking=False)
    embed._BULK_GATE.release()
