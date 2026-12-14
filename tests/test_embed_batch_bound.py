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
        seen.append(len(documents))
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
    assert calls == [PASSAGE_BATCH]
