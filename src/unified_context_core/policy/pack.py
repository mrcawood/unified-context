"""Data-driven PolicyPack loader for silo-owned policy documents.

Core owns no silo identifiers, paths, hostnames, or taxonomies.  A silo
supplies a JSON policy pack (``kind: "policy-pack"``) that carries:

* lexical profile (including one ``text_search_config``);
* identifier patterns;
* additional redaction rules;
* authority tiers and deterministic tier-selection rules;
* presentation and ranking policy.

The generic core redaction rules always run first; pack rules extend them and
cannot disable the core secret-shape checks.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import math
from pathlib import Path
import re
from types import MappingProxyType
from typing import Mapping, Sequence

from ..chunking import ChunkingPolicy
from ..errors import CoreError, ErrorCode
from ..models import AuthorityAnnotation, Identifier
from ..screening import (
    DEFAULT_SCREENING_PRESET,
    contains_record_sensitivity,
    iter_scan_text,
    validate_screening_selection,
)
from .authority import AuthorityContext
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
from .generic import GenericPolicy, TOKEN_PATTERN
from .schema_validation import load_policy_pack_schema, validate_json_schema

SCHEMA_VERSION = "1.0.0"
POLICY_PACK_KIND = "policy-pack"
_UNKNOWN = "unknown"
_CODE_TOKEN = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_VERSION_TOKEN = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+(?:[A-Za-z0-9.+-]*)?$")


def _policy_error(message: str, field_name: str, reason: str = "POLICY_PACK_INVALID") -> CoreError:
    return CoreError(
        ErrorCode.POLICY_VIOLATION,
        message,
        field_name=field_name,
        reason=reason,
    )


def _mapping(value: object, field_name: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise _policy_error("policy pack value must be an object", field_name)
    return value


def _string(value: object, field_name: str) -> str:
    if not isinstance(value, str) or not value:
        raise _policy_error("policy pack value must be a non-empty string", field_name)
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise _policy_error("policy pack value contains control characters", field_name)
    return value


def _token(value: object, field_name: str) -> str:
    if not isinstance(value, str) or _CODE_TOKEN.fullmatch(value) is None:
        raise _policy_error("policy pack value must be a policy token", field_name)
    return value


def _reject_unknown(
    value: Mapping[str, object], allowed: frozenset[str], field_name: str
) -> None:
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise _policy_error("policy pack contains unknown fields", field_name)


@dataclass(frozen=True)
class IdentifierRule:
    kind: str
    pattern: str
    normalize_lower: bool = False
    compiled: re.Pattern[str] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        _token(self.kind, "identifier_patterns.kind")
        _string(self.pattern, "identifier_patterns.pattern")
        try:
            compiled = re.compile(self.pattern)
        except re.error as exc:
            raise _policy_error(
                "identifier pattern is not valid regex",
                "identifier_patterns.pattern",
            ) from exc
        object.__setattr__(self, "compiled", compiled)

    def to_dict(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "pattern": self.pattern,
            "normalize_lower": self.normalize_lower,
        }


@dataclass(frozen=True)
class RedactionRule:
    rule_id: str
    pattern: str
    replacement: str
    compiled: re.Pattern[str] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        _token(self.rule_id, "redaction.rules.rule_id")
        _string(self.pattern, "redaction.rules.pattern")
        _string(self.replacement, "redaction.rules.replacement")
        try:
            compiled = re.compile(self.pattern)
        except re.error as exc:
            raise _policy_error(
                "redaction pattern is not valid regex",
                "redaction.rules.pattern",
            ) from exc
        object.__setattr__(self, "compiled", compiled)

    def to_dict(self) -> dict[str, object]:
        return {
            "rule_id": self.rule_id,
            "pattern": self.pattern,
            "replacement": self.replacement,
        }


@dataclass(frozen=True)
class AuthorityTier:
    tier: int
    tier_id: str
    label: str
    ranking_weight: float
    warning_code: str | None = None
    presentation_label: str | None = None
    epistemic_status: str | None = None
    session: bool = False

    def __post_init__(self) -> None:
        if isinstance(self.tier, bool) or not isinstance(self.tier, int) or not 1 <= self.tier <= 7:
            raise _policy_error(
                "authority tier number must be in [1, 7]",
                "authority_tiers.tier",
            )
        _token(self.tier_id, "authority_tiers.tier_id")
        _string(self.label, "authority_tiers.label")
        if isinstance(self.ranking_weight, bool) or not isinstance(
            self.ranking_weight, (int, float)
        ):
            raise _policy_error(
                "authority tier weight must be numeric",
                "authority_tiers.ranking_weight",
            )
        weight = float(self.ranking_weight)
        if not math.isfinite(weight) or not 0.0 <= weight <= 10.0:
            raise _policy_error(
                "authority tier weight must be finite and in [0.0, 10.0]",
                "authority_tiers.ranking_weight",
            )
        object.__setattr__(self, "ranking_weight", weight)
        for name in ("warning_code", "presentation_label", "epistemic_status"):
            value = getattr(self, name)
            if value is not None:
                _token(value, f"authority_tiers.{name}")
        if not isinstance(self.session, bool):
            raise _policy_error("authority tier session flag must be boolean", "authority_tiers.session")

    def to_dict(self) -> dict[str, object]:
        return {
            "tier": self.tier,
            "tier_id": self.tier_id,
            "label": self.label,
            "ranking_weight": self.ranking_weight,
            "warning_code": self.warning_code,
            "presentation_label": self.presentation_label,
            "epistemic_status": self.epistemic_status,
            "session": self.session,
        }


@dataclass(frozen=True)
class AuthorityRule:
    match: Mapping[str, str]
    tier_id: str

    def __post_init__(self) -> None:
        if not isinstance(self.match, Mapping) or not self.match:
            raise _policy_error(
                "authority rule match must be a non-empty object",
                "authority_rules.match",
            )
        normalized: dict[str, str] = {}
        allowed = frozenset(
            {
                "source_kind",
                "source_instance",
                "display_path_prefix",
                "native_id_prefix",
                "uri_prefix",
                "status",
            }
        )
        for key, value in self.match.items():
            key_text = _string(key, "authority_rules.match")
            if key_text not in allowed:
                raise _policy_error(
                    "authority rule match field is not supported",
                    "authority_rules.match",
                )
            normalized[key_text] = _string(value, f"authority_rules.match.{key_text}")
        _token(self.tier_id, "authority_rules.tier_id")
        object.__setattr__(self, "match", MappingProxyType(normalized))

    def to_dict(self) -> dict[str, object]:
        return {"match": dict(self.match), "tier_id": self.tier_id}


@dataclass(frozen=True)
class TieredAuthorityPolicy:
    """Deterministic authority-tier annotation driven by pack data."""

    tiers: tuple[AuthorityTier, ...]
    rules: tuple[AuthorityRule, ...]
    default_tier_id: str
    policy_id: str = "policy-pack-authority"
    version: str = "1.0.0"

    def __post_init__(self) -> None:
        ids = [tier.tier_id for tier in self.tiers]
        if not self.tiers or len(set(ids)) != len(ids):
            raise _policy_error(
                "authority tiers must be non-empty and unique",
                "authority_tiers",
            )
        numbers = sorted(tier.tier for tier in self.tiers)
        if numbers != list(range(1, 8)):
            raise _policy_error(
                "authority tiers must cover tiers 1 through 7",
                "authority_tiers",
            )
        tier_ids = set(ids)
        if self.default_tier_id not in tier_ids:
            raise _policy_error(
                "authority default tier is not defined",
                "authority_default_tier",
            )
        for rule in self.rules:
            if rule.tier_id not in tier_ids:
                raise _policy_error(
                    "authority rule references an undefined tier",
                    "authority_rules.tier_id",
                )

    def describe(self) -> PolicyDescriptor:
        payload = {
            "policy_id": self.policy_id,
            "version": self.version,
            "tiers": [tier.to_dict() for tier in self.tiers],
            "rules": [rule.to_dict() for rule in self.rules],
            "default_tier_id": self.default_tier_id,
        }
        digest = hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        return PolicyDescriptor(
            policy_id=self.policy_id,
            version=self.version,
            REDACTED,
            fingerprint=digest,
            parser_version="1.0.0",
            redactor_version="1.0.0",
            denylist_fingerprint=hashlib.sha256(b"").hexdigest(),
        )

    def _field(self, record: Mapping[str, object], context: object, name: str) -> str | None:
        value = record.get(name)
        if value is None and context is not None:
            value = getattr(context, name, None)
        if value is None and name == "status":
            metadata = record.get("metadata")
            if isinstance(metadata, Mapping):
                value = metadata.get("status")
        return None if value is None else str(value)

    def _matches(self, record: Mapping[str, object], context: object, rule: AuthorityRule) -> bool:
        for key, expected in rule.match.items():
            field_name = key[: -len("_prefix")] if key.endswith("_prefix") else key
            actual = self._field(record, context, field_name)
            if actual is None:
                return False
            if key.endswith("_prefix"):
                if not actual.startswith(expected):
                    return False
            elif actual != expected:
                return False
        return True

    def annotate(
        self, record: Mapping[str, object], context: object
    ) -> AuthorityAnnotation:
        tiers = {tier.tier_id: tier for tier in self.tiers}
        source_kind = self._field(record, context, "source_kind")
        selected: AuthorityTier | None = None
        if source_kind == "session":
            selected = next((tier for tier in self.tiers if tier.session), None)
        if selected is None:
            for rule in self.rules:
                if self._matches(record, context, rule):
                    selected = tiers[rule.tier_id]
                    break
        if selected is None:
            selected = tiers[self.default_tier_id]
        status = self._field(record, context, "status")
        warning = selected.warning_code
        if status == "working":
            warning = "warning.working_status"
        elif selected.tier >= 6 and warning is None:
            warning = "warning.low_authority_tier"
        elif selected.session:
            warning = selected.warning_code or "warning.session_demoted"
        return AuthorityAnnotation(
            authority_tier=selected.tier_id,
            epistemic_status=selected.epistemic_status,
            warning_code=warning,
            ranking_weight=selected.ranking_weight,
            presentation_label=selected.presentation_label,
        )


def _compile_redaction_value(
    value: object,
    rules: tuple[RedactionRule, ...],
    *,
    path: str,
) -> tuple[object, int, list[str]]:
    if isinstance(value, str):
        text = value
        count = 0
        applied: list[str] = []
        for rule in rules:
            text, replaced = rule.compiled.subn(rule.replacement, text)
            if replaced:
                count += replaced
                if rule.rule_id not in applied:
                    applied.append(rule.rule_id)
        return text, count, applied
    if isinstance(value, Mapping):
        result: dict[str, object] = {}
        count = 0
        applied: list[str] = []
        for key, child in value.items():
            new_key, key_count, key_rules = _compile_redaction_value(
                str(key), rules, path=f"{path}.key"
            )
            count += key_count
            for rule_id in key_rules:
                if rule_id not in applied:
                    applied.append(rule_id)
            new_child, child_count, child_rules = _compile_redaction_value(
                child, rules, path=f"{path}.{new_key}"
            )
            count += child_count
            for rule_id in child_rules:
                if rule_id not in applied:
                    applied.append(rule_id)
            result[str(new_key)] = new_child
        return result, count, applied
    if isinstance(value, (list, tuple)):
        items: list[object] = []
        count = 0
        applied = []
        for child in value:
            new_child, child_count, child_rules = _compile_redaction_value(
                child, rules, path=f"{path}[]"
            )
            items.append(new_child)
            count += child_count
            for rule_id in child_rules:
                if rule_id not in applied:
                    applied.append(rule_id)
        return items, count, applied
    return value, 0, []


def _contains_residual(value: object, rules: tuple[RedactionRule, ...]) -> bool:
    if isinstance(value, str):
        for rule in rules:
            for match in rule.compiled.finditer(value):
                if match.group(0) != rule.replacement:
                    return True
        return False
    if isinstance(value, Mapping):
        return any(
            _contains_residual(str(key), rules)
            or _contains_residual(child, rules)
            for key, child in value.items()
        )
    if isinstance(value, (list, tuple)):
        return any(_contains_residual(child, rules) for child in value)
    return False


def _matching_rule_ids(
    value: object, rules: tuple[RedactionRule, ...]
) -> tuple[str, ...]:
    matched: list[str] = []
    for text in iter_scan_text(value):
        for rule in rules:
            for match in rule.compiled.finditer(text):
                if match.group(0) == rule.replacement:
                    continue
                if rule.rule_id not in matched:
                    matched.append(rule.rule_id)
                break
    return tuple(matched)


@dataclass(frozen=True)
class DataPolicyPack:
    """PolicyPack implementation backed by a validated JSON document."""

    policy_id: str
    version: str
    base: GenericPolicy
    identifier_rules: tuple[IdentifierRule, ...] = ()
    redaction_rules: tuple[RedactionRule, ...] = ()
    authority_tiers_def: tuple[AuthorityTier, ...] = ()
    authority_rules: tuple[AuthorityRule, ...] = ()
    authority_default_tier: str = ""
    parser_version: str = "1.0.0"
    redactor_version: str = "1.0.0"

    def chunking_profile(self) -> ChunkingPolicy:
        return self.base.chunking_profile()

    def describe(self) -> PolicyDescriptor:
        content = {
            "policy_id": self.policy_id,
            "version": self.version,
            "lexical": self.base.lexical_profile().to_dict(),
            "chunking": self.base.chunking_profile().to_dict(),
            "ranking": self.base.ranking().to_dict(),
            "presentation": self.base.presentation().to_dict(),
            "collection_keys": {
                key: list(value) for key, value in self.base.collection_keys.items()
            },
            "retrieval_keys": list(self.base.retrieval_keys),
            "identifier_patterns": [rule.to_dict() for rule in self.identifier_rules],
            "redaction_rules": [rule.to_dict() for rule in self.redaction_rules],
            "authority_tiers": [tier.to_dict() for tier in self.authority_tiers_def],
            "authority_rules": [rule.to_dict() for rule in self.authority_rules],
            "authority_default_tier": self.authority_default_tier,
            "parser_version": self.parser_version,
            "redactor_version": self.redactor_version,
        }
        fingerprint = hashlib.sha256(
            json.dumps(content, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        denylist = hashlib.sha256(
            json.dumps(
                [rule.to_dict() for rule in self.redaction_rules],
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        return PolicyDescriptor(
            policy_id=self.policy_id,
            version=self.version,
            REDACTED,
            fingerprint=fingerprint,
            parser_version=self.parser_version,
            redactor_version=self.redactor_version,
            denylist_fingerprint=denylist,
        )

    def lexical_profile(self) -> LexicalProfile:
        return self.base.lexical_profile()

    def query_terms(self, query: str) -> tuple[str, ...]:
        return self.base.query_terms(query)

    def query_phrases(self, query: str) -> tuple[str, ...]:
        return self.base.query_phrases(query)

    def tokenize(self, text: str) -> tuple[str, ...]:
        return self.base.tokenize(text)

    def extract_identifiers(self, text: str) -> tuple[Identifier, ...]:
        found: list[Identifier] = []
        seen: set[tuple[str, str]] = set()
        for rule in self.identifier_rules:
            for match in rule.compiled.finditer(text):
                value = match.group(0)
                if rule.normalize_lower:
                    value = value.lower()
                key = (value, rule.kind)
                if key in seen:
                    continue
                seen.add(key)
                found.append(Identifier(value=value, kind=rule.kind))
        return tuple(found)

    def redact(
        self, record: Mapping[str, object], context: RedactionContext
    ) -> RedactionResult:
        settings = validate_screening_selection(
            context.screening_preset,
            context.permissive_acknowledged,
            field_name="redaction.context",
        )
        if settings.bypasses_redaction:
            return RedactionResult(
                record=record,
                replacement_count=0,
                applied_rule_ids=(),
                safe=True,
            )
        base_result = self.base.redact(record, context)
        if settings.excludes_restricted:
            pack_rules = _matching_rule_ids(record, self.redaction_rules)
            if base_result.excluded or pack_rules:
                matched = list(base_result.excluded_rule_ids)
                for rule_id in pack_rules:
                    if rule_id not in matched:
                        matched.append(rule_id)
                return RedactionResult(
                    record=record,
                    replacement_count=0,
                    applied_rule_ids=(),
                    safe=False,
                    excluded=True,
                    exclusion_reason="screening_restricted",
                    excluded_rule_ids=tuple(matched),
                )
            return base_result
        transformed, extra_count, extra_rules = _compile_redaction_value(
            dict(base_result.record),
            self.redaction_rules,
            path=context.field_path or "record",
        )
        applied = list(base_result.applied_rule_ids)
        for rule_id in extra_rules:
            if rule_id not in applied:
                applied.append(rule_id)
        safe = (
            bool(base_result.safe)
            and not _contains_residual(transformed, self.redaction_rules)
            and not contains_record_sensitivity(transformed)
        )
        return RedactionResult(
            record=transformed,  # type: ignore[arg-type]
            replacement_count=base_result.replacement_count + extra_count,
            applied_rule_ids=tuple(applied),
            safe=safe,
        )

    def scan(
        self,
        record: Mapping[str, object],
        secrets: object,
        *,
        screening_preset: str = DEFAULT_SCREENING_PRESET,
        permissive_acknowledged: bool = False,
    ) -> tuple[Violation, ...]:
        settings = validate_screening_selection(
            screening_preset,
            permissive_acknowledged,
            field_name="scan.screening",
        )
        violations = list(
            self.base.scan(
                record,
                secrets,
                screening_preset=settings.preset,
                permissive_acknowledged=settings.permissive_acknowledged,
            )
        )
        if settings.bypasses_redaction:
            return tuple(violations)
        if _contains_residual(record, self.redaction_rules):
            violations.append(
                Violation(
                    rule_id="residual-secret-shape",
                    field_path="record",
                    message="redacted record still contains a policy-pack secret shape",
                )
            )
        return tuple(violations)

    def ranking(self) -> RankingPolicy:
        return self.base.ranking()

    def presentation(self) -> PresentationPolicy:
        return self.base.presentation()

    def session_visible(self, silo: str, session_id: str) -> bool:
        return self.base.session_visible(silo, session_id)

    def collection_dedupe_keys(self, source_kind: str) -> tuple[str, ...]:
        return self.base.collection_dedupe_keys(source_kind)

    def retrieval_dedupe_keys(self) -> tuple[str, ...]:
        return self.base.retrieval_dedupe_keys()

    def authority_tiers(self) -> tuple[AuthorityTier, ...]:
        return self.authority_tiers_def

    def authority_policy(self) -> TieredAuthorityPolicy:
        return TieredAuthorityPolicy(
            tiers=self.authority_tiers_def,
            rules=self.authority_rules,
            default_tier_id=self.authority_default_tier,
            policy_id=f"{self.policy_id}-authority",
            version=self.version,
        )


_PACK_FIELDS = frozenset(
    {
        "schema_version",
        "kind",
        "policy_id",
        "version",
        "description",
        "lexical",
        "identifier_patterns",
        "redaction",
        "authority_tiers",
        "authority_rules",
        "authority_default_tier",
        "presentation",
        "ranking",
        "collection_keys",
        "retrieval_keys",
        "connector_options",
        "sensitivity",
    }
)
_LEXICAL_FIELDS = frozenset(
    {
        "tokenizer_id",
        "stopwords",
        "phrase_limit",
        "scorer_id",
        "scorer_version",
        "text_search_config",
        "chunker_version",
        "chunk_min_tokens",
        "chunk_max_tokens",
        "chunk_overlap_tokens",
    }
)
_IDENTIFIER_FIELDS = frozenset({"kind", "pattern", "normalize_lower"})
_REDACTION_FIELDS = frozenset({"rules", "mode"})
_REDACTION_RULE_FIELDS = frozenset({"rule_id", "pattern", "replacement"})
_TIER_FIELDS = frozenset(
    {
        "tier",
        "tier_id",
        "label",
        "ranking_weight",
        "warning_code",
        "presentation_label",
        "epistemic_status",
        "session",
    }
)
_AUTHORITY_RULE_FIELDS = frozenset({"match", "tier_id"})


def load_policy_pack(source: str | Path | Mapping[str, object]) -> DataPolicyPack:
    """Load and validate a JSON policy pack from a path or mapping."""

    if isinstance(source, Mapping):
        raw: object = dict(source)
    else:
        path = Path(source)
        if not path.is_file() or path.is_symlink():
            raise _policy_error(
                "policy pack must be a regular file",
                "policy_pack",
                reason="POLICY_PACK_UNAVAILABLE",
            )
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise _policy_error(
                "policy pack is not valid JSON",
                "policy_pack",
                reason="POLICY_PACK_INVALID",
            ) from exc
    data = _mapping(raw, "policy_pack")
    schema_errors = validate_json_schema(
        data, load_policy_pack_schema(), root_schema=load_policy_pack_schema()
    )
    if schema_errors:
        raise _policy_error(
            f"policy pack fails schema validation: {schema_errors[0]}",
            "policy_pack",
            reason="POLICY_PACK_INVALID",
        )
    _reject_unknown(data, _PACK_FIELDS, "policy_pack")
    if data.get("schema_version") != SCHEMA_VERSION:
        raise _policy_error("unsupported policy pack schema version", "schema_version")
    if data.get("kind") != POLICY_PACK_KIND:
        raise _policy_error("document is not a policy pack", "kind")
    policy_id = _token(data.get("policy_id"), "policy_id")
    version = _string(data.get("version"), "version")
    if _VERSION_TOKEN.fullmatch(version) is None:
        raise _policy_error("policy pack version must be a semantic version", "version")

    lexical = _mapping(data.get("lexical"), "lexical")
    _reject_unknown(lexical, _LEXICAL_FIELDS, "lexical")
    stopwords_raw = lexical.get("stopwords")
    if not isinstance(stopwords_raw, (list, tuple)) or not all(
        isinstance(item, str) and item for item in stopwords_raw
    ):
        raise _policy_error("lexical stopwords must be an array of strings", "lexical.stopwords")
    chunker_version = _token(lexical.get("chunker_version", "chunker-v1"), "lexical.chunker_version")
    chunk_min = lexical.get("chunk_min_tokens", 200)
    chunk_max = lexical.get("chunk_max_tokens", 400)
    chunk_overlap = lexical.get("chunk_overlap_tokens", 60)
    for name, value in (
        ("chunk_min_tokens", chunk_min),
        ("chunk_max_tokens", chunk_max),
        ("chunk_overlap_tokens", chunk_overlap),
    ):
        if isinstance(value, bool) or not isinstance(value, int):
            raise _policy_error("chunk bounds must be integers", f"lexical.{name}")
    try:
        base = GenericPolicy(
            policy_id=policy_id,
            version=version,
            stopwords=tuple(stopwords_raw),
            phrase_limit=lexical["phrase_limit"],
            scorer_id=lexical["scorer_id"],
            scorer_version=lexical["scorer_version"],
            tokenizer_id=lexical["tokenizer_id"],
            text_search_config=validate_text_search_config(
                lexical["text_search_config"]
            ),
            chunker_version=chunker_version,
            chunk_min_tokens=chunk_min,
            chunk_max_tokens=chunk_max,
            chunk_overlap_tokens=chunk_overlap,
            ranking_policy=RankingPolicy(**dict(data.get("ranking", {}) or {})),
            presentation_policy=PresentationPolicy(
                **dict(data.get("presentation", {}) or {})
            ),
            collection_keys={
                str(key): tuple(value)
                for key, value in dict(data.get("collection_keys", {}) or {}).items()
            },
            retrieval_keys=tuple(data.get("retrieval_keys", ("uri",)) or ("uri",)),
        )
    except (TypeError, ValueError) as exc:
        raise _policy_error(
            "policy pack lexical or policy values are invalid",
            "lexical",
        ) from exc

    identifier_raw = data.get("identifier_patterns", ())
    if not isinstance(identifier_raw, (list, tuple)):
        raise _policy_error("identifier_patterns must be an array", "identifier_patterns")
    identifier_rules: list[IdentifierRule] = []
    for index, item in enumerate(identifier_raw):
        payload = _mapping(item, f"identifier_patterns[{index}]")
        _reject_unknown(payload, _IDENTIFIER_FIELDS, f"identifier_patterns[{index}]")
        normalize_lower = payload.get("normalize_lower", False)
        if not isinstance(normalize_lower, bool):
            raise _policy_error("normalize_lower must be boolean", f"identifier_patterns[{index}].normalize_lower")
        identifier_rules.append(
            IdentifierRule(
                kind=_token(payload.get("kind"), f"identifier_patterns[{index}].kind"),
                pattern=_string(payload.get("pattern"), f"identifier_patterns[{index}].pattern"),
                normalize_lower=normalize_lower,
            )
        )

    redaction_raw = _mapping(data.get("redaction"), "redaction")
    _reject_unknown(redaction_raw, _REDACTION_FIELDS, "redaction")
    if redaction_raw.get("mode") != "extend_generic":
        raise _policy_error("redaction mode must be extend_generic", "redaction.mode")
    rules_raw = redaction_raw.get("rules")
    if not isinstance(rules_raw, (list, tuple)):
        raise _policy_error("redaction rules must be an array", "redaction.rules")
    redaction_rules: list[RedactionRule] = []
    seen_rule_ids: set[str] = set()
    for index, item in enumerate(rules_raw):
        payload = _mapping(item, f"redaction.rules[{index}]")
        _reject_unknown(payload, _REDACTION_RULE_FIELDS, f"redaction.rules[{index}]")
        rule = RedactionRule(
            rule_id=_token(payload.get("rule_id"), f"redaction.rules[{index}].rule_id"),
            pattern=_string(payload.get("pattern"), f"redaction.rules[{index}].pattern"),
            replacement=_string(
                payload.get("replacement"), f"redaction.rules[{index}].replacement"
            ),
        )
        if rule.rule_id in seen_rule_ids:
            raise _policy_error("duplicate redaction rule id", "redaction.rules")
        seen_rule_ids.add(rule.rule_id)
        redaction_rules.append(rule)

    tiers_raw = data.get("authority_tiers", ())
    if not isinstance(tiers_raw, (list, tuple)):
        raise _policy_error("authority_tiers must be an array", "authority_tiers")
    tiers: list[AuthorityTier] = []
    for index, item in enumerate(tiers_raw):
        payload = _mapping(item, f"authority_tiers[{index}]")
        _reject_unknown(payload, _TIER_FIELDS, f"authority_tiers[{index}]")
        tiers.append(
            AuthorityTier(
                tier=payload.get("tier"),  # type: ignore[arg-type]
                tier_id=_token(payload.get("tier_id"), f"authority_tiers[{index}].tier_id"),
                label=_string(payload.get("label"), f"authority_tiers[{index}].label"),
                ranking_weight=payload["ranking_weight"],  # type: ignore[arg-type]
                warning_code=(
                    _token(payload.get("warning_code"), f"authority_tiers[{index}].warning_code")
                    if payload.get("warning_code") is not None
                    else None
                ),
                presentation_label=(
                    _token(
                        payload.get("presentation_label"),
                        f"authority_tiers[{index}].presentation_label",
                    )
                    if payload.get("presentation_label") is not None
                    else None
                ),
                epistemic_status=(
                    _token(
                        payload.get("epistemic_status"),
                        f"authority_tiers[{index}].epistemic_status",
                    )
                    if payload.get("epistemic_status") is not None
                    else None
                ),
                session=payload["session"],  # type: ignore[arg-type]
            )
        )
    authority_rules_raw = data.get("authority_rules", ())
    if not isinstance(authority_rules_raw, (list, tuple)):
        raise _policy_error("authority_rules must be an array", "authority_rules")
    authority_rules: list[AuthorityRule] = []
    for index, item in enumerate(authority_rules_raw):
        payload = _mapping(item, f"authority_rules[{index}]")
        _reject_unknown(payload, _AUTHORITY_RULE_FIELDS, f"authority_rules[{index}]")
        authority_rules.append(
            AuthorityRule(
                match=_mapping(payload.get("match"), f"authority_rules[{index}].match"),
                tier_id=_token(payload.get("tier_id"), f"authority_rules[{index}].tier_id"),
            )
        )
    default_tier = _token(data.get("authority_default_tier"), "authority_default_tier")
    if not tiers:
        raise _policy_error("policy pack must define authority tiers", "authority_tiers")
    # Validate authority policy invariants now so loading fails closed.
    TieredAuthorityPolicy(
        tiers=tuple(tiers),
        rules=tuple(authority_rules),
        default_tier_id=default_tier,
        policy_id=f"{policy_id}-authority",
        version=version,
    )
    return DataPolicyPack(
        policy_id=policy_id,
        version=version,
        base=base,
        identifier_rules=tuple(identifier_rules),
        redaction_rules=tuple(redaction_rules),
        authority_tiers_def=tuple(tiers),
        authority_rules=tuple(authority_rules),
        authority_default_tier=default_tier,
    )


def load_policy_document(source: str | Path | Mapping[str, object]) -> object:
    """Load either a policy pack or a conformance profile JSON document."""

    if isinstance(source, Mapping):
        raw: object = dict(source)
    else:
        path = Path(source)
        if not path.is_file() or path.is_symlink():
            raise _policy_error(
                "policy document must be a regular file",
                "policy",
                reason="POLICY_DOCUMENT_UNAVAILABLE",
            )
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise _policy_error(
                "policy document is not valid JSON",
                "policy",
                reason="POLICY_DOCUMENT_INVALID",
            ) from exc
    if isinstance(raw, Mapping):
        if raw.get("kind") == POLICY_PACK_KIND:
            return load_policy_pack(raw)
        raise _policy_error(
            "policy document mapping is not a policy pack",
            "policy",
            reason="POLICY_DOCUMENT_INVALID",
        )
    from ..conformance.runner import load_profile

    return load_profile(source).policy


__all__ = [
    "AuthorityRule",
    "AuthorityTier",
    "DataPolicyPack",
    "IdentifierRule",
    "POLICY_PACK_KIND",
    "RedactionRule",
    "SCHEMA_VERSION",
    "TieredAuthorityPolicy",
    "load_policy_document",
    "load_policy_pack",
]
