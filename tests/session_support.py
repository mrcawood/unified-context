"""Synthetic fixtures for archive projection and session enablement tests.

Everything here is synthetic and temporary; no live archive, raw export, host
path, or production config is read or copied into the repository.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path

CITATION_FIXTURE = {
    "schema_version": "1.0.0",
    "kind": "archive-citation-decision",
    "decision_id": "archive-citation",
    "status": "ACCEPTED",
    "recorded_at": "2026-12-25T00:00:00+00:00",
    "recorded_by": "operator",
    "scheme": [
        "manifest_path",
        "shard_sha256",
        "record_id",
        "shard_path",
    ],
    "citation_format": (
        "manifest_path#sha256=<manifest_sha256>;"
        "shard_path#sha256=<shard_sha256>;record=<record_id>;turn=<turn_id>"
    ),
    "scope": "synthetic tests",
    "source": "synthetic decision record",
}

SECRET_TITLE_MARKER = "SYNTHETIC_TITLE_MARKER_7c1"
SECRET_BODY_MARKER = "SYNTHETIC_BODY_MARKER_7c1"


def _content_hash(turns: list[dict[str, object]]) -> str:
    digest = hashlib.sha256()
    for turn in turns:
        digest.update(str(turn["role"]).encode("utf-8"))
        digest.update(b"\0")
        digest.update(str(turn["text"]).encode("utf-8"))
        digest.update(b"\0")
    return digest.hexdigest()


def _record(
    *,
    source_id: str,
    title: str,
    turns: list[dict[str, object]],
    create_time: str,
) -> dict[str, object]:
    roles: dict[str, int] = {}
    user_chars = 0
    assistant_chars = 0
    for turn in turns:
        role = str(turn["role"])
        roles[role] = roles.get(role, 0) + 1
        if role == "user":
            user_chars += len(str(turn["text"]))
        elif role == "assistant":
            assistant_chars += len(str(turn["text"]))
    return {
        "schema_version": "conversation-archive-v1",
        "source_id": source_id,
        "title": title,
        "create_time": create_time,
        "update_time": create_time,
        "turn_count": roles.get("user", 0) + roles.get("assistant", 0),
        "user_text_chars": user_chars,
        "assistant_text_chars": assistant_chars,
        "text_chars": user_chars + assistant_chars,
        "content_hash": _content_hash(turns),
        "current_node": str(turns[-1]["turn_id"]),
        "attachments": [],
        "has_code": 0,
        "is_archived": False,
        "is_starred": False,
        "memory_scope": None,
        "realm": "personal",
        "source": "chatgpt_export",
        "turns": turns,
    }


def synthetic_conversations(*, include_excluded: bool = True) -> list[dict[str, object]]:
    long_user = (
        f"{SECRET_BODY_MARKER} Synthetic planning conversation about roadmap, "
        "decision, architecture, and acceptance criteria. "
    ) + ("Synthetic planning context detail. " * 8)
    eligible_one = _record(
        source_id="conv-eligible-001",
        title=f"{SECRET_TITLE_MARKER} Eligible One",
        create_time="2025-01-02T03:04:05+00:00",
        turns=[
            {
                "turn_id": "conv-eligible-001-u1",
                "role": "user",
                "text": long_user,
                "content_type": "text",
                "create_time": "2025-01-02T03:04:05+00:00",
                "parent_id": None,
            },
            {
                "turn_id": "conv-eligible-001-a1",
                "role": "assistant",
                "text": "Synthetic planning answer about projection rollback.",
                "content_type": "text",
                "create_time": "2025-01-02T03:05:05+00:00",
                "parent_id": "conv-eligible-001-u1",
            },
        ],
    )
    code_record = _record(
        source_id="conv-eligible-002",
        title="Synthetic Eligible Code Two",
        create_time="2025-01-03T03:04:05+00:00",
        turns=[
            {
                "turn_id": "conv-eligible-002-u1",
                "role": "user",
                "text": "Synthetic code question:\n```python\ndef synthetic(): return 'ok'\n```",
                "content_type": "text",
                "create_time": "2025-01-03T03:04:05+00:00",
                "parent_id": None,
            },
            {
                "turn_id": "conv-eligible-002-a1",
                "role": "assistant",
                "text": "Synthetic code answer about tombstone canary checks.",
                "content_type": "text",
                "create_time": "2025-01-03T03:05:05+00:00",
                "parent_id": "conv-eligible-002-u1",
            },
        ],
    )
    code_record["has_code"] = 1
    records = [eligible_one, code_record]
    if include_excluded:
        records.append(
            _record(
                source_id="conv-excluded-003",
                title="Synthetic Excluded Short Three",
                create_time="2025-01-04T03:04:05+00:00",
                turns=[
                    {
                        "turn_id": "conv-excluded-003-u1",
                        "role": "user",
                        "text": "Synthetic short question about widgets.",
                        "content_type": "text",
                        "create_time": "2025-01-04T03:04:05+00:00",
                        "parent_id": None,
                    },
                    {
                        "turn_id": "conv-excluded-003-a1",
                        "role": "assistant",
                        "text": "Synthetic short answer about widgets.",
                        "content_type": "text",
                        "create_time": "2025-01-04T03:05:05+00:00",
                        "parent_id": "conv-excluded-003-u1",
                    },
                ],
            )
        )
    return records


def write_archive(
    root: Path,
    *,
    records: list[dict[str, object]] | None = None,
    shard_count: int = 1,
) -> dict[str, object]:
    root.mkdir(parents=True, exist_ok=True)
    canonical = root / "canonical"
    canonical.mkdir(parents=True, exist_ok=True)
    if records is None:
        records = synthetic_conversations()
    if shard_count < 1:
        raise ValueError("shard_count must be positive")
    shards_payload = []
    for shard_index in range(shard_count):
        shard_records = records[shard_index::shard_count]
        shard_path = f"canonical/conversations-{shard_index:03d}.jsonl"
        data = "".join(
            json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n"
            for record in shard_records
        ).encode("utf-8")
        (root / shard_path).write_bytes(data)
        shards_payload.append(
            {
                "file": shard_path,
                "sha256": hashlib.sha256(data).hexdigest(),
                "records": len(shard_records),
            }
        )
    roles: dict[str, int] = {}
    user_turns = assistant_turns = context_turns = total_turns = 0
    attachments = 0
    for record in records:
        for turn in record["turns"]:
            role = str(turn["role"])
            roles[role] = roles.get(role, 0) + 1
            total_turns += 1
            if role == "user":
                user_turns += 1
            elif role == "assistant":
                assistant_turns += 1
            elif role == "context":
                context_turns += 1
        attachments += len(record.get("attachments", []) or [])
    manifest = {
        "schema_version": "conversation-archive-v1",
        "generated_at": "2026-01-02T00:00:00+00:00",
        "generator": "synthetic-fixture",
        "realm": "personal",
        "source": "chatgpt_export",
        "source_export": {
            "bytes": 0,
            "path": "synthetic-export.zip",
            "sha256": "1" * 64,
        },
        "counts": {
            "assistant_turns": assistant_turns,
            "attachments_referenced": attachments,
            "attachments_resolved": attachments,
            "attachments_unresolved": 0,
            "canonical_conversations": len(records),
            "context_turns": context_turns,
            "duplicate_source_ids": 0,
            "raw_conversations": len(records),
            "roles": roles,
            "skipped_missing_id": 0,
            "turns_total": total_turns,
            "user_turns": user_turns,
        },
        "duplicate_source_ids": [],
        "shards": shards_payload,
    }
    (root / "manifest.json").write_text(
        json.dumps(manifest, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )
    return manifest


def write_config(
    tmp_path: Path,
    *,
    sessions: dict[str, object] | None = None,
    sources: list[dict[str, object]] | None = None,
) -> Path:
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    kb_root = tmp_path / "kb"
    kb_root.mkdir(exist_ok=True)
    config = {
        "config_version": "1.0.0",
        "silo": "silo-a",
        "index": {"path": "../index/context_index.db"},
        "sources": sources
        if sources is not None
        else [{"id": "kb-main", "kind": "kb", "root": str(kb_root)}],
        "policy_scopes": {"default": {"builtin": "generic-v1"}},
        "default_policy_ref": "default",
        "limits": {"default_limit": 10, "max_limit": 50},
        "sessions": sessions
        if sessions is not None
        else {
            "enabled": False,
            "tombstones_path": "../session/tombstones.json",
        },
        "runtime": {"read_only": True, "allow_source_sync": False, "log_content": False},
    }
    path = cfg_dir / "config.json"
    path.write_text(json.dumps(config, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    return path


def write_citation_record(path: Path) -> Path:
    path.write_text(
        json.dumps(CITATION_FIXTURE, sort_keys=True, indent=2) + "\n", encoding="utf-8"
    )
    return path


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def write_signing_key(directory: Path, name: str = "report-signing.key") -> Path:
    """Create an operator-private HMAC key file for synthetic tests."""

    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_bytes(os.urandom(32).hex().encode("utf-8"))
    os.chmod(path, 0o600)
    return path
