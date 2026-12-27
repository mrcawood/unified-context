"""Offline tests for the Ollama embedder adapter (injectable transport)."""

from __future__ import annotations

import json
import math

import pytest

from unified_context_core.models import EmbedderBinding
from unified_context_core.retrieval.ollama import (
    DEFAULT_OLLAMA_ENDPOINT_ENV,
    OllamaEmbedder,
    embedder_fingerprint,
)
from unified_context_core.retrieval.vector import (
    EmbedderUnavailable,
    VectorQuery,
)


def _transport(response: object, calls: list | None = None):
    def call(url: str, body: bytes, timeout: float) -> bytes:
        if calls is not None:
            calls.append((url, json.loads(body.decode()), timeout))
        if isinstance(response, Exception):
            raise response
        if isinstance(response, bytes):
            return response
        return json.dumps(response).encode()

    return call


def test_ollama_embedder_request_and_normalization() -> None:
    calls: list = []
    embedder = OllamaEmbedder(
        endpoint="http://example.invalid:11434",
        model="bge-m3",
        dimensions=4,
        normalization="l2",
        transport=_transport(
            {"embeddings": [[3.0, 4.0, 0.0, 0.0]]}, calls
        ),
    )
    query = VectorQuery(
        text="synthetic query", limit=3, policy_fingerprint="0" * 64
    )
    vector = embedder.embed_query(query)
    assert len(vector) == 4
    assert math.isclose(math.sqrt(sum(v * v for v in vector)), 1.0)
    assert vector[0] == pytest.approx(0.6) and vector[1] == pytest.approx(0.8)
    assert calls and calls[0][0] == "http://example.invalid:11434/api/embed"
    assert calls[0][1]["model"] == "bge-m3"
    assert calls[0][1]["input"] == ["synthetic query"]
    assert calls[0][1]["truncate"] is True
    descriptor = embedder.describe()
    assert descriptor.id == "ollama"
    assert descriptor.dimensions == 4
    assert len(descriptor.fingerprint) == 64
    assert descriptor.binding() == EmbedderBinding(
        id="ollama",
        version=descriptor.version,
        fingerprint=descriptor.fingerprint,
        dimensions=4,
        normalization="l2",
    )


def test_ollama_embedder_legacy_embedding_and_batch() -> None:
    def transport(url: str, body: bytes, timeout: float) -> bytes:
        payload = json.loads(body.decode())
        texts = payload["input"]
        return json.dumps(
            {"embeddings": [[float(i), 1.0] for i, _ in enumerate(texts)]}
        ).encode()

    embedder = OllamaEmbedder(
        endpoint="http://example.invalid",
        dimensions=2,
        normalization="none",
        transport=transport,
    )
    vectors = embedder.embed_texts(["a", "b"])
    assert vectors == ((0.0, 1.0), (1.0, 1.0))
    legacy = OllamaEmbedder(
        endpoint="http://example.invalid",
        dimensions=2,
        normalization="none",
        transport=_transport({"embedding": [1, 2]}),
    )
    assert legacy.embed_text("x") == (1.0, 2.0)


def test_ollama_endpoint_comes_from_env_only(monkeypatch) -> None:
    monkeypatch.delenv(DEFAULT_OLLAMA_ENDPOINT_ENV, raising=False)
    embedder = OllamaEmbedder(dimensions=2)
    with pytest.raises(EmbedderUnavailable) as excinfo:
        embedder.embed_text("x")
    assert excinfo.value.reason == "EMBEDDER_ENDPOINT_UNAVAILABLE"
    monkeypatch.setenv(DEFAULT_OLLAMA_ENDPOINT_ENV, "http://example.invalid")
    calls: list = []
    env_embedder = OllamaEmbedder(
        dimensions=2,
        transport=_transport({"embeddings": [[1, 0]]}, calls),
    )
    assert env_embedder.embed_text("x")
    assert calls[0][0] == "http://example.invalid/api/embed"


def test_ollama_model_comes_from_env_when_not_configured(monkeypatch) -> None:
    from unified_context_core.retrieval.ollama import DEFAULT_OLLAMA_MODEL_ENV

    monkeypatch.delenv(DEFAULT_OLLAMA_MODEL_ENV, raising=False)
    default = OllamaEmbedder(
        endpoint="http://example.invalid",
        dimensions=2,
        transport=_transport({"embeddings": [[1, 0]]}),
    )
    assert default.model == "bge-m3"
    monkeypatch.setenv(DEFAULT_OLLAMA_MODEL_ENV, "nomic-embed-text")
    calls: list = []
    env_embedder = OllamaEmbedder(
        endpoint="http://example.invalid",
        dimensions=2,
        transport=_transport({"embeddings": [[1, 0]]}, calls),
    )
    assert env_embedder.model == "nomic-embed-text"
    assert env_embedder.fingerprint != default.fingerprint
    assert env_embedder.embed_text("x")
    assert calls[0][1]["model"] == "nomic-embed-text"
    explicit = OllamaEmbedder(
        endpoint="http://example.invalid",
        model="explicit-model",
        dimensions=2,
        transport=_transport({"embeddings": [[1, 0]]}, calls),
    )
    assert explicit.model == "explicit-model"
    calls.clear()
    assert explicit.embed_text("x")
    assert calls[-1][1]["model"] == "explicit-model"


@pytest.mark.parametrize(
    "response",
    [
        {"embeddings": [[1.0, 2.0, 3.0]]},
        {"embeddings": []},
        {"bad": "shape"},
        b"not json",
        {"embeddings": [[1.0, float("nan")]]},
    ],
)
def test_ollama_bad_responses_are_typed_unavailable(response) -> None:
    embedder = OllamaEmbedder(
        endpoint="http://example.invalid",
        dimensions=2,
        transport=_transport(response),
    )
    with pytest.raises(EmbedderUnavailable):
        embedder.embed_text("x")


def test_ollama_network_timeout_is_typed_unavailable() -> None:
    embedder = OllamaEmbedder(
        endpoint="http://example.invalid",
        dimensions=2,
        transport=_transport(TimeoutError("timeout")),
    )
    with pytest.raises(EmbedderUnavailable) as excinfo:
        embedder.embed_text("x")
    assert excinfo.value.reason == "EMBEDDER_UNAVAILABLE"


def test_ollama_fingerprint_is_stable_and_distinct() -> None:
    first = embedder_fingerprint(
        model="bge-m3", version="1.0.0", dimensions=1024, normalization="l2"
    )
    second = embedder_fingerprint(
        model="bge-m3", version="1.0.0", dimensions=1024, normalization="l2"
    )
    other = embedder_fingerprint(
        model="bge-m3", version="1.0.0", dimensions=768, normalization="l2"
    )
    assert first == second and first != other and len(first) == 64
    with pytest.raises(ValueError):
        OllamaEmbedder(dimensions=0)
    with pytest.raises(ValueError):
        OllamaEmbedder(normalization="bad")
    with pytest.raises(ValueError):
        OllamaEmbedder(model=" ")
    with pytest.raises(ValueError):
        OllamaEmbedder(fingerprint="not-hex")
