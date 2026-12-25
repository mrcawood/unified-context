"""Session identity, visibility, and collector precedence models.

WP-06 owns this module.  It implements the composite ``(silo, session_id)``
identity, scope-filtered legacy lookup, and per-session collector selection
required by §11.2/§11.4.  Normalized turns and snapshot v2 are retrieval
projections only; nothing here is a canonical conversation archive.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import unicodedata
from typing import Iterable, Mapping, Sequence

from ..identity import (
    MAX_SESSION_ID_CHARS,
    SessionURI,
    TurnURI,
    parse_uri,
    session_uri,
    turn_uri,
    validate_native_id,
    validate_silo,
)
from ..models import SessionConflict, SessionSourceState, Turn

SESSION_PROJECTION_NOTICE = "PROJECTION_NOT_CANONICAL_ARCHIVE"
AMBIGUOUS_SESSION_SOURCE = "AMBIGUOUS_SESSION_SOURCE"
INCOMPLETE_SESSION_SOURCE = "INCOMPLETE_SESSION_SOURCE"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _nfc(value: str) -> str:
    """Return NFC text, rejecting lone surrogates/control-surrogate code points."""

    if not isinstance(value, str):
        raise ValueError("canonical JSON values must be strings")
    normalized = unicodedata.normalize("NFC", value)
    # Strict UTF-8 encoding rejects lone surrogates instead of escaping or
    # replacing them.  Control characters are legal JSON when escaped, so
    # only the surrogate category is rejected here.
    normalized.encode("utf-8", errors="strict")
    return normalized


def canonicalize_json(value: object) -> object:
    """Recursively NFC-normalize strings in a JSON value."""

    if isinstance(value, str):
        return _nfc(value)
    if isinstance(value, Mapping):
        return {_nfc(str(key)): canonicalize_json(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [canonicalize_json(item) for item in value]
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise ValueError("canonical JSON rejects non-finite numbers")
        return value
    raise ValueError("value is not canonical JSON")


def canonical_json(value: object) -> str:
    """Canonical snapshot JSON: UTF-8 NFC, sorted keys, compact separators."""

    return json.dumps(
        canonicalize_json(value),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def canonical_json_bytes(value: object) -> bytes:
    return canonical_json(value).encode("utf-8", errors="strict")


@dataclass(frozen=True)
class SessionKey:
    """The only valid session identity: never a bare ``session_id``."""

    silo: str
    session_id: str

    def __post_init__(self) -> None:
        validate_silo(self.silo, field_name="session.silo")
        validate_native_id(
            self.session_id,
            field_name="session.session_id",
            max_chars=MAX_SESSION_ID_CHARS,
        )

    @property
    def uri(self) -> str:
        return session_uri(self.silo, self.session_id)

    def to_dict(self) -> dict[str, str]:
        return {"silo": self.silo, "session_id": self.session_id, "uri": self.uri}


@dataclass(frozen=True)
class TurnKey:
    """Composite turn identity including its turn index."""

    silo: str
    session_id: str
    turn_index: int

    def __post_init__(self) -> None:
        validate_silo(self.silo, field_name="turn.silo")
        validate_native_id(
            self.session_id,
            field_name="turn.session_id",
            max_chars=MAX_SESSION_ID_CHARS,
        )
        if (
            isinstance(self.turn_index, bool)
            or not isinstance(self.turn_index, int)
            or self.turn_index < 0
        ):
            raise ValueError("turn.turn_index must be a non-negative integer")

    @property
    def session_uri(self) -> str:
        return session_uri(self.silo, self.session_id)

    @property
    def uri(self) -> str:
        return turn_uri(self.silo, self.session_id, self.turn_index)

    def to_dict(self) -> dict[str, object]:
        return {
            "silo": self.silo,
            "session_id": self.session_id,
            "turn_index": self.turn_index,
            "session_uri": self.session_uri,
            "uri": self.uri,
        }


@dataclass(frozen=True)
class SessionVisibilityScope:
    """Caller scope for session visibility and legacy ambiguity handling.

    Scope filtering always happens before ambiguity handling.  An explicit
    ``legacy_default_silo`` is the only unqualified legacy target; foreign
    matches never fall back into visibility.
    """

    authorized_silos: tuple[str, ...] = ()
    legacy_default_silo: str | None = None
    allow_unqualified_legacy_lookup: bool = False

    def __post_init__(self) -> None:
        silos = tuple(self.authorized_silos)
        for silo in silos:
            validate_silo(silo, field_name="scope.authorized_silos")
        if self.legacy_default_silo is not None:
            validate_silo(
                self.legacy_default_silo,
                field_name="scope.legacy_default_silo",
            )
        object.__setattr__(self, "authorized_silos", silos)

    def visible(self, present_silos: Iterable[str]) -> tuple[str, ...]:
        present = set(present_silos)
        if self.authorized_silos:
            return tuple(sorted(present.intersection(self.authorized_silos)))
        return tuple(sorted(present))

    def select_legacy(self, present_silos: Iterable[str]) -> tuple[str, ...]:
        """Apply the legacy-default restriction after scope filtering."""

        visible = self.visible(present_silos)
        if self.legacy_default_silo is None:
            return visible
        if self.legacy_default_silo in visible:
            return (self.legacy_default_silo,)
        return ()


@dataclass(frozen=True)
class SessionLookup:
    """Result of scope-filtered session lookup.

    ``status`` is ``FOUND``, ``NOT_FOUND`` or ``AMBIGUOUS``.  ``silos`` only
    ever contains caller-visible silos; unauthorized foreign existence is
    indistinguishable from a miss.
    """

    status: str
    silo: str | None = None
    silos: tuple[str, ...] = ()
    reason: str | None = None

    @property
    def found(self) -> bool:
        return self.status == "FOUND"

    def to_dict(self) -> dict[str, object]:
        return {
            "status": self.status,
            "silo": self.silo,
            "silos": list(self.silos),
            "reason": self.reason,
        }


def resolve_session_lookup(
    present_silos: Iterable[str],
    scope: SessionVisibilityScope,
    *,
    qualified_silo: str | None = None,
) -> SessionLookup:
    """Resolve a session reference without disclosing foreign silos.

    ``present_silos`` is the set of silos that actually contain the requested
    native ID.  A qualified lookup is checked against caller scope first; an
    unqualified lookup is permitted only when the scope enables it.
    """

    present = tuple(present_silos)
    if qualified_silo is not None:
        validate_silo(qualified_silo, field_name="session.silo")
        visible = scope.visible(present)
        if qualified_silo in visible:
            return SessionLookup("FOUND", silo=qualified_silo, silos=(qualified_silo,))
        return SessionLookup("NOT_FOUND", reason="NOT_FOUND")
    if not scope.allow_unqualified_legacy_lookup:
        return SessionLookup("NOT_FOUND", reason="UNQUALIFIED_LOOKUP_DISABLED")
    selected = scope.select_legacy(present)
    if not selected:
        return SessionLookup("NOT_FOUND", reason="NOT_FOUND")
    if len(selected) > 1:
        return SessionLookup(
            "AMBIGUOUS",
            silos=tuple(sorted(selected)),
            reason="AMBIGUOUS_SESSION",
        )
    return SessionLookup("FOUND", silo=selected[0], silos=selected)


@dataclass(frozen=True)
class CollectorBatch:
    """One collector's complete-or-partial view of one session."""

    silo: str
    session_id: str
    source_instance: str
    producer_id: str
    complete: bool
    turns: tuple[Turn, ...] = ()
    source_revision: str | None = None
    observed_at: str = field(default_factory=_now)

    def __post_init__(self) -> None:
        validate_silo(self.silo, field_name="collector.silo")
        validate_native_id(
            self.session_id,
            field_name="collector.session_id",
            max_chars=MAX_SESSION_ID_CHARS,
        )
        if not self.source_instance:
            raise ValueError("collector.source_instance is required")
        if not self.producer_id:
            raise ValueError("collector.producer_id is required")
        if not isinstance(self.complete, bool):
            raise ValueError("collector.complete must be boolean")
        turns = tuple(self.turns)
        seen: set[int] = set()
        for turn in turns:
            if not isinstance(turn, Turn):
                raise ValueError("collector.turns must contain Turn values")
            if turn.silo != self.silo or turn.session_id != self.session_id:
                raise ValueError("collector turn identity does not match batch")
            if turn.turn_index in seen:
                raise ValueError("collector contains duplicate turn indexes")
            seen.add(turn.turn_index)
        object.__setattr__(self, "turns", turns)

    @property
    def key(self) -> SessionKey:
        return SessionKey(self.silo, self.session_id)

    @property
    def content_sha256(self) -> str:
        return canonical_turn_sequence_hash(
            self.turns, silo=self.silo, session_id=self.session_id
        )

    def to_state(self) -> SessionSourceState:
        return SessionSourceState(
            silo=self.silo,
            session_id=self.session_id,
            source_instance=self.source_instance,
            producer_id=self.producer_id,
            complete=self.complete,
            turn_count=len(self.turns),
            content_sha256=self.content_sha256,
            source_revision=self.source_revision,
            observed_at=self.observed_at,
        )


@dataclass(frozen=True)
class CollectorSelection:
    """Deterministic result of per-session collector precedence."""

    silo: str
    session_id: str
    status: str
    turns: tuple[Turn, ...] = ()
    canonical_source: str | None = None
    canonical_producer: str | None = None
    aliases: tuple[tuple[str, str], ...] = ()
    states: tuple[SessionSourceState, ...] = ()
    conflict: SessionConflict | None = None
    warning: str | None = None

    @property
    def excluded(self) -> bool:
        return self.status in {
            AMBIGUOUS_SESSION_SOURCE,
            INCOMPLETE_SESSION_SOURCE,
        }

    def to_dict(self) -> dict[str, object]:
        return {
            "silo": self.silo,
            "session_id": self.session_id,
            "status": self.status,
            "turn_count": len(self.turns),
            "canonical_source": self.canonical_source,
            "canonical_producer": self.canonical_producer,
            "aliases": [
                {"source_instance": source, "producer_id": producer}
                for source, producer in self.aliases
            ],
            "states": [state.to_dict() for state in self.states],
            "conflict": self.conflict.to_dict() if self.conflict else None,
            "warning": self.warning,
            "excluded": self.excluded,
        }


def canonical_turn_sequence_hash(
    turns: Sequence[Turn],
    *,
    silo: str | None = None,
    session_id: str | None = None,
) -> str:
    """Hash the turn-index-ordered normalized Turn sequence.

    The hash covers every normalized Turn field (including session/turn URIs)
    and an explicit turn count, so a 10-turn collector cannot collide with a
    12-turn collector.  Empty sequences still bind the supplied session
    identity.
    """

    ordered = tuple(sorted(turns, key=lambda turn: turn.turn_index))
    indexes = [turn.turn_index for turn in ordered]
    if len(indexes) != len(set(indexes)):
        raise ValueError("turn sequence contains duplicate turn indexes")
    if ordered:
        session_uri_value = ordered[0].session_uri
    elif silo is not None and session_id is not None:
        session_uri_value = session_uri(silo, session_id)
    else:
        session_uri_value = None
    payload = {
        "session_uri": session_uri_value,
        "turn_count": len(ordered),
        "turns": [turn.to_dict() for turn in ordered],
    }
    return hashlib.sha256(canonical_json_bytes(payload)).hexdigest()


def _precedence_key(
    batch: CollectorBatch, canonical_order: Sequence[str]
) -> tuple[int, str, str]:
    try:
        rank = tuple(canonical_order).index(batch.source_instance)
    except ValueError:
        rank = len(tuple(canonical_order))
    return (rank, batch.source_instance, batch.producer_id)


def select_collectors(
    batches: Sequence[CollectorBatch],
    *,
    canonical_producer_order: Sequence[str] = (),
    observed_at: str | None = None,
) -> CollectorSelection:
    """Select one canonical collector, aliases, or a durable conflict."""

    if not batches:
        raise ValueError("at least one collector batch is required")
    first = batches[0]
    for batch in batches:
        if (batch.silo, batch.session_id) != (first.silo, first.session_id):
            raise ValueError("collector batches must describe one session")
    detected_at = observed_at or _now()
    states = tuple(
        batch.to_state()
        for batch in sorted(
            batches,
            key=lambda item: (item.source_instance, item.producer_id),
        )
    )
    complete = [batch for batch in batches if batch.complete]
    if not complete:
        return CollectorSelection(
            silo=first.silo,
            session_id=first.session_id,
            status=INCOMPLETE_SESSION_SOURCE,
            states=states,
            warning=INCOMPLETE_SESSION_SOURCE,
        )
    hashes = {batch.content_sha256 for batch in complete}
    if len(hashes) > 1:
        conflict = SessionConflict(
            silo=first.silo,
            session_id=first.session_id,
            source_instances=tuple(
                sorted({batch.source_instance for batch in complete})
            ),
            producer_ids=tuple(
                sorted({batch.producer_id for batch in complete})
            ),
            content_sha256_values=tuple(sorted(hashes)),
            reason=AMBIGUOUS_SESSION_SOURCE,
            detected_at=detected_at,
        )
        return CollectorSelection(
            silo=first.silo,
            session_id=first.session_id,
            status=AMBIGUOUS_SESSION_SOURCE,
            states=states,
            conflict=conflict,
        )
    selected = sorted(complete, key=lambda item: _precedence_key(
        item, canonical_producer_order
    ))[0]
    selected_hash = selected.content_sha256
    aliases = tuple(
        sorted(
            (batch.source_instance, batch.producer_id)
            for batch in batches
            if batch is not selected and batch.content_sha256 == selected_hash
        )
    )
    return CollectorSelection(
        silo=first.silo,
        session_id=first.session_id,
        status="CANONICAL",
        turns=tuple(sorted(selected.turns, key=lambda turn: turn.turn_index)),
        canonical_source=selected.source_instance,
        canonical_producer=selected.producer_id,
        aliases=aliases,
        states=states,
    )


def _blocked_by_tombstones(tombstones: object, silo: str, session_id: str) -> bool:
    if tombstones is None:
        return False
    contains = getattr(tombstones, "contains", None)
    if callable(contains):
        return bool(contains(silo, session_id))
    keys = getattr(tombstones, "keys", None)
    if callable(keys):
        return (silo, session_id) in set(keys())
    if isinstance(tombstones, Mapping):
        return (silo, session_id) in set(tombstones)
    try:
        return (silo, session_id) in set(tombstones)  # type: ignore[arg-type]
    except TypeError:
        return False


def filter_session_turns(
    turns: Iterable[Turn], tombstones: object
) -> tuple[Turn, ...]:
    """Read/query-time tombstone filter for normalized turns."""

    return tuple(
        turn
        for turn in turns
        if not _blocked_by_tombstones(tombstones, turn.silo, turn.session_id)
    )


def filter_session_states(
    states: Iterable[SessionSourceState], tombstones: object
) -> tuple[SessionSourceState, ...]:
    return tuple(
        state
        for state in states
        if not _blocked_by_tombstones(tombstones, state.silo, state.session_id)
    )


def filter_session_conflicts(
    conflicts: Iterable[SessionConflict], tombstones: object
) -> tuple[SessionConflict, ...]:
    return tuple(
        conflict
        for conflict in conflicts
        if not _blocked_by_tombstones(
            tombstones, conflict.silo, conflict.session_id
        )
    )


__all__ = [
    "AMBIGUOUS_SESSION_SOURCE",
    "INCOMPLETE_SESSION_SOURCE",
    "SESSION_PROJECTION_NOTICE",
    "CollectorBatch",
    "CollectorSelection",
    "SessionKey",
    "SessionLookup",
    "SessionVisibilityScope",
    "TurnKey",
    "canonical_json",
    "canonical_json_bytes",
    "canonical_turn_sequence_hash",
    "canonicalize_json",
    "filter_session_conflicts",
    "filter_session_states",
    "filter_session_turns",
    "resolve_session_lookup",
    "select_collectors",
]