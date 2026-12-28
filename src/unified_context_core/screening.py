"""Portable shared sensitivity screening engine and presets (UC-R2).

The module owns one detector/redaction rule set shared by the generic policy,
data-driven policy packs, connector normalization, conversation-archive turn
redaction, and raw-import screening.  It contains no hostnames, silo
identifiers, or private paths.

Presets:

* ``strict``: records matching a restricted sensitivity rule are excluded
  from the imported/searchable copy.
* ``balanced`` (default): exact detected spans are replaced with typed
  placeholders and surrounding text is preserved; a residual scan must be
  clean.
* ``permissive``: no redaction and no shape scan, allowed only when the source
  explicitly opts in and acknowledges the risk.  Known-secret handling and
  config/authority validation remain fail-closed.

Preset selection is fail-closed: omitted means ``balanced``; unknown values
and unacknowledged ``permissive`` are errors rather than fallbacks.
"""

from __future__ import annotations

from dataclasses import dataclass
import inspect
import re
from typing import Callable, Mapping, Sequence

from .errors import CoreError, ErrorCode

SCREENING_PRESETS = ("strict", "balanced", "permissive")
DEFAULT_SCREENING_PRESET = "balanced"
SCREENING_PRESET_OPTION = "screening_preset"
SCREENING_PERMISSIVE_ACK_OPTION = "screening_permissive_acknowledged"

SCREENING_REASON_PRESET_INVALID = "SCREENING_PRESET_INVALID"
SCREENING_REASON_ACK_REQUIRED = "SCREENING_PERMISSIVE_ACK_REQUIRED"
SCREENING_REASON_ACK_INVALID = "SCREENING_PERMISSIVE_ACK_INVALID"

# Exact placeholder tokens emitted by this engine (plus the legacy prefix-token
# placeholder from earlier generic redaction).  Only an exact known token is
# treated as already-redacted; input text that merely contains ``[REDACTED_``
# is never trusted or skipped.
KNOWN_PLACEHOLDERS = frozenset(
    {
        "[REDACTED_PRIVATE_KEY]",
        "[REDACTED_ASSIGNMENT]",
        "[REDACTED_JWT]",
        "[REDACTED_AUTH_HEADER]",
        "[REDACTED_URL_CREDS]",
        "[REDACTED_CLI_AUTH]",
        "[REDACTED_API_KEY]",
        "[REDACTED_TOKEN]",
        "[REDACTED_AWS_KEY]",
        "[REDACTED_SSN]",
        "[REDACTED_PAYMENT_CARD]",
        "[REDACTED_PREFIX_TOKEN]",
    }
)
_ASSIGNMENT_RULE_IDS = frozenset(
    {"variable_assignment_env", "variable_assignment_prose"}
)


@dataclass(frozen=True)
class SensitivityRule:
    """One detector/redaction rule shared across all screening paths."""

    rule_id: str
    category: str
    pattern: re.Pattern[str]
    replacement: str
    prefilter_keywords: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, str]:
        return {
            "rule_id": self.rule_id,
            "category": self.category,
            "replacement": self.replacement,
        }


def _compile(pattern: str, flags: int = 0) -> re.Pattern[str]:
    return re.compile(pattern, flags)


# Rule order is deterministic and preserves the historical generic-policy
# ordering for existing placeholders.  Secret-shaped assignments run before
# isolated token rules so an assignment span is redacted as one span.
SENSITIVITY_RULES: tuple[SensitivityRule, ...] = (
    SensitivityRule(
        "private_key",
        "credentials",
        _compile(
            r"-----BEGIN[ A-Z0-9_-]*PRIVATE KEY-----[\s\S]*?"
            r"-----END[ A-Z0-9_-]*PRIVATE KEY-----"
            r"|-----BEGIN[ A-Z0-9_-]*PRIVATE KEY-----"
        ),
        "[REDACTED_PRIVATE_KEY]",
    ),
    SensitivityRule(
        "variable_assignment_env",
        "secret_shapes",
        _compile(
            r"(?<![A-Za-z0-9_-])[A-Za-z0-9_-]{0,128}?"
            r"(TOKEN|SECRET|PASSWORD|PASSWD|API[_-]?KEY|API[_-]?TOKEN|"
            r"SECRET[_-]?KEY|ACCESS[_-]?KEY|AUTH[_-]?TOKEN)"
            r"(?:[-_][A-Za-z0-9]+){0,8}"
            r"['\"]?\s*[=:]\s*['\"]?(?P<value>[^\s\"',]{8,})",
            re.IGNORECASE,
        ),
        "[REDACTED_ASSIGNMENT]",
        (
            "token",
            "secret",
            "password",
            "passwd",
            "api",
            "access",
            "auth",
        ),
    ),
    SensitivityRule(
        "variable_assignment_prose",
        "secret_shapes",
        _compile(
            r"\b(password|passwd|token|secret|api[_-]?key|api[_-]?token|"
            r"access[_-]?token|auth[_-]?token|client[_-]?secret)\b"
            r"['\"]?\s*[=:]\s*['\"]?(?P<value>[^\s\"',]{8,})",
            re.IGNORECASE,
        ),
        "[REDACTED_ASSIGNMENT]",
        (
            "password",
            "passwd",
            "token",
            "secret",
            "api",
            "access",
            "auth",
            "client",
        ),
    ),
    SensitivityRule(
        "jwt_token",
        "credentials",
        _compile(
            r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]*\b"
        ),
        "[REDACTED_JWT]",
    ),
    SensitivityRule(
        "authorization_header",
        "credentials",
        _compile(r"\b(?:Bearer|Basic)\s+[A-Za-z0-9_./+=-]{16,}", re.IGNORECASE),
        "[REDACTED_AUTH_HEADER]",
    ),
    SensitivityRule(
        "url_credentials",
        "credentials",
        _compile(r"https?://[^:***@\s]+:[^@\s]+@[^\s]+", re.IGNORECASE),
        "[REDACTED_URL_CREDS]",
    ),
    SensitivityRule(
        "curl_user_flag",
        "credentials",
        _compile(r"(?i)(?:-u|--user)\s+['\"]?[^:\s]+:([^\s'\"]+)"),
        "-u [REDACTED_CLI_AUTH]",
    ),
    SensitivityRule(
        "api_key",
        "credentials",
        _compile(
            r"\b(?:sk-ant-|sk-proj-|sk-|AIza)[A-Za-z0-9_\-]{16,}\b"
        ),
        "[REDACTED_API_KEY]",
    ),
    SensitivityRule(
        "prefixed_token",
        "credentials",
        _compile(
            r"\b(?:gho_|ghp_|ghu_|ghs_|ghr_|github_pat_|AKCp|cmVmdGtu)"
            r"[A-Za-z0-9_\-]{16,}\b"
        ),
        "[REDACTED_TOKEN]",
    ),
    SensitivityRule(
        "aws_access_key",
        "credentials",
        _compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
        "[REDACTED_AWS_KEY]",
    ),
    SensitivityRule(
        "government_id_ssn",
        "government_ids",
        _compile(r"\b\d{3}-\d{2}-\d{4}\b"),
        "[REDACTED_SSN]",
    ),
    SensitivityRule(
        "payment_card",
        "payment_cards",
        _compile(
            r"\b(?:4\d{3}|5[1-5]\d{2}|6(?:011|5\d{2}))"
            r"(?:[ -]?\d{4}){3}\b"
            r"|\b3[47]\d{2}[ -]?\d{6}[ -]?\d{5}\b"
        ),
        "[REDACTED_PAYMENT_CARD]",
    ),
)

@dataclass(frozen=True)
class ScreeningSettings:
    """Validated effective screening settings for one source or operation."""

    preset: str = DEFAULT_SCREENING_PRESET
    permissive_acknowledged: bool = False

    @property
    def redacts(self) -> bool:
        return self.preset == "balanced"

    @property
    def excludes_restricted(self) -> bool:
        return self.preset == "strict"

    @property
    def bypasses_redaction(self) -> bool:
        return self.preset == "permissive"


def _screening_error(
    message: str,
    *,
    field_name: str,
    reason: str,
) -> CoreError:
    return CoreError(
        ErrorCode.POLICY_VIOLATION,
        message,
        field_name=field_name,
        reason=reason,
    )


def validate_screening_selection(
    preset: object,
    acknowledged: object,
    *,
    field_name: str = "screening",
) -> ScreeningSettings:
    """Validate an explicit preset/acknowledgement pair fail-closed."""

    if not isinstance(preset, str) or preset not in SCREENING_PRESETS:
        raise _screening_error(
            "screening preset must be strict, balanced, or permissive",
            field_name=f"{field_name}.{SCREENING_PRESET_OPTION}",
            reason=SCREENING_REASON_PRESET_INVALID,
        )
    if not isinstance(acknowledged, bool):
        raise _screening_error(
            "screening permissive acknowledgement must be boolean",
            field_name=f"{field_name}.{SCREENING_PERMISSIVE_ACK_OPTION}",
            reason=SCREENING_REASON_ACK_INVALID,
        )
    if preset == "permissive":
        if acknowledged is not True:
            raise _screening_error(
                "permissive screening requires explicit acknowledgement",
                field_name=f"{field_name}.{SCREENING_PERMISSIVE_ACK_OPTION}",
                reason=SCREENING_REASON_ACK_REQUIRED,
            )
    elif acknowledged:
        raise _screening_error(
            "screening permissive acknowledgement is only valid for permissive",
            field_name=f"{field_name}.{SCREENING_PERMISSIVE_ACK_OPTION}",
            reason=SCREENING_REASON_ACK_INVALID,
        )
    return ScreeningSettings(
        preset=preset,
        permissive_acknowledged=acknowledged and preset == "permissive",
    )


def resolve_screening_settings(
    options: Mapping[str, object] | None,
    *,
    field_name: str = "source.options",
) -> ScreeningSettings:
    """Resolve effective screening settings from a source options mapping.

    Omitted keys default to ``balanced``.  Present invalid values, including
    unacknowledged ``permissive``, fail closed.  ``permissive`` is never
    selected by fallback.
    """

    if options is None:
        return ScreeningSettings()
    if not isinstance(options, Mapping):
        raise _screening_error(
            "screening options must be an object",
            field_name=field_name,
            reason=SCREENING_REASON_PRESET_INVALID,
        )
    if SCREENING_PRESET_OPTION in options:
        preset = options.get(SCREENING_PRESET_OPTION)
    else:
        preset = DEFAULT_SCREENING_PRESET
    acknowledged = options.get(SCREENING_PERMISSIVE_ACK_OPTION, False)
    return validate_screening_selection(
        preset,
        acknowledged,
        field_name=field_name,
    )


def iter_scan_text(value: object):
    """Yield text leaves and mapping keys without serializing structure.

    Scanning ``json.dumps`` output lets JSON syntax and escaped whitespace
    synthesize secret-shaped runs that do not exist in any field value.
    """

    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for key, child in value.items():
            yield str(key)
            yield from iter_scan_text(child)
    elif isinstance(value, (list, tuple)):
        for child in value:
            yield from iter_scan_text(child)


def _luhn_valid(value: str) -> bool:
    digits = [int(character) for character in value if character.isdigit()]
    if len(digits) < 13:
        return False
    total = 0
    parity = len(digits) % 2
    for index, digit in enumerate(digits):
        if index % 2 == parity:
            digit *= 2
            if digit > 9:
                digit -= 9
        total += digit
    return total % 10 == 0


def _match_is_accepted(rule: SensitivityRule, match: re.Match[str]) -> bool:
    if rule.rule_id in _ASSIGNMENT_RULE_IDS:
        value = match.groupdict().get("value")
        if value in KNOWN_PLACEHOLDERS:
            return False
    if rule.rule_id == "payment_card":
        return _luhn_valid(match.group(0))
    return True


def _iter_rule_matches(rule: SensitivityRule, text: str, lowered: str):
    if rule.prefilter_keywords and not any(
        keyword in lowered for keyword in rule.prefilter_keywords
    ):
        return
    for match in rule.pattern.finditer(text):
        if _match_is_accepted(rule, match):
            yield match


def detect_sensitivity_rules(text: str) -> tuple[str, ...]:
    """Return unique matched restricted rule ids for one text value."""

    if not isinstance(text, str) or not text:
        return ()
    lowered = text.lower()
    matched: list[str] = []
    for rule in SENSITIVITY_RULES:
        for _match in _iter_rule_matches(rule, text, lowered):
            matched.append(rule.rule_id)
            break
    return tuple(matched)


def contains_sensitivity(text: str) -> bool:
    return bool(detect_sensitivity_rules(text))


def record_sensitivity_rules(value: object) -> tuple[str, ...]:
    """Recursively detect restricted sensitivity rules in a record."""

    matched: list[str] = []
    for text in iter_scan_text(value):
        for rule_id in detect_sensitivity_rules(text):
            if rule_id not in matched:
                matched.append(rule_id)
    return tuple(matched)


def contains_record_sensitivity(value: object) -> bool:
    return bool(record_sensitivity_rules(value))


def _redact_rule(text: str, rule: SensitivityRule) -> tuple[str, int]:
    lowered = text.lower()
    pieces: list[str] = []
    cursor = 0
    replaced = 0
    for match in _iter_rule_matches(rule, text, lowered):
        pieces.append(text[cursor : match.start()])
        pieces.append(rule.replacement)
        cursor = match.end()
        replaced += 1
    if not replaced:
        return text, 0
    pieces.append(text[cursor:])
    return "".join(pieces), replaced


def redact_text(text: str) -> tuple[str, int, tuple[str, ...]]:
    """Redact detected spans in one string with typed placeholders."""

    count = 0
    applied: list[str] = []
    for rule in SENSITIVITY_RULES:
        text, replaced = _redact_rule(text, rule)
        if replaced:
            count += replaced
            if rule.rule_id not in applied:
                applied.append(rule.rule_id)
    return text, count, tuple(applied)


def redact_record_value(value: object) -> tuple[object, int, tuple[str, ...]]:
    """Recursively redact string leaves and mapping keys in a record."""

    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, Mapping):
        result: dict[str, object] = {}
        count = 0
        applied: list[str] = []
        for key, child in value.items():
            new_key, key_count, key_rules = redact_text(str(key))
            count += key_count
            for rule_id in key_rules:
                if rule_id not in applied:
                    applied.append(rule_id)
            new_child, child_count, child_rules = redact_record_value(child)
            count += child_count
            for rule_id in child_rules:
                if rule_id not in applied:
                    applied.append(rule_id)
            result[new_key] = new_child
        return result, count, tuple(applied)
    if isinstance(value, (list, tuple)):
        items: list[object] = []
        count = 0
        applied = []
        for child in value:
            new_child, child_count, child_rules = redact_record_value(child)
            count += child_count
            for rule_id in child_rules:
                if rule_id not in applied:
                    applied.append(rule_id)
            items.append(new_child)
        return items, count, tuple(applied)
    return value, 0, ()


def call_policy_scan(
    scan: Callable[..., object],
    record: Mapping[str, object],
    secrets: object,
    settings: ScreeningSettings,
):
    """Call a policy scan with preset keywords when the callable supports them.

    Preserves compatibility with existing two-argument custom policy scan
    implementations used by callers and tests.
    """

    try:
        signature = inspect.signature(scan)
    except (TypeError, ValueError):
        return scan(record, secrets)
    parameters = signature.parameters
    accepts_kwargs = any(
        parameter.kind == inspect.Parameter.VAR_KEYWORD
        for parameter in parameters.values()
    )
    if accepts_kwargs or "screening_preset" in parameters:
        return scan(
            record,
            secrets,
            screening_preset=settings.preset,
            permissive_acknowledged=settings.permissive_acknowledged,
        )
    return scan(record, secrets)


def screening_settings_by_source(sources: object) -> dict[str, ScreeningSettings]:
    """Resolve effective screening settings for each configured source id."""

    settings_by_source: dict[str, ScreeningSettings] = {}
    for source in sources or ():
        if isinstance(source, Mapping):
            source_id = source.get("id", source.get("source_instance"))
            options = source.get("options")
        else:
            source_id = getattr(source, "id", None) or getattr(
                source, "source_instance", None
            )
            options = getattr(source, "options", None)
        if isinstance(source_id, str) and source_id:
            settings_by_source[source_id] = resolve_screening_settings(
                options, field_name="source.options"
            )
    return settings_by_source


def turn_screening_settings(
    turns: Sequence[object],
    session_states: Sequence[object],
    source_screening: Mapping[str, ScreeningSettings],
) -> dict[str, ScreeningSettings]:
    """Map each turn URI to the effective settings of its source."""

    source_by_session: dict[tuple[str, str], str] = {}
    for state in session_states or ():
        silo = getattr(state, "silo", None)
        session_id = getattr(state, "session_id", None)
        source_instance = getattr(state, "source_instance", None)
        if (
            isinstance(silo, str)
            and isinstance(session_id, str)
            and isinstance(source_instance, str)
        ):
            source_by_session[(silo, session_id)] = source_instance
    result: dict[str, ScreeningSettings] = {}
    for turn in turns or ():
        silo = str(getattr(turn, "silo", ""))
        session_id = str(getattr(turn, "session_id", ""))
        source_instance = source_by_session.get((silo, session_id))
        settings = source_screening.get(source_instance) if source_instance else None
        result[str(getattr(turn, "uri", ""))] = settings or ScreeningSettings()
    return result


__all__ = [
    "DEFAULT_SCREENING_PRESET",
    "KNOWN_PLACEHOLDERS",
    "SCREENING_PERMISSIVE_ACK_OPTION",
    "SCREENING_PRESET_OPTION",
    "SCREENING_PRESETS",
    "SCREENING_REASON_ACK_INVALID",
    "SCREENING_REASON_ACK_REQUIRED",
    "SCREENING_REASON_PRESET_INVALID",
    "SENSITIVITY_RULES",
    "ScreeningSettings",
    "SensitivityRule",
    "call_policy_scan",
    "contains_record_sensitivity",
    "contains_sensitivity",
    "detect_sensitivity_rules",
    "iter_scan_text",
    "record_sensitivity_rules",
    "redact_record_value",
    "redact_text",
    "resolve_screening_settings",
    "screening_settings_by_source",
    "turn_screening_settings",
    "validate_screening_selection",
]
