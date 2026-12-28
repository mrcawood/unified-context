"""Content-free telemetry event log, sinks, fingerprints, and soak queries."""

from .eligibility import (
    ELIGIBLE_GOLDEN_STATUSES,
    evaluate_soak_eligibility,
    exclusion_category,
    shadow_eligibility,
)
from .errors import (
    TelemetryDisabledError,
    TelemetryEpochError,
    TelemetryError,
    TelemetryKeyError,
    TelemetryValidationError,
    TelemetryWriteError,
)
from .fingerprint import (
    KEY_BYTES,
    TelemetryKeyRing,
    fingerprint_query,
    load_key_ring,
)
from .metrics import (
    METRIC_FAMILIES,
    export_prometheus,
    render_prometheus,
)
from .schema import (
    TELEMETRY_SCHEMA_VERSION,
    make_event,
    normalize_query_text,
    validate_eval_queries,
    validate_eval_query,
    validate_event,
)
from .sink import (
    NullTelemetrySink,
    SQLiteTelemetrySink,
    TelemetrySink,
    build_telemetry_sink,
    telemetry_config_health,
)
from .store import (
    TELEMETRY_DB_SCHEMA_VERSION,
    TelemetryStore,
)

__all__ = [
    "ELIGIBLE_GOLDEN_STATUSES",
    "KEY_BYTES",
    "METRIC_FAMILIES",
    "NullTelemetrySink",
    "SQLiteTelemetrySink",
    "TELEMETRY_DB_SCHEMA_VERSION",
    "TELEMETRY_SCHEMA_VERSION",
    "TelemetryDisabledError",
    "TelemetryEpochError",
    "TelemetryError",
    "TelemetryKeyError",
    "TelemetryKeyRing",
    "TelemetrySink",
    "TelemetryStore",
    "TelemetryValidationError",
    "TelemetryWriteError",
    "build_telemetry_sink",
    "evaluate_soak_eligibility",
    "exclusion_category",
    "export_prometheus",
    "fingerprint_query",
    "load_key_ring",
    "make_event",
    "normalize_query_text",
    "render_prometheus",
    "shadow_eligibility",
    "telemetry_config_health",
    "validate_eval_queries",
    "validate_eval_query",
    "validate_event",
]
