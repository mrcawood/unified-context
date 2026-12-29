"""Bash shell-history snapshot adapter (``firstparty.bash-history``).

Reads opt-in read-only snapshot files under a configured directory.  Only
top-level regular non-dot files ending in ``.bash_history`` are read; the
adapter never opens a live host shell-history path.  The parsing contract is
documented in ``docs/ADAPTER-AUTHORING.md``:

* one non-empty line is one command record;
* a line beginning with ``#`` is a timestamp marker and must be exactly
  ``#<non-negative-decimal-epoch>``; invalid, consecutive, or dangling
  timestamp lines fail closed;
* a timestamp applies to the next command, and timestamps are converted to
  UTC ISO-8601;
* every non-empty physical line is a separate command; multi-line history
  entries are not reconstructed and a trailing backslash stays part of the
  command; and
* no exit status, duration, working directory, or host is invented.
"""

from __future__ import annotations

from unified_context_core.connectors.base import CancellationToken

from .contract import ADAPTER_VERSION
from .shell_history import (
    HistoryRecord,
    ShellHistoryAdapter,
    _DIGITS_RE,
    epoch_to_utc_iso,
)

CONNECTOR_ID = "firstparty.bash-history"
CONNECTOR_VERSION = ADAPTER_VERSION
SNAPSHOT_SUFFIX = ".bash_history"

REASON_RECORD_INVALID = "BASH_HISTORY_RECORD_INVALID"
REASON_LAYOUT_INVALID = "BASH_HISTORY_LAYOUT_INVALID"


class BashHistoryAdapter(ShellHistoryAdapter):
    """Read-only bash-history snapshot adapter for ``kind: session``."""

    connector_id = CONNECTOR_ID
    version = CONNECTOR_VERSION
    file_suffix = SNAPSHOT_SUFFIX
    shell_name = "bash"
    label = "bash history"
    reason_record_invalid = REASON_RECORD_INVALID
    reason_layout_invalid = REASON_LAYOUT_INVALID
    identifier_session_kind = "bash_history_session"
    identifier_file_kind = "bash_history_file"
    identifier_line_kind = "bash_history_line"

    def _parse_records(
        self,
        raw: bytes,
        *,
        field_name: str,
        source_instance: str,
        cancellation: CancellationToken,
    ) -> tuple[HistoryRecord, ...]:
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise self._error(
                "bash history snapshot is not valid UTF-8",
                reason=REASON_RECORD_INVALID,
                field_name=field_name,
                source_instance=source_instance,
            ) from None
        records: list[HistoryRecord] = []
        pending_timestamp: str | None = None
        pending_line: int | None = None
        for line_number, raw_line in enumerate(text.split("\n"), 1):
            cancellation.check()
            line = raw_line[:-1] if raw_line.endswith("\r") else raw_line
            if not line.strip():
                continue
            line_field = f"{field_name}.lines[{line_number}]"
            if line.startswith("#"):
                timestamp_text = line[1:]
                if (
                    not timestamp_text
                    or _DIGITS_RE.fullmatch(timestamp_text) is None
                ):
                    raise self._error(
                        "bash history timestamp line is invalid",
                        reason=REASON_RECORD_INVALID,
                        field_name=line_field,
                        source_instance=source_instance,
                    )
                if pending_timestamp is not None:
                    raise self._error(
                        "bash history timestamp line is repeated",
                        reason=REASON_RECORD_INVALID,
                        field_name=line_field,
                        source_instance=source_instance,
                    )
                pending_timestamp = epoch_to_utc_iso(
                    timestamp_text,
                    field_name=line_field,
                    source_instance=source_instance,
                    error=self._error(
                        "bash history timestamp line is invalid",
                        reason=REASON_RECORD_INVALID,
                        field_name=line_field,
                        source_instance=source_instance,
                    ),
                )
                pending_line = line_number
                continue
            timestamp = pending_timestamp
            pending_timestamp = None
            pending_line = None
            records.append(
                HistoryRecord(
                    index=len(records),
                    line_number=line_number,
                    timestamp=timestamp,
                    command=line,
                )
            )
        if pending_timestamp is not None:
            raise self._error(
                "bash history timestamp line has no command",
                reason=REASON_RECORD_INVALID,
                field_name=f"{field_name}.lines[{pending_line}]",
                source_instance=source_instance,
            )
        return tuple(records)


__all__ = [
    "CONNECTOR_ID",
    "CONNECTOR_VERSION",
    "SNAPSHOT_SUFFIX",
    "REASON_LAYOUT_INVALID",
    "REASON_RECORD_INVALID",
    "BashHistoryAdapter",
]
