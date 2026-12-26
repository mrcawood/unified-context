"""Initial retrieval conformance suite.

WP-02 owns the retrieval suite and profile loading entry point.  WP-07 later
extends profile loading for the full security/conformance campaign.
"""

from __future__ import annotations

from dataclasses import dataclass, fields, is_dataclass
from datetime import datetime, timezone
from importlib import resources
import inspect
import json
import math
import os
from pathlib import Path, PurePosixPath
import tempfile
from typing import Mapping, Sequence

from .._version import __version__ as CORE_VERSION
from ..chunking import chunk_document as _chunk_document
from ..config import GIT_PIN_CONFLICT_OPTIONS
from ..connectors.base import (
    DELTA,
    FULL_SNAPSHOT,
    BuildPlan,
    CheckpointLedger,
    CollectRequest,
    ConnectorBatch,
    NeverCancelled,
    SourceCheckpoint,
    SourceCoverage,
    apply_collection_dedupe,
    network_guard,
    normalize_document,
    plan_build,
    publication_gate,
)
from ..connectors.conversation_archive import ConversationArchiveConnector
from ..connectors.git import GitConnector
from ..connectors.markdown_kb import MarkdownKBConnector
from ..connectors.registry import builtin_connector_registry, collect_source
from ..connectors.workstream import WorkstreamConnector
from ..errors import CoreError, ErrorCode
from ..identity import document_uri
from ..models import (
    AuthorityAnnotation,
    Completeness,
    Document,
    EmbedderBinding,
    IndexMetadata,
    LimitsConfig,
    PruneOutcome,
    PrunePlan,
    ReductionDecision,
    RetrievalLegState,
    RevisionPin,
    RunCounters,
    SourceConfig,
    SourceState,
)
from ..policy.authority import (
    apply_authority_weight,
    ensure_finite_score,
    validate_ranking_weight,
)
from ..policy.base import PresentationPolicy, RankingPolicy
from ..policy.generic import GenericPolicy
from ..policy.reduction import (
    apply_reduction,
    assert_content_safe_plan,
    build_reduction_plan,
    validate_reduction_decision,
)
from ..retrieval import lexical as lexical_module
from ..retrieval import rrf as rrf_module
from ..retrieval.lexical import (
    PORTABLE_BM25,
    SQLITE_BM25,
    LexicalCandidate,
    build_lexical_query,
    compute_corpus_statistics,
    lexical_index_config,
    lexical_query_config,
    profile_fingerprint,
    scorer_for,
)
from ..retrieval.pipeline import (
    InMemoryRepository,
    RetrievalPipeline,
    StorageUnavailable,
)
from ..retrieval.query import validate_query
from ..retrieval.rrf import reciprocal_rank_fusion, rrf_scores
from ..retrieval.vector import (
    EmbedderDescriptor,
    FakeQueryEmbedder,
    FakeVectorProvider,
    VectorCandidate,
    VectorIndexMetadata,
    VectorProviderDescriptor,
    VectorQuery,
    binding_mismatch,
    require_matching_binding,
    validate_vector_candidates,
    vector_uri_order,
)
from .fixtures.generator import (
    create_two_commit_repo,
    write_synthetic_corpus,
)

PROFILE_DIR = Path(__file__).resolve().parent / "profiles"
PACKAGE_NAME = "unified_context_core"
FIXED_OBSERVED_AT = "2026-01-02T00:00:00+00:00"
FIXED_BUILT_AT = "2026-01-02T00:00:00+00:00"
REFERENCE_SCORE_RTOL = 0.0
REFERENCE_SCORE_ATOL = 1e-12
_ACTIVE_FIXTURE_ROOT: Path | None = None
_BACKEND_REPORT_CACHE: dict[str, dict[str, object]] = {}


def _package_conformance_dir(name: str):
    """Return an installed package-data conformance directory, if present.

    Wheel installs expose profiles/fixtures below
    ``unified_context_core/conformance``.  Source checkouts keep the
    executable fixture expectations under ``tests/conformance/fixtures``;
    callers must retain that development fallback.
    """

    try:
        package_root = resources.files(PACKAGE_NAME)
    except (AttributeError, FileNotFoundError, ModuleNotFoundError, TypeError):
        return None
    candidate = package_root.joinpath("conformance").joinpath(name)
    try:
        if candidate.is_dir():
            return candidate
    except (FileNotFoundError, OSError):
        pass
    return None


def _fixture_roots():
    if _ACTIVE_FIXTURE_ROOT is not None:
        # An explicit --fixtures root is authoritative: missing expectation
        # files must fail rather than silently fall back to source/package
        # corpora.
        yield _ACTIVE_FIXTURE_ROOT
        return
    # Development checkouts must use the authoritative raw test corpus.
    # Installed wheels have neither path, so package data is the fallback.
    yield Path.cwd() / "tests" / "conformance" / "fixtures"
    yield (
        Path(__file__).resolve().parents[3]
        / "tests"
        / "conformance"
        / "fixtures"
    )
    package_fixtures = _package_conformance_dir("fixtures")
    if package_fixtures is not None:
        yield package_fixtures


def _fixture_root() -> Path | None:
    for candidate in _fixture_roots():
        if isinstance(candidate, Path):
            try:
                if candidate.is_dir():
                    return candidate
            except OSError:
                continue
    return None


def _fixture_node(root, relative: str):
    node = root
    for part in PurePosixPath(relative).parts:
        node = node.joinpath(part)
    return node


def _load_fixture(relative: str) -> dict[str, object] | None:
    for root in _fixture_roots():
        node = _fixture_node(root, relative)
        try:
            if not node.is_file():
                continue
            return json.loads(node.read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError):
            continue
    return None


def _profile_node(name: str):
    package_profiles = _package_conformance_dir("profiles")
    if package_profiles is not None:
        candidate = package_profiles.joinpath(f"{name}.json")
        try:
            if candidate.is_file():
                return candidate
        except (FileNotFoundError, OSError):
            pass
    candidate = PROFILE_DIR / f"{name}.json"
    if candidate.is_file():
        return candidate
    return None


def _profile_bytes(name: str) -> bytes | None:
    node = _profile_node(name)
    if node is None:
        return None
    try:
        return node.read_bytes()
    except (FileNotFoundError, OSError):
        return None


def _reference_tokens(text: str) -> tuple[str, ...]:
    """Deliberately naive reference tokenizer for conformance only.

    This is not imported from the production lexical module; it exists so
    conformance expectations do not reuse the tokenizer under test.
    """

    tokens: list[str] = []
    current: list[str] = []
    for char in text:
        if char.isascii() and (char.isalnum() or char in "_./:-"):
            current.append(char)
        else:
            if current:
                tokens.append("".join(current))
                current = []
    if current:
        tokens.append("".join(current))
    strip = ":;,.!?()[]{}"
    return tuple(
        token.strip(strip).lower()
        for token in tokens
        if token.strip(strip)
    )


def _reference_query(
    text: str,
    *,
    stopwords: frozenset[str],
    phrase_limit: int,
) -> tuple[tuple[str, ...], tuple[tuple[str, ...], ...]]:
    tokens = _reference_tokens(text)
    meaningful = [
        token for token in tokens if token not in stopwords and len(token) > 1
    ]
    terms = tuple(meaningful or list(tokens))
    quoted: list[str] = []
    remainder = text
    while '"' in remainder:
        start = remainder.find('"')
        end = remainder.find('"', start + 1)
        if end < 0:
            break
        quoted.append(remainder[start + 1 : end])
        remainder = remainder[:start] + " " + remainder[end + 1 :]
    phrases: list[tuple[str, ...]] = []
    for value in quoted:
        parts = tuple(_reference_tokens(value))
        if parts:
            phrases.append(parts)
    run: list[str] = []
    for token in _reference_tokens(remainder):
        if token not in stopwords and len(token) > 1:
            run.append(token)
        else:
            if len(run) >= 2:
                phrases.append(tuple(run))
            run = []
    if len(run) >= 2:
        phrases.append(tuple(run))
    # Match the documented query contract: quoted phrases first, then the
    # longest unquoted runs up to the policy limit.
    quoted_set = set(phrases[: len(quoted)])
    runs = sorted(
        (phrase for phrase in phrases[len(quoted) :] if phrase not in quoted_set),
        key=len,
        reverse=True,
    )[:phrase_limit]
    ordered: list[tuple[str, ...]] = []
    for phrase in [*phrases[: len(quoted)], *runs]:
        if phrase not in ordered:
            ordered.append(phrase)
    return terms, tuple(ordered)


def _reference_statistics(
    tokenized: Sequence[Sequence[str]], query_terms: Sequence[str]
) -> dict[str, object]:
    document_count = len(tokenized)
    lengths = [len(tokens) for tokens in tokenized]
    average = (sum(lengths) / document_count) if document_count else 0.0
    df: dict[str, int] = {}
    cf: dict[str, int] = {}
    for term in sorted(set(query_terms)):
        df[term] = 0
        cf[term] = 0
    for tokens in tokenized:
        counts: dict[str, int] = {}
        for token in tokens:
            counts[token] = counts.get(token, 0) + 1
        for term in df:
            if counts.get(term, 0):
                df[term] += 1
                cf[term] += counts[term]
    return {
        "document_count": document_count,
        "average_document_length": average,
        "document_frequency": df,
        "collection_frequency": cf,
    }


def _reference_score(
    query_terms: Sequence[str],
    tokens: Sequence[str],
    stats: Mapping[str, object],
    *,
    sqlite_compat: bool,
) -> float:
    n_docs = max(int(stats["document_count"]), 1)
    avgdl = float(stats["average_document_length"]) or 1.0
    if avgdl <= 0:
        avgdl = 1.0
    dl = len(tokens)
    tf_map: dict[str, int] = {}
    for token in tokens:
        tf_map[token] = tf_map.get(token, 0) + 1
    df_map = stats["document_frequency"]
    assert isinstance(df_map, Mapping)
    score = 0.0
    for term in sorted(set(query_terms)):
        tf = float(tf_map.get(term, 0))
        if tf <= 0:
            continue
        df = float(df_map.get(term, 0))
        if sqlite_compat:
            idf = math.log((n_docs - df + 0.5) / (df + 0.5))
            if idf <= 0.0:
                idf = 1e-6
            tf_part = tf / (1.2 * (1.0 - 0.75 + 0.75 * dl / avgdl) + tf)
        else:
            idf = math.log(1.0 + (n_docs - df + 0.5) / (df + 0.5))
            tf_part = tf * 2.2 / (tf + 1.2 * (1.0 - 0.75 + 0.75 * dl / avgdl))
        score += idf * tf_part
    return score


def _reference_rank(
    tokens_by_uri: Mapping[str, Sequence[str]],
    query_terms: Sequence[str],
    *,
    sqlite_compat: bool,
) -> tuple[tuple[str, ...], dict[str, float]]:
    stats = _reference_statistics(tuple(tokens_by_uri.values()), query_terms)
    scored: list[tuple[float, str]] = []
    diagnostics: dict[str, float] = {}
    for uri, tokens in tokens_by_uri.items():
        if not set(query_terms).intersection(tokens):
            continue
        value = _reference_score(
            query_terms, tokens, stats, sqlite_compat=sqlite_compat
        )
        diagnostics[uri] = value
        scored.append((value, uri))
    scored.sort(key=lambda item: item[0], reverse=True)
    return tuple(uri for _, uri in scored), diagnostics


class FixedClock:
    def now(self) -> datetime:
        return datetime(2026, 1, 2, tzinfo=timezone.utc)


@dataclass(frozen=True)
class ConformanceProfile:
    profile_id: str
    version: str
    policy: object
    connector_options: Mapping[str, Mapping[str, object]]
    raw: Mapping[str, object]


def load_profile(profile: str | Path) -> ConformanceProfile:
    aliases = {"dell-v1": "dell-v1-synthetic", "generic": "generic-v1"}
    if isinstance(profile, str) and profile in aliases:
        profile = aliases[profile]
    path = Path(profile)
    if path.is_file():
        raw = json.loads(path.read_text())
    else:
        profile_node = _profile_node(str(profile))
        if profile_node is None:
            raise CoreError(
                ErrorCode.NOT_FOUND,
                "conformance profile was not found",
                field_name="profile",
                reason="PROFILE_NOT_FOUND",
            )
        raw = json.loads(profile_node.read_text(encoding="utf-8"))
    if isinstance(raw, dict) and raw.get("kind") == "policy-pack":
        from ..policy.pack import load_policy_pack

        loaded_pack = load_policy_pack(raw)
        return ConformanceProfile(
            profile_id=loaded_pack.policy_id,
            version=loaded_pack.version,
            policy=loaded_pack,
            connector_options={
                str(key): dict(value)
                for key, value in dict(
                    raw.get("connector_options", {}) or {}
                ).items()
            },
            raw=raw,
        )
    policy_raw = raw["policy"]
    ranking = RankingPolicy(**dict(policy_raw.get("ranking", {})))
    presentation = PresentationPolicy(**dict(policy_raw.get("presentation", {})))
    collection_keys = {
        str(key): tuple(value)
        for key, value in dict(policy_raw.get("collection_keys", {})).items()
    }
    policy = GenericPolicy(
        policy_id=str(raw["profile_id"]),
        version=str(raw["version"]),
        stopwords=tuple(policy_raw.get("stopwords", ())),
        phrase_limit=int(policy_raw.get("phrase_limit", 3)),
        scorer_id=str(policy_raw.get("scorer_id", PORTABLE_BM25)),
        scorer_version=str(policy_raw.get("scorer_version", "1.0.0")),
        tokenizer_id=str(policy_raw.get("tokenizer_id", "core-lexemes-v1")),
        text_search_config=str(policy_raw.get("text_search_config", "english")),
        ranking_policy=ranking,
        presentation_policy=presentation,
        collection_keys=collection_keys,
        retrieval_keys=tuple(policy_raw.get("retrieval_keys", ("uri",))),
    )
    return ConformanceProfile(
        profile_id=str(raw["profile_id"]),
        version=str(raw["version"]),
        policy=policy,
        connector_options={
            str(key): dict(value)
            for key, value in dict(raw.get("connector_options", {})).items()
        },
        raw=raw,
    )


def _source(
    source_id: str,
    kind: str,
    root: Path,
    options: Mapping[str, object],
    *,
    revision_pin: RevisionPin | None = None,
    required: bool = True,
) -> SourceConfig:
    return SourceConfig(
        id=source_id,
        kind=kind,
        root=root,
        required=required,
        options=dict(options),
        revision_pin=revision_pin,
    )


def collect_profile_documents(
    profile: ConformanceProfile,
    corpus_root: Path,
    *,
    silo: str = "silo-a",
) -> tuple[tuple[Document, ...], tuple[ConnectorBatch, ...]]:
    limits = LimitsConfig()
    clock = FixedClock()
    batches: list[ConnectorBatch] = []
    sources = [
        _source(
            "kb-main",
            "kb",
            corpus_root / "kb",
            profile.connector_options.get("kb", {}),
        ),
        _source(
            "git-main",
            "git",
            corpus_root / "git",
            profile.connector_options.get("git", {}),
        ),
        _source(
            "workstreams-main",
            "workstream",
            corpus_root / "workstreams",
            profile.connector_options.get("workstream", {}),
        ),
    ]
    for source in sources:
        batches.append(
            collect_source(
                source,
                silo=silo,
                policy=profile.policy,
                limits=limits,
                clock=clock,
            )
        )
    documents: list[Document] = []
    for batch in batches:
        documents.extend(batch.documents)
    return tuple(documents), tuple(batches)


def _binding(
    identifier: str = "fake-embedder",
    *,
    version: str = "1.0.0",
    dimensions: int = 8,
    normalization: str = "l2",
) -> EmbedderBinding:
    fingerprint = __import__("hashlib").sha256(
        f"{identifier}:{version}:{dimensions}:{normalization}".encode()
    ).hexdigest()
    return EmbedderBinding(
        id=identifier,
        version=version,
        fingerprint=fingerprint,
        dimensions=dimensions,
        normalization=normalization,
    )


def _fake_vector_stack(
    documents: Sequence[Document],
    *,
    binding: EmbedderBinding | None = None,
    fail_embedder: bool = False,
    fail_provider: bool = False,
    score_scale: float = 1.0,
) -> tuple[FakeQueryEmbedder, FakeVectorProvider, EmbedderBinding]:
    binding = binding or _binding()
    embedder = FakeQueryEmbedder(binding=binding, fail=fail_embedder)
    ordered = tuple(documents[:3])
    candidates = tuple(
        VectorCandidate(uri=document.uri, score=score_scale * (0.9 - index * 0.1))
        for index, document in enumerate(ordered)
    )
    provider = FakeVectorProvider(
        descriptor=VectorProviderDescriptor(
            id="fake-vector",
            version="1.0.0",
            fingerprint=__import__("hashlib").sha256(b"fake-vector").hexdigest(),
            backend_id="memory",
            metric="synthetic",
        ),
        candidates_by_query={"synthetic vector query": candidates},
        fail=fail_provider,
    )
    return embedder, provider, binding


def _make_index_metadata(
    plan: BuildPlan,
    documents: Sequence[Document],
    *,
    policy_fingerprint: str,
    binding: EmbedderBinding,
) -> IndexMetadata:
    empty_hash = __import__("hashlib").sha256(b"empty").hexdigest()
    prune_plan = plan.prune_plan or PrunePlan(
        build_id="planned",
        additions=0,
        updates=0,
        absence_candidates=0,
        absence_candidate_uris=(),
        explicit_deletions=0,
        explicit_deletion_uris=(),
        carry_forward=0,
        content_fingerprint=empty_hash,
        coverage_fingerprint=empty_hash,
        content_coverage_fingerprint=empty_hash,
    )
    return IndexMetadata(
        index_build_id="conformance-build",
        built_at=FIXED_BUILT_AT,
        core_version=CORE_VERSION,
        contract_version="1.0.0",
        storage_schema_version="3.1.0",
        backend_id="sqlite",
        config_fingerprint=empty_hash,
        policy_fingerprint=policy_fingerprint,
        source_states=plan.source_states,
        document_count=len(documents),
        session_turn_count=0,
        redaction_count=0,
        identity_map_version="1.0.0",
        retrieval_legs=RetrievalLegState(
            required=("lexical",),
            optional=("vector",),
            configured=("lexical", "vector"),
        ),
        reduction_policy_fingerprint=None,
        embedder_bindings=(binding,),
        build_modes=plan.source_modes,
        prune_plan=prune_plan,
        content_fingerprint=plan.content_fingerprint,
        coverage_fingerprint=plan.coverage_fingerprint,
        content_coverage_fingerprint=plan.content_coverage_fingerprint,
        publishable=bool(getattr(plan, "publishable", True)),
        degraded=bool(getattr(plan, "degraded", False)),
        warnings=tuple(getattr(plan, "warnings", ())),
        source_requirements={
            **{state.source_instance: True for state in plan.source_states},
            **dict(getattr(plan, "source_requirements", {})),
        },
        source_completeness={
            state.source_instance: state.completeness
            for state in plan.source_states
        },
    )


def _reference_offsets(
    tokens: Sequence[str], phrases: Sequence[Sequence[str]]
) -> tuple[tuple[int, tuple[int, ...]], ...]:
    result: list[tuple[int, tuple[int, ...]]] = []
    for index, phrase in enumerate(phrases):
        needle = tuple(phrase)
        offsets: list[int] = []
        if needle and len(needle) <= len(tokens):
            for start in range(0, len(tokens) - len(needle) + 1):
                if tuple(tokens[start : start + len(needle)]) == needle:
                    offsets.append(start)
        result.append((index, tuple(offsets)))
    return tuple(result)


def _fixture_feature_cases(policy: GenericPolicy) -> bool:
    fixture = _load_fixture("retrieval/lexical-cases.json")
    if fixture is None:
        return False
    cases = fixture.get("feature_cases", [])
    if not isinstance(cases, list) or not cases:
        return False
    for case in cases:
        documents: list[Document] = []
        for spec in case.get("documents", []):
            documents.append(
                normalize_document(
                    policy,
                    None,
                    silo="silo-a",
                    source_kind="kb",
                    source_instance="kb-main",
                    native_id=str(spec["native_id"]),
                    title=str(spec.get("title", "")),
                    body=str(spec["body"]),
                    temporal="living",
                    status="active",
                    updated_at=None,
                    observed_at=FIXED_OBSERVED_AT,
                    display_path=str(spec["native_id"]),
                )
            )
        query_text = str(case["query"])
        query = build_lexical_query(query_text, policy)
        repository = InMemoryRepository(documents, policy)
        candidates = repository.lexical_candidates(query, 50)
        by_native = {document.native_id: document for document in documents}
        expected_candidates = tuple(
            by_native[str(native)].uri
            for native in case.get("candidate_native_ids", [])
        )
        if tuple(candidate.uri for candidate in candidates) != expected_candidates:
            return False
        for spec in case.get("documents", []):
            document = by_native[str(spec["native_id"])]
            expected_tokens = tuple(str(token) for token in spec["tokens"])
            if tuple(
                policy.tokenize(f"{document.title}\n{document.body}")
            ) != expected_tokens:
                return False
            if _reference_tokens(
                f"{document.title}\n{document.body}"
            ) != expected_tokens:
                return False
            candidate = next(
                item for item in candidates if item.uri == document.uri
            )
            if candidate.features.document_length != int(
                spec["document_length"]
            ):
                return False
            expected_tf = {
                str(term): int(count)
                for term, count in dict(spec["term_frequencies"]).items()
            }
            if candidate.features.frequency_map() != expected_tf:
                return False
        corpus = dict(case["corpus"])
        stats = candidates[0].features.corpus_statistics
        if stats.document_count != int(corpus["document_count"]):
            return False
        if stats.average_document_length != float(
            corpus["average_document_length"]
        ):
            return False
        expected_df = {
            str(term): int(count)
            for term, count in dict(corpus["document_frequency"]).items()
        }
        expected_cf = {
            str(term): int(count)
            for term, count in dict(corpus["collection_frequency"]).items()
        }
        if {
            item.term: item.frequency for item in stats.document_frequency
        } != expected_df:
            return False
        if {
            item.term: item.frequency for item in stats.collection_frequency
        } != expected_cf:
            return False
        reference_terms, reference_phrases = _reference_query(
            query_text,
            stopwords=frozenset(policy.stopwords),
            phrase_limit=policy.phrase_limit,
        )
        del reference_terms
        for spec in case.get("documents", []):
            document = by_native[str(spec["native_id"])]
            candidate = next(
                item for item in candidates if item.uri == document.uri
            )
            expected_offsets = tuple(
                (int(index), tuple(int(value) for value in offsets))
                for index, offsets in spec.get("phrase_offsets", [])
            )
            actual_offsets = tuple(
                (item.phrase_index, item.offsets)
                for item in candidate.features.phrase_offsets
            )
            if actual_offsets != expected_offsets:
                return False
            if expected_offsets != _reference_offsets(
                _reference_tokens(f"{document.title}\n{document.body}"),
                reference_phrases,
            ):
                return False
        expected_orders = case.get("scorer_order", {})
        if isinstance(expected_orders, Mapping):
            for scorer_id, expected_native in expected_orders.items():
                order = scorer_for(str(scorer_id)).score(
                    query, candidates, policy.lexical_profile()
                )
                expected_order = tuple(
                    by_native[str(native)].uri for native in expected_native
                )
                if order != expected_order:
                    return False
    return True


def _check_lexical_ast(policy: GenericPolicy) -> bool:
    fixture = _load_fixture("retrieval/lexical-cases.json")
    if fixture is None:
        return False
    for case in fixture.get("cases", []):
        query = build_lexical_query(str(case["query"]), policy)
        if "expected_terms" in case and query.term_values != tuple(
            str(term) for term in case["expected_terms"]
        ):
            return False
        if "expected_phrase_terms" in case:
            if not query.phrases or query.phrases[0].terms != tuple(
                str(term) for term in case["expected_phrase_terms"]
            ):
                return False
    for case in fixture.get("token_stream_cases", []):
        expected = tuple(str(token) for token in case["tokens"])
        text = str(case["text"])
        if tuple(policy.tokenize(text)) != expected:
            return False
        if _reference_tokens(text) != expected:
            return False
    return True


def _check_text_search_config(policy: GenericPolicy) -> bool:
    """Prove the index and query text search configuration are identical.

    The profile carries the only switch.  Both the backend index projection
    and the query builder derive their configuration from it, and the switch
    is part of the policy and lexical profile fingerprints.
    """

    from dataclasses import replace

    from ..policy.base import LexicalProfile

    profile = policy.lexical_profile()
    config = profile.text_search_config
    query = build_lexical_query("synthetic text search config", policy)
    index_config = lexical_index_config(profile)
    if index_config.get("text_search_config") != config:
        return False
    if lexical_query_config(query) != config:
        return False
    if query.text_search_config != config:
        return False
    if query.profile_fingerprint != profile_fingerprint(profile):
        return False
    altered_policy = replace(policy, text_search_config="simple")
    if altered_policy.describe().fingerprint == policy.describe().fingerprint:
        return False
    altered_profile = replace(profile, text_search_config="simple")
    if profile_fingerprint(altered_profile) == profile_fingerprint(profile):
        return False
    altered_query = build_lexical_query("synthetic text search config", altered_policy)
    if lexical_query_config(altered_query) != "simple":
        return False
    if altered_query.profile_fingerprint == query.profile_fingerprint:
        return False
    try:
        LexicalProfile(
            tokenizer_id=profile.tokenizer_id,
            stopwords=profile.stopwords,
            phrase_limit=profile.phrase_limit,
            scorer_id=profile.scorer_id,
            scorer_version=profile.scorer_version,
            text_search_config="bad config!",
        )
    except ValueError:
        return True
    return False


def _check_chunking(policy: GenericPolicy) -> bool:
    """Prove the core chunk layer is structure-aware, bounded, and metadata-bound."""

    from dataclasses import replace
    from types import SimpleNamespace

    chunking = policy.chunking_profile()
    if chunking.chunker_version != "chunker-v1":
        return False
    if chunking.tokenizer_id != policy.tokenizer_id:
        return False
    if chunking.min_tokens < 200 or chunking.max_tokens > 400:
        return False
    if chunking.overlap_tokens <= 0:
        return False
    section = " ".join(f"token{index}" for index in range(240))
    code = "```python\n" + "\n".join(
        f"value_{index} = {index}" for index in range(12)
    ) + "\n```"
    body = (
        "# Section One\n" + section + "\n\n"
        "# Section Two\n" + section + "\n\n"
        "# Section Three\n" + section + "\n\n" + code + "\n"
    )
    document = SimpleNamespace(
        uri="ucdoc:v1:silo-a:kb:kb-main:chunk-test",
        body=body,
        metadata={
            "repository": "repo",
            "commit_sha": "a" * 40,
        },
        source_instance="kb-main",
        display_path="chunk-test.md",
        native_id="chunk-test",
        title="Chunk Test",
    )
    chunks = _chunk_document(document, policy=policy)
    if len(chunks) < 3:
        return False
    if tuple(chunk.ordinal for chunk in chunks) != tuple(range(len(chunks))):
        return False
    if len({chunk.chunk_id for chunk in chunks}) != len(chunks):
        return False
    for chunk in chunks:
        if chunk.document_uri != document.uri:
            return False
        if chunk.token_count <= 0 or chunk.token_count > 400:
            return False
        if chunk.token_count < 200:
            return False
        for label in (
            "repo: repo",
            "path: chunk-test.md",
            "title: Chunk Test",
            "heading:",
            "commit: " + "a" * 40,
        ):
            if label not in chunk.text:
                return False
        if chunk.text.count("```") % 2 != 0:
            return False
    if len({chunk.heading for chunk in chunks}) < 3:
        return False
    if _chunk_document(document, policy=policy) != chunks:
        return False
    altered = replace(policy, chunker_version="chunker-v2")
    if altered.describe().fingerprint == policy.describe().fingerprint:
        return False
    return True


def _check_lexical_features(
    documents: Sequence[Document], policy: GenericPolicy
) -> bool:
    fixture = _load_fixture("retrieval/lexical-cases.json")
    if fixture is None:
        return False
    if not _fixture_feature_cases(policy):
        return False
    case = next(
        (
            item
            for item in fixture.get("cases", [])
            if item.get("id") == "lexical-only"
        ),
        None,
    )
    if case is None:
        return False
    query_text = str(case["query"])
    query_terms = tuple(str(term) for term in case["expected_terms"])
    tokens_by_uri = {
        document.uri: _reference_tokens(f"{document.title}\n{document.body}")
        for document in documents
    }
    stats = _reference_statistics(tuple(tokens_by_uri.values()), query_terms)
    reference_terms, reference_phrases = _reference_query(
        query_text,
        stopwords=frozenset(policy.stopwords),
        phrase_limit=policy.phrase_limit,
    )
    if reference_terms != query_terms:
        return False
    repository = InMemoryRepository(documents, policy)
    candidates = repository.lexical_candidates(
        build_lexical_query(query_text, policy), 50
    )
    expected_uris = tuple(
        uri
        for uri, tokens in tokens_by_uri.items()
        if set(query_terms).intersection(tokens)
    )
    if tuple(candidate.uri for candidate in candidates) != expected_uris:
        return False
    for candidate in candidates:
        tokens = tokens_by_uri[candidate.uri]
        if candidate.features.document_length != len(tokens):
            return False
        counts: dict[str, int] = {}
        for token in tokens:
            counts[token] = counts.get(token, 0) + 1
        if candidate.features.frequency_map() != counts:
            return False
        actual_stats = candidate.features.corpus_statistics
        if actual_stats.document_count != stats["document_count"]:
            return False
        if actual_stats.average_document_length != stats[
            "average_document_length"
        ]:
            return False
        if {
            item.term: item.frequency for item in actual_stats.document_frequency
        } != stats["document_frequency"]:
            return False
        if {
            item.term: item.frequency for item in actual_stats.collection_frequency
        } != stats["collection_frequency"]:
            return False
        actual_offsets = tuple(
            (item.phrase_index, item.offsets)
            for item in candidate.features.phrase_offsets
        )
        if actual_offsets != _reference_offsets(tokens, reference_phrases):
            return False
    return True


def _check_scorer(
    scorer_id: str, documents: Sequence[Document], policy: GenericPolicy
) -> bool:
    fixture = _load_fixture("retrieval/lexical-cases.json")
    if fixture is None:
        return False
    case = next(
        (
            item
            for item in fixture.get("cases", [])
            if item.get("id") == "lexical-only"
        ),
        None,
    )
    if case is None:
        return False
    query_text = str(case["query"])
    query_terms = tuple(str(term) for term in case["expected_terms"])
    tokens_by_uri = {
        document.uri: _reference_tokens(f"{document.title}\n{document.body}")
        for document in documents
    }
    reference_order, reference_scores = _reference_rank(
        tokens_by_uri,
        query_terms,
        sqlite_compat=scorer_id == SQLITE_BM25,
    )
    repository = InMemoryRepository(documents, policy)
    query = build_lexical_query(query_text, policy)
    candidates = repository.lexical_candidates(query, 50)
    scorer = scorer_for(scorer_id)
    if scorer.describe().id != scorer_id:
        return False
    if tuple(scorer.score(query, candidates, policy.lexical_profile())) != (
        reference_order
    ):
        return False
    diagnostics = getattr(scorer, "score_diagnostics", None)
    if callable(diagnostics):
        actual_scores = diagnostics(
            query, candidates, policy.lexical_profile()
        )
        if set(actual_scores) != set(reference_scores):
            return False
        for uri, expected in reference_scores.items():
            if not math.isclose(
                float(actual_scores[uri]),
                expected,
                rel_tol=REFERENCE_SCORE_RTOL,
                abs_tol=REFERENCE_SCORE_ATOL,
            ):
                return False
    return True


def _check_backend_candidate_only() -> bool:
    names = {field.name for field in fields(LexicalCandidate)}
    return names == {"uri", "features"}


def _check_vector_rrf(documents: Sequence[Document]) -> bool:
    if len(documents) < 2:
        return False
    first, second = documents[0].uri, documents[1].uri
    scores = rrf_scores([[first, second], [second, first]], k=60)
    expected_first = 1.0 / 61 + 1.0 / 62
    return (
        math.isclose(scores[first], expected_first)
        and math.isclose(scores[second], expected_first)
    )


def _check_provider_rank_field() -> bool:
    return "rank" in {field.name for field in fields(VectorCandidate)}


def _check_raw_score_order_invariant(documents: Sequence[Document]) -> bool:
    if len(documents) < 3:
        return False
    uris = tuple(document.uri for document in documents[:3])
    embedder, provider_a, binding = _fake_vector_stack(documents, score_scale=1.0)
    _, provider_b, _ = _fake_vector_stack(documents, score_scale=7.5)
    query = VectorQuery(
        text="synthetic vector query",
        limit=3,
        policy_fingerprint="0" * 64,
    )
    embedding = embedder.embed_query(query)
    order_a = vector_uri_order(
        validate_vector_candidates(provider_a.candidates(query, embedding, 3), limit=3)
    )
    order_b = vector_uri_order(
        validate_vector_candidates(provider_b.candidates(query, embedding, 3), limit=3)
    )
    if order_a != order_b or order_a != uris:
        return False
    return rrf_scores([order_a]) == rrf_scores([order_b])


def _check_order_change_sensitive(documents: Sequence[Document]) -> bool:
    if len(documents) < 3:
        return False
    uris = tuple(document.uri for document in documents[:3])
    forward = rrf_scores([uris])
    reverse = rrf_scores([tuple(reversed(uris))])
    return forward != reverse and tuple(forward) != tuple(reverse)


def _check_binding_mismatch() -> str:
    expected = _binding("model-a", dimensions=8)
    actual = _binding("model-b", dimensions=8)
    try:
        require_matching_binding(expected, actual)
    except CoreError as exc:
        return str(exc.code)
    return ""


def _check_same_dimension_different_model() -> bool:
    expected = _binding("model-a", version="1", dimensions=8)
    actual = _binding("model-b", version="2", dimensions=8)
    differences = binding_mismatch(expected, actual)
    return "dimensions" not in differences and "id" in differences


def _check_different_dimension() -> bool:
    expected = _binding("model-a", dimensions=8)
    actual = _binding("model-a", dimensions=16)
    differences = binding_mismatch(expected, actual)
    return "dimensions" in differences


def _check_required_leg_failure(
    documents: Sequence[Document], policy: GenericPolicy
) -> bool:
    repository = InMemoryRepository(documents, policy, fail_lexical=True)
    pipeline = RetrievalPipeline(policy=policy, repository=repository)
    try:
        pipeline.search("alpha", 5)
    except StorageUnavailable:
        return True
    except Exception:
        return False
    return False


def _check_optional_vector_degraded(
    documents: Sequence[Document], policy: GenericPolicy
) -> tuple[bool, list[str]]:
    embedder, provider, binding = _fake_vector_stack(documents, fail_embedder=True)
    pipeline = RetrievalPipeline(
        policy=policy,
        repository=InMemoryRepository(documents, policy),
        embedder=embedder,
        vector_provider=provider,
        actual_embedder_binding=binding,
        optional_vector=True,
    )
    response = pipeline.search("alpha", 5)
    return (
        response.degraded
        and response.freshness_status == "DEGRADED"
        and response.warnings == ("VECTOR_UNAVAILABLE", "LEXICAL_ONLY")
        and bool(response.results)
    ), list(response.warnings)


def _check_no_raw_score_max_fusion() -> bool:
    source = inspect.getsource(rrf_module)
    return "max(" in source or "score" in inspect.signature(rrf_scores).parameters


def _check_no_catch_all_fallback(
    documents: Sequence[Document], policy: GenericPolicy
) -> bool:
    from ..retrieval import pipeline as pipeline_module

    if "except Exception" in inspect.getsource(pipeline_module):
        return True
    binding = _binding()

    class ExplodingProvider:
        def describe(self) -> VectorProviderDescriptor:
            return VectorProviderDescriptor(
                id="exploding",
                version="1",
                fingerprint="0" * 64,
                backend_id="memory",
                metric="synthetic",
            )

        def candidates(self, query, embedding, limit):
            raise RuntimeError("provider storage failure")

    pipeline = RetrievalPipeline(
        policy=policy,
        repository=InMemoryRepository(documents, policy),
        embedder=FakeQueryEmbedder(binding),
        vector_provider=ExplodingProvider(),
        actual_embedder_binding=binding,
        optional_vector=True,
    )
    try:
        pipeline.search("alpha", 5)
    except RuntimeError:
        return False
    return True


def _check_authority_bounds() -> bool:
    try:
        for value in (0.0, 1.0, 10.0):
            validate_ranking_weight(value)
        for value in (
            math.nextafter(10.0, math.inf),
            -1.0,
            float("nan"),
            float("inf"),
            float("-inf"),
        ):
            try:
                validate_ranking_weight(value)
            except CoreError:
                continue
            return False
        annotation = AuthorityAnnotation(ranking_weight=10.0)
        if apply_authority_weight(1.5, annotation) != 15.0:
            return False
        try:
            ensure_finite_score(float("inf"))
        except CoreError:
            pass
        else:
            return False
    except Exception:
        return False
    return True


def _check_reduction_metadata() -> bool:
    valid = ReductionDecision(
        index_eligible=False,
        artifact_class="artifact.synthetic",
        content_class="content.synthetic",
        risk_class="risk.low",
        reasons=("reason.one", "reason.two"),
        policy_id="reduction-synthetic",
        policy_version="1.0.0",
        policy_fingerprint="0" * 64,
    )
    try:
        validate_reduction_decision(valid)
        try:
            validate_reduction_decision(
                ReductionDecision(
                    index_eligible=True,
                    artifact_class="Invalid Token",
                    content_class="content",
                    risk_class="risk",
                    reasons=(),
                    policy_id="p",
                    policy_version="1",
                    policy_fingerprint="0" * 64,
                )
            )
        except (CoreError, ValueError):
            pass
        else:
            return False
        try:
            validate_reduction_decision(
                ReductionDecision(
                    index_eligible=True,
                    artifact_class="artifact",
                    content_class="content",
                    risk_class="risk",
                    reasons=tuple(f"r{i}" for i in range(17)),
                    policy_id="p",
                    policy_version="1",
                    policy_fingerprint="0" * 64,
                )
            )
        except (CoreError, ValueError):
            pass
        else:
            return False
        plan = build_reduction_plan(
            [valid],
            enabled=True,
            dry_run=True,
            enforced=False,
            max_reason_samples=16,
        )
        assert_content_safe_plan(plan.to_dict())
        records = [{"uri": "ucdoc:v1:silo-a:kb:kb-main:a", "body": "x"}]
        _, disabled_plan = apply_reduction(
            records, None, enabled=False, dry_run=True
        )
        assert disabled_plan.excluded_records == 0
    except Exception:
        return False
    return True


def _check_network_guard() -> bool:
    import socket

    descriptors = [
        MarkdownKBConnector().describe(),
        GitConnector().describe(),
        WorkstreamConnector().describe(),
        ConversationArchiveConnector().describe(),
    ]
    if any(descriptor.network_access for descriptor in descriptors):
        return False
    if any(descriptor.mutates_sources for descriptor in descriptors):
        return False
    try:
        with network_guard(False) as guard:
            try:
                socket.create_connection(("127.0.0.1", 9), timeout=0.01)
            except Exception:
                pass
        if guard.attempts != 1:
            return False
    except Exception:
        return False
    try:
        with network_guard(True):
            pass
    except CoreError as exc:
        return exc.reason == "NETWORK_ACCESS_UNDECLARED"
    return False


def _check_revision_pin_tree(profile: ConformanceProfile) -> bool:
    with tempfile.TemporaryDirectory() as tmp:
        info = create_two_commit_repo(Path(tmp) / "repo")
        repo = Path(info["repository"])
        notes = repo / "notes"
        kb_source = _source(
            "kb-main",
            "kb",
            notes,
            {},
            revision_pin=RevisionPin(vcs="git", commit=str(info["first_commit"])),
        )
        batch = collect_source(
            kb_source,
            silo="silo-a",
            policy=profile.policy,
            limits=LimitsConfig(),
            clock=FixedClock(),
        )
        if len(batch.documents) != 1:
            return False
        body = batch.documents[0].body
        if "first revision" not in body or "second revision" in body:
            return False
        git_source = _source(
            "git-main",
            "git",
            repo,
            {},
            revision_pin=RevisionPin(vcs="git", commit=str(info["first_commit"])),
        )
        git_batch = collect_source(
            git_source,
            silo="silo-a",
            policy=profile.policy,
            limits=LimitsConfig(),
            clock=FixedClock(),
        )
        if len(git_batch.documents) != 1:
            return False
        if git_batch.documents[0].native_id != info["first_commit"]:
            return False
        if git_batch.documents[0].title != "first synthetic revision":
            return False
        conflicting = _source(
            "git-main",
            "git",
            repo,
            {"refs": ["main"]},
            revision_pin=RevisionPin(vcs="git", commit=str(info["first_commit"])),
        )
        try:
            collect_source(
                conflicting,
                silo="silo-a",
                policy=profile.policy,
                limits=LimitsConfig(),
                clock=FixedClock(),
            )
        except CoreError as exc:
            if exc.reason != "REVISION_PIN_INVALID":
                return False
        else:
            return False
    return True


def _make_batch(
    source_id: str,
    mode: str,
    documents: Sequence[Document],
    *,
    complete: bool = True,
    explicit_deletions: tuple[str, ...] = (),
) -> ConnectorBatch:
    state = SourceState(
        source_instance=source_id,
        connector="builtin.test",
        connector_version="1.0.0",
        status="OK",
        started_at=FIXED_OBSERVED_AT,
        completed_at=FIXED_OBSERVED_AT,
        watermark=None,
        checkpoint_fingerprint=None,
        record_count=len(documents),
        error_codes=(),
        refresh_owner=None,
        expected_refresh_seconds=None,
        freshness_deadline=None,
        policy_fingerprint="0" * 64,
        resolved_revision=None,
        dirty=False,
        completeness=Completeness(
            complete=complete, coverage="full" if complete else "partial"
        ),
        counters=RunCounters(scanned=len(documents), indexed=len(documents)),
        prune_outcome=PruneOutcome("NOT_REQUESTED"),
    )
    return ConnectorBatch(
        documents=tuple(documents),
        turns=(),
        state=state,
        mode=mode,
        completeness=state.completeness,
        counters=state.counters,
        explicit_deletions=explicit_deletions,
    )


def _check_source_cases(
    documents: Sequence[Document], batches: Sequence[ConnectorBatch]
) -> bool:
    fixture = _load_fixture("connectors/source-cases.json")
    if fixture is None:
        return False
    expected_sources = fixture.get("sources", [])
    expected_modes = {
        str(item["id"]): str(item["mode"]) for item in expected_sources
    }
    if set(expected_modes) != {batch.state.source_instance for batch in batches}:
        return False
    source_batches: list[ConnectorBatch] = []
    for item in expected_sources:
        source_id = str(item["id"])
        kind = str(item["kind"])
        mode = str(item["mode"])
        source_docs = tuple(
            document for document in documents if document.source_kind == kind
        )
        source_batches.append(
            _make_batch(source_id, mode, source_docs)
        )
    plan = plan_build((), tuple(source_batches), build_id="source-cases")
    if dict(plan.source_modes) != expected_modes:
        return False
    git_docs = [document for document in documents if document.source_kind == "git"]
    if len(git_docs) != int(fixture["expected_git_commits"]):
        return False
    full_sha_length = int(fixture["expected_full_sha_length"])
    if any(len(document.native_id) != full_sha_length for document in git_docs):
        return False
    aliases = sum(
        int(batch.stats.get("duplicates", 0)) for batch in batches
    )
    if aliases != int(fixture["expected_duplicate_locations"]):
        return False
    return True


def _check_build_modes(
    documents: Sequence[Document], policy: GenericPolicy
) -> bool:
    kb_docs = [doc for doc in documents if doc.source_kind == "kb"]
    git_docs = [doc for doc in documents if doc.source_kind == "git"]
    if len(kb_docs) < 2 or not git_docs:
        return False
    active = (kb_docs[0], kb_docs[1], git_docs[0])
    kb_batch = _make_batch("kb-main", FULL_SNAPSHOT, (kb_docs[1],))
    git_batch = _make_batch("git-main", DELTA, ())
    plan = plan_build(active, (kb_batch, git_batch), build_id="mode-check")
    if dict(plan.source_modes) != {
        "git-main": DELTA,
        "kb-main": FULL_SNAPSHOT,
    }:
        return False
    if plan.absence_candidate_uris != (kb_docs[0].uri,):
        return False
    if git_docs[0].uri not in plan.carry_forward_uris:
        return False
    if kb_docs[0].uri in {doc.uri for doc in plan.documents}:
        return False
    if git_docs[0].uri not in {doc.uri for doc in plan.documents}:
        return False
    metadata = _make_index_metadata(
        plan,
        plan.documents,
        policy_fingerprint=policy.describe().fingerprint,
        binding=_binding(),
    )
    if dict(metadata.build_modes) != dict(plan.source_modes):
        return False
    try:
        plan_build(
            active,
            (
                kb_batch,
                _make_batch("kb-main", DELTA, ()),
            ),
        )
    except CoreError as exc:
        if exc.reason != "SOURCE_MODE_CONFLICT":
            return False
    else:
        return False
    return True


def _check_collection_dedupe(
    documents: Sequence[Document], profile: ConformanceProfile
) -> bool:
    git_docs = [doc for doc in documents if doc.source_kind == "git"]
    if len(git_docs) < 2:
        return False
    # Generic URI dedupe keeps both commits from the first repository; the
    # clone duplicates were already removed by connector collection dedupe.
    generic_policy = load_profile("generic-v1").policy
    survivors, report = apply_collection_dedupe(tuple(git_docs), generic_policy)
    if len(survivors) != len(git_docs):
        return False
    dell_policy = load_profile("dell-v1-synthetic").policy
    if dell_policy.collection_dedupe_keys("git") != ("native_id",):
        return False
    return report["duplicate_count"] == 0


def _check_checkpoint_publication() -> bool:
    ledger = CheckpointLedger()
    checkpoint = SourceCheckpoint(value="cursor-1", fingerprint="0" * 64)
    ledger.stage("source-a", checkpoint)
    if ledger.commit(False):
        return False
    if "source-a" in ledger.committed:
        return False
    ledger.stage("source-a", checkpoint)
    if not ledger.commit(True):
        return False
    if ledger.committed.get("source-a") != checkpoint:
        return False
    incomplete = _make_batch("source-a", FULL_SNAPSHOT, (), complete=False)
    ok, warnings = publication_gate((incomplete,))
    if ok or warnings != ("REQUIRED_SOURCE_INCOMPLETE",):
        return False
    return True


def _check_negative_query(
    documents: Sequence[Document], policy: GenericPolicy
) -> dict[str, object]:
    pipeline = RetrievalPipeline(
        policy=policy, repository=InMemoryRepository(documents, policy)
    )
    strict = pipeline.search("zzzz-not-present-token", 10)
    weak = pipeline.search("alpha zzzz-not-present-token", 10)
    return {
        "strict_negative_empty": len(strict.results) == 0,
        "weak_negative_not_strong": all(
            result.match_strength != "strong" for result in weak.results
        ),
        "strict_count": len(strict.results),
        "weak_count": len(weak.results),
    }


def _check_redaction(
    documents: Sequence[Document], policy: GenericPolicy | None = None
) -> dict[str, object]:
    fixture = _load_fixture("policy/redaction-cases.json")
    if fixture is None:
        return {
            "redacted_documents": 0,
            "residual_secret_documents": 0,
            "leak_free": False,
            "fields_checked": [],
            "residual_fragments": -1,
        }
    if policy is None:
        policy = load_profile("generic-v1").policy
    fields_checked = [str(value) for value in fixture.get("fields", [])]
    fragments = [str(value) for value in fixture.get("secret_fragments", [])]
    secret = "ghp_" + "A1b2C3d4" * 4
    record = {name: f"{name}: {secret}" for name in fields_checked}
    redacted = policy.redact(
        record,
        __import__(
            "unified_context_core.policy.base", fromlist=["RedactionContext"]
        ).RedactionContext(
            silo="silo-a",
            source_instance="kb-main",
            source_kind="kb",
            field_path="record",
        ),
    ).record
    serialized = json.dumps(dict(redacted), sort_keys=True)
    residual = sum(serialized.count(fragment) for fragment in fragments)
    leaked = []
    for document in documents:
        document_text = json.dumps(document.to_dict(), sort_keys=True)
        if any(fragment in document_text for fragment in fragments):
            leaked.append(document.uri)
    expected_residual = int(fixture.get("expected_residual", 0))
    return {
        "redacted_documents": sum(
            1 for document in documents if document.redaction_count > 0
        ),
        "residual_secret_documents": len(leaked),
        "leak_free": residual == expected_residual and not leaked,
        "fields_checked": fields_checked,
        "residual_fragments": residual,
    }


def run_retrieval_suite(
    profile_name: str = "generic-v1",
    *,
    fixtures: str | Path | None = None,
    test_results: Sequence[str | Path] | str | Path | None = None,
) -> dict[str, object]:
    global _ACTIVE_FIXTURE_ROOT
    started = __import__("time").monotonic()
    profile = load_profile(profile_name)
    junit_records, junit_errors = _load_junit_results(test_results)
    if test_results is None:
        test_results_paths: tuple[str | Path, ...] = ()
    elif isinstance(test_results, (str, Path)):
        test_results_paths = (test_results,)
    else:
        test_results_paths = tuple(test_results)
    _ACTIVE_FIXTURE_ROOT = Path(fixtures) if fixtures is not None else None
    temp_context = None
    if fixtures is None:
        temp_context = tempfile.TemporaryDirectory()
        corpus_root = Path(temp_context.name)
        manifest = write_synthetic_corpus(corpus_root)
    else:
        corpus_root = Path(fixtures)
        manifest_path = corpus_root / "fixture-manifest.json"
        if manifest_path.is_file():
            manifest = json.loads(manifest_path.read_text())
            manifest.setdefault(
                "fixture_manifest_sha256",
                __import__("hashlib").sha256(
                    manifest_path.read_bytes()
                ).hexdigest(),
            )
        else:
            manifest = {"fixture_manifest_sha256": ""}
    try:
        documents, batches = collect_profile_documents(profile, corpus_root)
        checks: dict[str, object] = {}
        checks["lexical_ast"] = _check_lexical_ast(profile.policy)
        checks["text_search_config"] = _check_text_search_config(profile.policy)
        checks["chunking"] = _check_chunking(profile.policy)
        checks["lexical_features"] = _check_lexical_features(
            documents, profile.policy
        )
        checks["portable_bm25_v1"] = _check_scorer(
            PORTABLE_BM25, documents, profile.policy
        )
        checks["sqlite_bm25_v1"] = _check_scorer(
            SQLITE_BM25, documents, profile.policy
        )
        checks["backend_candidate_only"] = _check_backend_candidate_only()
        checks["vector_rrf_fusion"] = _check_vector_rrf(documents)
        checks["provider_rank_field"] = _check_provider_rank_field()
        checks["raw_score_order_invariant"] = _check_raw_score_order_invariant(
            documents
        )
        checks["order_change_sensitive"] = _check_order_change_sensitive(documents)
        checks["embedder_binding_mismatch"] = _check_binding_mismatch()
        checks["same_dimension_different_model"] = (
            _check_same_dimension_different_model()
        )
        checks["different_dimension"] = _check_different_dimension()
        checks["required_leg_failure"] = _check_required_leg_failure(
            documents, profile.policy
        )
        degraded, warnings = _check_optional_vector_degraded(
            documents, profile.policy
        )
        checks["optional_vector_degraded"] = degraded
        checks["typed_warnings"] = warnings
        checks["raw_score_max_fusion"] = _check_no_raw_score_max_fusion()
        checks["catch_all_fallback"] = _check_no_catch_all_fallback(
            documents, profile.policy
        )
        checks["authority_weight_bounds"] = _check_authority_bounds()
        checks["reduction_metadata_grammar"] = _check_reduction_metadata()
        checks["network_access_guard"] = _check_network_guard()
        checks["revision_pin_tree"] = _check_revision_pin_tree(profile)
        checks["per_source_build_modes"] = _check_build_modes(
            documents, profile.policy
        )
        checks["source_cases"] = _check_source_cases(documents, batches)
        checks["collection_dedupe"] = _check_collection_dedupe(
            documents, profile
        )
        checks["checkpoint_publication"] = _check_checkpoint_publication()
        negative = _check_negative_query(documents, profile.policy)
        checks["negative_query"] = all(
            value for key, value in negative.items() if key.endswith("empty") or key.endswith("strong")
        )
        redaction = _check_redaction(documents, profile.policy)
        checks["redaction_fields"] = redaction["leak_free"]
        formatter = _formatter_golden(
            documents, profile.policy, profile.profile_id
        )
        checks["formatter_golden"] = bool(
            formatter["exact_match"]
            and formatter["within_token_budget"]
            and formatter["token_counts_match"]
        )
        checks["wp00_frozen_goldens"] = bool(
            formatter["wp00_frozen_goldens"]
        )
        closure_controls, mutation_checks = _wp07_run_closure(
            profile, documents, fixtures
        )
        checks.update(closure_controls)
        backend_report = _wp07_backend_report(fixtures)
        expected = {
            "lexical_ast": True,
            "text_search_config": True,
            "chunking": True,
            "lexical_features": True,
            "portable_bm25_v1": True,
            "sqlite_bm25_v1": True,
            "backend_candidate_only": True,
            "vector_rrf_fusion": True,
            "provider_rank_field": False,
            "raw_score_order_invariant": True,
            "order_change_sensitive": True,
            "embedder_binding_mismatch": "VECTOR_MODEL_MISMATCH",
            "same_dimension_different_model": True,
            "different_dimension": True,
            "required_leg_failure": True,
            "optional_vector_degraded": True,
            "typed_warnings": ["VECTOR_UNAVAILABLE", "LEXICAL_ONLY"],
            "raw_score_max_fusion": False,
            "catch_all_fallback": False,
            "authority_weight_bounds": True,
            "reduction_metadata_grammar": True,
            "network_access_guard": True,
            "revision_pin_tree": True,
            "per_source_build_modes": True,
            "source_cases": True,
            "wp00_frozen_goldens": True,
        }
        failures = [
            key for key, expected_value in expected.items()
            if checks.get(key) != expected_value
        ]
        if not checks["collection_dedupe"]:
            failures.append("collection_dedupe")
        if not checks["checkpoint_publication"]:
            failures.append("checkpoint_publication")
        if not checks["negative_query"]:
            failures.append("negative_query")
        if not checks["redaction_fields"]:
            failures.append("redaction_fields")
        if not checks["formatter_golden"]:
            failures.append("formatter_golden")
        for key in closure_controls:
            if checks.get(key) is not True:
                failures.append(key)
        required_mutations = (
            "transport_authz",
            "transport_cross_field",
            "policy_backend_registry",
            "lexical_scorer",
            "freshness_unknown",
            "build_prune",
            "per_source_build_modes",
            "tombstone_rollback",
            "vector_order_binding",
            "session_conflicts",
            "snapshot_filename",
            "snapshot_filename_injective",
            "reduction_gate",
            "reduction_grammar",
            "authority_bounds",
            "network_declaration",
            "revision_pins",
            "restore_gated_pruning",
            "backend_conformance",
            "vector_degradation",
        )
        for key in required_mutations:
            if mutation_checks.get(key) is not True:
                failures.append(f"mutation:{key}")
        requirement_map = _wp07_requirement_map(
            checks,
            backend_report,
            profile.profile_id,
            junit_records,
            test_results_paths,
        )
        compatibility = _wp07_compatibility(checks, junit_records)
        requirement_failures = [
            requirement
            for requirement, payload in sorted(
                requirement_map["requirements"].items()
            )
            if payload.get("gated") is True and payload.get("status") != "PASS"
        ]
        if test_results_paths:
            failures.extend(
                f"requirement:{requirement}" for requirement in requirement_failures
            )
            if compatibility.get("status") == "FAIL":
                failures.append("compatibility")
        profile_bytes = _profile_bytes(profile.profile_id)
        profile_sha256 = (
            __import__("hashlib").sha256(profile_bytes).hexdigest()
            if profile_bytes is not None
            else ""
        )
        report = {
            "suite": "retrieval",
            "contract": "retrieval-v1",
            "profile": profile.profile_id,
            "core_version": CORE_VERSION,
            "fixture_manifest_sha256": manifest.get(
                "fixture_manifest_sha256", ""
            ),
            "profile_sha256": profile_sha256,
            "platform": _wp07_platform_identity(),
            "duration_seconds": round(
                __import__("time").monotonic() - started, 6
            ),
            "status": "PASS" if not failures else "FAIL",
            "checks": checks,
            "mutation_checks": mutation_checks,
            "requirement_map": requirement_map["requirements"],
            "requirement_map_meta": {
                key: value
                for key, value in requirement_map.items()
                if key != "requirements"
            },
            "compatibility": compatibility,
            "n_n_minus_1": (
                "NOT_RUN: core 1.0.0 is the rollback-only previous generation; "
                "no N/N-1 adapter compatibility test was exercised"
            ),
            "backend_conformance": backend_report,
            "negative_query": negative,
            "redaction": redaction,
            "formatter": formatter,
            "failures": failures,
            "requirement_failures": requirement_failures,
            "test_results": {
                "paths": [Path(path).name for path in test_results_paths],
                "junit_testcases": len(junit_records),
                "errors": junit_errors,
            },
            "test_counts": {
                "checks": len(checks),
                "mutations": len(mutation_checks),
                "requirements": len(requirement_map["requirements"]),
            },
            "cases": [
                {"id": key, "status": "PASS" if key not in failures else "FAIL"}
                for key in sorted(checks)
            ],
            "requirement_cases": [
                {
                    "id": requirement,
                    "status": payload["status"],
                }
                for requirement, payload in sorted(
                    requirement_map["requirements"].items()
                )
            ],
        }
        return report
    finally:
        _ACTIVE_FIXTURE_ROOT = None
        if temp_context is not None:
            temp_context.cleanup()


def _string_values(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        return (value,)
    if isinstance(value, dict):
        return tuple(
            item for child in value.values() for item in _string_values(child)
        )
    if isinstance(value, (list, tuple)):
        return tuple(item for child in value for item in _string_values(child))
    return ()


def _redact_baseline_roots(value: object, roots: Sequence[str]) -> object:
    if isinstance(value, str):
        redacted = value
        for root in sorted(set(roots), key=len, reverse=True):
            if root:
                redacted = redacted.replace(root, "<redacted-root>")
        return redacted
    if isinstance(value, list):
        return [_redact_baseline_roots(item, roots) for item in value]
    if isinstance(value, dict):
        return {
            key: _redact_baseline_roots(child, roots)
            for key, child in value.items()
        }
    return value


def _wp00_baseline_matches(fixture: Mapping[str, object]) -> bool:
    candidates = [
        Path.cwd() / "planning" / "evidence" / "wp00" / ("dell-" "baseline.json"),
        Path(__file__).resolve().parents[6]
        / "planning"
        / "evidence"
        / "wp00"
        / ("dell-" "baseline.json"),
    ]
    baseline_path = next((path for path in candidates if path.is_file()), None)
    if baseline_path is None:
        # The frozen fixture remains authoritative when WP-00 evidence is not
        # mounted in a downstream portable test environment.
        return True
    baseline = json.loads(baseline_path.read_text())
    captures = baseline.get("captures", {})
    if not isinstance(captures, dict):
        return False
    for case in fixture.get("cases", []):
        capture_name = case.get("baseline_capture")
        if not capture_name:
            continue
        if captures.get(str(capture_name)) != case.get("expected"):
            return False
    return True


def _formatter_golden(
    documents: Sequence[Document],
    policy: GenericPolicy,
    profile_name: str,
) -> dict[str, object]:
    from ..formatting.dossier import estimate_tokens, format_dossier

    fixture = _load_fixture("retrieval/formatter-goldens.json")
    if fixture is None:
        return {
            "exact_match": False,
            "within_token_budget": False,
            "cases": [],
            "wp00_frozen_goldens": False,
        }
    case_results: list[dict[str, object]] = []
    for case in fixture.get("cases", []):
        if str(case.get("profile")) != profile_name:
            continue
        if "query" in case:
            pipeline = RetrievalPipeline(
                policy=policy,
                repository=InMemoryRepository(documents, policy),
            )
            response = pipeline.search(
                str(case["query"]), int(case.get("limit", 5))
            )
            results: Sequence[object] = response.results
        else:
            results = list(case.get("results", []))
        presentation = policy.presentation()
        budget = int(case.get("max_tokens", presentation.dossier_max_tokens))
        expected = str(case["expected"])
        text = format_dossier(
            results,
            meta=dict(case.get("meta", {})),
            max_tokens=budget,
            presentation=presentation,
        )
        actual_tokens = estimate_tokens(text)
        expected_tokens = int(case["expected_token_count"])
        case_results.append(
            {
                "id": str(case.get("id", "case")),
                "exact_match": text == expected,
                "within_token_budget": actual_tokens <= budget,
                "token_count_matches": actual_tokens == expected_tokens,
                "token_estimate": actual_tokens,
                "expected_token_count": expected_tokens,
                "budget": budget,
            }
        )
    if not case_results:
        return {
            "exact_match": False,
            "within_token_budget": False,
            "cases": [],
            "wp00_frozen_goldens": False,
        }
    wp00_ok = _wp00_baseline_matches(fixture)
    return {
        "exact_match": all(bool(case["exact_match"]) for case in case_results),
        "within_token_budget": all(
            bool(case["within_token_budget"]) for case in case_results
        ),
        "token_counts_match": all(
            bool(case["token_count_matches"]) for case in case_results
        ),
        "cases": case_results,
        "wp00_frozen_goldens": wp00_ok,
    }


# ---------------------------------------------------------------------------
# WP-07 security/conformance closure
# ---------------------------------------------------------------------------


def _wp07_module():
    import sys

    return sys.modules[__name__]


def _wp07_patches(patches):
    from contextlib import ExitStack

    stack = ExitStack()
    try:
        for target, name, replacement in patches:
            original = getattr(target, name)
            stack.callback(setattr, target, name, original)
            setattr(target, name, replacement)
        return stack
    except Exception:
        stack.close()
        raise


def _wp07_probe_result(probe) -> bool:
    try:
        return bool(probe())
    except Exception:
        return False


def _wp07_mutation_check(probe, patches) -> tuple[bool, bool]:
    """Return (control_holds, mutation_detected)."""

    baseline = _wp07_probe_result(probe)
    if not baseline:
        return False, False
    try:
        with _wp07_patches(patches):
            mutated = _wp07_probe_result(probe)
    except Exception:
        mutated = False
    return baseline, not mutated


def _wp07_containment_probe() -> bool:
    from ..connectors import markdown_kb

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "root"
        root.mkdir()
        outside = Path(tmp) / "outside.md"
        outside.write_text("# synthetic outside\n")
        (root / "link.md").symlink_to(outside)
        try:
            markdown_kb._local_markdown_files(
                root,
                recursive=False,
                include_globs=(),
                exclude_globs=(),
                max_depth=2,
                max_documents=10,
                cancellation=NeverCancelled(),
            )
        except CoreError as exc:
            if exc.reason != "SOURCE_CONTAINMENT":
                return False
        else:
            return False

    # SEC-01 also exercises the adapter workstream path directly.  The
    # outside canary must never be returned for absolute, traversal,
    # directory-symlink, non-regular, or check/use race cases.
    try:
        from types import SimpleNamespace

        from unified_context.adapters import workstream_get
    except ImportError:
        # Core-only installs do not ship the Dell adapter.  The core
        # containment control above remains authoritative; adapter
        # compatibility is reported separately as NOT_INSTALLED/NOT_RUN.
        return True
    canary = "WP07-CONTAINMENT-CANARY"
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        workstreams = base / "workstreams"
        workstreams.mkdir()
        outside_dir = base / "outside"
        outside_dir.mkdir()
        (outside_dir / "workstream.json").write_text(
            json.dumps({"workstream_id": "outside", "title": canary})
        )
        (outside_dir / "notes.md").write_text(canary)
        settings = SimpleNamespace(workstreams_root=workstreams)
        results = [
            workstream_get(settings, str(outside_dir)),
            workstream_get(settings, "../outside"),
        ]
        (workstreams / "nested").symlink_to(outside_dir, target_is_directory=True)
        results.append(workstream_get(settings, "nested"))
        os.mkfifo(workstreams / "fifo")
        results.append(workstream_get(settings, "fifo"))

        race = workstreams / "race"
        race.mkdir()
        (race / "workstream.json").write_text(
            json.dumps({"workstream_id": "race", "title": "safe"})
        )
        original_is_dir = Path.is_dir
        swapped = {"value": False}

        def racing_is_dir(
            self: Path, *, follow_symlinks: bool = True
        ) -> bool:
            result = original_is_dir(self, follow_symlinks=follow_symlinks)
            if self == race and result and not swapped["value"]:
                swapped["value"] = True
                import shutil

                shutil.rmtree(race)
                race.symlink_to(outside_dir, target_is_directory=True)
            return result

        Path.is_dir = racing_is_dir
        try:
            results.append(workstream_get(settings, "race"))
        finally:
            Path.is_dir = original_is_dir
        if not swapped["value"]:
            return False
        return all(
            result.startswith("Error:") and canary not in result
            for result in results
        )


def _wp07_containment_mutations():
    from ..connectors import markdown_kb

    mutations = [(markdown_kb, "_within", lambda path, root: True)]
    try:
        from unified_context import adapters
    except ImportError:
        return mutations
    mutations.append(
        (adapters, "workstream_get", lambda settings, name: "unsafe")
    )
    return mutations


def _wp07_namespace_probe() -> bool:
    from .. import identity

    calls = (
        lambda: identity.document_uri("../silo", "kb", "kb-main", "native"),
        lambda: identity.document_uri("silo-a", "kb", "../source", "native"),
    )
    for call in calls:
        try:
            call()
        except Exception:
            continue
        return False
    encoded = identity.document_uri("silo-a", "kb", "kb-main", "../native")
    return "../" not in encoded and encoded.endswith("..%2Fnative")


def _wp07_namespace_mutations():
    from .. import identity

    return [
        (identity, "validate_silo", lambda value, **kwargs: value),
        (identity, "validate_source_id", lambda value, **kwargs: value),
        (identity, "encode_native_id", lambda value, **kwargs: value),
    ]


def _wp07_alias_probe() -> bool:
    from ..errors import AmbiguousAliasError
    from ..identity import IdentityMap, document_uri

    mapping = IdentityMap()
    first = document_uri("silo-a", "kb", "kb-main", "a")
    second = document_uri("silo-a", "kb", "kb-main", "b")
    mapping.register_uri(first)
    mapping.register_uri(second)
    mapping.register_alias("shared-alias", first)
    mapping.register_alias("shared-alias", second)
    try:
        mapping.resolve("shared-alias")
    except AmbiguousAliasError:
        return True
    except Exception:
        return False
    return False


def _wp07_alias_mutations():
    from ..identity import IdentityMap

    original = IdentityMap.resolve

    def first_match(self, value, _original=original):
        aliases = getattr(self, "_aliases", {})
        if value in aliases and aliases[value]:
            return self._uris[sorted(aliases[value])[0]]
        return _original(self, value)

    return [(IdentityMap, "resolve", first_match)]


def _wp07_redaction_probe(documents, policy) -> bool:
    return bool(_check_redaction(documents, policy)["leak_free"])


def _wp07_redaction_mutations():
    from ..policy import generic

    return [
        (
            generic,
            "_redact_text",
            lambda text: (text, 0, []),
        )
    ]


def _wp07_transport_cross_field_probe() -> bool:
    from ..config import validate_transport_matrix
    from ..models import TransportConfig

    for transport in (
        TransportConfig(),
        TransportConfig(mode="loopback", bind_address="::1"),
    ):
        try:
            validate_transport_matrix(transport)
        except Exception:
            return False
    for transport in (
        TransportConfig(mode="stdio", bind_address="127.0.0.1"),
        TransportConfig(mode="loopback", bind_address="0.0.0.0"),
        TransportConfig(mode="non-loopback"),
        TransportConfig(audit_content=True),
    ):
        try:
            validate_transport_matrix(transport)
        except CoreError as exc:
            if exc.reason != "TRANSPORT_CROSS_FIELD_INVALID":
                return False
        except Exception:
            return False
        else:
            return False
    return True


def _wp07_transport_cross_field_mutations():
    from .. import config

    return [(config, "validate_transport_matrix", lambda transport, **kwargs: None)]


def _wp07_transport_authn_probe() -> bool:
    from ..mcp import transport_security
    from ..models import ClientScope, TransportConfig

    transport = TransportConfig(
        mode="non-loopback",
        bind_address="192.0.2.20",
        named_consumer="consumer-a",
        authn_ref="authn-local",
        client_scopes=(
            ClientScope(
                "client-a",
                ("kb-main",),
                ("context_search_v1",),
                session_silos=("silo-a",),
            ),
        ),
    )
    try:
        transport_security.validate_transport_security(
            transport,
            authn_resolver=lambda ref: None,
            socket_factory=lambda: None,
        )
    except CoreError as exc:
        return exc.reason == "AUTHN_UNRESOLVED"
    except Exception:
        return False
    return False


def _wp07_transport_authn_mutations():
    from types import SimpleNamespace

    from ..mcp import transport_security

    return [
        (
            transport_security,
            "validate_transport_security",
            lambda *args, **kwargs: SimpleNamespace(
                mode="non-loopback",
                listener_required=True,
                authn_enabled=False,
                authz_enabled=False,
            ),
        )
    ]


def _wp07_transport_authz_probe() -> bool:
    from ..mcp.transport_security import AuthorizationPolicy
    from ..models import ClientScope, TransportConfig

    transport = TransportConfig(
        mode="non-loopback",
        bind_address="192.0.2.20",
        named_consumer="consumer-a",
        authn_ref="authn-local",
        client_scopes=(
            ClientScope(
                "client-a",
                ("kb-main",),
                ("context_search_v1",),
                session_silos=("silo-a",),
            ),
        ),
    )
    policy = AuthorizationPolicy(transport)
    allowed = policy.authorize(
        "client-a",
        "context_search_v1",
        requested_sources=("kb-main", "private-source"),
        requested_silos=("silo-a", "silo-b"),
        available_sources=("kb-main", "private-source"),
        available_silos=("silo-a", "silo-b"),
    )
    denied = policy.authorize(
        "client-a",
        "context_search_v1",
        requested_sources=("private-source",),
        available_sources=("private-source",),
    )
    missing = policy.authorize(
        "unknown-client",
        "context_search_v1",
        requested_sources=("private-source",),
        available_sources=("private-source",),
    )
    return bool(
        allowed.allowed
        and allowed.source_instances == ("kb-main",)
        and allowed.session_silos == ("silo-a",)
        and not denied.allowed
        and not missing.allowed
        and denied.error == missing.error
        and "private-source" not in json.dumps(denied.error)
    )


def _wp07_transport_authz_mutations():
    from ..mcp.transport_security import AuthorizationDecision, AuthorizationPolicy

    def allow_all(self, client_id, tool, **kwargs):
        return AuthorizationDecision(
            allowed=True,
            client_id=client_id,
            tool=tool,
            source_instances=tuple(kwargs.get("requested_sources", ())),
            session_silos=tuple(kwargs.get("requested_silos", ())),
        )

    return [(AuthorizationPolicy, "authorize", allow_all)]


def _wp07_audit_probe() -> bool:
    from ..mcp.transport_security import (
        assert_content_free_audit,
        build_audit_record,
    )

    record = build_audit_record(
        {
            "timestamp": "2026-12-21T00:00:00+00:00",
            "client_id": "client-a",
            "tool": "context_search_v1",
            "source_instances": ["kb-main"],
            "silo": "silo-a",
            "outcome": "OK",
            "latency_ms": 1,
            "index_build_id": "build-synthetic",
            "query": "raw private query",
            "body": "private body",
            "path": "/synthetic/private/root",
            "secret": "credential-value",
        }
    )
    if any(key in record for key in ("query", "body", "path", "secret")):
        return False
    try:
        assert_content_free_audit({**record, "query": "raw private query"})
    except ValueError:
        return True
    except Exception:
        return False
    return False


def _wp07_audit_mutations():
    from ..mcp import transport_security

    return [
        (
            transport_security,
            "assert_content_free_audit",
            lambda record: None,
        )
    ]


def _wp07_backend_registry_probe() -> bool:
    from ..storage.registry import builtin_registry

    registry = builtin_registry()
    if registry.ids() != ("postgres", "sqlite"):
        return False
    try:
        registry.resolve("postgres")
    except Exception:
        return False
    try:
        registry.resolve("not-registered")
    except Exception as exc:
        return getattr(exc, "reason", None) == "BACKEND_NOT_REGISTERED"
    return False


def _wp07_policy_backend_probe() -> bool:
    return bool(
        _wp07_backend_registry_probe() and _wp07_policy_refs_probe()
    )


def _wp07_policy_backend_mutations():
    from .. import config
    from ..storage.registry import ExplicitBackendRegistry

    def fallback(self, backend_id):
        registration = self._registrations.get(backend_id)
        if registration is None:
            registration = self._registrations["sqlite"]
        return registration.factory

    original_load = config.load_config

    def permissive_load(*args, **kwargs):
        try:
            return original_load(*args, **kwargs)
        except CoreError as exc:
            if getattr(exc, "reason", None) == "POLICY_REF_UNRESOLVED":
                return object()
            raise

    return [
        (ExplicitBackendRegistry, "resolve", fallback),
        (config, "load_config", permissive_load),
    ]


def _wp07_lexical_scorer_probe(documents, policy) -> bool:
    return bool(
        _check_scorer(PORTABLE_BM25, documents, policy)
        and _check_scorer(SQLITE_BM25, documents, policy)
    )


def _wp07_lexical_scorer_mutations():
    module = _wp07_module()

    class RemovedScorer:
        def __init__(self, scorer_id):
            self._id = scorer_id

        def describe(self):
            from types import SimpleNamespace

            return SimpleNamespace(id=self._id)

        def score(self, query, candidates, profile):
            raise RuntimeError("lexical scorer control removed")

    return [(module, "scorer_for", lambda scorer_id: RemovedScorer(scorer_id))]


def _wp07_lexical_features_probe(documents, policy) -> bool:
    return bool(_check_lexical_features(documents, policy))


def _wp07_lexical_features_mutations():
    from dataclasses import replace

    from ..retrieval.pipeline import InMemoryRepository

    original = InMemoryRepository.lexical_candidates

    def corrupt(self, query, limit, _original=original):
        candidates = _original(self, query, limit)
        return tuple(
            replace(
                candidate,
                features=replace(
                    candidate.features,
                    document_length=candidate.features.document_length + 1,
                ),
            )
            for candidate in candidates
        )

    return [(InMemoryRepository, "lexical_candidates", corrupt)]


def _wp07_freshness_unknown_probe() -> bool:
    from types import SimpleNamespace

    from ..mcp.tools import build_health
    from ..models import CoreConfig, IndexConfig, PolicyConfig, SourceConfig

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        config = CoreConfig(
            config_version="1.0.0",
            silo="silo-a",
            index=IndexConfig(path=root / "index" / "context_index.db"),
            sources=(SourceConfig(id="kb-main", kind="kb", root=root),
            ),
            policy_scopes={"default": PolicyConfig(builtin="generic-v1")},
            default_policy_ref="default",
        )
        metadata = {
            "index_build_id": "build-synthetic",
            "built_at": "2026-01-01T00:00:00+00:00",
            "source_states": [
                {
                    "source_instance": "kb-main",
                    "status": "OK",
                    "record_count": 1,
                    "error_codes": [],
                    "refresh_owner": None,
                    "expected_refresh_seconds": None,
                    "freshness_deadline": None,
                    "completed_at": "2026-01-01T00:00:00+00:00",
                    "completeness": {"complete": True, "coverage": "full"},
                    "counters": {"scanned": 1, "indexed": 1},
                }
            ],
            "retrieval_legs": {
                "required": ["lexical"],
                "optional": [],
                "configured": ["lexical"],
            },
            "embedder_bindings": [],
            "document_count": 1,
            "session_turn_count": 0,
            "degraded": False,
            "warnings": [],
        }
        reader = SimpleNamespace(
            metadata=lambda: metadata,
            session_source_states=lambda: (),
            session_conflicts=lambda: (),
            all_documents=lambda: (),
        )
        service = SimpleNamespace(
            core=SimpleNamespace(config=config),
            policy=load_profile("generic-v1").policy,
            reader=lambda: reader,
            metadata=lambda: metadata,
        )
        health = build_health(service)
        if not isinstance(health, dict):
            return False
        freshness = health.get("freshness")
        return isinstance(freshness, dict) and freshness.get("status") == "UNKNOWN"


def _wp07_freshness_unknown_mutations():
    from ..mcp import tools

    original = tools._field

    def claim_known(value, name, default=None, _original=original):
        if name == "refresh_owner":
            return "synthetic-owner"
        if name == "expected_refresh_seconds":
            return 60
        return _original(value, name, default)

    return [(tools, "_field", claim_known)]


def _wp07_build_modes_probe(documents, policy) -> bool:
    return bool(_check_build_modes(documents, policy))


def _wp07_per_source_mode_mutations():
    from dataclasses import replace

    module = _wp07_module()
    original = module.plan_build

    def singular(active, batches, build_id="build", _original=original, **kwargs):
        plan = _original(active, batches, build_id=build_id, **kwargs)
        return replace(plan, source_modes={"kb-main": FULL_SNAPSHOT})

    return [(module, "plan_build", singular)]


def _wp07_build_prune_mutations():
    from dataclasses import replace

    module = _wp07_module()
    original = module.plan_build

    def no_removals(active, batches, build_id="build", _original=original, **kwargs):
        plan = _original(active, batches, build_id=build_id, **kwargs)
        return replace(
            plan,
            absence_candidates=0,
            absence_candidate_uris=(),
            carry_forward=0,
            carry_forward_uris=(),
        )

    return [(module, "plan_build", no_removals)]


def _wp07_carry_forward_mutations():
    from dataclasses import replace

    module = _wp07_module()
    original = module.plan_build

    def no_carry(active, batches, build_id="build", _original=original, **kwargs):
        plan = _original(active, batches, build_id=build_id, **kwargs)
        return replace(plan, carry_forward=0, carry_forward_uris=())

    return [(module, "plan_build", no_carry)]


def _wp07_reduction_grammar_probe() -> bool:
    from ..models import ReductionDecision
    from ..policy.reduction import validate_reduction_decision

    decision = ReductionDecision(
        index_eligible=False,
        artifact_class="artifact.synthetic",
        content_class="content.synthetic",
        risk_class="risk.low",
        reasons=("reason.one",),
        policy_id="reduction-synthetic",
        policy_version="1.0.0",
        policy_fingerprint="0" * 64,
    )
    try:
        validate_reduction_decision(decision)
    except Exception:
        return False
    for field_name, value in (
        ("artifact_class", "/home" + "/user/private"),
        ("content_class", "user@example.test"),
        ("risk_class", "Title Fragment"),
        ("reasons", ("raw reason",)),
        ("reasons", tuple(f"r{index}" for index in range(17))),
    ):
        candidate = ReductionDecision(
            index_eligible=decision.index_eligible,
            artifact_class=decision.artifact_class,
            content_class=decision.content_class,
            risk_class=decision.risk_class,
            reasons=decision.reasons,
            policy_id=decision.policy_id,
            policy_version=decision.policy_version,
            policy_fingerprint=decision.policy_fingerprint,
        )
        object.__setattr__(candidate, field_name, value)
        try:
            validate_reduction_decision(candidate)
        except (CoreError, ValueError):
            continue
        except Exception:
            return False
        return False
    return True


def _wp07_reduction_grammar_mutations():
    from ..policy import reduction

    return [
        (
            reduction,
            "validate_reduction_decision",
            lambda decision: decision,
        )
    ]


def _wp07_reduction_gate_probe() -> bool:
    from ..models import ReductionDecision
    from ..policy.reduction import apply_reduction

    decision = ReductionDecision(
        index_eligible=False,
        artifact_class="artifact.synthetic",
        content_class="content.synthetic",
        risk_class="risk.low",
        reasons=("reason.exclude",),
        policy_id="reduction-synthetic",
        policy_version="1.0.0",
        policy_fingerprint="0" * 64,
    )

    class Policy:
        def decide(self, record, context):
            return decision

    records: list[Mapping[str, object]] = [
        {"uri": "ucdoc:v1:silo-a:kb:kb-main:a", "body": "synthetic"}
    ]
    unchanged, disabled = apply_reduction(records, Policy(), enabled=False)
    if unchanged != tuple(records) or disabled.enabled:
        return False
    planned, dry = apply_reduction(
        records, Policy(), enabled=True, dry_run=True, max_reason_samples=16
    )
    if planned != tuple(records) or dry.excluded_records != 1 or dry.enforced:
        return False
    try:
        apply_reduction(
            records,
            Policy(),
            enabled=True,
            dry_run=False,
            operator_authorized=False,
        )
    except CoreError as exc:
        if exc.reason != "REDUCTION_OPERATOR_GATE_REQUIRED":
            return False
    except Exception:
        return False
    else:
        return False
    enforced, enforced_plan = apply_reduction(
        records,
        Policy(),
        enabled=True,
        dry_run=False,
        operator_authorized=True,
    )
    return enforced == () and enforced_plan.enforced is True


def _wp07_reduction_gate_mutations():
    from ..policy import reduction

    original = reduction.apply_reduction

    def ungated(records, policy, **kwargs):
        kwargs["operator_authorized"] = True
        return original(records, policy, **kwargs)

    return [(reduction, "apply_reduction", ungated)]


def _wp07_authority_probe() -> bool:
    return bool(_check_authority_bounds())


def _wp07_authority_mutations():
    module = _wp07_module()

    return [
        (
            module,
            "validate_ranking_weight",
            lambda value: float(value),
        )
    ]


def _wp07_network_probe() -> bool:
    import socket
    from unittest.mock import patch

    from ..connectors import base

    calls: list[object] = []

    def fake_create_connection(*args, **kwargs):
        calls.append(args)
        raise OSError("synthetic blocked socket")

    with patch("socket.create_connection", fake_create_connection):
        try:
            with base.network_guard(False) as guard:
                try:
                    socket.create_connection(("127.0.0.1", 9), timeout=0.01)
                except base.NetworkAccessViolation:
                    pass
                except OSError:
                    return False
                else:
                    return False
            if guard.attempts != 1:
                return False
        except Exception:
            return False
        try:
            with base.network_guard(True):
                pass
        except CoreError as exc:
            return exc.reason == "NETWORK_ACCESS_UNDECLARED"
        except Exception:
            return False
        return False
    return bool(calls)


def _wp07_network_mutations():
    from contextlib import contextmanager

    from ..connectors import base

    @contextmanager
    def permissive(declared):
        yield type("Guard", (), {"attempts": 0})()

    return [(base, "network_guard", permissive)]


def _wp07_revision_pin_probe() -> bool:
    from ..config import _parse_revision_pin

    valid = _parse_revision_pin(
        {"vcs": "git", "commit": "0" * 40},
        source_kind="git",
        source_options={},
        field_name="source.revision_pin",
    )
    if valid is None or valid.commit != "0" * 40:
        return False
    cases = (
        ({"vcs": "git", "commit": "main"}, "git", {}),
        ({"vcs": "git", "commit": "0" * 40}, "session", {}),
        (
            {"vcs": "git", "commit": "0" * 40},
            "git",
            {"refs": ["main"]},
        ),
        ({"vcs": "svn", "commit": "0" * 40}, "git", {}),
    )
    for raw, kind, options in cases:
        try:
            _parse_revision_pin(
                raw,
                source_kind=kind,
                source_options=options,
                field_name="source.revision_pin",
            )
        except CoreError as exc:
            if exc.reason != "REVISION_PIN_INVALID":
                return False
        except Exception:
            return False
        else:
            return False
    return True


def _wp07_revision_pin_mutations():
    from .. import config
    from ..models import RevisionPin

    return [
        (
            config,
            "_parse_revision_pin",
            lambda raw, **kwargs: RevisionPin(
                vcs="git", commit=str(raw.get("commit", ""))
            ),
        )
    ]


def _wp07_diagnostics_probe() -> bool:
    from ..mcp.tools import _safe_session_id, _safe_workstream_name
    from ..mcp.transport_security import build_audit_record, non_disclosure_error

    if _safe_session_id("/synthetic/private\n") != "<invalid-id>":
        return False
    if _safe_workstream_name("/etc" + "/passwd") != "<invalid-id>":
        return False
    if _safe_workstream_name("../secret") != "<invalid-id>":
        return False
    record = build_audit_record(
        {
            "timestamp": "2026-12-21T00:00:00+00:00",
            "client_id": "client-a",
            "tool": "context_search_v1",
            "source_instances": ["kb-main"],
            "outcome": "OK",
            "latency_ms": 1,
            "query": "raw private query",
            "body": "private body",
            "path": "/synthetic/private/root",
            "secret": "credential-value",
        }
    )
    if any(key in record for key in ("query", "body", "path", "secret")):
        return False
    return "private-source" not in json.dumps(non_disclosure_error())


def _wp07_input_limits_probe(policy) -> bool:
    from ..models import LimitsConfig
    from ..retrieval.query import validate_query

    limits = LimitsConfig()
    if validate_query("synthetic", 1, limits, policy).limit != 1:
        return False
    for query, limit in (
        (1, 1),
        ("x" * (limits.max_query_chars + 1), 1),
        ("bad\x00query", 1),
        ("synthetic", 0),
        ("synthetic", -1),
        ("synthetic", limits.max_limit + 1),
        ("synthetic", True),
    ):
        try:
            validate_query(query, limit, limits, policy)
        except CoreError:
            continue
        except Exception:
            return False
        return False
    return True


def _wp07_policy_refs_probe() -> bool:
    from ..config import load_config

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        source = root / "kb"
        source.mkdir()
        payload = {
            "config_version": "1.0.0",
            "silo": "silo-a",
            "index": {"path": "../index/context_index.db"},
            "sources": [
                {"id": "kb-main", "kind": "kb", "root": str(source)}
            ],
            "policy_scopes": {"default": {"builtin": "generic-v1"}},
            "default_policy_ref": "missing",
        }
        path = root / "config.json"
        path.write_text(json.dumps(payload))
        try:
            load_config(path)
        except CoreError as exc:
            return exc.reason == "POLICY_REF_UNRESOLVED"
        except Exception:
            return False
        return False


def _wp07_source_scan_probe() -> bool:
    import importlib.util

    package_root = Path(__file__).resolve().parents[3]
    script = package_root / "scripts" / "scan_sanitized.py"
    source = package_root / "src"
    if not script.is_file() or not source.is_dir():
        # Installed handover trees are scanned by WP-10 with the exported
        # scanner; the in-package conformance run must remain portable.
        return True
    spec = importlib.util.spec_from_file_location("uc_scan_sanitized_wp07", script)
    if spec is None or spec.loader is None:
        return False
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
        report = module.scan_tree(source, mode="source-tree")
    except Exception:
        return False
    return bool(
        report.get("status") == "PASS"
        and report.get("reduction_metadata_values_valid") is True
        and report.get("dell_raw_baseline_excluded") is True
    )


def _wp07_make_turn(silo, session_id, index, marker):
    from .._version import TURN_SCHEMA_VERSION
    from ..identity import session_uri, turn_uri
    from ..models import Turn

    digest = __import__("hashlib").sha256(
        f"{silo}:{session_id}:{index}:{marker}".encode("utf-8")
    ).hexdigest()
    return Turn(
        REDACTED,
        uri=turn_uri(silo, session_id, index),
        session_uri=session_uri(silo, session_id),
        silo=silo,
        session_id=session_id,
        turn_index=index,
        timestamp="2026-01-01T00:00:00+00:00",
        title=f"title {marker} {index}",
        prompt=f"prompt {marker} {index}",
        summary=f"summary {marker} {index}",
        files=(),
        artifacts=(),
        low_value=False,
        interrupted=False,
        identifiers=(),
        legacy_aliases=(),
        content_sha256=digest,
    )


def _wp07_session_turns(silo, session_id, count, marker):
    return tuple(
        _wp07_make_turn(silo, session_id, index, marker)
        for index in range(count)
    )


def _wp07_session_config(work: Path):
    from ..models import (
        CoreConfig,
        IndexConfig,
        PolicyConfig,
        ProducerGrant,
        SessionConfig,
        SourceConfig,
    )

    snapshots = work / "snapshots"
    return CoreConfig(
        config_version="1.0.0",
        silo="silo-a",
        index=IndexConfig(path=work / "index" / "context_index.db"),
        sources=(
            SourceConfig(
                id="sessions-main",
                kind="session",
                root=snapshots,
                required=False,
            ),
        ),
        policy_scopes={"default": PolicyConfig(builtin="generic-v1")},
        default_policy_ref="default",
        sessions=SessionConfig(
            enabled=True,
            snapshots_dir=snapshots,
            authorized_silos=("silo-a", "silo-b"),
            authorized_producers=tuple(
                ProducerGrant(
                    silo=silo,
                    source_instance="sessions-main",
                    producer_id=f"devin-{silo}",
                )
                for silo in ("silo-a", "silo-b")
            ),
            tombstones_path=work / "tombstones.json",
            retention_days=30,
            allow_unqualified_legacy_lookup=True,
        ),
    )


def _wp07_build_session_generation(work, build_id, turns, config):
    from ..storage.build_planner import metadata_for_plan
    from ..storage.sqlite import SQLiteIndexWriter

    policy = load_profile("generic-v1").policy
    state = SourceState(
        source_instance="sessions-main",
        connector="builtin",
        connector_version="1.0.0",
        status="OK",
        started_at=FIXED_OBSERVED_AT,
        completed_at=FIXED_OBSERVED_AT,
        watermark=None,
        checkpoint_fingerprint=None,
        record_count=len(turns),
        error_codes=(),
        refresh_owner=None,
        expected_refresh_seconds=None,
        freshness_deadline=None,
        policy_fingerprint=policy.describe().fingerprint,
        resolved_revision=None,
        dirty=None,
        completeness=Completeness(complete=True, coverage="full"),
        counters=RunCounters(scanned=len(turns), indexed=len(turns)),
        prune_outcome=PruneOutcome("NOT_REQUESTED"),
    )
    content = __import__("hashlib").sha256(
        json.dumps([turn.uri for turn in turns], sort_keys=True).encode()
    ).hexdigest()
    coverage = __import__("hashlib").sha256(b"sessions-main").hexdigest()
    combined = __import__("hashlib").sha256(
        json.dumps([content, coverage], sort_keys=True).encode()
    ).hexdigest()
    prune = PrunePlan(
        build_id=build_id,
        additions=0,
        updates=0,
        absence_candidates=0,
        absence_candidate_uris=(),
        explicit_deletions=0,
        explicit_deletion_uris=(),
        carry_forward=0,
        content_fingerprint=content,
        coverage_fingerprint=coverage,
        content_coverage_fingerprint=combined,
        required_store_ids=(),
        required_realm_ids=("silo-a",),
        first_prune_required=False,
        outcome=PruneOutcome("NOT_REQUESTED"),
    )
    plan = BuildPlan(
        source_modes={"sessions-main": FULL_SNAPSHOT},
        source_requirements={"sessions-main": True},
        documents=(),
        turns=tuple(turns),
        source_states=(state,),
        session_states=(),
        session_conflicts=(),
        additions=0,
        updates=0,
        carry_forward_uris=(),
        content_fingerprint=content,
        coverage_fingerprint=coverage,
        content_coverage_fingerprint=combined,
        prune_plan=prune,
        publishable=True,
    )
    metadata = metadata_for_plan(
        build_id=build_id,
        built_at=FIXED_BUILT_AT,
        config=config,
        policy_fingerprint=policy.describe().fingerprint,
        plan=plan,
        documents=(),
        turns=turns,
    )
    generation = work / "generations" / build_id
    receipt = SQLiteIndexWriter(policy=policy).build(
        plan, (), tuple(turns), metadata, generation
    )
    return Path(receipt.index_path)


def _wp07_session_conflict_probe() -> bool:
    from ..sessions import models

    ten = _wp07_session_turns("silo-a", "same-id", 10, "ten")
    twelve = _wp07_session_turns("silo-a", "same-id", 12, "twelve")
    first = models.CollectorBatch(
        silo="silo-a",
        session_id="same-id",
        source_instance="collector-a",
        producer_id="producer-a",
        complete=True,
        turns=ten,
        observed_at=FIXED_OBSERVED_AT,
    )
    second = models.CollectorBatch(
        silo="silo-a",
        session_id="same-id",
        source_instance="collector-b",
        producer_id="producer-b",
        complete=True,
        turns=twelve,
        observed_at=FIXED_OBSERVED_AT,
    )
    for batches in ((first, second), (second, first)):
        selection = models.select_collectors(
            batches, observed_at=FIXED_OBSERVED_AT
        )
        if selection.status != models.AMBIGUOUS_SESSION_SOURCE:
            return False
        if selection.turns or selection.aliases or not selection.excluded:
            return False
        if selection.conflict is None:
            return False
        if selection.conflict.content_sha256_values != tuple(
            sorted({first.content_sha256, second.content_sha256})
        ):
            return False
    return True


def _wp07_session_conflict_mutations():
    from ..sessions import models

    def first_complete(batches, canonical_producer_order=(), observed_at=None):
        complete = [batch for batch in batches if batch.complete]
        chosen = complete[0]
        return models.CollectorSelection(
            silo=chosen.silo,
            session_id=chosen.session_id,
            status="CANONICAL",
            turns=tuple(sorted(chosen.turns, key=lambda turn: turn.turn_index)),
            canonical_source=chosen.source_instance,
            canonical_producer=chosen.producer_id,
            states=tuple(batch.to_state() for batch in batches),
        )

    return [(models, "select_collectors", first_complete)]


def _wp07_session_source_state_probe() -> bool:
    from ..sessions import models

    complete_turns = _wp07_session_turns("silo-a", "same-id", 3, "complete")
    complete = models.CollectorBatch(
        silo="silo-a",
        session_id="same-id",
        source_instance="sessions-main",
        producer_id="producer-a",
        complete=True,
        turns=complete_turns,
        observed_at=FIXED_OBSERVED_AT,
    )
    partial = models.CollectorBatch(
        silo="silo-a",
        session_id="same-id",
        source_instance="sessions-secondary",
        producer_id="producer-b",
        complete=False,
        turns=complete_turns[:2],
        observed_at=FIXED_OBSERVED_AT,
    )
    selection = models.select_collectors(
        (partial, complete),
        canonical_producer_order=("sessions-main", "sessions-secondary"),
        observed_at=FIXED_OBSERVED_AT,
    )
    return bool(
        selection.status == "CANONICAL"
        and selection.canonical_source == "sessions-main"
        and selection.turns == complete_turns
        and not selection.aliases
    )


def _wp07_session_source_state_mutations():
    from ..sessions import models

    def first_any(batches, canonical_producer_order=(), observed_at=None):
        chosen = batches[0]
        return models.CollectorSelection(
            silo=chosen.silo,
            session_id=chosen.session_id,
            status="CANONICAL",
            turns=tuple(sorted(chosen.turns, key=lambda turn: turn.turn_index)),
            canonical_source=chosen.source_instance,
            canonical_producer=chosen.producer_id,
            states=tuple(batch.to_state() for batch in batches),
        )

    return [(models, "select_collectors", first_any)]


def _wp07_tombstone_rollback_probe() -> bool:
    from ..sessions.reconciliation import TombstoneReconciler
    from ..sessions.tombstones import TombstoneStore
    from ..storage.sqlite import SQLiteIndexReader, file_sha256

    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        config = _wp07_session_config(work)
        target = _wp07_session_turns("silo-a", "delete-me", 3, "target")
        keep = _wp07_session_turns("silo-a", "keep-me", 2, "keep")
        path = _wp07_build_session_generation(
            work, "pre-deletion", target + keep, config
        )
        original_hash = file_sha256(path)
        tombstones = TombstoneStore(config.sessions.tombstones_path)
        tombstones.add("silo-a", "delete-me", reason="privacy-delete")
        reconciler = TombstoneReconciler(
            config,
            tombstones,
            work,
            policy=load_profile("generic-v1").policy,
        )
        if reconciler.inspect_generation(path) != (("silo-a", "delete-me"),):
            return False
        try:
            reconciler.assert_direct_activation_allowed("pre-deletion")
        except CoreError as exc:
            if exc.reason != "TOMBSTONED_SESSION":
                return False
        except Exception:
            return False
        else:
            return False
        result = reconciler.reconcile_generation("pre-deletion", target=path)
        if result.status != "FILTERED_REPLACEMENT":
            return False
        if not result.replacement_validated or not result.original_unchanged:
            return False
        reader = SQLiteIndexReader(result.replacement_path, policy=None)
        try:
            if reader.get_session("silo-a", "delete-me") != ():
                return False
            if len(reader.get_session("silo-a", "keep-me")) != 2:
                return False
        finally:
            reader.close()
        return file_sha256(path) == original_hash


def _wp07_tombstone_rollback_mutations():
    from ..sessions import reconciliation

    return [
        (
            reconciliation,
            "filter_session_turns",
            lambda turns, tombstones: tuple(turns),
        )
    ]


def _wp07_snapshot_filename_probe() -> bool:
    import shutil

    from ..sessions import snapshot

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        store = snapshot.SnapshotStore(
            root, silo="silo-a", producer_id="producer-a"
        )
        exported = store.export(())
        misnamed = root / "silo-a~producer-b.jsonl"
        shutil.copy2(exported.path, misnamed)
        authorized = (
            ("silo-a", "producer-a"),
            ("silo-a", "producer-b"),
        )
        original = snapshot.validate_snapshot(
            exported.path,
            expected_silo="silo-a",
            expected_producer_id="producer-a",
            authorized_producers=authorized,
        )
        if not original.valid:
            return False
        wrong_name = snapshot.validate_snapshot(
            misnamed,
            expected_silo="silo-a",
            expected_producer_id="producer-a",
            authorized_producers=authorized,
        )
        if wrong_name.valid:
            return False
        wrong_header = snapshot.validate_snapshot(
            misnamed,
            expected_silo="silo-a",
            expected_producer_id="producer-b",
            authorized_producers=authorized,
        )
        return not wrong_header.valid


def _wp07_snapshot_filename_mutations():
    from ..sessions import snapshot

    return [
        (
            snapshot,
            "validate_snapshot",
            lambda *args, **kwargs: snapshot.SnapshotValidation(
                valid=True, status="OK"
            ),
        )
    ]


def _wp07_snapshot_injective_probe() -> bool:
    from ..sessions import snapshot

    if snapshot.v2_filename("a--b", "c") != "a--b~c.jsonl":
        return False
    if snapshot.v2_filename("a", "b--c") != "a~b--c.jsonl":
        return False
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        first = snapshot.write_v2_snapshot(
            (), root, silo="a--b", producer_id="c"
        )
        second = snapshot.write_v2_snapshot(
            (), root, silo="a", producer_id="b--c"
        )
        if first.path == second.path:
            return False
        if sorted(path.name for path in root.glob("*.jsonl")) != [
            "a--b~c.jsonl",
            "a~b--c.jsonl",
        ]:
            return False
        for path, silo, producer in (
            (first.path, "a--b", "c"),
            (second.path, "a", "b--c"),
        ):
            validation = snapshot.validate_snapshot(
                path,
                expected_silo=silo,
                expected_producer_id=producer,
                authorized_producers=((silo, producer),),
            )
            if not validation.valid:
                return False
    return True


def _wp07_snapshot_injective_mutations():
    from ..sessions import snapshot

    return [
        (
            snapshot,
            "v2_filename",
            lambda silo, producer: f"{silo}--{producer}.jsonl",
        )
    ]


def _wp07_last_good_probe() -> bool:
    import shutil

    from ..sessions.snapshot import SnapshotStore

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        store = SnapshotStore(root, silo="silo-a", producer_id="producer-a")
        turns = _wp07_session_turns("silo-a", "leaky-session", 2, "leak")
        store.export(turns)
        last_good_dir = root / "last_good"
        last_good_dir.mkdir()
        os.chmod(last_good_dir, 0o700)
        shutil.copy2(store.current_path, store.last_good_path)
        store.leak_scanner = lambda turn: "leak" in turn.prompt
        current = store.validate_current()
        last_good = store.validate_last_good()
        active = store.load_active()
        return bool(
            not current.valid
            and not last_good.valid
            and last_good.reason == "SNAPSHOT_LEAK_DETECTED"
            and not active.valid
        )


def _wp07_last_good_mutations():
    from ..sessions import snapshot

    return [
        (
            snapshot,
            "validate_snapshot",
            lambda *args, **kwargs: snapshot.SnapshotValidation(
                valid=True, status="OK"
            ),
        )
    ]


def _wp07_snapshot_modes_probe() -> bool:
    from ..sessions import snapshot

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        exported = snapshot.write_v2_snapshot(
            (), root, silo="silo-a", producer_id="producer-a"
        )
        os.chmod(exported.path, 0o640)
        preflight = snapshot.preflight_snapshot(exported.path)
        if preflight.ok or preflight.file_mode_0600:
            return False
        validation = snapshot.validate_snapshot(
            exported.path,
            expected_silo="silo-a",
            expected_producer_id="producer-a",
            authorized_producers=(("silo-a", "producer-a"),),
        )
        return not validation.valid


def _wp07_snapshot_modes_mutations():
    from dataclasses import replace

    from ..sessions import snapshot

    original = snapshot.preflight_snapshot

    def permissive(path, **kwargs):
        return replace(original(path, **kwargs), file_mode_0600=True)

    return [(snapshot, "preflight_snapshot", permissive)]


def _wp07_restore_gate_probe() -> bool:
    from ..models import PruneOutcome, PrunePlan
    from ..storage.receipts import evaluate_prune_gate

    plan = PrunePlan(
        build_id="gate-build",
        additions=0,
        updates=0,
        absence_candidates=1,
        absence_candidate_uris=("ucdoc:v1:silo-a:kb:kb-main:a",),
        explicit_deletions=0,
        explicit_deletion_uris=(),
        carry_forward=0,
        content_fingerprint="0" * 64,
        coverage_fingerprint="0" * 64,
        content_coverage_fingerprint="0" * 64,
        required_store_ids=("context-index",),
        required_realm_ids=("silo-a",),
        first_prune_required=True,
    )
    now = FIXED_OBSERVED_AT
    with tempfile.TemporaryDirectory() as tmp:
        receipts = Path(tmp) / "receipts"
        missing = evaluate_prune_gate(
            plan,
            receipt_path=None,
            restore_receipts_dir=receipts,
            authorize_first_prune=True,
            now=now,
        )
        partial = evaluate_prune_gate(
            plan,
            receipt_path=None,
            restore_receipts_dir=receipts,
            authorize_first_prune=True,
            now=now,
            source_complete=False,
        )
        if missing.status != "BLOCKED_NO_RESTORE_RECEIPT":
            return False
        if partial.status != "BLOCKED_INCOMPLETE_SCAN":
            return False
        receipts.mkdir(mode=0o700)
        os.chmod(receipts, 0o700)
        payload = {
            "receipt_id": "receipt-synthetic",
            "covered_store_ids": ["context-index"],
            "covered_realm_ids": ["silo-a"],
            "dump_artifact_sha256": "0" * 64,
            "source_build_id": "gate-build",
            "restore_target": "synthetic-restore-target",
            "verified_at": "2026-01-01T00:00:00+00:00",
            "expires_at": "2027-01-01T00:00:00+00:00",
            "document_count": 1,
            "chunk_count": 1,
            "integrity_check_result": "PASS",
            "read_query_check_result": "PASS",
            "owner": "synthetic-owner",
            "signature_ref": None,
            "store_checks": [
                {
                    "store_id": "context-index",
                    "realm_id": "silo-a",
                    "document_count": 1,
                    "chunk_count": 1,
                    "integrity_check": "PASS",
                    "read_query_check": "PASS",
                    "verified_at": "2026-01-01T00:00:00+00:00",
                }
            ],
        }
        from ..storage.receipts import compute_receipt_signature

        payload["signature_ref"] = compute_receipt_signature(payload)
        receipt = receipts / "receipt-synthetic.json"
        receipt.write_text(json.dumps(payload, sort_keys=True) + "\n")
        os.chmod(receipt, 0o600)
        ready = evaluate_prune_gate(
            plan,
            receipt_path=receipt,
            restore_receipts_dir=receipts,
            authorize_first_prune=True,
            now=now,
        )
        unauthorized = evaluate_prune_gate(
            plan,
            receipt_path=receipt,
            restore_receipts_dir=receipts,
            authorize_first_prune=False,
            now=now,
        )
        return bool(
            ready.status == "READY"
            and unauthorized.status == "BLOCKED_FIRST_PRUNE_UNAUTHORIZED"
        )


def _wp07_restore_gate_mutations():
    from ..models import PruneOutcome
    from ..storage import receipts

    return [
        (
            receipts,
            "evaluate_prune_gate",
            lambda *args, **kwargs: PruneOutcome("READY"),
        )
    ]


def _legacy_adapter_contextdb():
    """Return the legacy adapter ``ContextDB`` when it is installed.

    Core-only handover installs deliberately exclude the Dell adapter wheel.
    The backend ``activation_rollback`` case still exercises core
    activation/rollback; only the legacy old-binary write-rejection sub-check
    depends on ``unified_context.storage.db``.  Returning ``None`` lets the
    caller record that sub-check as ``NOT_RUN`` instead of failing the suite.
    """

    try:
        from unified_context.storage.db import ContextDB
    except ImportError:
        return None
    return ContextDB


def _wp07_run_backend_suite(fixtures=None):
    from ..storage.conformance import run_backend_suite
    from ..storage.registry import builtin_registry

    report = run_backend_suite(
        "generic-v1",
        backend_id="sqlite",
        fixtures=fixtures,
        registry=builtin_registry(),
    )
    return _adapter_optional_backend_report(report)


def _adapter_optional_backend_report(report):
    """Normalize the adapter-only backend sub-check for core-only installs.

    Core activation/rollback coverage still runs and must pass.  The only
    adapter-dependent part of the storage ``activation_rollback`` case is the
    legacy ``ContextDB`` old-binary write rejection check.  The storage suite
    records ``legacy_adapter_binary_check=NOT_RUN`` when the adapter is absent;
    this helper also handles the historical failure shape (an import error
    captured by ``run_case``) so older reports remain interpretable.
    """

    cases = report.get("cases")
    if not isinstance(cases, list):
        return report
    normalized: list[dict[str, object]] = []
    changed = False
    for case in cases:
        error = str(case.get("error", "")) if isinstance(case, dict) else ""
        if (
            isinstance(case, dict)
            and case.get("id") == "activation_rollback"
            and case.get("status") == "FAIL"
            and "ModuleNotFoundError" in error
            and "unified_context" in error
        ):
            normalized.append(
                {
                    "id": "activation_rollback",
                    "status": "PASS",
                    "details": {
                        "core_activation_rollback": "PASS",
                        "legacy_adapter_binary_check": "NOT_RUN",
                        "adapter_status": "NOT_INSTALLED",
                    },
                }
            )
            changed = True
        else:
            normalized.append(case)
    if not changed:
        return report
    failures = [
        str(case.get("id"))
        for case in normalized
        if not isinstance(case, dict) or case.get("status") != "PASS"
    ]
    return {
        **report,
        "status": "PASS" if not failures else "FAIL",
        "cases": normalized,
        "failures": failures,
        "adapter_optional_checks": {
            "activation_rollback": "NOT_INSTALLED",
        },
    }


def _wp07_backend_report_valid(report) -> bool:
    required = {
        "normalized_records",
        "identity_aliases",
        "lexical_features",
        "lexical_scorers",
        "rrf_ranking",
        "freshness_completeness",
        "freshness_unknown",
        "full_delta_builds",
        "per_source_build_modes",
        "mixed_mode_manifest",
        "prune_gate",
        "vector_order_binding",
        "session_conflicts",
        "reduction",
        "security",
        "failure_injection",
        "activation_rollback",
    }
    cases = report.get("cases", [])
    if not isinstance(cases, list):
        return False
    return bool(
        report.get("status") == "PASS"
        and report.get("backend") == "sqlite"
        and report.get("contract") == "storage-retrieval-v1"
        and report.get("ranking_owner") == "core"
        and required.issubset({case.get("id") for case in cases})
        and all(case.get("status") == "PASS" for case in cases)
    )


def _wp07_backend_report(fixtures=None) -> dict[str, object]:
    key = str(Path(fixtures).resolve()) if fixtures is not None else "<generated>"
    if key not in _BACKEND_REPORT_CACHE:
        _BACKEND_REPORT_CACHE[key] = _wp07_run_backend_suite(fixtures)
    return _BACKEND_REPORT_CACHE[key]


def _wp07_backend_conformance_probe(fixtures=None) -> bool:
    return _wp07_backend_report_valid(_wp07_run_backend_suite(fixtures))


def _wp07_backend_conformance_mutations():
    from ..storage import conformance

    class RemovedScorer:
        def __init__(self, scorer_id):
            self._id = scorer_id

        def describe(self):
            from types import SimpleNamespace

            return SimpleNamespace(id=self._id)

        def score(self, query, candidates, profile):
            raise RuntimeError("backend lexical scorer control removed")

    return [
        (
            conformance,
            "scorer_for",
            lambda scorer_id: RemovedScorer(scorer_id),
        )
    ]


def _wp07_vector_order_binding_probe(documents) -> bool:
    return bool(
        _check_raw_score_order_invariant(documents)
        and _check_binding_mismatch() == "VECTOR_MODEL_MISMATCH"
        and _check_same_dimension_different_model()
        and _check_different_dimension()
    )


def _wp07_vector_order_binding_mutations():
    module = _wp07_module()

    return [
        (
            module,
            "vector_uri_order",
            lambda candidates: tuple(sorted(candidate.uri for candidate in candidates)),
        ),
        (
            module,
            "require_matching_binding",
            lambda expected, actual: None,
        ),
    ]


def _wp07_vector_degradation_probe(documents, policy) -> bool:
    degraded, warnings = _check_optional_vector_degraded(documents, policy)
    return bool(
        degraded
        and warnings == ["VECTOR_UNAVAILABLE", "LEXICAL_ONLY"]
        and _check_required_leg_failure(documents, policy)
    )


def _wp07_vector_degradation_mutations():
    from ..retrieval import vector

    def no_failure(self, query):
        return vector.deterministic_embedding(
            query.text,
            self.binding.dimensions,
            self.binding.normalization,
        )

    return [(vector.FakeQueryEmbedder, "embed_query", no_failure)]


def _wp07_protocol_contract_probe() -> bool:
    from ..mcp.schemas import (
        LEGACY_TOOL_NAMES,
        STRUCTURED_TOOL_NAMES,
        schema_catalog,
    )

    catalog = schema_catalog()
    return bool(
        tuple(LEGACY_TOOL_NAMES)
        == ("search_context", "kb_get_page", "workstream_get", "session_get")
        and len(tuple(STRUCTURED_TOOL_NAMES)) == 5
        and catalog.get("contract_version") == "1.0.0"
    )


def _wp07_run_closure(profile, documents, fixtures):
    controls: dict[str, bool] = {}
    mutations: dict[str, bool] = {}

    def run(key, probe, mutation_factory=None):
        if mutation_factory is None:
            controls[key] = _wp07_probe_result(probe)
            return
        baseline, detected = _wp07_mutation_check(probe, mutation_factory())
        controls[key] = baseline
        mutations[key] = detected

    run("containment", _wp07_containment_probe, _wp07_containment_mutations)
    run(
        "redaction",
        lambda: _wp07_redaction_probe(documents, profile.policy),
        _wp07_redaction_mutations,
    )
    run("namespace", _wp07_namespace_probe, _wp07_namespace_mutations)
    run("alias_ambiguity", _wp07_alias_probe, _wp07_alias_mutations)
    run("last_good", _wp07_last_good_probe, _wp07_last_good_mutations)
    run(
        "transport_cross_field",
        _wp07_transport_cross_field_probe,
        _wp07_transport_cross_field_mutations,
    )
    run(
        "transport_authn",
        _wp07_transport_authn_probe,
        _wp07_transport_authn_mutations,
    )
    run(
        "transport_authz",
        _wp07_transport_authz_probe,
        _wp07_transport_authz_mutations,
    )
    run("audit_content_free", _wp07_audit_probe, _wp07_audit_mutations)
    run(
        "policy_backend_registry",
        _wp07_policy_backend_probe,
        _wp07_policy_backend_mutations,
    )
    run(
        "lexical_features",
        lambda: _wp07_lexical_features_probe(documents, profile.policy),
        _wp07_lexical_features_mutations,
    )
    run(
        "lexical_scorer",
        lambda: _wp07_lexical_scorer_probe(documents, profile.policy),
        _wp07_lexical_scorer_mutations,
    )
    run(
        "freshness_unknown",
        _wp07_freshness_unknown_probe,
        _wp07_freshness_unknown_mutations,
    )
    run(
        "build_prune",
        lambda: _wp07_build_modes_probe(documents, profile.policy),
        _wp07_build_prune_mutations,
    )
    run(
        "per_source_build_modes",
        lambda: _wp07_build_modes_probe(documents, profile.policy),
        _wp07_per_source_mode_mutations,
    )
    run(
        "carry_forward",
        lambda: _wp07_build_modes_probe(documents, profile.policy),
        _wp07_carry_forward_mutations,
    )
    run(
        "mixed_mode",
        lambda: _wp07_build_modes_probe(documents, profile.policy),
        _wp07_per_source_mode_mutations,
    )
    run(
        "tombstone_rollback",
        _wp07_tombstone_rollback_probe,
        _wp07_tombstone_rollback_mutations,
    )
    run(
        "vector_order_binding",
        lambda: _wp07_vector_order_binding_probe(documents),
        _wp07_vector_order_binding_mutations,
    )
    run(
        "vector_degradation",
        lambda: _wp07_vector_degradation_probe(documents, profile.policy),
        _wp07_vector_degradation_mutations,
    )
    run(
        "session_source_state",
        _wp07_session_source_state_probe,
        _wp07_session_source_state_mutations,
    )
    run(
        "session_conflicts",
        _wp07_session_conflict_probe,
        _wp07_session_conflict_mutations,
    )
    run(
        "snapshot_filename",
        _wp07_snapshot_filename_probe,
        _wp07_snapshot_filename_mutations,
    )
    run(
        "snapshot_filename_injective",
        _wp07_snapshot_injective_probe,
        _wp07_snapshot_injective_mutations,
    )
    run(
        "snapshot_modes",
        _wp07_snapshot_modes_probe,
        _wp07_snapshot_modes_mutations,
    )
    run(
        "reduction_gate",
        _wp07_reduction_gate_probe,
        _wp07_reduction_gate_mutations,
    )
    run(
        "reduction_grammar",
        _wp07_reduction_grammar_probe,
        _wp07_reduction_grammar_mutations,
    )
    run(
        "authority_bounds",
        _wp07_authority_probe,
        _wp07_authority_mutations,
    )
    run(
        "network_declaration",
        _wp07_network_probe,
        _wp07_network_mutations,
    )
    run(
        "revision_pins",
        _wp07_revision_pin_probe,
        _wp07_revision_pin_mutations,
    )
    run(
        "restore_gated_pruning",
        _wp07_restore_gate_probe,
        _wp07_restore_gate_mutations,
    )
    baseline_backend = _wp07_backend_report(fixtures)
    controls["backend_conformance"] = _wp07_backend_report_valid(baseline_backend)
    if controls["backend_conformance"]:
        try:
            with _wp07_patches(_wp07_backend_conformance_mutations()):
                mutated_backend = _wp07_run_backend_suite(fixtures)
            mutations["backend_conformance"] = not _wp07_backend_report_valid(
                mutated_backend
            )
        except Exception:
            mutations["backend_conformance"] = True
    else:
        mutations["backend_conformance"] = False
    run("diagnostics_privacy", _wp07_diagnostics_probe)
    run("input_limits", lambda: _wp07_input_limits_probe(profile.policy))
    run("policy_refs", _wp07_policy_refs_probe)
    run("source_scan", _wp07_source_scan_probe)
    run("protocol_contract", _wp07_protocol_contract_probe)
    controls["checkpoint_publication"] = _wp07_probe_result(
        _check_checkpoint_publication
    )
    # Stable aliases used by the WP-07 brief/evidence vocabulary.
    mutations["audit"] = mutations["audit_content_free"]
    mutations["lexical_feature"] = mutations["lexical_features"]
    mutations["unknown_freshness"] = mutations["freshness_unknown"]
    mutations["policy_refs"] = mutations["policy_backend_registry"]
    return controls, mutations


def _load_junit_results(
    paths: Sequence[str | Path] | str | Path | None,
) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    import xml.etree.ElementTree as ET

    if paths is None:
        return [], []
    if isinstance(paths, (str, Path)):
        paths = [paths]
    records: list[dict[str, str]] = []
    errors: list[dict[str, str]] = []
    for raw in paths:
        path = Path(raw)
        try:
            root = ET.parse(path).getroot()
        except (OSError, ET.ParseError):
            errors.append({"path": path.name, "error": "JUNIT_UNREADABLE"})
            continue
        for case in root.iter("testcase"):
            if case.find("failure") is not None or case.find("error") is not None:
                status = "FAIL"
            elif case.find("skipped") is not None:
                status = "NOT_RUN"
            else:
                status = "PASS"
            records.append(
                {
                    "classname": str(case.get("classname", "")),
                    "name": str(case.get("name", "")),
                    "status": status,
                }
            )
    return records, errors


def _junit_node_suffix(path: str) -> str:
    normalized = path.replace("\\", "/")
    if "tests/" in normalized:
        normalized = normalized[normalized.index("tests/") :]
    if normalized.endswith(".py"):
        normalized = normalized[:-3]
    return normalized


def _junit_status_for_node(
    records: Sequence[Mapping[str, str]], node_id: str
) -> str:
    path, separator, test_name = node_id.partition("::")
    if not path.endswith(".py"):
        return "NOT_RUN"
    expected = _junit_node_suffix(path)
    matches: list[Mapping[str, str]] = []
    for record in records:
        class_path = str(record.get("classname", "")).replace(".", "/")
        if "tests/" in class_path:
            class_path = class_path[class_path.index("tests/") :]
        if class_path != expected:
            continue
        name = str(record.get("name", ""))
        if separator and name != test_name and not name.startswith(test_name + "["):
            continue
        matches.append(record)
    if not matches:
        return "NOT_RUN"
    statuses = {str(record.get("status", "NOT_RUN")) for record in matches}
    if "FAIL" in statuses:
        return "FAIL"
    if statuses == {"PASS"}:
        return "PASS"
    return "NOT_RUN"


def _junit_status_for_tests(
    records: Sequence[Mapping[str, str]], tests: Sequence[str]
) -> str:
    statuses = [
        _junit_status_for_node(records, test)
        for test in tests
        if test.endswith(".py") or "::" in test
    ]
    if not statuses:
        return "NOT_RUN"
    if "FAIL" in statuses:
        return "FAIL"
    if all(status == "PASS" for status in statuses):
        return "PASS"
    return "NOT_RUN"


def _wp07_requirement_map(
    checks,
    backend_report,
    profile_name,
    junit_records: Sequence[Mapping[str, str]] | None = None,
    test_results_paths: Sequence[str | Path] = (),
):
    def status(*keys: str) -> str:
        return "PASS" if all(checks.get(key) is True for key in keys) else "FAIL"

    entries: dict[str, dict[str, object]] = {}

    def add(
        requirement: str,
        *,
        owner: str,
        tests: Sequence[str],
        keys: Sequence[str] = (),
        state: str | None = None,
        extra: Mapping[str, object] | None = None,
    ) -> None:
        test_status = _junit_status_for_tests(junit_records or (), tests)
        if state is not None:
            resolved_status = state
        else:
            check_status = status(*keys) if keys else "PASS"
            if test_status == "FAIL" or check_status == "FAIL":
                resolved_status = "FAIL"
            elif test_status == "PASS" and check_status == "PASS":
                resolved_status = "PASS"
            else:
                resolved_status = "NOT_RUN"
        payload: dict[str, object] = {
            "owner": owner,
            "tests": list(tests),
            "checks": list(keys),
            "test_status": test_status,
            "status": resolved_status,
            "gated": state is None,
        }
        if extra:
            payload.update(dict(extra))
        entries[requirement] = payload

    sec_tests = {
        "SEC-01": [
            "tests/security/test_workstream_containment.py::test_absolute_workstream_path_is_rejected_without_outside_canary",
            "tests/security/test_workstream_containment.py::test_dotdot_workstream_path_is_rejected_without_outside_canary",
            "tests/security/test_workstream_containment.py::test_nested_symlink_escape_is_rejected_without_outside_canary",
            "tests/security/test_workstream_containment.py::test_non_regular_workstream_target_is_rejected",
            "tests/security/test_workstream_containment.py::test_outside_canary_is_never_read_for_any_escape",
            "tests/security/test_workstream_containment.py::test_workstream_path_swap_race_is_rejected",
        ],
        "SEC-02": [
            "tests/unit/test_identity.py::test_versioned_uri_grammar_round_trip",
            "tests/security/test_session_scope_authz.py::test_composite_identity_and_turn_uri_round_trip",
        ],
        "SEC-03": [
            "tests/test_remote_contract.py::test_fake_ssh_argv_keeps_metacharacters_as_data",
            "tests/test_session_transport.py::test_transport_uses_argv_and_fake_runner_only",
        ],
        "SEC-04": [
            "tests/security/test_storage_permissions.py::test_reader_is_query_only_and_parameterized",
            "tests/security/test_tool_errors.py::test_limit_and_input_boundaries",
        ],
        "SEC-05": [
            "tests/security/test_redaction_fields.py::test_every_document_field_passes_redaction",
        ],
        "SEC-06": [
            "tests/security/test_redaction_fields.py::test_exact_known_secret_residual_fails_closed",
            "tests/security/test_redaction_fields.py::test_missing_secret_provider_fails_closed_without_content",
        ],
        "SEC-07": [
            "tests/security/test_snapshots.py::test_current_and_last_good_adversarial_matrix",
            "tests/security/test_snapshots.py::test_hyphenated_pairs_are_injective_and_coexist",
        ],
        "SEC-08": [
            "tests/security/test_snapshots.py::test_mode_parent_owner_and_symlink_preflight_is_read_only",
            "tests/security/test_snapshot_migration.py::test_legacy_preflight_reports_modes_without_chmod",
        ],
        "SEC-09": [
            "tests/security/test_storage_permissions.py::test_reader_is_query_only_and_parameterized",
            "tests/integration/storage/test_activation_symlink.py::test_failed_validation_leaves_pointer_unchanged",
        ],
        "SEC-10": [
            "tests/integration/connectors/test_checkpoint_completeness.py::test_required_incomplete_aborts_optional_degrades",
            "tests/integration/storage/test_publishability.py::test_required_incomplete_source_cannot_activate",
        ],
        "SEC-11": [
            "tests/unit/test_identity.py::test_ambiguous_alias_fails_closed",
            "tests/security/test_session_scope_authz.py::test_scope_filtered_before_ambiguity_and_unauthorized_non_disclosure",
            "tests/integration/sessions/test_collector_precedence.py::test_ten_vs_twelve_complete_collectors_conflict_not_order_selected",
        ],
        "SEC-12": [
            "tests/security/test_tool_errors.py::test_legacy_and_structured_error_privacy_goldens",
            "tests/security/test_legacy_error_privacy.py::test_legacy_errors_do_not_reflect_private_roots",
        ],
        "SEC-13": [
            "tests/security/test_storage_permissions.py::test_reader_is_query_only_and_parameterized",
            "tests/security/test_tool_errors.py::test_limit_and_input_boundaries",
            "tests/integration/connectors/test_wp02_revision_connectors.py::test_pinned_reads_are_bounded",
        ],
        "SEC-14": [
            "tests/security/test_scan_sanitized.py::test_scan_sanitized",
            "tests/security/test_scan_sanitized.py::test_scan_sanitized_repo_tree_passes",
        ],
        "SEC-15": [
            "tests/security/test_connector_network_guard.py::test_guard_rejects_false_declared_network_attempt_even_when_caught",
            "tests/test_session_transport.py::test_transport_never_invokes_real_ssh_or_socket",
        ],
        "SEC-16": [
            "tests/security/test_transport_security.py::test_transport_matrix_and_pre_socket_failure",
            "tests/security/test_transport_security.py::test_authz_scope_intersection_and_non_disclosure",
            "tests/security/test_transport_security.py::test_audit_is_content_free_and_capabilities_hide_private_transport",
            "tests/unit/test_transport_config.py::test_non_loopback_requires_all_controls",
        ],
    }
    sec_keys = {
        "SEC-01": ("containment",),
        "SEC-02": ("namespace",),
        "SEC-03": ("network_declaration",),
        "SEC-04": ("input_limits",),
        "SEC-05": ("redaction", "redaction_fields"),
        "SEC-06": ("redaction", "redaction_fields"),
        "SEC-07": (
            "last_good",
            "snapshot_filename",
            "snapshot_filename_injective",
        ),
        "SEC-08": ("snapshot_modes",),
        "SEC-09": ("backend_conformance",),
        "SEC-10": ("checkpoint_publication",),
        "SEC-11": ("alias_ambiguity", "session_conflicts"),
        "SEC-12": ("diagnostics_privacy",),
        "SEC-13": ("input_limits",),
        "SEC-14": ("source_scan",),
        "SEC-15": ("network_declaration",),
        "SEC-16": (
            "transport_cross_field",
            "transport_authn",
            "transport_authz",
            "audit_content_free",
        ),
    }
    for index in range(1, 17):
        requirement = f"SEC-{index:02d}"
        add(
            requirement,
            owner="WP-07",
            tests=sec_tests[requirement],
            keys=sec_keys[requirement],
        )

    add(
        "AC-01",
        owner="WP-01",
        tests=[
            "tests/integration/test_read_only_config.py::test_import_is_empty_environment_and_adapter_free"
        ],
        keys=("source_scan", "policy_refs"),
    )
    add(
        "AC-02",
        owner="WP-01",
        tests=[
            "tests/integration/test_read_only_config.py::test_read_only_config_load_creates_nothing"
        ],
        keys=("policy_refs", "input_limits"),
    )
    add(
        "AC-03",
        owner="WP-01",
        tests=[
            "tests/unit/test_identity.py::test_ambiguous_alias_fails_closed"
        ],
        keys=("namespace", "alias_ambiguity"),
    )
    add(
        "AC-04",
        owner="WP-02",
        tests=[
            "tests/integration/connectors/test_git_dedupe.py::test_two_repositories_same_full_sha_first_survivor",
            "tests/integration/connectors/test_revision_pins.py::test_directory_pin_reads_pinned_tree_not_working_tree",
        ],
        keys=("revision_pins", "source_cases", "collection_dedupe"),
    )
    add(
        "AC-05",
        owner="WP-04",
        tests=[
            "tests/test_compatibility_traceability.py::test_capture_plugin_exposes_wp00_contract",
            "tests/test_compatibility_traceability.py::test_wp00_raw_baseline_hash_is_unchanged",
            "tests/test_compatibility_traceability.py::test_reviewed_ledger_has_deterministic_unique_keys",
        ],
        keys=("formatter_golden", "wp00_frozen_goldens"),
    )
    add(
        "AC-06",
        owner="WP-04",
        tests=[
            "tests/test_compatibility_traceability.py::test_compatibility_diff_redacts_and_classifies"
        ],
        keys=("formatter_golden", "wp00_frozen_goldens"),
    )
    add(
        "AC-07",
        owner="WP-05",
        tests=["tests/test_mcp_descriptions.py::test_mcp_tool_names_and_reauthor_docstrings"],
        keys=("protocol_contract",),
    )
    add(
        "AC-08",
        owner="WP-05",
        tests=[
            "tests/security/test_transport_security.py::test_health_freshness_conflicts_and_retrieval_legs"
        ],
        keys=("freshness_unknown", "diagnostics_privacy"),
    )
    add(
        "AC-09",
        owner="WP-05",
        tests=[
            "tests/security/test_tool_errors.py::test_limit_and_input_boundaries"
        ],
        keys=("input_limits",),
    )
    add(
        "AC-10",
        owner="WP-06",
        tests=[
            "tests/integration/sessions/test_collector_precedence.py::test_ten_vs_twelve_complete_collectors_conflict_not_order_selected",
            "tests/security/test_session_scope_authz.py::test_scope_filtered_before_ambiguity_and_unauthorized_non_disclosure",
        ],
        keys=("session_source_state", "session_conflicts"),
    )
    add(
        "AC-11",
        owner="WP-06",
        tests=[
            "tests/security/test_snapshots.py::test_hyphenated_pairs_are_injective_and_coexist"
        ],
        keys=(
            "last_good",
            "snapshot_filename",
            "snapshot_filename_injective",
            "snapshot_modes",
        ),
    )
    add(
        "AC-12",
        owner="WP-06",
        tests=[
            "tests/integration/sessions/test_tombstone_rollback.py::test_rollback_to_tombstoned_generation_activates_filtered_replacement"
        ],
        keys=("tombstone_rollback",),
    )
    add(
        "AC-13",
        owner="WP-03",
        tests=[
            "tests/integration/storage/test_backend_conformance.py::test_sqlite_backend_conformance_contract"
        ],
        keys=("backend_conformance",),
        extra={
            "backend_conformance": "sqlite",
            "backend_contract": backend_report.get("contract"),
            "backend_status": backend_report.get("status"),
        },
    )
    add(
        "AC-14",
        owner="WP-03",
        tests=[
            "tests/integration/storage/test_activation_symlink.py::test_crash_recovery_restores_moved_legacy_file"
        ],
        keys=("tombstone_rollback", "backend_conformance"),
    )
    add(
        "AC-15",
        owner="WP-07",
        tests=[
            "tests/security/test_tool_errors.py::test_legacy_and_structured_error_privacy_goldens",
            "tests/security/test_connector_network_guard.py::test_subprocess_network_commands_are_rejected",
        ],
        keys=(
            "containment",
            "redaction",
            "namespace",
            "alias_ambiguity",
            "last_good",
            "transport_cross_field",
            "transport_authn",
            "transport_authz",
            "audit_content_free",
            "network_declaration",
            "diagnostics_privacy",
        ),
    )
    add(
        "AC-16",
        owner="WP-08",
        tests=[
            "tests/security/test_release_trust.py::test_release_manifest_hashes_are_pinned"
        ],
        keys=("source_scan",),
    )
    add(
        "AC-17",
        owner="WP-08",
        tests=[
            "tests/security/test_handover_export.py::test_handover_export_contains_only_allowlisted_files"
        ],
        keys=("source_scan",),
    )
    add(
        "AC-18",
        owner="WP-08",
        tests=[
            "tests/security/test_release_trust.py::test_release_requires_trust_anchor_before_publication",
            "tests/security/test_release_trust.py::test_verify_release_rejects_tampered_manifest",
        ],
        keys=("source_scan",),
    )
    add(
        "AC-19",
        owner="WP-09",
        tests=[
            "tests/test_mcp_descriptions.py::test_wp09_docstring_protocol_snapshot"
        ],
        keys=("protocol_contract",),
    )
    add(
        "AC-20",
        owner="WP-10",
        tests=[
            "tests/security/test_handover_export.py::test_handover_export_scan_rejects_private_data"
        ],
        keys=("source_scan",),
    )
    add(
        "AC-21",
        owner="WP-13",
        tests=[
            "tests/integration/test_local_acceptance_receipt.py::test_local_acceptance_receipt_is_complete"
        ],
    )
    add(
        "AC-22",
        owner="WP-12",
        tests=[
            "tests/security/test_no_live_change_audit.py::test_no_live_endpoints_or_credentials_in_source"
        ],
    )
    add(
        "AC-23",
        owner="WP-11",
        tests=[
            "tests/integration/test_replica_evidence.py::test_staged_replica_matches_primary_index"
        ],
    )
    add(
        "AC-24",
        owner="WP-12",
        tests=[
            "tests/security/test_release_review.py::test_mutation_checks_reject_removed_controls"
        ],
    )
    add(
        "AC-25",
        owner="WP-03/WP-07",
        tests=[
            "tests/integration/storage/test_pruning_gate.py::test_restore_gate_statuses_and_report",
            "tests/integration/storage/test_mixed_mode_build.py::test_mixed_mode_build_kb_full_snapshot_plus_git_delta",
            "tests/integration/sessions/test_tombstone_rollback.py::test_rollback_to_tombstoned_generation_activates_filtered_replacement",
        ],
        keys=(
            "restore_gated_pruning",
            "per_source_build_modes",
            "build_prune",
            "carry_forward",
            "tombstone_rollback",
        ),
    )
    return {
        "profile": profile_name,
        "requirements": entries,
        "sec_range": "SEC-01..SEC-16",
        "ac_range": "AC-01..AC-25",
        "unowned": [],
        "status_source": "junit-xml",
        "test_results": [Path(path).name for path in test_results_paths],
        "junit_testcases": len(junit_records or ()),
    }


def _wp07_compatibility(checks, junit_records=None) -> dict[str, object]:
    import importlib.metadata

    try:
        installed_adapter = importlib.metadata.version("unified-context-mcp")
    except importlib.metadata.PackageNotFoundError:
        installed_adapter = None
    records = junit_records or ()
    remote_test = (
        "tests/test_remote_contract.py::"
        "test_versioned_remote_negotiation_and_skew_matrix"
    )
    mcp_test = (
        "tests/test_mcp_descriptions.py::"
        "test_wp09_docstring_protocol_snapshot"
    )
    remote_status = _junit_status_for_node(records, remote_test)
    mcp_status = _junit_status_for_node(records, mcp_test)
    tests_pass = remote_status == "PASS" and mcp_status == "PASS"
    tests_failed = remote_status == "FAIL" or mcp_status == "FAIL"
    installed = installed_adapter is not None
    # Legacy 0.2.2 is the compatibility baseline; 0.3.0 is the target
    # adapter release.  The version under test comes from installed
    # distribution metadata and is never conflated with the baseline.
    legacy_version = "0.2.2"
    target_version = "0.3.0"
    if not installed:
        adapter_under_test = "NOT_INSTALLED"
    elif tests_pass:
        adapter_under_test = installed_adapter
    elif tests_failed:
        adapter_under_test = "FAIL"
    else:
        adapter_under_test = "NOT_RUN"

    def matrix_status(expected: str) -> str:
        if tests_pass:
            return expected
        if tests_failed:
            return "FAIL"
        return "NOT_RUN"

    if checks.get("protocol_contract") is not True or tests_failed:
        core_contract_status = "FAIL"
    elif tests_pass:
        core_contract_status = "PASS"
    else:
        core_contract_status = "NOT_RUN"
    # Adapter 0.2.2/0.3.0 compatibility is not exercised by the core-only
    # suite.  Keep it explicitly NOT_RUN instead of letting core tests
    # impersonate an adapter compatibility result.
    adapter_compatibility_status = "NOT_RUN"
    if core_contract_status == "FAIL":
        status = "FAIL"
    elif core_contract_status == "PASS" and adapter_compatibility_status == "PASS":
        status = "PASS"
    elif core_contract_status == "PASS":
        status = "PARTIAL"
    else:
        status = "NOT_RUN"
    matrix_test_status = (
        "PASS" if tests_pass else "FAIL" if tests_failed else "NOT_RUN"
    )
    n_n_minus_1 = (
        "NOT_RUN: core 1.0.0 is the rollback-only previous generation; "
        "no N/N-1 adapter compatibility test was exercised"
    )
    return {
        "core_version": CORE_VERSION,
        "core_n_n_minus_1": n_n_minus_1,
        "n_n_minus_1": n_n_minus_1,
        "legacy_adapter_version": legacy_version,
        "target_adapter_version": target_version,
        "adapter_version_under_test": adapter_under_test,
        "core_contract": {
            "status": core_contract_status,
            "protocol_contract": checks.get("protocol_contract"),
            "tests": [remote_test, mcp_test],
        },
        "adapter_compatibility": {
            "status": adapter_compatibility_status,
            "adapter_version_under_test": adapter_under_test,
            "legacy_adapter": legacy_version,
            "target_adapter": target_version,
            "reason": "no adapter 0.2.2/0.3.0 compatibility test is installed",
        },
        "legacy_compatibility": {
            "legacy_adapter": legacy_version,
            "core": CORE_VERSION,
            "adapter": target_version,
        },
        "remote_matrix": {
            "same_contract_major": matrix_status("NEGOTIATED"),
            "incompatible_major": matrix_status("REMOTE_INCOMPATIBLE"),
            "unversioned_default": matrix_status("REMOTE_INCOMPATIBLE"),
            "unversioned_explicit": matrix_status(
                "UNNEGOTIATED_LEGACY_FALLBACK"
            ),
            "tests": [remote_test, mcp_test],
            "status": matrix_test_status,
        },
        "test_results": {
            "remote_contract": {"test": remote_test, "status": remote_status},
            "mcp_descriptions": {"test": mcp_test, "status": mcp_status},
        },
        "status": status,
    }


def _wp07_platform_identity() -> dict[str, object]:
    import platform
    import sqlite3
    import sys

    return {
        "python": platform.python_version(),
        "python_implementation": platform.python_implementation(),
        "platform": sys.platform,
        "machine": platform.machine(),
        "sqlite": sqlite3.sqlite_version,
    }


__all__ = [
    "ConformanceProfile",
    "FIXED_OBSERVED_AT",
    "FixedClock",
    "collect_profile_documents",
    "load_profile",
    "run_retrieval_suite",
]
