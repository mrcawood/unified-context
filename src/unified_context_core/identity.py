"""Versioned, root-independent identity and indexed alias resolution.

The grammar is the normative ``02-spec.md`` §8.1 contract:

```
silo          = [a-z0-9][a-z0-9._-]{0,62}
source-kind   = "kb" / "git" / "workstream" / "session" / extension-token
source-id     = [a-z0-9][a-z0-9._-]{0,62}
extension-kind= "x-" [a-z0-9][a-z0-9._-]{0,60}
encoded       = UTF-8 NFC, then percent-encode every octet except A-Z a-z 0-9 - . _ ~
turn-index    = "0" / positive-decimal-without-leading-zeroes
turn-key      = turn-index / ("id=" encoded(turn-id))

document-uri  = "ucdoc:v1:" silo ":" source-kind ":" source-id ":" encoded(native-id)
session-uri   = "ucsession:v1:" silo ":" encoded(session-id)
turn-uri      = "ucturn:v1:" silo ":" encoded(session-id) ":" turn-key
```

A numeric ``turn-key`` remains the positional contract identity.  A canonical
string turn identifier is carried in the ``id=`` form, where ``=`` is never
part of the percent-encoded turn id payload, so the two forms cannot collide.

Resolution is exact-URI first, then a unique legacy alias.  Both lookups are
constant-time dictionary operations; no filesystem, substring, or installed
plugin scan is permitted.  Existing artifact content is never rewritten.
"""

from __future__ import annotations

from dataclasses import dataclass
import re
import unicodedata
from urllib.parse import quote, unquote

from ._version import IDENTITY_MAP_VERSION
from .errors import AmbiguousAliasError, ErrorCode, IdentityError

SILO_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,62}$")
SOURCE_ID_RE = SILO_RE
EXTENSION_KIND_RE = re.compile(r"^x-[a-z0-9][a-z0-9._-]{0,60}$")
CORE_KINDS = frozenset({"kb", "git", "workstream", "session"})
TOKEN_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_UNRESERVED = frozenset(
    "REDACTED._~"
)
_PERCENT_RE = re.compile(r"^(?:[A-Za-z0-9._~-]|%[0-9A-Fa-f]{2})*$")

MAX_URI_CHARS = 8_192
MAX_NATIVE_ID_CHARS = 2_048
MAX_SESSION_ID_CHARS = 512
MAX_TURN_ID_CHARS = 2_048
MAX_TURN_INDEX = 1_000_000
MAX_ALIAS_CHARS = 8_192

PRESERVED_SILO_IDS = ("wsl-devin", "tunas-devin")
TRUST_DOMAIN_LABELS = frozenset({"dell", "homelab"})


def _reject_controls(value: str, *, field_name: str) -> None:
    for char in value:
        category = unicodedata.category(char)
        if category in {"Cc", "Cs"}:
            raise IdentityError(
                "identity value contains a control character",
                field_name=field_name,
                reason="IDENTITY_CONTROL_CHARACTER",
            )


def _require_nfc(value: str, *, field_name: str) -> str:
    if not isinstance(value, str):
        raise IdentityError(
            "identity value must be a string",
            field_name=field_name,
            reason="IDENTITY_TYPE",
        )
    _reject_controls(value, field_name=field_name)
    if unicodedata.normalize("NFC", value) != value:
        raise IdentityError(
            "identity value is not Unicode NFC",
            field_name=field_name,
            reason="IDENTITY_NOT_NFC",
        )
    return value


def validate_silo(silo: str, *, field_name: str = "silo") -> str:
    _require_nfc(silo, field_name=field_name)
    if not SILO_RE.fullmatch(silo):
        raise IdentityError(
            "silo identifier is invalid",
            field_name=field_name,
            reason="SILO_INVALID",
        )
    return silo


def validate_source_id(source_id: str, *, field_name: str = "source_id") -> str:
    _require_nfc(source_id, field_name=field_name)
    if not SOURCE_ID_RE.fullmatch(source_id):
        raise IdentityError(
            "source identifier is invalid",
            field_name=field_name,
            reason="SOURCE_ID_INVALID",
        )
    return source_id


def validate_source_kind(kind: str, *, field_name: str = "source_kind") -> str:
    _require_nfc(kind, field_name=field_name)
    if kind in CORE_KINDS or EXTENSION_KIND_RE.fullmatch(kind):
        return kind
    raise IdentityError(
        "source kind is invalid",
        field_name=field_name,
        reason="SOURCE_KIND_INVALID",
    )


def validate_token(value: str, *, field_name: str) -> str:
    _require_nfc(value, field_name=field_name)
    if not TOKEN_RE.fullmatch(value):
        raise IdentityError(
            "token is invalid",
            field_name=field_name,
            reason="TOKEN_INVALID",
        )
    return value


def validate_native_id(
    native_id: str,
    *,
    field_name: str = "native_id",
    max_chars: int = MAX_NATIVE_ID_CHARS,
) -> str:
    _require_nfc(native_id, field_name=field_name)
    if not native_id:
        raise IdentityError(
            "native identifier is empty",
            field_name=field_name,
            reason="NATIVE_ID_EMPTY",
        )
    if len(native_id) > max_chars:
        raise IdentityError(
            "native identifier is too long",
            field_name=field_name,
            reason="NATIVE_ID_TOO_LONG",
        )
    return native_id


def encode_native_id(
    native_id: str,
    *,
    field_name: str = "native_id",
    max_chars: int = MAX_NATIVE_ID_CHARS,
) -> str:
    validate_native_id(native_id, field_name=field_name, max_chars=max_chars)
    return quote(native_id, safe="-._~", encoding="utf-8", errors="strict")


def decode_native_id(
    encoded: str,
    *,
    field_name: str = "native_id",
    max_chars: int = MAX_NATIVE_ID_CHARS,
) -> str:
    if not isinstance(encoded, str) or not encoded:
        raise IdentityError(
            "encoded native identifier is empty",
            field_name=field_name,
            reason="NATIVE_ID_EMPTY",
        )
    if not _PERCENT_RE.fullmatch(encoded):
        raise IdentityError(
            "encoded native identifier is not canonical",
            field_name=field_name,
            reason="NATIVE_ID_ENCODING_INVALID",
        )
    decoded = unquote(encoded, encoding="utf-8", errors="strict")
    validate_native_id(decoded, field_name=field_name, max_chars=max_chars)
    if encode_native_id(decoded, field_name=field_name, max_chars=max_chars) != encoded:
        raise IdentityError(
            "encoded native identifier is not canonical",
            field_name=field_name,
            reason="NATIVE_ID_ENCODING_NONCANONICAL",
        )
    return decoded


def _validate_uri_length(uri: str, *, field_name: str) -> str:
    if len(uri) > MAX_URI_CHARS:
        raise IdentityError(
            "URI exceeds the contract limit",
            field_name=field_name,
            reason="URI_TOO_LONG",
        )
    return uri


def document_uri(
    silo: str,
    source_kind: str,
    source_id: str,
    native_id: str,
    *,
    field_name: str = "uri",
) -> str:
    validate_silo(silo, field_name=f"{field_name}.silo")
    validate_source_kind(source_kind, field_name=f"{field_name}.source_kind")
    validate_source_id(source_id, field_name=f"{field_name}.source_id")
    encoded = encode_native_id(native_id, field_name=f"{field_name}.native_id")
    return _validate_uri_length(
        f"ucdoc:v1:{silo}:{source_kind}:{source_id}:{encoded}",
        field_name=field_name,
    )


def session_uri(silo: str, session_id: str, *, field_name: str = "session_uri") -> str:
    validate_silo(silo, field_name=f"{field_name}.silo")
    encoded = encode_native_id(
        session_id,
        field_name=f"{field_name}.session_id",
        max_chars=MAX_SESSION_ID_CHARS,
    )
    return _validate_uri_length(
        f"ucsession:v1:{silo}:{encoded}", field_name=field_name
    )


def turn_uri(
    silo: str,
    session_id: str,
    turn_index: int | None = None,
    *,
    turn_id: str | None = None,
    field_name: str = "turn_uri",
) -> str:
    validate_silo(silo, field_name=f"{field_name}.silo")
    encoded = encode_native_id(
        session_id,
        field_name=f"{field_name}.session_id",
        max_chars=MAX_SESSION_ID_CHARS,
    )
    if turn_id is not None:
        if turn_index is not None:
            raise IdentityError(
                "turn identity must be either an index or a turn id",
                field_name=field_name,
                reason="TURN_IDENTITY_CONFLICT",
            )
        encoded_turn_id = encode_native_id(
            turn_id,
            field_name=f"{field_name}.turn_id",
            max_chars=MAX_TURN_ID_CHARS,
        )
        segment = f"id={encoded_turn_id}"
    else:
        if turn_index is None:
            raise IdentityError(
                "turn identity is required",
                field_name=field_name,
                reason="TURN_IDENTITY_REQUIRED",
            )
        if isinstance(turn_index, bool) or not isinstance(turn_index, int):
            raise IdentityError(
                "turn index must be an integer",
                field_name=f"{field_name}.turn_index",
                reason="TURN_INDEX_INVALID",
            )
        if not 0 <= turn_index <= MAX_TURN_INDEX:
            raise IdentityError(
                "turn index is outside the contract range",
                field_name=f"{field_name}.turn_index",
                reason="TURN_INDEX_RANGE",
            )
        segment = str(turn_index)
    return _validate_uri_length(
        f"ucturn:v1:{silo}:{encoded}:{segment}",
        field_name=field_name,
    )


@dataclass(frozen=True)
class DocumentURI:
    silo: str
    source_kind: str
    source_id: str
    native_id: str

    def __str__(self) -> str:
        return document_uri(
            self.silo, self.source_kind, self.source_id, self.native_id
        )


@dataclass(frozen=True)
class SessionURI:
    silo: str
    session_id: str

    def __str__(self) -> str:
        return session_uri(self.silo, self.session_id)


@dataclass(frozen=True)
class TurnURI:
    silo: str
    session_id: str
    turn_index: int | None = None
    turn_id: str | None = None

    def __post_init__(self) -> None:
        if (self.turn_index is None) == (self.turn_id is None):
            raise IdentityError(
                "turn URI must carry exactly one of turn_index or turn_id",
                field_name="turn_uri",
                reason="TURN_IDENTITY_CONFLICT",
            )

    def __str__(self) -> str:
        if self.turn_id is not None:
            return turn_uri(self.silo, self.session_id, turn_id=self.turn_id)
        return turn_uri(self.silo, self.session_id, self.turn_index)


ParsedURI = DocumentURI | SessionURI | TurnURI


def parse_uri(value: str, *, field_name: str = "uri") -> ParsedURI:
    if not isinstance(value, str) or not value:
        raise IdentityError(
            "URI is empty",
            field_name=field_name,
            reason="URI_EMPTY",
        )
    _require_nfc(value, field_name=field_name)
    _validate_uri_length(value, field_name=field_name)

    if value.startswith("ucdoc:v1:"):
        remainder = value[len("ucdoc:v1:") :]
        parts = remainder.split(":")
        if len(parts) != 4:
            raise IdentityError(
                "document URI has the wrong shape",
                field_name=field_name,
                reason="URI_SHAPE",
            )
        silo, source_kind, source_id, encoded = parts
        validate_silo(silo, field_name=f"{field_name}.silo")
        validate_source_kind(source_kind, field_name=f"{field_name}.source_kind")
        validate_source_id(source_id, field_name=f"{field_name}.source_id")
        native_id = decode_native_id(encoded, field_name=f"{field_name}.native_id")
        return DocumentURI(
            silo=silo, source_kind=source_kind, source_id=source_id, native_id=native_id
        )

    if value.startswith("ucsession:v1:"):
        remainder = value[len("ucsession:v1:") :]
        parts = remainder.split(":")
        if len(parts) != 2:
            raise IdentityError(
                "session URI has the wrong shape",
                field_name=field_name,
                reason="URI_SHAPE",
            )
        silo, encoded = parts
        validate_silo(silo, field_name=f"{field_name}.silo")
        session_id = decode_native_id(
            encoded,
            field_name=f"{field_name}.session_id",
            max_chars=MAX_SESSION_ID_CHARS,
        )
        return SessionURI(silo=silo, session_id=session_id)

    if value.startswith("ucturn:v1:"):
        remainder = value[len("ucturn:v1:") :]
        parts = remainder.split(":")
        if len(parts) != 3:
            raise IdentityError(
                "turn URI has the wrong shape",
                field_name=field_name,
                reason="URI_SHAPE",
            )
        silo, encoded, index_text = parts
        validate_silo(silo, field_name=f"{field_name}.silo")
        session_id = decode_native_id(
            encoded,
            field_name=f"{field_name}.session_id",
            max_chars=MAX_SESSION_ID_CHARS,
        )
        if re.fullmatch(r"0|[1-9][0-9]*", index_text):
            turn_index = int(index_text)
            if turn_index > MAX_TURN_INDEX:
                raise IdentityError(
                    "turn index is outside the contract range",
                    field_name=f"{field_name}.turn_index",
                    reason="TURN_INDEX_RANGE",
                )
            return TurnURI(
                silo=silo, session_id=session_id, turn_index=turn_index
            )
        if index_text.startswith("id="):
            turn_id = decode_native_id(
                index_text[len("id=") :],
                field_name=f"{field_name}.turn_id",
                max_chars=MAX_TURN_ID_CHARS,
            )
            return TurnURI(silo=silo, session_id=session_id, turn_id=turn_id)
        raise IdentityError(
            "turn identity is not canonical",
            field_name=f"{field_name}.turn_index",
            reason="TURN_INDEX_INVALID",
        )

    raise IdentityError(
        "URI scheme or version is not supported",
        field_name=field_name,
        reason="URI_SCHEME_UNSUPPORTED",
    )


def parse_legacy_session_alias(value: str, *, field_name: str = "alias") -> TurnURI:
    """Parse ``session://<silo>/<sid>/<index>`` without rewriting it.

    The legacy form is a compatibility alias only.  The returned canonical
    turn URI is what the alias resolves to; the original bytes are untouched.
    """

    if not isinstance(value, str) or not value.startswith("session://"):
        raise IdentityError(
            "legacy session alias has the wrong scheme",
            field_name=field_name,
            reason="LEGACY_ALIAS_INVALID",
        )
    _require_nfc(value, field_name=field_name)
    remainder = value[len("session://") :]
    parts = remainder.split("/")
    if len(parts) != 3:
        raise IdentityError(
            "legacy session alias has the wrong shape",
            field_name=field_name,
            reason="LEGACY_ALIAS_INVALID",
        )
    silo, session_id, index_text = parts
    validate_silo(silo, field_name=f"{field_name}.silo")
    validate_native_id(
        session_id,
        field_name=f"{field_name}.session_id",
        max_chars=MAX_SESSION_ID_CHARS,
    )
    if not re.fullmatch(r"0|[1-9][0-9]*", index_text):
        raise IdentityError(
            "legacy turn index is not canonical",
            field_name=field_name,
            reason="TURN_INDEX_INVALID",
        )
    turn_index = int(index_text)
    if turn_index > MAX_TURN_INDEX:
        raise IdentityError(
            "turn index is outside the contract range",
            field_name=field_name,
            reason="TURN_INDEX_RANGE",
        )
    return TurnURI(silo=silo, session_id=session_id, turn_index=turn_index)


@dataclass(frozen=True)
class AliasRecord:
    alias: str
    uri: str

    def to_dict(self) -> dict[str, str]:
        return {"alias": self.alias, "uri": self.uri}


class IdentityMap:
    """Versioned exact-URI and legacy-alias index.

    All lookups are dictionary lookups.  The class deliberately exposes no
    filesystem, substring, or entry-point discovery path.
    """

    def __init__(self, version: str = IDENTITY_MAP_VERSION) -> None:
        if not isinstance(version, str) or not version:
            raise IdentityError(
                "identity map version is invalid",
                field_name="version",
                reason="IDENTITY_MAP_VERSION_INVALID",
            )
        if version != IDENTITY_MAP_VERSION:
            raise IdentityError(
                "identity map version is not supported",
                field_name="version",
                reason="IDENTITY_MAP_VERSION_UNSUPPORTED",
            )
        self.version = version
        self._uris: dict[str, ParsedURI] = {}
        self._aliases: dict[str, set[str]] = {}

    # -- registration -----------------------------------------------------
    def register_uri(self, uri: str) -> ParsedURI:
        parsed = parse_uri(uri)
        canonical = str(parsed)
        if canonical != uri:
            raise IdentityError(
                "URI is not in canonical form",
                field_name="uri",
                reason="URI_NONCANONICAL",
            )
        self._uris[uri] = parsed
        return parsed

    def register_alias(self, alias: str, uri: str) -> None:
        if not isinstance(alias, str) or not alias:
            raise IdentityError(
                "legacy alias is empty",
                field_name="alias",
                reason="LEGACY_ALIAS_INVALID",
            )
        _require_nfc(alias, field_name="alias")
        if len(alias) > MAX_ALIAS_CHARS:
            raise IdentityError(
                "legacy alias is too long",
                field_name="alias",
                reason="LEGACY_ALIAS_TOO_LONG",
            )
        parsed = self._uris.get(uri)
        if parsed is None:
            parsed = self.register_uri(uri)
        self._aliases.setdefault(alias, set()).add(str(parsed))

    def register_legacy_session_alias(
        self,
        silo: str,
        session_id: str,
        turn_index: int,
        *,
        alias: str | None = None,
    ) -> str:
        canonical = turn_uri(silo, session_id, turn_index)
        legacy = alias if alias is not None else f"session://{silo}/{session_id}/{turn_index}"
        self.register_alias(legacy, canonical)
        return canonical

    # -- lookup -----------------------------------------------------------
    def resolve(self, value: str) -> ParsedURI:
        if not isinstance(value, str) or not value:
            raise IdentityError(
                "lookup value is empty",
                field_name="value",
                reason="IDENTITY_EMPTY",
            )
        exact = self._uris.get(value)
        if exact is not None:
            return exact

        matches = self._aliases.get(value)
        if matches:
            if len(matches) == 1:
                return self._uris[next(iter(matches))]
            raise AmbiguousAliasError(value, tuple(sorted(matches)))

        # A legacy session alias may be canonicalized and resolved through
        # the same indexed URI table, but only after exact URI/alias misses.
        if value.startswith("session://"):
            try:
                legacy = parse_legacy_session_alias(value)
            except IdentityError:
                legacy = None
            if legacy is not None:
                canonical = str(legacy)
                parsed = self._uris.get(canonical)
                if parsed is not None:
                    return parsed

        raise IdentityError(
            "identity was not found",
            field_name="value",
            reason="IDENTITY_NOT_FOUND",
            code=ErrorCode.NOT_FOUND,
        )

    def resolve_uri(self, value: str) -> str:
        return str(self.resolve(value))

    def aliases_for(self, uri: str) -> tuple[str, ...]:
        if uri not in self._uris:
            raise IdentityError(
                "URI is not registered",
                field_name="uri",
                reason="IDENTITY_NOT_FOUND",
            )
        return tuple(sorted(alias for alias, targets in self._aliases.items() if uri in targets))

    def to_dict(self) -> dict[str, object]:
        return {
            "version": self.version,
            "uris": sorted(self._uris),
            "aliases": [
                AliasRecord(alias=alias, uri=uri).to_dict()
                for alias in sorted(self._aliases)
                for uri in sorted(self._aliases[alias])
            ],
        }

    @classmethod
    def from_dict(cls, value: dict[str, object]) -> "IdentityMap":
        if not isinstance(value, dict):
            raise IdentityError("identity map must be an object", field_name="identity_map")
        unknown = set(value) - {"version", "uris", "aliases"}
        if unknown:
            raise IdentityError(
                "identity map has unknown fields",
                field_name="identity_map",
                reason="IDENTITY_MAP_UNKNOWN_FIELD",
            )
        version = value.get("version")
        if not isinstance(version, str):
            raise IdentityError(
                "identity map version is invalid",
                field_name="version",
                reason="IDENTITY_MAP_VERSION_INVALID",
            )
        result = cls(version)
        uris = value.get("uris", [])
        if not isinstance(uris, list):
            raise IdentityError("identity map uris must be a list", field_name="uris")
        for uri in uris:
            if not isinstance(uri, str):
                raise IdentityError("identity map URI must be a string", field_name="uris")
            result.register_uri(uri)
        aliases = value.get("aliases", [])
        if not isinstance(aliases, list):
            raise IdentityError(
                "identity map aliases must be a list", field_name="aliases"
            )
        for entry in aliases:
            if not isinstance(entry, dict) or set(entry) != {"alias", "uri"}:
                raise IdentityError(
                    "identity map alias entry is invalid", field_name="aliases"
                )
            alias = entry["alias"]
            uri = entry["uri"]
            if not isinstance(alias, str) or not isinstance(uri, str):
                raise IdentityError(
                    "identity map alias entry is invalid", field_name="aliases"
                )
            result.register_alias(alias, uri)
        return result


__all__ = [
    "AliasRecord",
    "AmbiguousAliasError",
    "CORE_KINDS",
    "DocumentURI",
    "IDENTITY_MAP_VERSION",
    "IdentityError",
    "IdentityMap",
    "MAX_ALIAS_CHARS",
    "MAX_NATIVE_ID_CHARS",
    "MAX_SESSION_ID_CHARS",
    "MAX_TURN_ID_CHARS",
    "MAX_TURN_INDEX",
    "MAX_URI_CHARS",
    "PRESERVED_SILO_IDS",
    "ParsedURI",
    "SessionURI",
    "SILO_RE",
    "TOKEN_RE",
    "TRUST_DOMAIN_LABELS",
    "TurnURI",
    "decode_native_id",
    "document_uri",
    "encode_native_id",
    "parse_legacy_session_alias",
    "parse_uri",
    "session_uri",
    "turn_uri",
    "validate_native_id",
    "validate_silo",
    "validate_source_id",
    "validate_source_kind",
    "validate_token",
]
