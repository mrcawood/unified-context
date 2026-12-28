"""SQLite WAL telemetry store, epochs, soak query, rollups, and retention.

The store is portable and local.  Every write uses an explicit transaction;
read paths open short-lived connections with a bounded busy timeout.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
from typing import Any, Iterable, Mapping, Sequence
import uuid

from ..evaluation.metrics import latency_percentile
from .eligibility import evaluate_soak_eligibility, exclusion_category
from .errors import (
    TelemetryEpochError,
    TelemetryValidationError,
    TelemetryWriteError,
)
from .schema import (
    GATE_STATUSES,
    GOLDEN_STATUSES,
    MODES,
    SCALE_LABELS,
    TELEMETRY_SCHEMA_VERSION,
    make_event,
    validate_eval_queries,
    validate_event,
)

TELEMETRY_DB_SCHEMA_VERSION = "1.0.0"
DEFAULT_BUSY_TIMEOUT_MS = 500
_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}$")
_GOLDEN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,79}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_SCHEMA_SQL = (
    """
    CREATE TABLE IF NOT EXISTS telemetry_meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS telemetry_event (
        event_id TEXT PRIMARY KEY,
        schema_version TEXT NOT NULL,
        event_type TEXT NOT NULL,
        ts TEXT NOT NULL,
        day TEXT NOT NULL,
        epoch_id TEXT,
        build_id TEXT,
        policy_fingerprint TEXT,
        config_fingerprint TEXT,
        key_id TEXT,
        status TEXT NOT NULL,
        error_code TEXT,
        payload TEXT NOT NULL,
        size_bytes INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS telemetry_eval_query (
        run_id TEXT NOT NULL,
        query_id TEXT NOT NULL,
        ts TEXT NOT NULL,
        day TEXT NOT NULL,
        status TEXT NOT NULL,
        route_reason_code TEXT,
        warning_codes TEXT NOT NULL,
        matched_expected INTEGER,
        first_relevant_rank INTEGER,
        recall_at_10 REAL,
        ndcg_at_10 REAL,
        latency_ms REAL,
        PRIMARY KEY (run_id, query_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS telemetry_epoch (
        epoch_id TEXT PRIMARY KEY,
        label TEXT NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('open', 'closed')),
        started_at TEXT NOT NULL,
        ended_at TEXT,
        steady_state_build_id TEXT NOT NULL,
        config_fingerprint TEXT,
        policy_fingerprint TEXT,
        golden_id TEXT NOT NULL,
        required_golden_status TEXT NOT NULL CHECK (required_golden_status IN ('PROVISIONAL', 'FROZEN')),
        required_mode TEXT NOT NULL,
        required_route_policy TEXT NOT NULL,
        target_chunks INTEGER NOT NULL,
        required_comparable_count INTEGER NOT NULL,
        require_production_scale INTEGER NOT NULL,
        require_production_claim INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS telemetry_soak_day (
        epoch_id TEXT NOT NULL,
        day TEXT NOT NULL,
        build_id TEXT NOT NULL,
        golden_id TEXT NOT NULL,
        mode TEXT NOT NULL,
        route_policy TEXT NOT NULL,
        scale_label TEXT NOT NULL,
        gate_status TEXT NOT NULL,
        comparable_declared_count INTEGER NOT NULL,
        comparable_executed INTEGER NOT NULL,
        queries_executed INTEGER NOT NULL,
        eligible INTEGER NOT NULL,
        runs INTEGER NOT NULL,
        first_run TEXT,
        last_run TEXT,
        derived_at TEXT NOT NULL,
        PRIMARY KEY (
            epoch_id, day, build_id, golden_id, mode, route_policy,
            scale_label, gate_status, comparable_declared_count,
            comparable_executed, queries_executed, eligible
        )
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS telemetry_daily_rollup (
        day TEXT NOT NULL,
        event_family TEXT NOT NULL,
        build_id TEXT NOT NULL,
        event_count INTEGER NOT NULL,
        ok_count INTEGER NOT NULL,
        error_count INTEGER NOT NULL,
        degraded_count INTEGER NOT NULL,
        pass_count INTEGER NOT NULL,
        fail_count INTEGER NOT NULL,
        cache_hit_count INTEGER NOT NULL,
        cache_miss_count INTEGER NOT NULL,
        cache_partial_count INTEGER NOT NULL,
        cache_applicable_count INTEGER NOT NULL,
        cache_hit_ratio REAL,
        latency_p50_ms REAL,
        latency_p95_ms REAL,
        latency_count INTEGER NOT NULL,
        result_count_sum INTEGER NOT NULL,
        result_count_min INTEGER,
        result_count_max INTEGER,
        route_counts TEXT NOT NULL,
        golden_recall_at_10 REAL,
        golden_ndcg_at_10 REAL,
        golden_precision_at_10 REAL,
        golden_latency_p95_ms REAL,
        golden_leak_count INTEGER,
        golden_negative_fpr REAL,
        dropped_count INTEGER NOT NULL,
        write_failure_count INTEGER NOT NULL,
        derived_at TEXT NOT NULL,
        PRIMARY KEY (day, event_family, build_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_telemetry_event_ts ON telemetry_event (ts)",
    "CREATE INDEX IF NOT EXISTS idx_telemetry_event_type_ts ON telemetry_event (event_type, ts)",
    "CREATE INDEX IF NOT EXISTS idx_telemetry_event_epoch_type_ts ON telemetry_event (epoch_id, event_type, ts)",
    "CREATE INDEX IF NOT EXISTS idx_telemetry_event_build_ts ON telemetry_event (build_id, ts)",
    "CREATE INDEX IF NOT EXISTS idx_telemetry_event_epoch_day ON telemetry_event (epoch_id, day)",
    "CREATE INDEX IF NOT EXISTS idx_telemetry_eval_query_ts ON telemetry_eval_query (ts)",
    "CREATE INDEX IF NOT EXISTS idx_telemetry_soak_day_epoch_day ON telemetry_soak_day (epoch_id, day)",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_telemetry_epoch_single_open ON telemetry_epoch (state) WHERE state = 'open'",
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _day_from_ts(ts: str) -> str:
    return ts[:10]


def _canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _validate_day(value: object) -> str:
    if not isinstance(value, str) or _DAY_RE.fullmatch(value) is None:
        raise TelemetryValidationError("day must be YYYY-MM-DD", field_name="day")
    try:
        date.fromisoformat(value)
    except ValueError as exc:
        raise TelemetryValidationError("day is not a calendar date", field_name="day") from exc
    return value


def _token(value: object, field_name: str, *, max_chars: int = 96) -> str:
    if not isinstance(value, str) or not value or len(value) > max_chars:
        raise TelemetryEpochError(f"{field_name} is invalid", code="TELEMETRY_EPOCH_INVALID")
    if _TOKEN_RE.fullmatch(value) is None:
        raise TelemetryEpochError(f"{field_name} is not a bounded token", code="TELEMETRY_EPOCH_INVALID")
    return value


def _optional_hex64(value: object, field_name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or _HEX64_RE.fullmatch(value) is None:
        raise TelemetryEpochError(f"{field_name} must be 64 lowercase hex characters", code="TELEMETRY_EPOCH_INVALID")
    return value


class TelemetryStore:
    """Local SQLite telemetry event store."""

    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS,
        initialize: bool = True,
    ) -> None:
        self.path = Path(path)
        self.busy_timeout_ms = int(busy_timeout_ms)
        if initialize:
            self.initialize()

    # ------------------------------------------------------------------
    # Connection and schema

    def _connect(self, *, readonly: bool = False) -> sqlite3.Connection:
        if readonly:
            uri = "file:" + self.path.as_posix() + "?mode=ro"
            try:
                connection = sqlite3.connect(
                    uri,
                    uri=True,
                    timeout=self.busy_timeout_ms / 1000.0,
                    isolation_level=None,
                )
            except sqlite3.Error as exc:
                raise TelemetryWriteError(
                    "telemetry store is unavailable",
                    code="TELEMETRY_STORE_UNAVAILABLE",
                ) from exc
        else:
            try:
                connection = sqlite3.connect(
                    str(self.path),
                    timeout=self.busy_timeout_ms / 1000.0,
                    isolation_level=None,
                )
            except sqlite3.Error as exc:
                raise TelemetryWriteError(
                    "telemetry store is unavailable",
                    code="TELEMETRY_STORE_UNAVAILABLE",
                ) from exc
        connection.row_factory = sqlite3.Row
        try:
            connection.execute(f"PRAGMA busy_timeout = {self.busy_timeout_ms}")
            if not readonly:
                connection.execute("PRAGMA synchronous = NORMAL")
        except sqlite3.Error:
            connection.close()
            raise
        return connection

    def initialize(self) -> None:
        parent = self.path.parent
        try:
            if not parent.exists():
                parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        except OSError as exc:
            raise TelemetryWriteError(
                "telemetry store path is unavailable",
                code="TELEMETRY_STORE_UNAVAILABLE",
            ) from exc
        connection: sqlite3.Connection | None = None
        try:
            connection = self._connect()
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("BEGIN IMMEDIATE")
            for statement in _SCHEMA_SQL:
                connection.execute(statement)
            now = _utc_now()
            connection.execute(
                "INSERT OR IGNORE INTO telemetry_meta (key, value, updated_at) VALUES (?, ?, ?)",
                ("schema_version", TELEMETRY_DB_SCHEMA_VERSION, now),
            )
            connection.execute(
                "INSERT OR IGNORE INTO telemetry_meta (key, value, updated_at) VALUES (?, ?, ?)",
                ("created_at", now, now),
            )
            connection.execute("COMMIT")
            if os.name == "posix":
                try:
                    os.chmod(self.path, 0o600)
                except OSError:
                    pass
        except sqlite3.DatabaseError as exc:
            if connection is not None:
                try:
                    connection.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            text = str(exc).lower()
            code = (
                "TELEMETRY_STORE_CORRUPT"
                if "not a database" in text or "corrupt" in text
                else "TELEMETRY_STORE_UNAVAILABLE"
            )
            raise TelemetryWriteError("telemetry store could not be initialized", code=code) from exc
        except sqlite3.Error as exc:
            if connection is not None:
                try:
                    connection.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise TelemetryWriteError(
                "telemetry store could not be initialized",
                code="TELEMETRY_STORE_UNAVAILABLE",
            ) from exc
        finally:
            if connection is not None:
                connection.close()

    def exists(self) -> bool:
        return self.path.is_file()

    def journal_mode(self) -> str | None:
        if not self.path.is_file():
            return None
        connection = self._connect(readonly=True)
        try:
            row = connection.execute("PRAGMA journal_mode").fetchone()
            return str(row[0]).lower() if row is not None else None
        except sqlite3.Error:
            return None
        finally:
            connection.close()

    # ------------------------------------------------------------------
    # Metadata and counters

    def get_meta(self, key: str, default: str | None = None) -> str | None:
        connection = self._connect(readonly=self.path.is_file())
        try:
            row = connection.execute(
                "SELECT value FROM telemetry_meta WHERE key = ?", (key,)
            ).fetchone()
            return str(row["value"]) if row is not None else default
        except sqlite3.Error:
            return default
        finally:
            connection.close()

    def set_meta(self, key: str, value: str) -> None:
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "INSERT INTO telemetry_meta (key, value, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                (key, value, _utc_now()),
            )
            connection.execute("COMMIT")
        except sqlite3.Error as exc:
            try:
                connection.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise TelemetryWriteError(
                "telemetry meta update failed", code="TELEMETRY_WRITE_FAILED"
            ) from exc
        finally:
            connection.close()

    def increment_counter(
        self, name: str, delta: int = 1, *, day: str | None = None
    ) -> bool:
        if delta < 0:
            raise ValueError("counter delta must be non-negative")
        keys = [name]
        if day is not None:
            keys.append(f"{name}:{_validate_day(day)}")
        connection: sqlite3.Connection | None = None
        try:
            connection = self._connect()
            connection.execute("BEGIN IMMEDIATE")
            now = _utc_now()
            for key in keys:
                row = connection.execute(
                    "SELECT value FROM telemetry_meta WHERE key = ?", (key,)
                ).fetchone()
                current = 0
                if row is not None:
                    try:
                        current = int(row["value"])
                    except (TypeError, ValueError):
                        current = 0
                connection.execute(
                    "INSERT INTO telemetry_meta (key, value, updated_at) VALUES (?, ?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                    (key, str(current + delta), now),
                )
            connection.execute("COMMIT")
            return True
        except Exception:  # noqa: BLE001 - best effort counter persistence
            if connection is not None:
                try:
                    connection.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            return False
        finally:
            if connection is not None:
                connection.close()

    def counters(self) -> dict[str, Any]:
        return {
            "dropped_total": self._meta_int("dropped_total"),
            "write_failures_total": self._meta_int("write_failures_total"),
            "detail_truncated": self.get_meta("detail_truncated", "0") == "1",
            "last_prune_at": self.get_meta("last_prune_at"),
            "schema_version": self.get_meta("schema_version"),
            "created_at": self.get_meta("created_at"),
        }

    def _meta_int(self, key: str) -> int:
        raw = self.get_meta(key, "0")
        try:
            return int(raw or "0")
        except (TypeError, ValueError):
            return 0

    def storage_usage(self) -> dict[str, int]:
        """Return content-free storage counters for quota and retention export."""

        empty = {
            "detail_bytes": 0,
            "detail_rows": 0,
            "rollup_rows": 0,
            "soak_day_rows": 0,
        }
        if not self.path.is_file():
            return empty
        connection = self._connect(readonly=True)
        try:
            detail_row = connection.execute(
                "SELECT COALESCE(SUM(size_bytes), 0) AS bytes_total, COUNT(*) AS rows_total "
                "FROM telemetry_event WHERE event_type = 'retrieval'"
            ).fetchone()
            rollup_row = connection.execute(
                "SELECT COUNT(*) AS rows_total FROM telemetry_daily_rollup"
            ).fetchone()
            soak_row = connection.execute(
                "SELECT COUNT(*) AS rows_total FROM telemetry_soak_day"
            ).fetchone()
        except sqlite3.Error as exc:
            raise TelemetryWriteError(
                "telemetry storage usage read failed",
                code="TELEMETRY_STORE_UNAVAILABLE",
            ) from exc
        finally:
            connection.close()
        return {
            "detail_bytes": int(detail_row["bytes_total"]) if detail_row else 0,
            "detail_rows": int(detail_row["rows_total"]) if detail_row else 0,
            "rollup_rows": int(rollup_row["rows_total"]) if rollup_row else 0,
            "soak_day_rows": int(soak_row["rows_total"]) if soak_row else 0,
        }

    # ------------------------------------------------------------------
    # Event writes and reads

    def _event_row(self, event: Mapping[str, Any]) -> tuple[Any, ...]:
        normalized = validate_event(event)
        payload = _canonical_json(normalized)
        return (
            normalized["event_id"],
            normalized["schema_version"],
            normalized["event_type"],
            normalized["ts"],
            _day_from_ts(normalized["ts"]),
            normalized.get("epoch_id"),
            normalized.get("build_id"),
            normalized.get("policy_fingerprint"),
            normalized.get("config_fingerprint"),
            normalized.get("key_id"),
            normalized["status"],
            normalized.get("error_code"),
            payload,
            len(payload.encode("utf-8")),
        )

    def write_events(self, events: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
        if isinstance(events, (str, bytes)) or not isinstance(events, Sequence):
            raise TelemetryValidationError("events must be an array", field_name="events")
        normalized_events = [validate_event(event) for event in events]
        if not normalized_events:
            return []
        rows = [self._event_row(event) for event in normalized_events]
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.executemany(
                "INSERT INTO telemetry_event ("
                "event_id, schema_version, event_type, ts, day, epoch_id, build_id, "
                "policy_fingerprint, config_fingerprint, key_id, status, error_code, "
                "payload, size_bytes"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
            connection.execute("COMMIT")
        except sqlite3.IntegrityError as exc:
            try:
                connection.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise TelemetryWriteError(
                "telemetry event already exists", code="TELEMETRY_WRITE_FAILED"
            ) from exc
        except sqlite3.Error as exc:
            try:
                connection.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise TelemetryWriteError(
                "telemetry event write failed", code="TELEMETRY_WRITE_FAILED"
            ) from exc
        finally:
            connection.close()
        return normalized_events

    def write_event(self, event: Mapping[str, Any]) -> dict[str, Any]:
        return self.write_events([event])[0]

    def write_evaluation(
        self,
        event: Mapping[str, Any],
        queries: Sequence[Mapping[str, Any]] = (),
    ) -> str:
        """Synchronously write one evaluation event and its query rows.

        Failure rolls back the transaction and raises so callers can fail
        closed.  Success is verified by reading the event id back.
        """

        normalized = validate_event(event)
        if normalized["event_type"] != "evaluation":
            raise TelemetryValidationError(
                "evaluation write requires an evaluation event",
                field_name="event_type",
            )
        normalized_queries = validate_eval_queries(list(queries))
        run_id = normalized["run_id"]
        ts = normalized["ts"]
        day = _day_from_ts(ts)
        event_row = self._event_row(normalized)
        query_rows = [
            (
                run_id,
                row["query_id"],
                ts,
                day,
                row["status"],
                row["route_reason_code"],
                json.dumps(row["warning_codes"], sort_keys=True, separators=(",", ":")),
                row["matched_expected"],
                row["first_relevant_rank"],
                row["recall_at_10"],
                row["ndcg_at_10"],
                row["latency_ms"],
            )
            for row in normalized_queries
        ]
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "INSERT INTO telemetry_event ("
                "event_id, schema_version, event_type, ts, day, epoch_id, build_id, "
                "policy_fingerprint, config_fingerprint, key_id, status, error_code, "
                "payload, size_bytes"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                event_row,
            )
            if query_rows:
                connection.executemany(
                    "INSERT INTO telemetry_eval_query ("
                    "run_id, query_id, ts, day, status, route_reason_code, warning_codes, "
                    "matched_expected, first_relevant_rank, recall_at_10, ndcg_at_10, latency_ms"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    query_rows,
                )
            row = connection.execute(
                "SELECT event_id FROM telemetry_event WHERE event_id = ?",
                (normalized["event_id"],),
            ).fetchone()
            if row is None:
                raise sqlite3.IntegrityError("event id was not persisted")
            connection.execute("COMMIT")
        except sqlite3.Error as exc:
            try:
                connection.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise TelemetryWriteError(
                "evaluation telemetry write failed", code="TELEMETRY_WRITE_FAILED"
            ) from exc
        finally:
            connection.close()
        return str(normalized["event_id"])

    def _row_event(self, row: sqlite3.Row) -> dict[str, Any]:
        return json.loads(str(row["payload"]))

    def fetch_events(
        self,
        *,
        event_type: str | None = None,
        epoch_id: str | None = None,
        day: str | None = None,
        since: str | None = None,
        until: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if event_type is not None:
            clauses.append("event_type = ?")
            params.append(event_type)
        if epoch_id is not None:
            clauses.append("epoch_id = ?")
            params.append(epoch_id)
        if day is not None:
            clauses.append("day = ?")
            params.append(_validate_day(day))
        if since is not None:
            clauses.append("ts >= ?")
            params.append(since)
        if until is not None:
            clauses.append("ts < ?")
            params.append(until)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        connection = self._connect(readonly=True)
        try:
            rows = connection.execute(
                "SELECT payload FROM telemetry_event" + where + " ORDER BY ts, rowid",
                tuple(params),
            ).fetchall()
            return [self._row_event(row) for row in rows]
        except sqlite3.Error as exc:
            raise TelemetryWriteError(
                "telemetry event read failed", code="TELEMETRY_STORE_UNAVAILABLE"
            ) from exc
        finally:
            connection.close()

    def fetch_eval_queries(self, run_id: str) -> list[dict[str, Any]]:
        connection = self._connect(readonly=True)
        try:
            rows = connection.execute(
                "SELECT query_id, status, route_reason_code, warning_codes, "
                "matched_expected, first_relevant_rank, recall_at_10, ndcg_at_10, latency_ms "
                "FROM telemetry_eval_query WHERE run_id = ? ORDER BY query_id",
                (run_id,),
            ).fetchall()
        except sqlite3.Error as exc:
            raise TelemetryWriteError(
                "telemetry evaluation query read failed",
                code="TELEMETRY_STORE_UNAVAILABLE",
            ) from exc
        finally:
            connection.close()
        result = []
        for row in rows:
            result.append(
                {
                    "query_id": row["query_id"],
                    "status": row["status"],
                    "route_reason_code": row["route_reason_code"],
                    "warning_codes": json.loads(row["warning_codes"]),
                    "matched_expected": row["matched_expected"],
                    "first_relevant_rank": row["first_relevant_rank"],
                    "recall_at_10": row["recall_at_10"],
                    "ndcg_at_10": row["ndcg_at_10"],
                    "latency_ms": row["latency_ms"],
                }
            )
        return result

    def event_count(self, event_type: str | None = None) -> int:
        connection = self._connect(readonly=True)
        try:
            if event_type is None:
                row = connection.execute("SELECT COUNT(*) AS n FROM telemetry_event").fetchone()
            else:
                row = connection.execute(
                    "SELECT COUNT(*) AS n FROM telemetry_event WHERE event_type = ?",
                    (event_type,),
                ).fetchone()
            return int(row["n"]) if row is not None else 0
        finally:
            connection.close()

    def event_exists(self, event_id: str) -> bool:
        if not isinstance(event_id, str) or not event_id:
            return False
        connection = self._connect(readonly=True)
        try:
            row = connection.execute(
                "SELECT 1 FROM telemetry_event WHERE event_id = ?", (event_id,)
            ).fetchone()
            return row is not None
        except sqlite3.Error as exc:
            raise TelemetryWriteError(
                "telemetry event lookup failed",
                code="TELEMETRY_STORE_UNAVAILABLE",
            ) from exc
        finally:
            connection.close()

    # ------------------------------------------------------------------
    # Epochs

    def _epoch_credit(self, epoch_id: str, label: str) -> bool:
        if label == "pre-steady-state":
            return False
        marker = self.get_meta(f"epoch_soak_credit:{epoch_id}")
        if marker == "ineligible":
            return False
        return True

    def _epoch_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "epoch_id": row["epoch_id"],
            "label": row["label"],
            "state": row["state"],
            "started_at": row["started_at"],
            "ended_at": row["ended_at"],
            "steady_state_build_id": row["steady_state_build_id"],
            "config_fingerprint": row["config_fingerprint"],
            "policy_fingerprint": row["policy_fingerprint"],
            "golden_id": row["golden_id"],
            "required_golden_status": row["required_golden_status"],
            "required_mode": row["required_mode"],
            "required_route_policy": row["required_route_policy"],
            "target_chunks": int(row["target_chunks"]),
            "required_comparable_count": int(row["required_comparable_count"]),
            "require_production_scale": bool(row["require_production_scale"]),
            "require_production_claim": bool(row["require_production_claim"]),
            "soak_credit": self._epoch_credit(
                str(row["epoch_id"]), str(row["label"])
            ),
        }

    def open_epoch_id(self) -> str | None:
        if not self.path.is_file():
            return None
        connection = self._connect(readonly=True)
        try:
            row = connection.execute(
                "SELECT epoch_id FROM telemetry_epoch WHERE state = 'open' LIMIT 1"
            ).fetchone()
            return str(row["epoch_id"]) if row is not None else None
        except sqlite3.Error:
            return None
        finally:
            connection.close()

    def start_epoch(
        self,
        *,
        epoch_id: str | None = None,
        label: str,
        steady_state_build_id: str,
        golden_id: str,
        required_golden_status: str = "PROVISIONAL",
        required_mode: str = "hybrid",
        required_route_policy: str = "lexical_first_hybrid_conceptual",
        target_chunks: int = 0,
        required_comparable_count: int = 0,
        require_production_scale: bool = True,
        require_production_claim: bool = True,
        config_fingerprint: str | None = None,
        policy_fingerprint: str | None = None,
        started_at: str | None = None,
    ) -> dict[str, Any]:
        label_value = _token(label, "label", max_chars=64)
        build_id = _token(steady_state_build_id, "steady_state_build_id", max_chars=96)
        if not isinstance(golden_id, str) or _GOLDEN_ID_RE.fullmatch(golden_id) is None:
            raise TelemetryEpochError(
                "golden_id is not a bounded golden identifier",
                code="TELEMETRY_EPOCH_INVALID",
            )
        if required_golden_status not in {"PROVISIONAL", "FROZEN"}:
            raise TelemetryEpochError(
                "required_golden_status must be PROVISIONAL or FROZEN",
                code="TELEMETRY_EPOCH_INVALID",
            )
        if required_mode not in MODES:
            raise TelemetryEpochError(
                "required_mode must be lexical, hybrid, or lexical-first",
                code="TELEMETRY_EPOCH_INVALID",
            )
        route_policy = _token(required_route_policy, "required_route_policy", max_chars=64)
        if isinstance(target_chunks, bool) or not isinstance(target_chunks, int) or target_chunks < 0:
            raise TelemetryEpochError(
                "target_chunks must be a non-negative integer",
                code="TELEMETRY_EPOCH_INVALID",
            )
        if (
            isinstance(required_comparable_count, bool)
            or not isinstance(required_comparable_count, int)
            or required_comparable_count < 0
        ):
            raise TelemetryEpochError(
                "required_comparable_count must be a non-negative integer",
                code="TELEMETRY_EPOCH_INVALID",
            )
        cfg_fp = _optional_hex64(config_fingerprint, "config_fingerprint")
        pol_fp = _optional_hex64(policy_fingerprint, "policy_fingerprint")
        if epoch_id is None:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            epoch_id = f"epoch-{stamp}-{uuid.uuid4().hex[:8]}"
        else:
            epoch_id = _token(epoch_id, "epoch_id", max_chars=96)
        started = _normalize_utc(started_at) if started_at is not None else _utc_now()
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT epoch_id FROM telemetry_epoch WHERE state = 'open' LIMIT 1"
            ).fetchone()
            if existing is not None:
                raise TelemetryEpochError(
                    "an epoch is already open", code="TELEMETRY_EPOCH_OPEN"
                )
            connection.execute(
                "INSERT INTO telemetry_epoch ("
                "epoch_id, label, state, started_at, ended_at, steady_state_build_id, "
                "config_fingerprint, policy_fingerprint, golden_id, required_golden_status, "
                "required_mode, required_route_policy, target_chunks, required_comparable_count, "
                "require_production_scale, require_production_claim"
                ") VALUES (?, ?, 'open', ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    epoch_id,
                    label_value,
                    started,
                    build_id,
                    cfg_fp,
                    pol_fp,
                    golden_id,
                    required_golden_status,
                    required_mode,
                    route_policy,
                    target_chunks,
                    required_comparable_count,
                    1 if require_production_scale else 0,
                    1 if require_production_claim else 0,
                ),
            )
            connection.execute("COMMIT")
        except TelemetryEpochError:
            try:
                connection.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        except sqlite3.IntegrityError as exc:
            try:
                connection.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise TelemetryEpochError(
                "an epoch with this identifier already exists",
                code="TELEMETRY_EPOCH_OPEN",
            ) from exc
        except sqlite3.Error as exc:
            try:
                connection.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise TelemetryWriteError(
                "epoch start failed", code="TELEMETRY_WRITE_FAILED"
            ) from exc
        finally:
            connection.close()
        return self.get_epoch(epoch_id)

    def close_epoch(
        self, epoch_id: str | None = "current", *, ended_at: str | None = None
    ) -> dict[str, Any]:
        epoch = self.get_epoch(epoch_id or "current")
        if epoch["state"] != "open":
            raise TelemetryEpochError(
                "epoch is already closed", code="TELEMETRY_EPOCH_CLOSED"
            )
        ended = _normalize_utc(ended_at) if ended_at is not None else _utc_now()
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "UPDATE telemetry_epoch SET state = 'closed', ended_at = ? WHERE epoch_id = ?",
                (ended, epoch["epoch_id"]),
            )
            connection.execute("COMMIT")
        except sqlite3.Error as exc:
            try:
                connection.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise TelemetryWriteError(
                "epoch close failed", code="TELEMETRY_WRITE_FAILED"
            ) from exc
        finally:
            connection.close()
        return self.get_epoch(epoch["epoch_id"])

    def get_epoch(self, epoch_id: str = "current") -> dict[str, Any]:
        if not self.path.is_file():
            raise TelemetryEpochError(
                "epoch not found", code="TELEMETRY_EPOCH_NOT_FOUND"
            )
        connection = self._connect(readonly=True)
        try:
            if epoch_id in {"current", ""}:
                row = connection.execute(
                    "SELECT * FROM telemetry_epoch WHERE state = 'open' LIMIT 1"
                ).fetchone()
            else:
                row = connection.execute(
                    "SELECT * FROM telemetry_epoch WHERE epoch_id = ?", (epoch_id,)
                ).fetchone()
        except sqlite3.Error as exc:
            raise TelemetryWriteError(
                "epoch read failed", code="TELEMETRY_STORE_UNAVAILABLE"
            ) from exc
        finally:
            connection.close()
        if row is None:
            raise TelemetryEpochError(
                "epoch not found", code="TELEMETRY_EPOCH_NOT_FOUND"
            )
        return self._epoch_dict(row)

    def list_epochs(self) -> list[dict[str, Any]]:
        if not self.path.is_file():
            return []
        connection = self._connect(readonly=True)
        try:
            rows = connection.execute(
                "SELECT * FROM telemetry_epoch ORDER BY started_at, epoch_id"
            ).fetchall()
            return [self._epoch_dict(row) for row in rows]
        finally:
            connection.close()

    def import_legacy_dual_run(
        self,
        records: Sequence[Mapping[str, Any]],
        *,
        epoch_id: str = "pre-steady-state",
        label: str = "pre-steady-state",
        ended_at: str | None = None,
    ) -> dict[str, Any]:
        """Import historical dual-run JSONL rows into a closed epoch.

        The imported epoch is closed and marked ineligible for new soak
        credit.  Events remain queryable for historical review, and the source
        ledger is read-only: this method only accepts already-loaded records.
        """

        if isinstance(records, (str, bytes)) or not isinstance(records, Sequence):
            raise TelemetryValidationError(
                "legacy records must be an array", field_name="records"
            )
        if not records:
            raise TelemetryValidationError(
                "legacy records must not be empty", field_name="records"
            )
        epoch_token = _token(epoch_id, "epoch_id", max_chars=96)
        label_token = _token(label, "label", max_chars=64)
        raw_records = list(records)
        default_golden_id = "homelab-golden-v1"
        default_build_id = "legacy-unknown-build"
        for record in raw_records:
            if not isinstance(record, Mapping):
                raise TelemetryValidationError(
                    "legacy record must be an object", field_name="records"
                )
            raw_golden = record.get("golden_id")
            if (
                isinstance(raw_golden, str)
                and _GOLDEN_ID_RE.fullmatch(raw_golden) is not None
            ):
                default_golden_id = raw_golden
                break
        for record in raw_records:
            index_info = record.get("index")
            index_info = index_info if isinstance(index_info, Mapping) else {}
            raw_build = index_info.get("build_id", record.get("build_id"))
            if isinstance(raw_build, str) and _TOKEN_RE.fullmatch(raw_build) is not None:
                default_build_id = raw_build
                break
        events = [
            self._legacy_to_evaluation_event(
                record,
                index,
                epoch_id=epoch_token,
                default_golden_id=default_golden_id,
                default_build_id=default_build_id,
            )
            for index, record in enumerate(raw_records)
        ]
        events.sort(key=lambda event: (event["ts"], event["run_id"]))
        first_ts = events[0]["ts"]
        last_ts = events[-1]["ts"]
        ended = _normalize_utc(ended_at) if ended_at is not None else last_ts
        build_ids = [event["build_id"] for event in events if event.get("build_id")]
        steady_build = build_ids[0] if build_ids else default_build_id
        golden_ids = [event["golden_id"] for event in events]
        golden_id = golden_ids[0] if golden_ids else default_golden_id
        mode = events[0].get("mode") or "hybrid"
        route_policy = events[0].get("route_policy") or (
            "lexical_only" if mode == "lexical" else "lexical_first_hybrid_conceptual"
        )
        comparable_counts = [
            int(event.get("comparable_declared_count") or 0)
            for event in events
            if int(event.get("comparable_declared_count") or 0) > 0
        ]
        required_comparable = min(comparable_counts) if comparable_counts else 0
        target_chunks = max(
            [int(event.get("target_chunks") or 0) for event in events] or [0]
        )
        source_hash = hashlib.sha256(
            "\n".join(_canonical_json(event) for event in events).encode("utf-8")
        ).hexdigest()
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT 1 FROM telemetry_epoch WHERE epoch_id = ?", (epoch_token,)
            ).fetchone()
            if existing is not None:
                raise TelemetryEpochError(
                    "an epoch with this identifier already exists",
                    code="TELEMETRY_EPOCH_OPEN",
                )
            connection.execute(
                "INSERT INTO telemetry_epoch ("
                "epoch_id, label, state, started_at, ended_at, steady_state_build_id, "
                "config_fingerprint, policy_fingerprint, golden_id, required_golden_status, "
                "required_mode, required_route_policy, target_chunks, required_comparable_count, "
                "require_production_scale, require_production_claim"
                ") VALUES (?, ?, 'closed', ?, ?, ?, NULL, NULL, ?, 'PROVISIONAL', ?, ?, ?, ?, 1, 1)",
                (
                    epoch_token,
                    label_token,
                    first_ts,
                    ended,
                    steady_build,
                    golden_id,
                    mode,
                    route_policy,
                    target_chunks,
                    required_comparable,
                ),
            )
            rows = [self._event_row(event) for event in events]
            connection.executemany(
                "INSERT INTO telemetry_event ("
                "event_id, schema_version, event_type, ts, day, epoch_id, build_id, "
                "policy_fingerprint, config_fingerprint, key_id, status, error_code, "
                "payload, size_bytes"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
            now = _utc_now()
            for key, value in (
                (f"epoch_soak_credit:{epoch_token}", "ineligible"),
                (f"legacy_backfill_source_hash:{epoch_token}", source_hash),
            ):
                connection.execute(
                    "INSERT INTO telemetry_meta (key, value, updated_at) VALUES (?, ?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                    (key, value, now),
                )
            connection.execute("COMMIT")
        except TelemetryEpochError:
            try:
                connection.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        except sqlite3.Error as exc:
            try:
                connection.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise TelemetryWriteError(
                "legacy dual-run import failed", code="TELEMETRY_WRITE_FAILED"
            ) from exc
        finally:
            connection.close()
        days = sorted({_day_from_ts(str(event["ts"])) for event in events})
        for day_value in days:
            self.derive_soak_day(epoch_token, day_value)
        epoch = self.get_epoch(epoch_token)
        return {
            "status": "IMPORTED",
            "epoch": epoch,
            "epoch_id": epoch_token,
            "records_imported": len(events),
            "days": days,
            "source_hash": source_hash,
            "first_run": first_ts,
            "last_run": last_ts,
            "soak_credit": False,
            "eligible_for_new_soak_credit": False,
            "legacy_ledger_read_only": True,
        }

    def _legacy_to_evaluation_event(
        self,
        record: Mapping[str, Any],
        index: int,
        *,
        epoch_id: str,
        default_golden_id: str,
        default_build_id: str,
    ) -> dict[str, Any]:
        scale = record.get("scale")
        scale = scale if isinstance(scale, Mapping) else {}
        index_info = record.get("index")
        index_info = index_info if isinstance(index_info, Mapping) else {}
        ts = record.get("timestamp", record.get("ts"))
        raw_golden = record.get("golden_id")
        golden_id = (
            raw_golden
            if isinstance(raw_golden, str)
            and _GOLDEN_ID_RE.fullmatch(raw_golden) is not None
            else default_golden_id
        )
        golden_status = record.get("golden_status")
        if golden_status not in GOLDEN_STATUSES:
            golden_status = "SEED"
        mode = record.get("mode")
        if mode not in MODES:
            mode = "hybrid"
        route_raw = record.get("route_policy")
        if isinstance(route_raw, str) and _TOKEN_RE.fullmatch(route_raw) is not None:
            route_policy = route_raw
        else:
            route_policy = (
                "lexical_only" if mode == "lexical" else "lexical_first_hybrid_conceptual"
            )
        scale_label = scale.get("label")
        if scale_label not in SCALE_LABELS:
            scale_label = (
                record.get("scale_label")
                if record.get("scale_label") in SCALE_LABELS
                else "unknown"
            )
        raw_build = index_info.get("build_id", record.get("build_id"))
        build_id = (
            raw_build
            if isinstance(raw_build, str) and _TOKEN_RE.fullmatch(raw_build) is not None
            else default_build_id
        )
        comparable_executed = _legacy_nonneg(record.get("comparable_executed"))
        queries_executed = _legacy_nonneg(record.get("queries_executed"))
        if queries_executed == 0 and comparable_executed:
            queries_executed = comparable_executed
        comparable_declared = _legacy_nonneg(
            record.get("comparable_declared_count")
        )
        if comparable_declared == 0:
            comparable_declared = comparable_executed or queries_executed
        target_chunks = _legacy_nonneg(scale.get("target_chunks"))
        actual_chunks = _legacy_nonneg(scale.get("index_chunks"))
        if actual_chunks == 0:
            actual_chunks = _legacy_nonneg(index_info.get("chunk_count"))
        gate_status = record.get("gate_status")
        if gate_status not in GATE_STATUSES:
            gate_status = "NOT_RUN"
        return make_event(
            "evaluation",
            ts=ts,
            epoch_id=epoch_id,
            build_id=build_id,
            run_id=f"legacy-run-{index + 1:04d}",
            golden_id=golden_id,
            golden_status=golden_status,
            mode=mode,
            route_policy=route_policy,
            scale_label=scale_label,
            production_claim=bool(scale.get("production_claim", False)),
            target_chunks=target_chunks,
            actual_chunks=actual_chunks,
            scale_satisfied=bool(scale.get("scale_satisfied", False)),
            comparable_declared_count=comparable_declared,
            comparable_executed=comparable_executed,
            queries_executed=queries_executed,
            degraded_queries=_legacy_nonneg(record.get("degraded_queries")),
            gate_status=gate_status,
        )

    # ------------------------------------------------------------------
    # Soak-day and daily rollups

    def derive_soak_day(self, epoch_id: str, day: str) -> int:
        day_value = _validate_day(day)
        epoch = self.get_epoch(epoch_id)
        events = [
            event
            for event in self.fetch_events(
                event_type="evaluation", epoch_id=epoch["epoch_id"], day=day_value
            )
        ]
        groups: dict[tuple[Any, ...], dict[str, Any]] = {}
        for event in events:
            eligible, _reason = evaluate_soak_eligibility(event, epoch)
            key = (
                str(event.get("build_id") or ""),
                str(event.get("golden_id") or ""),
                str(event.get("mode") or ""),
                str(event.get("route_policy") or ""),
                str(event.get("scale_label") or ""),
                str(event.get("gate_status") or ""),
                int(event.get("comparable_declared_count") or 0),
                int(event.get("comparable_executed") or 0),
                int(event.get("queries_executed") or 0),
                1 if eligible else 0,
            )
            entry = groups.get(key)
            if entry is None:
                groups[key] = {
                    "first_run": event.get("ts"),
                    "last_run": event.get("ts"),
                    "runs": 1,
                }
            else:
                entry["runs"] += 1
                ts = event.get("ts")
                if ts is not None:
                    if entry["first_run"] is None or ts < entry["first_run"]:
                        entry["first_run"] = ts
                    if entry["last_run"] is None or ts > entry["last_run"]:
                        entry["last_run"] = ts
        now = _utc_now()
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "DELETE FROM telemetry_soak_day WHERE epoch_id = ? AND day = ?",
                (epoch["epoch_id"], day_value),
            )
            for key, entry in sorted(groups.items()):
                connection.execute(
                    "INSERT INTO telemetry_soak_day ("
                    "epoch_id, day, build_id, golden_id, mode, route_policy, scale_label, "
                    "gate_status, comparable_declared_count, comparable_executed, queries_executed, "
                    "eligible, runs, first_run, last_run, derived_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        epoch["epoch_id"],
                        day_value,
                        *key,
                        entry["runs"],
                        entry["first_run"],
                        entry["last_run"],
                        now,
                    ),
                )
            connection.execute("COMMIT")
        except sqlite3.Error as exc:
            try:
                connection.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise TelemetryWriteError(
                "soak-day derivation failed", code="TELEMETRY_WRITE_FAILED"
            ) from exc
        finally:
            connection.close()
        return len(groups)

    def fetch_soak_days(self, epoch_id: str) -> list[dict[str, Any]]:
        connection = self._connect(readonly=self.path.is_file())
        try:
            rows = connection.execute(
                "SELECT * FROM telemetry_soak_day WHERE epoch_id = ? ORDER BY day, build_id, golden_id",
                (epoch_id,),
            ).fetchall()
        except sqlite3.Error as exc:
            raise TelemetryWriteError(
                "soak-day read failed", code="TELEMETRY_STORE_UNAVAILABLE"
            ) from exc
        finally:
            connection.close()
        return [
            {
                "epoch_id": row["epoch_id"],
                "day": row["day"],
                "build_id": row["build_id"],
                "golden_id": row["golden_id"],
                "mode": row["mode"],
                "route_policy": row["route_policy"],
                "scale_label": row["scale_label"],
                "gate_status": row["gate_status"],
                "comparable_declared_count": int(row["comparable_declared_count"]),
                "comparable_executed": int(row["comparable_executed"]),
                "queries_executed": int(row["queries_executed"]),
                "eligible": bool(row["eligible"]),
                "runs": int(row["runs"]),
                "first_run": row["first_run"],
                "last_run": row["last_run"],
                "derived_at": row["derived_at"],
            }
            for row in rows
        ]

    def derive_rollup(self, day: str) -> dict[str, Any]:
        day_value = _validate_day(day)
        events = self.fetch_events(day=day_value)
        grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for event in events:
            key = (event["event_type"], str(event.get("build_id") or ""))
            grouped.setdefault(key, []).append(event)
        now = _utc_now()
        rows: list[tuple[Any, ...]] = []
        for (family, build_id), items in sorted(grouped.items()):
            latencies: list[float] = []
            results: list[int] = []
            routes: dict[str, int] = {}
            cache = {"hit": 0, "miss": 0, "partial": 0, "not_applicable": 0}
            ok_count = error_count = degraded_count = pass_count = fail_count = 0
            golden_recall: list[float] = []
            golden_ndcg: list[float] = []
            golden_precision: list[float] = []
            golden_latency: list[float] = []
            golden_leaks = 0
            golden_fpr: list[float] = []
            for event in items:
                status = str(event.get("status") or "")
                if status == "ok":
                    ok_count += 1
                if status in {"error", "timeout"} or event.get("outcome") in {"error", "timeout"}:
                    error_count += 1
                if status == "degraded" or event.get("degraded") is True:
                    degraded_count += 1
                if status == "pass":
                    pass_count += 1
                if status == "fail":
                    fail_count += 1
                if family == "retrieval":
                    latency = event.get("latency_ms")
                    if isinstance(latency, (int, float)) and not isinstance(latency, bool):
                        latencies.append(float(latency))
                    cache_state = str(event.get("cache_state") or "not_applicable")
                    if cache_state in cache:
                        cache[cache_state] += 1
                    result_count = event.get("result_count")
                    if isinstance(result_count, int) and not isinstance(result_count, bool):
                        results.append(result_count)
                    route = str(event.get("route") or "not_applicable")
                    routes[route] = routes.get(route, 0) + 1
                if family == "evaluation":
                    for name, target in (
                        ("recall_at_10", golden_recall),
                        ("ndcg_at_10", golden_ndcg),
                        ("precision_at_10", golden_precision),
                        ("latency_p95_ms", golden_latency),
                        ("negative_false_positive_rate", golden_fpr),
                    ):
                        value = event.get(name)
                        if isinstance(value, (int, float)) and not isinstance(value, bool):
                            target.append(float(value))
                    leaks = event.get("leak_count")
                    if isinstance(leaks, int) and not isinstance(leaks, bool):
                        golden_leaks += leaks
            applicable = cache["hit"] + cache["miss"] + cache["partial"]
            hit_ratio = (cache["hit"] / applicable) if applicable else 0.0
            p50 = latency_percentile(latencies, 50.0) if latencies else None
            p95 = latency_percentile(latencies, 95.0) if latencies else None
            rows.append(
                (
                    day_value,
                    family,
                    build_id,
                    len(items),
                    ok_count,
                    error_count,
                    degraded_count,
                    pass_count,
                    fail_count,
                    cache["hit"],
                    cache["miss"],
                    cache["partial"],
                    applicable,
                    hit_ratio,
                    p50,
                    p95,
                    len(latencies),
                    sum(results),
                    min(results) if results else None,
                    max(results) if results else None,
                    _canonical_json(routes),
                    _mean(golden_recall),
                    _mean(golden_ndcg),
                    _mean(golden_precision),
                    _mean(golden_latency),
                    golden_leaks if family == "evaluation" else None,
                    _mean(golden_fpr),
                    0,
                    0,
                    now,
                )
            )
        dropped_day = self._meta_int(f"dropped_total:{day_value}")
        failures_day = self._meta_int(f"write_failures_total:{day_value}")
        if dropped_day or failures_day:
            rows.append(
                (
                    day_value,
                    "telemetry",
                    "",
                    0,
                    0,
                    0,
                    0,
                    0,
                    0,
                    0,
                    0,
                    0,
                    0,
                    0.0,
                    None,
                    None,
                    0,
                    0,
                    None,
                    None,
                    _canonical_json({}),
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    dropped_day,
                    failures_day,
                    now,
                )
            )
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "DELETE FROM telemetry_daily_rollup WHERE day = ?", (day_value,)
            )
            if rows:
                connection.executemany(
                    "INSERT INTO telemetry_daily_rollup ("
                    "day, event_family, build_id, event_count, ok_count, error_count, "
                    "degraded_count, pass_count, fail_count, cache_hit_count, cache_miss_count, "
                    "cache_partial_count, cache_applicable_count, cache_hit_ratio, "
                    "latency_p50_ms, latency_p95_ms, latency_count, result_count_sum, "
                    "result_count_min, result_count_max, route_counts, golden_recall_at_10, "
                    "golden_ndcg_at_10, golden_precision_at_10, golden_latency_p95_ms, "
                    "golden_leak_count, golden_negative_fpr, dropped_count, write_failure_count, "
                    "derived_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    rows,
                )
            connection.execute("COMMIT")
        except sqlite3.Error as exc:
            try:
                connection.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise TelemetryWriteError(
                "daily rollup derivation failed", code="TELEMETRY_WRITE_FAILED"
            ) from exc
        finally:
            connection.close()
        return {"day": day_value, "rows": len(rows)}

    def derive_rollups(self, day: str | None = None) -> dict[str, Any]:
        if day is not None:
            days = [_validate_day(day)]
        else:
            connection = self._connect(readonly=self.path.is_file())
            try:
                rows = connection.execute(
                    "SELECT DISTINCT day FROM telemetry_event ORDER BY day"
                ).fetchall()
                days = [str(row["day"]) for row in rows]
            except sqlite3.Error:
                days = []
            finally:
                connection.close()
        epochs = self.list_epochs()
        rollup_rows = 0
        soak_rows = 0
        per_day: dict[str, dict[str, int]] = {}
        for day_value in days:
            rollup_report = self.derive_rollup(day_value)
            soak_count = 0
            for epoch in epochs:
                soak_count += self.derive_soak_day(epoch["epoch_id"], day_value)
            rollup_rows += int(rollup_report["rows"])
            soak_rows += soak_count
            per_day[day_value] = {
                "rollup_rows": int(rollup_report["rows"]),
                "soak_day_rows": soak_count,
            }
        return {
            "days": days,
            "rollup_rows": rollup_rows,
            "soak_day_rows": soak_rows,
            "per_day": per_day,
        }

    def fetch_rollups(self, *, day: str | None = None) -> list[dict[str, Any]]:
        connection = self._connect(readonly=self.path.is_file())
        try:
            if day is None:
                rows = connection.execute(
                    "SELECT * FROM telemetry_daily_rollup ORDER BY day, event_family, build_id"
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT * FROM telemetry_daily_rollup WHERE day = ? ORDER BY event_family, build_id",
                    (_validate_day(day),),
                ).fetchall()
        except sqlite3.Error as exc:
            raise TelemetryWriteError(
                "daily rollup read failed", code="TELEMETRY_STORE_UNAVAILABLE"
            ) from exc
        finally:
            connection.close()
        result = []
        for row in rows:
            item = dict(row)
            item["route_counts"] = json.loads(item["route_counts"])
            result.append(item)
        return result

    # ------------------------------------------------------------------
    # Soak status and summary

    def soak_status(self, epoch: str = "current") -> dict[str, Any]:
        epoch_row = self.get_epoch(epoch)
        epoch_id = epoch_row["epoch_id"]
        all_events = self.fetch_events(event_type="evaluation", epoch_id=epoch_id)
        event_days = {_day_from_ts(event["ts"]) for event in all_events}
        soak_rows = [
            row
            for row in self.fetch_soak_days(epoch_id)
            if row["day"] not in event_days
        ]
        total_runs = 0
        pass_count = fail_count = eligible_runs = 0
        comparable_queries = 0
        queries_executed = 0
        eligible_days: set[str] = set()
        first_run: str | None = None
        last_run: str | None = None
        eligible_first: str | None = None
        eligible_last: str | None = None
        event_build_ids: set[str] = set()
        reasons: dict[str, int] = {}
        categories = {
            "synthetic": 0,
            "build_mismatch": 0,
            "golden_status": 0,
            "scale_mismatch": 0,
            "excluded": 0,
        }
        recent_golden: dict[str, Any] | None = None
        for event in all_events:
            total_runs += 1
            ts = event.get("ts")
            if ts is not None:
                if first_run is None or ts < first_run:
                    first_run = ts
                if last_run is None or ts > last_run:
                    last_run = ts
            build_id = event.get("build_id")
            if build_id:
                event_build_ids.add(str(build_id))
            if event.get("gate_status") == "PASS":
                pass_count += 1
            elif event.get("gate_status") == "FAIL":
                fail_count += 1
            eligible, reason = evaluate_soak_eligibility(event, epoch_row)
            if eligible:
                eligible_runs += 1
                day = _day_from_ts(str(ts))
                eligible_days.add(day)
                comparable_queries += int(event.get("comparable_executed") or 0)
                queries_executed += int(event.get("queries_executed") or 0)
                if ts is not None:
                    if eligible_first is None or ts < eligible_first:
                        eligible_first = ts
                    if eligible_last is None or ts > eligible_last:
                        eligible_last = ts
            else:
                key = str(reason or "excluded")
                reasons[key] = reasons.get(key, 0) + 1
                category = exclusion_category(reason)
                if category in categories:
                    categories[category] += 1
                else:
                    categories["excluded"] += 1
            recent_golden = {
                "ts": ts,
                "run_id": event.get("run_id"),
                "build_id": build_id,
                "golden_status": event.get("golden_status"),
                "gate_status": event.get("gate_status"),
                "recall_at_10": event.get("recall_at_10"),
                "ndcg_at_10": event.get("ndcg_at_10"),
                "precision_at_10": event.get("precision_at_10"),
                "latency_p95_ms": event.get("latency_p95_ms"),
                "leak_count": event.get("leak_count"),
                "negative_false_positive_rate": event.get(
                    "negative_false_positive_rate"
                ),
            }
        for row in soak_rows:
            runs = int(row["runs"])
            total_runs += runs
            if row["gate_status"] == "PASS":
                pass_count += runs
            elif row["gate_status"] == "FAIL":
                fail_count += runs
            if row["eligible"]:
                eligible_runs += runs
                eligible_days.add(row["day"])
                comparable_queries += runs * int(row["comparable_executed"])
                queries_executed += runs * int(row["queries_executed"])
                for ts in (row.get("first_run"), row.get("last_run")):
                    if ts is not None:
                        if first_run is None or ts < first_run:
                            first_run = ts
                        if last_run is None or ts > last_run:
                            last_run = ts
                        if eligible_first is None or ts < eligible_first:
                            eligible_first = ts
                        if eligible_last is None or ts > eligible_last:
                            eligible_last = ts
            else:
                if row["build_id"] != epoch_row["steady_state_build_id"]:
                    categories["build_mismatch"] += runs
                    reasons["build_mismatch"] = reasons.get("build_mismatch", 0) + runs
                elif row["scale_label"] == "synthetic":
                    categories["synthetic"] += runs
                    reasons["synthetic_scale"] = reasons.get("synthetic_scale", 0) + runs
                elif row["golden_id"] != epoch_row["golden_id"]:
                    categories["golden_status"] += runs
                    reasons["golden_status_excluded"] = (
                        reasons.get("golden_status_excluded", 0) + runs
                    )
                else:
                    categories["excluded"] += runs
                    reasons["excluded"] = reasons.get("excluded", 0) + runs
        excluded_runs = total_runs - eligible_runs
        source = "events"
        if not all_events:
            source = "soak_day" if soak_rows else "none"
        elif soak_rows:
            source = "events+soak_day"
        health = self.counters()
        degraded = bool(
            health["write_failures_total"]
            or health["dropped_total"]
            or health["detail_truncated"]
        )
        return {
            "status": "OK",
            "epoch_id": epoch_id,
            "epoch_state": epoch_row["state"],
            "historical": epoch_row["state"] == "closed",
            "soak_credit": bool(epoch_row.get("soak_credit", True)),
            "eligible_for_new_soak": epoch_row["state"] == "open"
            and bool(epoch_row.get("soak_credit", True)),
            "build_id": epoch_row["steady_state_build_id"],
            "steady_state_build_id": epoch_row["steady_state_build_id"],
            "event_build_ids": sorted(event_build_ids),
            "eligible_days": len(eligible_days),
            "distinct_days": len(eligible_days),
            "eligible_runs": eligible_runs,
            "total_runs": total_runs,
            "eligible_comparable_queries": comparable_queries,
            "comparable_queries": comparable_queries,
            "queries_executed": queries_executed,
            "first_run": first_run,
            "last_run": last_run,
            "eligible_first_run": eligible_first,
            "eligible_last_run": eligible_last,
            "counts": {
                "total": total_runs,
                "pass": pass_count,
                "fail": fail_count,
                "eligible": eligible_runs,
                "excluded": excluded_runs,
                "synthetic": categories["synthetic"],
                "build_mismatch": categories["build_mismatch"],
                "golden_status": categories["golden_status"],
                "scale_mismatch": categories["scale_mismatch"],
                "other_excluded": categories["excluded"],
            },
            "pass": pass_count,
            "fail": fail_count,
            "excluded": excluded_runs,
            "synthetic": categories["synthetic"],
            "build_mismatch": categories["build_mismatch"],
            "golden_status": categories["golden_status"],
            "scale_mismatch": categories["scale_mismatch"],
            "excluded_reasons": dict(sorted(reasons.items())),
            "recent_golden": recent_golden,
            "retrieval_rollup": self._epoch_retrieval_rollup(epoch_id),
            "telemetry_health": {
                "write_failures_total": health["write_failures_total"],
                "write_failures": health["write_failures_total"],
                "dropped_total": health["dropped_total"],
                "dropped_retrieval_events": health["dropped_total"],
                "detail_truncated": health["detail_truncated"],
                "epoch_completeness": "DEGRADED" if degraded else "OK",
                "completeness": "DEGRADED" if degraded else "OK",
            },
            "thresholds": {
                "required_comparable_count": epoch_row["required_comparable_count"],
                "target_chunks": epoch_row["target_chunks"],
                "required_golden_status": epoch_row["required_golden_status"],
                "required_mode": epoch_row["required_mode"],
                "required_route_policy": epoch_row["required_route_policy"],
            },
            "source": source,
            "rules": {
                "steady_state_build_id": epoch_row["steady_state_build_id"],
                "golden_id": epoch_row["golden_id"],
                "required_golden_status": epoch_row["required_golden_status"],
                "required_mode": epoch_row["required_mode"],
                "required_route_policy": epoch_row["required_route_policy"],
                "target_chunks": epoch_row["target_chunks"],
                "required_comparable_count": epoch_row["required_comparable_count"],
                "require_production_scale": epoch_row["require_production_scale"],
                "require_production_claim": epoch_row["require_production_claim"],
            },
        }

    def _epoch_retrieval_rollup(self, epoch_id: str) -> dict[str, Any]:
        events = self.fetch_events(event_type="retrieval", epoch_id=epoch_id)
        latencies = [
            float(event["latency_ms"])
            for event in events
            if isinstance(event.get("latency_ms"), (int, float))
            and not isinstance(event.get("latency_ms"), bool)
        ]
        routes: dict[str, int] = {}
        cache_hits = cache_applicable = errors = degraded = 0
        result_counts: list[int] = []
        for event in events:
            route = str(event.get("route") or "not_applicable")
            routes[route] = routes.get(route, 0) + 1
            if event.get("cache_state") in {"hit", "miss", "partial"}:
                cache_applicable += 1
                if event.get("cache_state") == "hit":
                    cache_hits += 1
            if event.get("status") in {"error", "timeout"} or event.get("outcome") in {
                "error",
                "timeout",
            }:
                errors += 1
            if event.get("degraded") is True or event.get("status") == "degraded":
                degraded += 1
            result_count = event.get("result_count")
            if isinstance(result_count, int) and not isinstance(result_count, bool):
                result_counts.append(result_count)
        count = len(events)
        return {
            "event_count": count,
            "latency_p50_ms": latency_percentile(latencies, 50.0) if latencies else None,
            "latency_p95_ms": latency_percentile(latencies, 95.0) if latencies else None,
            "error_rate": (errors / count) if count else 0.0,
            "degraded_rate": (degraded / count) if count else 0.0,
            "cache_hit_ratio": (cache_hits / cache_applicable) if cache_applicable else 0.0,
            "route_counts": dict(sorted(routes.items())),
            "result_count_min": min(result_counts) if result_counts else None,
            "result_count_max": max(result_counts) if result_counts else None,
            "result_count_avg": (sum(result_counts) / len(result_counts)) if result_counts else None,
        }

    def summary(self) -> dict[str, Any]:
        if not self.path.is_file():
            return {
                "status": "MISSING",
                "path_exists": False,
                "counts_by_type": {},
                "counts_by_status": {},
                "meta": self.counters(),
                "epochs": {"total": 0, "open": 0},
            }
        connection = self._connect(readonly=True)
        try:
            type_rows = connection.execute(
                "SELECT event_type, COUNT(*) AS n FROM telemetry_event GROUP BY event_type ORDER BY event_type"
            ).fetchall()
            status_rows = connection.execute(
                "SELECT status, COUNT(*) AS n FROM telemetry_event GROUP BY status ORDER BY status"
            ).fetchall()
            bounds = connection.execute(
                "SELECT MIN(ts) AS first_ts, MAX(ts) AS last_ts, COUNT(*) AS n FROM telemetry_event"
            ).fetchone()
            epoch_rows = connection.execute(
                "SELECT state, COUNT(*) AS n FROM telemetry_epoch GROUP BY state"
            ).fetchall()
        finally:
            connection.close()
        epochs = {str(row["state"]): int(row["n"]) for row in epoch_rows}
        return {
            "status": "OK",
            "path_exists": True,
            "total_events": int(bounds["n"]) if bounds is not None else 0,
            "first_event": bounds["first_ts"] if bounds is not None else None,
            "last_event": bounds["last_ts"] if bounds is not None else None,
            "counts_by_type": {str(row["event_type"]): int(row["n"]) for row in type_rows},
            "counts_by_status": {str(row["status"]): int(row["n"]) for row in status_rows},
            "meta": self.counters(),
            "epochs": {"total": sum(epochs.values()), "open": epochs.get("open", 0), "closed": epochs.get("closed", 0)},
        }

    # ------------------------------------------------------------------
    # Retention

    def prune(
        self,
        *,
        now: str | datetime | None = None,
        detail_retention_days: int = 30,
        evaluation_retention_days: int = 730,
        rollup_retention_days: int = 365,
        max_detail_bytes: int = 512 * 1024 * 1024,
    ) -> dict[str, Any]:
        for name, value in (
            ("detail_retention_days", detail_retention_days),
            ("evaluation_retention_days", evaluation_retention_days),
            ("rollup_retention_days", rollup_retention_days),
            ("max_detail_bytes", max_detail_bytes),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{name} must be a positive integer")
        if now is None:
            now_dt = datetime.now(timezone.utc)
        elif isinstance(now, datetime):
            now_dt = now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
            now_dt = now_dt.astimezone(timezone.utc)
        else:
            now_dt = _parse_utc(now)
        detail_cutoff = (now_dt - timedelta(days=detail_retention_days)).isoformat()
        eval_cutoff = (now_dt - timedelta(days=evaluation_retention_days)).isoformat()
        rollup_cutoff_day = (now_dt - timedelta(days=rollup_retention_days)).date().isoformat()
        connection = self._connect()
        retrieval_deleted = eval_deleted = eval_queries_deleted = rollups_deleted = 0
        cap_deleted = 0
        detail_truncated = False
        try:
            connection.execute("BEGIN IMMEDIATE")
            before_row = connection.execute(
                "SELECT COALESCE(SUM(size_bytes), 0) AS total FROM telemetry_event WHERE event_type = 'retrieval'"
            ).fetchone()
            detail_bytes_before = int(before_row["total"]) if before_row is not None else 0
            cursor = connection.execute(
                "DELETE FROM telemetry_event WHERE event_type = 'retrieval' AND ts < ?",
                (detail_cutoff,),
            )
            retrieval_deleted += max(0, int(cursor.rowcount))
            rows = connection.execute(
                "SELECT event_id, size_bytes FROM telemetry_event "
                "WHERE event_type = 'retrieval' ORDER BY ts, rowid"
            ).fetchall()
            remaining = sum(int(row["size_bytes"]) for row in rows)
            if remaining > max_detail_bytes:
                detail_truncated = True
                to_delete: list[str] = []
                for row in rows:
                    if remaining <= max_detail_bytes:
                        break
                    to_delete.append(str(row["event_id"]))
                    remaining -= int(row["size_bytes"])
                for start in range(0, len(to_delete), 500):
                    batch = to_delete[start:start + 500]
                    placeholders = ",".join("?" for _ in batch)
                    c = connection.execute(
                        f"DELETE FROM telemetry_event WHERE event_id IN ({placeholders})",
                        tuple(batch),
                    )
                    deleted_now = max(0, int(c.rowcount))
                    cap_deleted += deleted_now
                    retrieval_deleted += deleted_now
            old_runs: list[str] = []
            for row in connection.execute(
                "SELECT payload FROM telemetry_event WHERE event_type = 'evaluation' AND ts < ?",
                (eval_cutoff,),
            ).fetchall():
                try:
                    payload = json.loads(str(row["payload"]))
                except (TypeError, ValueError):
                    continue
                run_id = payload.get("run_id")
                if isinstance(run_id, str) and run_id not in old_runs:
                    old_runs.append(run_id)
            c = connection.execute(
                "DELETE FROM telemetry_eval_query WHERE ts < ?", (eval_cutoff,)
            )
            eval_queries_deleted += max(0, int(c.rowcount))
            if old_runs:
                for start in range(0, len(old_runs), 500):
                    batch = old_runs[start:start + 500]
                    placeholders = ",".join("?" for _ in batch)
                    c = connection.execute(
                        f"DELETE FROM telemetry_eval_query WHERE run_id IN ({placeholders})",
                        tuple(batch),
                    )
                    eval_queries_deleted += max(0, int(c.rowcount))
            c = connection.execute(
                "DELETE FROM telemetry_event WHERE event_type = 'evaluation' AND ts < ?",
                (eval_cutoff,),
            )
            eval_deleted += max(0, int(c.rowcount))
            c = connection.execute(
                "DELETE FROM telemetry_daily_rollup WHERE day < ?",
                (rollup_cutoff_day,),
            )
            rollups_deleted += max(0, int(c.rowcount))
            after_row = connection.execute(
                "SELECT COALESCE(SUM(size_bytes), 0) AS total FROM telemetry_event WHERE event_type = 'retrieval'"
            ).fetchone()
            detail_bytes_after = int(after_row["total"]) if after_row is not None else 0
            bounds = connection.execute(
                "SELECT MIN(ts) AS oldest, MAX(ts) AS newest FROM telemetry_event WHERE event_type = 'retrieval'"
            ).fetchone()
            oldest = bounds["oldest"] if bounds is not None else None
            newest = bounds["newest"] if bounds is not None else None
            now_text = _utc_now()
            previous_truncated = self._meta_int("detail_truncated")
            meta_updates = {
                "last_prune_at": now_text,
                "detail_truncated": "1" if (detail_truncated or previous_truncated) else "0",
            }
            if oldest is not None:
                meta_updates["detail_retained_oldest"] = str(oldest)
            if newest is not None:
                meta_updates["detail_retained_newest"] = str(newest)
            for key, value in meta_updates.items():
                connection.execute(
                    "INSERT INTO telemetry_meta (key, value, updated_at) VALUES (?, ?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                    (key, value, now_text),
                )
            connection.execute("COMMIT")
        except sqlite3.Error as exc:
            try:
                connection.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise TelemetryWriteError(
                "telemetry prune failed", code="TELEMETRY_WRITE_FAILED"
            ) from exc
        finally:
            connection.close()
        return {
            "status": "OK",
            "retrieval_detail_deleted": retrieval_deleted,
            "retrieval_detail_cap_deleted": cap_deleted,
            "evaluation_events_deleted": eval_deleted,
            "evaluation_queries_deleted": eval_queries_deleted,
            "rollups_deleted": rollups_deleted,
            "detail_bytes_before": detail_bytes_before,
            "detail_bytes_after": detail_bytes_after,
            "detail_truncated": detail_truncated,
            "detail_truncated_ever": bool(detail_truncated or previous_truncated),
            "detail_retained_oldest": oldest,
            "detail_retained_newest": newest,
            "soak_days_preserved": True,
            "epochs_preserved": True,
        }

    def status(self) -> dict[str, Any]:
        summary = self.summary()
        summary["journal_mode"] = self.journal_mode()
        summary["path"] = str(self.path)
        summary["counters"] = self.counters()
        open_epoch = None
        if self.path.is_file():
            try:
                open_epoch = self.get_epoch("current")
            except TelemetryEpochError:
                open_epoch = None
        summary["open_epoch"] = open_epoch
        return summary


def _normalize_utc(value: str) -> str:
    return _parse_utc(value).isoformat()


def _parse_utc(value: str) -> datetime:
    if not isinstance(value, str) or not value:
        raise TelemetryValidationError("timestamp is invalid", field_name="timestamp")
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise TelemetryValidationError("timestamp is not ISO 8601", field_name="timestamp") from exc
    if parsed.tzinfo is None:
        raise TelemetryValidationError("timestamp must include a timezone", field_name="timestamp")
    if parsed.utcoffset() is None or parsed.utcoffset().total_seconds() != 0:
        raise TelemetryValidationError("timestamp must be UTC", field_name="timestamp")
    return parsed.astimezone(timezone.utc)


def _mean(values: Sequence[float]) -> float | None:
    if not values:
        return None
    return round(sum(values) / len(values), 6)


def _legacy_nonneg(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return int(value)


__all__ = [
    "DEFAULT_BUSY_TIMEOUT_MS",
    "TELEMETRY_DB_SCHEMA_VERSION",
    "TelemetryStore",
]
