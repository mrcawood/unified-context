"""Typed errors for the telemetry event log.

Error messages are content-free.  Callers map exception codes to bounded
telemetry error codes instead of storing arbitrary exception text.
"""

from __future__ import annotations


class TelemetryError(Exception):
    """Base class for telemetry failures."""

    code = "TELEMETRY_ERROR"

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code


class TelemetryValidationError(TelemetryError):
    """An event or query row violates the strict telemetry schema."""

    code = "TELEMETRY_SCHEMA_INVALID"

    def __init__(self, message: str, *, field_name: str | None = None) -> None:
        super().__init__(message)
        self.field_name = field_name


class TelemetryKeyError(TelemetryError):
    """The HMAC key file or environment reference is unavailable or unsafe."""

    code = "TELEMETRY_KEY_INVALID"


class TelemetryWriteError(TelemetryError):
    """A synchronous telemetry write failed."""

    code = "TELEMETRY_WRITE_FAILED"


class TelemetryDisabledError(TelemetryWriteError):
    """A required telemetry write was attempted while telemetry is disabled."""

    code = "TELEMETRY_DISABLED"


class TelemetryEpochError(TelemetryError):
    """An epoch operation violates epoch invariants."""

    code = "TELEMETRY_EPOCH_INVALID"


__all__ = [
    "TelemetryDisabledError",
    "TelemetryEpochError",
    "TelemetryError",
    "TelemetryKeyError",
    "TelemetryValidationError",
    "TelemetryWriteError",
]
