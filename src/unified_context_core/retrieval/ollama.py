"""Ollama embedding adapter for the optional vector leg.

The endpoint, model, dimensions, and normalization come from explicit
configuration or environment variables.  Core code contains no host,
credential, or model-server default beyond a generic localhost placeholder
that is never used unless the caller explicitly configures it.

Failures raise :class:`EmbedderUnavailable`, a typed
:class:`VectorLegUnavailable`; callers degrade visibly to ``LEXICAL_ONLY``
rather than returning a silent partial answer.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import math
import os
from typing import TYPE_CHECKING, Callable, Mapping, Sequence
from urllib import error as urlerror
from urllib import request as urlrequest

from ..errors import CoreError, ErrorCode
from ..models import EmbedderBinding
from .vector import (
    EmbedderDescriptor,
    EmbedderUnavailable,
    VectorQuery,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .cache import QueryEmbeddingCache

OLLAMA_EMBEDDER_VERSION = "1.0.0"
DEFAULT_OLLAMA_ENDPOINT_ENV = "UNIFIED_CONTEXT_OLLAMA_ENDPOINT"
DEFAULT_OLLAMA_MODEL_ENV = "UNIFIED_CONTEXT_OLLAMA_MODEL"
DEFAULT_OLLAMA_MODEL = "bge-m3"
DEFAULT_OLLAMA_DIMENSIONS = 1024
DEFAULT_OLLAMA_NORMALIZATION = "l2"
SUPPORTED_NORMALIZATIONS = frozenset({"l2", "none"})

# transport(url, body, timeout) -> response body bytes
EmbeddingTransport = Callable[[str, bytes, float], bytes]


def _default_transport(url: str, body: bytes, timeout: float) -> bytes:
    request = urlrequest.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urlrequest.urlopen(request, timeout=timeout) as response:  # noqa: S310
        return response.read()


def embedder_fingerprint(
    *,
    model: str,
    version: str,
    dimensions: int,
    normalization: str,
) -> str:
    payload = json.dumps(
        {
            "adapter": "ollama-embedder",
            "model": model,
            "version": version,
            "dimensions": dimensions,
            "normalization": normalization,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _normalize(values: Sequence[float], normalization: str) -> tuple[float, ...]:
    vector = tuple(float(value) for value in values)
    if normalization == "l2":
        norm = math.sqrt(sum(value * value for value in vector)) or 1.0
        return tuple(value / norm for value in vector)
    return vector


@dataclass(frozen=True)
class OllamaEmbedder:
    """bge-m3 (or configured model) query embedder over Ollama HTTP API.

    ``endpoint`` is required at call time; when omitted it is resolved from
    ``UNIFIED_CONTEXT_OLLAMA_ENDPOINT``.  The adapter must be constructed with
    an explicit endpoint/transport in tests; it never probes the network at
    construction time.
    """

    endpoint: str | None = None
    model: str | None = None
    version: str = OLLAMA_EMBEDDER_VERSION
    dimensions: int = DEFAULT_OLLAMA_DIMENSIONS
    normalization: str = DEFAULT_OLLAMA_NORMALIZATION
    fingerprint: str | None = None
    timeout: float = 10.0
    transport: EmbeddingTransport | None = None
    endpoint_env: str = DEFAULT_OLLAMA_ENDPOINT_ENV
    model_env: str = DEFAULT_OLLAMA_MODEL_ENV
    cache: "QueryEmbeddingCache | None" = None

    def __post_init__(self) -> None:
        if not isinstance(self.dimensions, int) or isinstance(self.dimensions, bool):
            raise ValueError("embedder dimensions must be an integer")
        if self.dimensions < 1:
            raise ValueError("embedder dimensions must be >= 1")
        if self.normalization not in SUPPORTED_NORMALIZATIONS:
            raise ValueError("unsupported embedder normalization")
        resolved_model = self.model or os.environ.get(self.model_env) or DEFAULT_OLLAMA_MODEL
        if not isinstance(resolved_model, str) or not resolved_model.strip():
            raise ValueError("embedder model must be non-empty")
        object.__setattr__(self, "model", resolved_model)
        if not isinstance(self.version, str) or not self.version.strip():
            raise ValueError("embedder version must be non-empty")
        if self.timeout <= 0 or not math.isfinite(float(self.timeout)):
            raise ValueError("embedder timeout must be positive and finite")
        resolved = self.fingerprint or embedder_fingerprint(
            model=self.model,
            version=self.version,
            dimensions=self.dimensions,
            normalization=self.normalization,
        )
        if len(resolved) != 64 or any(
            char not in "0123456789abcdef" for char in resolved
        ):
            raise ValueError("embedder fingerprint must be 64 lowercase hex")
        object.__setattr__(self, "fingerprint", resolved)

    def _resolved_endpoint(self) -> str:
        endpoint = self.endpoint or os.environ.get(self.endpoint_env)
        if not endpoint or not isinstance(endpoint, str):
            raise EmbedderUnavailable("EMBEDDER_ENDPOINT_UNAVAILABLE")
        return endpoint.rstrip("/")

    def describe(self) -> EmbedderDescriptor:
        return EmbedderDescriptor(
            id="ollama",
            version=self.version,
            fingerprint=str(self.fingerprint),
            dimensions=self.dimensions,
            normalization=self.normalization,
        )

    def binding(self) -> EmbedderBinding:
        return self.describe().binding()

    def _request(self, texts: Sequence[str]) -> list[list[float]]:
        endpoint = self._resolved_endpoint()
        model = self.model or DEFAULT_OLLAMA_MODEL
        body = json.dumps(
            {
                "model": model,
                "input": list(texts),
                "truncate": True,
            },
            sort_keys=True,
        ).encode("utf-8")
        transport = self.transport or _default_transport
        try:
            raw = transport(f"{endpoint}/api/embed", body, float(self.timeout))
        except (urlerror.URLError, TimeoutError, OSError) as exc:
            raise EmbedderUnavailable("EMBEDDER_UNAVAILABLE") from exc
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise EmbedderUnavailable("EMBEDDER_RESPONSE_INVALID") from exc
        if not isinstance(payload, Mapping):
            raise EmbedderUnavailable("EMBEDDER_RESPONSE_INVALID")
        vectors = payload.get("embeddings")
        if vectors is None and "embedding" in payload:
            vectors = [payload["embedding"]]
        if not isinstance(vectors, list) or len(vectors) != len(texts):
            raise EmbedderUnavailable("EMBEDDER_RESPONSE_INVALID")
        result: list[list[float]] = []
        for vector in vectors:
            if not isinstance(vector, list) or len(vector) != self.dimensions:
                raise EmbedderUnavailable("EMBEDDER_DIMENSION_MISMATCH")
            parsed: list[float] = []
            for value in vector:
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    raise EmbedderUnavailable("EMBEDDER_RESPONSE_INVALID")
                as_float = float(value)
                if not math.isfinite(as_float):
                    raise EmbedderUnavailable("EMBEDDER_RESPONSE_INVALID")
                parsed.append(as_float)
            result.append(parsed)
        return result

    def embed_texts(self, texts: Sequence[str]) -> tuple[tuple[float, ...], ...]:
        if not texts:
            return ()
        vectors = self._request(texts)
        return tuple(
            _normalize(vector, self.normalization) for vector in vectors
        )

    def embed_text(self, text: str) -> tuple[float, ...]:
        return self.embed_texts((text,))[0]

    def embed_query(self, query: VectorQuery) -> tuple[float, ...]:
        cache = self.cache
        fingerprint = str(self.fingerprint)
        if cache is not None:
            cached = cache.get(fingerprint, query.text)
            if cached is not None:
                return cached
        try:
            vector = self.embed_text(query.text)
        except EmbedderUnavailable:
            raise
        except CoreError as exc:
            if exc.code == ErrorCode.VECTOR_MODEL_MISMATCH:
                raise
            raise EmbedderUnavailable("EMBEDDER_UNAVAILABLE") from exc
        except Exception as exc:  # noqa: BLE001 - typed visible degradation
            raise EmbedderUnavailable("EMBEDDER_UNAVAILABLE") from exc
        if cache is not None:
            cache.put(fingerprint, query.text, vector)
        return vector


__all__ = [
    "DEFAULT_OLLAMA_DIMENSIONS",
    "DEFAULT_OLLAMA_ENDPOINT_ENV",
    "DEFAULT_OLLAMA_MODEL",
    "DEFAULT_OLLAMA_MODEL_ENV",
    "DEFAULT_OLLAMA_NORMALIZATION",
    "OLLAMA_EMBEDDER_VERSION",
    "OllamaEmbedder",
    "embedder_fingerprint",
]
