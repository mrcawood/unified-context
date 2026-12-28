"""Safe generic policy defaults.

The generic profile contains no silo-specific roots, identifiers, or
taxonomies.  Silo values are supplied as policy data by an adapter.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import re
from typing import Mapping

from ..chunking import ChunkingPolicy
from ..identity import TOKEN_RE
from ..models import Identifier
from .base import (
    LexicalProfile,
    PolicyDescriptor,
    PresentationPolicy,
    RankingPolicy,
    RedactionContext,
    RedactionResult,
    Violation,
    validate_text_search_config,
)

TOKEN_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_LEXEME_RE = re.compile(r"[A-Za-z0-9_./:-]+", re.UNICODE)
_STRIP_CHARS = ":;,.!?()[]{}"


def _compile(pattern: str, flags: int = 0) -> re.Pattern[str]:
    return re.compile(pattern, flags)


# Redaction rules are generic.  Environment-specific defaults are supplied by
# silo policy documents, never hard-coded here.
_REDACTION_RULES: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "private_key",
        _compile(
            r"-----BEGIN[ A-Z0-9_-]*PRIVATE KEY-----[\s\S]*?"
            r"-----END[ A-Z0-9_-]*PRIVATE KEY-----"
        ),
        "[REDACTED_PRIVATE_KEY]",
    ),
    (
        "variable_assignment_env",
        _compile(
            r"(?<![A-Za-z0-9])(?:[A-Za-z0-9]+[-_])*"
            r"(TOKEN|SECRET|PASSWORD|PASSWD|API[_-]?KEY|API[_-]?TOKEN|"
            r"SECRET[_-]?KEY|ACCESS[_-]?KEY|AUTH[_-]?TOKEN)"
            r"(?:[-_][A-Za-z0-9]+)*"
            r"['\"]?\s*[=:]\s*['\"]?(?!(?:\[REDACTED_))[^\s\"',]{8,}",
            re.IGNORECASE,
        ),
        "[REDACTED_ASSIGNMENT]",
    ),
    (
        "variable_assignment_prose",
        _compile(
            r"\b(password|passwd|token|secret|api[_-]?key|api[_-]?token|"
            r"access[_-]?token|auth[_-]?token|client[_-]?secret)\b"
            r"['\"]?\s*[=:]\s*['\"]?(?!(?:\[REDACTED_))[^\s\"',]{8,}",
            re.IGNORECASE,
        ),
        "[REDACTED_ASSIGNMENT]",
    ),
    (
        "jwt_token",
        _compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]*\b"),
        "[REDACTED_JWT]",
    ),
    (
        "authorization_header",
        _compile(r"\b(?:Bearer|Basic)\s+[A-Za-z0-9_./+=-]{16,}", re.IGNORECASE),
        "[REDACTED_AUTH_HEADER]",
    ),
    (
        "url_credentials",
        _compile(r"https?://[^:*@\s]+:[^@\s]+@[^\s]+", re.IGNORECASE),
        "[REDACTED_URL_CREDS]",
    ),
    (
        "curl_user_flag",
        _compile(
            r"(?i)(?:-u|--user)\s+['\"]?[^:\s]+:([^\s'\"]+)",
        ),
        "-u [REDACTED_CLI_AUTH]",
    ),
    (
        "prefixed_token",
        _compile(
            r"\b(?:gho_|ghp_|ghu_|ghs_|github_pat_|sk-|sk-ant-|AKCp|cmVmdGtu)"
            r"[A-Za-z0-9_\-]{16,}\b"
        ),
        "[REDACTED_PREFIX_TOKEN]",
    ),
    (
        "aws_access_key",
        _compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
        "[REDACTED_AWS_KEY]",
    ),
)

_IDENTIFIER_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("jira", _compile(r"\b[A-Z][A-Z0-9]+-\d+\b")),
    ("bdf", _compile(r"\b(?:[0-9a-fA-F]{4}:)?([0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-7])\b")),
    ("ip", _compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")),
    ("commit", _compile(r"\b[0-9a-fA-F]{40}\b")),
    ("path", _compile(r"(?<![\w])(?:/home|/data|/opt|~)/[^\s,)]+")),
    (
        "pr_url",
        _compile(
            r"https://(?:github\.com|example\.test)/[A-Za-z0-9_.-]+/"
            r"[A-Za-z0-9_.-]+/pull/\d+"
        ),
    ),
)


def _redact_text(text: str) -> tuple[str, int, list[str]]:
    count = 0
    applied: list[str] = []
    for rule_id, pattern, replacement in _REDACTION_RULES:
        text, n = pattern.subn(replacement, text)
        if n:
            count += n
            applied.append(rule_id)
    return text, count, applied


def _contains_secret_shape(text: str) -> bool:
    for rule_id, pattern, _ in _REDACTION_RULES:
        for match in pattern.finditer(text):
            if "[REDACTED_" not in match.group(0):
                return True
    return False


def _iter_scan_text(value: object):
    """Yield text leaves and mapping keys without serializing structure.

    Scanning ``json.dumps`` output lets JSON syntax and escaped whitespace
    synthesize secret-shaped runs that do not exist in any field value.
    """

    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for key, child in value.items():
            yield str(key)
            yield from _iter_scan_text(child)
    elif isinstance(value, (list, tuple)):
        for child in value:
            yield from _iter_scan_text(child)


@dataclass(frozen=True)
class GenericPolicy:
    """PolicyPack implementation driven entirely by constructor values."""

    policy_id: str = "generic-v1"
    version: str = "1.0.0"
    stopwords: tuple[str, ...] = ()
    phrase_limit: int = 3
    scorer_id: str = "portable-bm25-v1"
    scorer_version: str = "1.0.0"
    tokenizer_id: str = "core-lexemes-v1"
    text_search_config: str = "english"
    chunker_version: str = "chunker-v1"
    chunk_min_tokens: int = 200
    chunk_max_tokens: int = 400
    chunk_overlap_tokens: int = 60
    ranking_policy: RankingPolicy = field(default_factory=RankingPolicy)
    presentation_policy: PresentationPolicy = field(default_factory=PresentationPolicy)
    collection_keys: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    retrieval_keys: tuple[str, ...] = ("uri",)
    parser_version: str = "1.0.0"
    redactor_version: str = "1.0.0"
    denylist_fingerprint: str = field(
        default_factory=lambda: hashlib.sha256(b"").hexdigest()
    )

    def __post_init__(self) -> None:
        object.__setattr__(self, "stopwords", tuple(sorted(set(self.stopwords))))
        if self.phrase_limit < 0:
            raise ValueError("phrase_limit must be >= 0")
        if self.scorer_id not in {"portable-bm25-v1", "sqlite-bm25-v1"}:
            raise ValueError("unsupported lexical scorer")
        if not TOKEN_PATTERN.fullmatch(self.policy_id):
            raise ValueError("policy_id must be a policy token")
        validate_text_search_config(self.text_search_config)
        self.chunking_profile()

    def chunking_profile(self) -> ChunkingPolicy:
        return ChunkingPolicy(
            chunker_version=self.chunker_version,
            tokenizer_id=self.tokenizer_id,
            min_tokens=self.chunk_min_tokens,
            max_tokens=self.chunk_max_tokens,
            overlap_tokens=self.chunk_overlap_tokens,
        )

    # -- descriptors -----------------------------------------------------
    def describe(self) -> PolicyDescriptor:
        content = {
            "policy_id": self.policy_id,
            "version": self.version,
            "stopwords": list(self.stopwords),
            "phrase_limit": self.phrase_limit,
            "scorer_id": self.scorer_id,
            "scorer_version": self.scorer_version,
            "tokenizer_id": self.tokenizer_id,
            "text_search_config": self.text_search_config,
            "chunking": self.chunking_profile().to_dict(),
            "ranking": self.ranking_policy.to_dict(),
            "presentation": self.presentation_policy.to_dict(),
            "collection_keys": {
                key: list(value) for key, value in self.collection_keys.items()
            },
            "retrieval_keys": list(self.retrieval_keys),
            "parser_version": self.parser_version,
            "redactor_version": self.redactor_version,
        }
        fingerprint = hashlib.sha256(
            json.dumps(content, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        return PolicyDescriptor(
            policy_id=self.policy_id,
            version=self.version,
            schema_version="1.0.0",
            fingerprint=fingerprint,
            parser_version=self.parser_version,
            redactor_version=self.redactor_version,
            denylist_fingerprint=self.denylist_fingerprint,
        )

    def lexical_profile(self) -> LexicalProfile:
        return LexicalProfile(
            tokenizer_id=self.tokenizer_id,
            stopwords=self.stopwords,
            phrase_limit=self.phrase_limit,
            scorer_id=self.scorer_id,
            scorer_version=self.scorer_version,
            text_search_config=self.text_search_config,
        )

    # -- lexical semantics ---------------------------------------------
    def _tokens(self, text: str) -> list[str]:
        return [
            token.strip(_STRIP_CHARS).lower()
            for token in _LEXEME_RE.findall(text)
            if token.strip(_STRIP_CHARS)
        ]

    def tokenize(self, text: str) -> tuple[str, ...]:
        """Public core tokenizer used for document features."""

        return tuple(self._tokens(text))

    def query_terms(self, query: str) -> tuple[str, ...]:
        tokens = self._tokens(query)
        meaningful = [
            token
            for token in tokens
            if token not in self.stopwords and len(token) > 1
        ]
        # Preserve the legacy-safe fallback: a stopword-only query still has
        # deterministic lexical content rather than becoming match-everything.
        return tuple(meaningful or tokens)

    def query_phrases(self, query: str) -> tuple[str, ...]:
        quoted = re.findall(r'"([^"]+)"', query)
        cleaned = re.sub(r'"[^"]+"', " ", query)
        runs: list[str] = []
        current: list[str] = []
        for token in self._tokens(cleaned):
            if token not in self.stopwords and len(token) > 1:
                current.append(token)
            else:
                if len(current) >= 2:
                    runs.append(" ".join(current))
                current = []
        if len(current) >= 2:
            runs.append(" ".join(current))
        runs = sorted(runs, key=len, reverse=True)[: self.phrase_limit]
        normalized_quoted = [
            " ".join(self._tokens(value)) for value in quoted if self._tokens(value)
        ]
        return tuple(dict.fromkeys(normalized_quoted + runs))

    def extract_identifiers(self, text: str) -> tuple[Identifier, ...]:
        found: list[Identifier] = []
        seen: set[tuple[str, str]] = set()
        for kind, pattern in _IDENTIFIER_RULES:
            for match in pattern.finditer(text):
                if kind == "bdf":
                    value = match.group(1).lower()
                elif kind == "commit":
                    value = match.group(0).lower()
                else:
                    value = match.group(0)
                key = (value, kind)
                if key in seen:
                    continue
                seen.add(key)
                found.append(Identifier(value=value, kind=kind))
        return tuple(found)

    # -- redaction -------------------------------------------------------
    def redact(
        self, record: Mapping[str, object], context: RedactionContext
    ) -> RedactionResult:
        total = 0
        applied: list[str] = []

        def transform(value: object, path: str) -> object:
            nonlocal total
            if isinstance(value, str):
                redacted, count, rule_ids = _redact_text(value)
                total += count
                for rule_id in rule_ids:
                    if rule_id not in applied:
                        applied.append(rule_id)
                return redacted
            if isinstance(value, Mapping):
                result: dict[str, object] = {}
                for key, child in value.items():
                    new_key, key_count, key_rules = _redact_text(str(key))
                    total += key_count
                    for rule_id in key_rules:
                        if rule_id not in applied:
                            applied.append(rule_id)
                    result[new_key] = transform(child, f"{path}.{new_key}")
                return result
            if isinstance(value, (list, tuple)):
                return [transform(child, f"{path}[]") for child in value]
            return value

        transformed = transform(record, context.field_path or "record")
        return RedactionResult(
            record=transformed,  # type: ignore[arg-type]
            replacement_count=total,
            applied_rule_ids=tuple(applied),
            safe=True,
        )

    def scan(
        self, record: Mapping[str, object], secrets: object
    ) -> tuple[Violation, ...]:
        secret_shape = False
        contains = getattr(secrets, "contains_known_secret", None)
        has_provider = callable(contains)
        known_secret = False
        for text in _iter_scan_text(record):
            if not secret_shape and _contains_secret_shape(text):
                secret_shape = True
            if has_provider and not known_secret and contains(text):
                known_secret = True
            if secret_shape and (not has_provider or known_secret):
                break
        violations: list[Violation] = []
        if secret_shape:
            violations.append(
                Violation(
                    rule_id="residual-secret-shape",
                    field_path="record",
                    message="redacted record still contains a secret-shaped value",
                )
            )
        if known_secret:
            violations.append(
                Violation(
                    rule_id="known-secret-residual",
                    field_path="record",
                    message="redacted record contains an exact known secret",
                )
            )
        return tuple(violations)

    # -- remaining policy surfaces --------------------------------------
    def ranking(self) -> RankingPolicy:
        return self.ranking_policy

    def presentation(self) -> PresentationPolicy:
        return self.presentation_policy

    def session_visible(self, silo: str, session_id: str) -> bool:
        return True

    def collection_dedupe_keys(self, source_kind: str) -> tuple[str, ...]:
        return tuple(self.collection_keys.get(source_kind, ("uri",)))

    def retrieval_dedupe_keys(self) -> tuple[str, ...]:
        return tuple(self.retrieval_keys)


__all__ = ["GenericPolicy", "TOKEN_PATTERN"]