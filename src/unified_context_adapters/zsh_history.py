"""zsh shell-history snapshot adapter (``firstparty.zsh-history``).

Reads opt-in read-only snapshot files under a configured directory.  Only
top-level regular non-dot files ending in ``.zsh_history`` are read; the
adapter never opens a live host shell-history path.  The parsing contract is
documented in ``docs/ADAPTER-AUTHORING.md``:

* zsh extended history records ``: <start_epoch>:<elapsed>;<command>`` are
  parsed, and plain one-command-per-line records are also supported;
* a physical line ending in a backslash continues the current record on the
  next line; the trailing backslash is removed and the joined newline is kept
  in the command (zsh escaped-newline behavior), and a dangling continuation
  fails closed;
* zsh metafied bytes (``0x83`` followed by the byte XOR ``0x20``) are decoded
  before screening when the raw bytes are not already valid UTF-8;
* missing timestamps remain null, and no exit status, working directory, or
  session boundary is invented.
"""

from __future__ import annotations

import re

from unified_context_core.connectors.base import CancellationToken

from .contract import ADAPTER_VERSION
from .shell_history import (
    HistoryRecord,
    ShellHistoryAdapter,
    _DIGITS_RE,
    epoch_to_utc_iso,
)

CONNECTOR_ID = "firstparty.zsh-history"
CONNECTOR_VERSION = ADAPTER_VERSION
SNAPSHOT_SUFFIX = ".zsh_history"

REASON_RECORD_INVALID = "ZSH_HISTORY_RECORD_INVALID"
REASON_LAYOUT_INVALID = "ZSH_HISTORY_LAYOUT_INVALID"

_EXTENDED_HEADER_RE = re.compile(r"^: ([0-9]+):([0-9]+);")
_ZSH_META = 0x83


class ZshHistoryAdapter(ShellHistoryAdapter):
    """Read-only zsh-history snapshot adapter for ``kind: session``."""

    connector_id = CONNECTOR_ID
    version = CONNECTOR_VERSION
    file_suffix = SNAPSHOT_SUFFIX
    shell_name = "zsh"
    label = "zsh history"
    reason_record_invalid = REASON_RECORD_INVALID
    reason_layout_invalid = REASON_LAYOUT_INVALID
    identifier_session_kind = "zsh_history_session"
    identifier_file_kind = "zsh_history_file"
    identifier_line_kind = "zsh_history_line"

    def _decode_record_bytes(
        self,
        data: bytes,
        *,
        field_name: str,
        source_instance: str,
    ) -> str:
        # Decode at UTF-8 character boundaries so raw valid UTF-8 (including
        # continuation byte 0x83) is preserved, while zsh metafied bytes
        # (0x83 followed by original byte XOR 0x20) are decoded safely in the
        # same record.
        decoded = bytearray()
        index = 0
        while index < len(data):
            byte = data[index]
            if byte == _ZSH_META:
                if index + 1 >= len(data) or data[index + 1] < 0x80:
                    raise self._error(
                        "zsh history snapshot has malformed metafied bytes",
                        reason=REASON_RECORD_INVALID,
                        field_name=field_name,
                        source_instance=source_instance,
                    )
                decoded.append(data[index + 1] ^ 0x20)
                index += 2
                continue
            if byte < 0x80:
                sequence_length = 1
            elif 0xC2 <= byte <= 0xDF:
                sequence_length = 2
            elif 0xE0 <= byte <= 0xEF:
                sequence_length = 3
            elif 0xF0 <= byte <= 0xF4:
                sequence_length = 4
            else:
                raise self._error(
                    "zsh history snapshot is not valid UTF-8",
                    reason=REASON_RECORD_INVALID,
                    field_name=field_name,
                    source_instance=source_instance,
                )
            chunk = data[index : index + sequence_length]
            if len(chunk) != sequence_length:
                raise self._error(
                    "zsh history snapshot is not valid UTF-8",
                    reason=REASON_RECORD_INVALID,
                    field_name=field_name,
                    source_instance=source_instance,
                )
            try:
                chunk.decode("utf-8")
            except UnicodeDecodeError:
                raise self._error(
                    "zsh history snapshot is not valid UTF-8",
                    reason=REASON_RECORD_INVALID,
                    field_name=field_name,
                    source_instance=source_instance,
                ) from None
            decoded.extend(chunk)
            index += sequence_length
        try:
            return bytes(decoded).decode("utf-8")
        except UnicodeDecodeError:
            raise self._error(
                "zsh history snapshot is not valid UTF-8",
                reason=REASON_RECORD_INVALID,
                field_name=field_name,
                source_instance=source_instance,
            ) from None

    def _parse_records(
        self,
        raw: bytes,
        *,
        field_name: str,
        source_instance: str,
        cancellation: CancellationToken,
    ) -> tuple[HistoryRecord, ...]:
        logical_lines: list[tuple[int, bytes]] = []
        physical_lines = raw.split(b"\n")
        if physical_lines and physical_lines[-1] == b"":
            physical_lines.pop()
        buffer: bytearray | None = None
        start_line = 0
        for line_number, physical in enumerate(physical_lines, 1):
            cancellation.check()
            if physical.endswith(b"\r"):
                physical = physical[:-1]
            if buffer is None:
                buffer = bytearray(physical)
                start_line = line_number
            else:
                buffer.append(0x0A)
                buffer.extend(physical)
            if buffer.endswith(b"\\"):
                del buffer[-1]
                continue
            logical_lines.append((start_line, bytes(buffer)))
            buffer = None
        if buffer is not None:
            raise self._error(
                "zsh history multiline continuation is incomplete",
                reason=REASON_RECORD_INVALID,
                field_name=f"{field_name}.lines[{start_line}]",
                source_instance=source_instance,
            )

        records: list[HistoryRecord] = []
        for logical_line, data in logical_lines:
            cancellation.check()
            line_field = f"{field_name}.lines[{logical_line}]"
            text = self._decode_record_bytes(
                data,
                field_name=line_field,
                source_instance=source_instance,
            )
            if not text.strip():
                continue
            timestamp: str | None = None
            if text.startswith(": "):
                match = _EXTENDED_HEADER_RE.match(text)
                if match is None:
                    raise self._error(
                        "zsh extended history header is invalid",
                        reason=REASON_RECORD_INVALID,
                        field_name=line_field,
                        source_instance=source_instance,
                    )
                timestamp_text, elapsed_text = match.group(1), match.group(2)
                command = text[match.end() :]
                if _DIGITS_RE.fullmatch(elapsed_text) is None:
                    raise self._error(
                        "zsh extended history elapsed value is invalid",
                        reason=REASON_RECORD_INVALID,
                        field_name=line_field,
                        source_instance=source_instance,
                    )
                try:
                    elapsed_value = int(elapsed_text)
                except ValueError:
                    raise self._error(
                        "zsh extended history elapsed value is invalid",
                        reason=REASON_RECORD_INVALID,
                        field_name=line_field,
                        source_instance=source_instance,
                    ) from None
                if elapsed_value < 0 or elapsed_value > 2**63 - 1:
                    raise self._error(
                        "zsh extended history elapsed value is invalid",
                        reason=REASON_RECORD_INVALID,
                        field_name=line_field,
                        source_instance=source_instance,
                    )
                timestamp = epoch_to_utc_iso(
                    timestamp_text,
                    field_name=line_field,
                    source_instance=source_instance,
                    error=self._error(
                        "zsh extended history timestamp is invalid",
                        reason=REASON_RECORD_INVALID,
                        field_name=line_field,
                        source_instance=source_instance,
                    ),
                )
            else:
                command = text
            if not command.strip():
                continue
            records.append(
                HistoryRecord(
                    index=len(records),
                    line_number=logical_line,
                    timestamp=timestamp,
                    command=command,
                )
            )
        return tuple(records)


__all__ = [
    "CONNECTOR_ID",
    "CONNECTOR_VERSION",
    "SNAPSHOT_SUFFIX",
    "REASON_LAYOUT_INVALID",
    "REASON_RECORD_INVALID",
    "ZshHistoryAdapter",
]
