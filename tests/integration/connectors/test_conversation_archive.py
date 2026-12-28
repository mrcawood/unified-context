"""Conversation archive connector fixtures-only rehearsal tests.

All tests use committed synthetic fixtures or temporary copies.  No test
reads a raw export directory or a production archive.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import socket

import pytest

from unified_context_core.connectors import base
from unified_context_core.connectors.conversation_archive import (
    ARCHIVE_SCHEMA_VERSION,
    ArchiveCitation,
    ConversationArchiveConnector,
)
from unified_context_core.connectors.registry import (
    builtin_connector_registry,
    collect_source,
)
from unified_context_core.conformance.runner import load_profile
from unified_context_core.errors import CoreError
from unified_context_core.identity import parse_uri, SessionURI, TurnURI
from unified_context_core.models import (
    CoreConfig,
    IndexConfig,
    LimitsConfig,
    PolicyConfig,
    SessionConfig,
    SourceConfig,
)
from unified_context_core.sessions.reconciliation import TombstoneReconciler
from unified_context_core.sessions.tombstones import TombstoneStore
from unified_context_core.storage.activation import SQLiteActivation
from unified_context_core.storage.build_planner import (
    StorageBuildPlanner,
    metadata_for_plan,
)
from unified_context_core.storage.sqlite import (
    SQLiteIndexReader,
    SQLiteIndexWriter,
    file_sha256,
)

FIXED_OBSERVED_AT = "2026-01-02T00:00:00+00:00"
CONVERSATION_ONE_HASH = (
    "0c61085da0cdd613f0e0b2951636c0c97c5d80e98f8a2b465dd1bf03b68f5bbb"
)
CONVERSATION_TWO_HASH = (
    "339729cd6a79da58288daa970f611000fd81ad1a666eea75818f5dcd167fef5e"
)


def _archive_fixture(repo_root: Path) -> Path:
    return repo_root / "conformance" / "fixtures" / "archive"


def _copy_archive(repo_root: Path, tmp_path: Path) -> Path:
    target = tmp_path / "archive"
    shutil.copytree(_archive_fixture(repo_root), target)
    return target


def _collect(root: Path, *, silo: str = "silo-a", tombstones=None):
    policy = load_profile("generic-v1").policy
    source = SourceConfig(id="archive-main", kind="session", root=root)
    return collect_source(
        source,
        silo=silo,
        policy=policy,
        limits=LimitsConfig(),
        tombstones=tombstones,
    )


def _source(root: Path) -> SourceConfig:
    return SourceConfig(id="archive-main", kind="session", root=root)


def _config(work: Path, root: Path) -> CoreConfig:
    return CoreConfig(
        config_version="1.0.0",
        silo="silo-a",
        index=IndexConfig(path=work / "context_index.db"),
        sources=(_source(root),),
        policy_scopes={"default": PolicyConfig(builtin="generic-v1")},
        default_policy_ref="default",
        sessions=SessionConfig(
            enabled=False,
            tombstones_path=work / "tombstones.json",
            authorized_silos=("silo-a",),
        ),
    )


def _build_generation(profile, batch, work: Path, build_id: str, config: CoreConfig):
    planner = StorageBuildPlanner(silo="silo-a")
    plan = planner.plan((), (batch,))
    metadata = metadata_for_plan(
        build_id=build_id,
        built_at=FIXED_OBSERVED_AT,
        config=config,
        policy_fingerprint=profile.policy.describe().fingerprint,
        plan=plan,
        documents=(),
        turns=plan.turns,
    )
    generation = work / "generations" / build_id
    receipt = SQLiteIndexWriter(policy=profile.policy).build(
        plan, (), plan.turns, metadata, generation
    )
    return Path(receipt.index_path)


def _write_shard_and_manifest(
    root: Path,
    manifest: dict,
    records_by_shard: dict[str, list[dict]],
) -> None:
    for relative, records in records_by_shard.items():
        lines = "".join(
            json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n"
            for record in records
        )
        data = lines.encode("utf-8")
        shard_path = root / relative
        shard_path.parent.mkdir(parents=True, exist_ok=True)
        shard_path.write_bytes(data)
        digest = hashlib.sha256(data).hexdigest()
        for shard in manifest["shards"]:
            if shard["file"] == relative:
                shard["records"] = len(records)
                shard["sha256"] = digest
    (root / "manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n"
    )


def _manifest(root: Path) -> dict:
    return json.loads((root / "manifest.json").read_text(encoding="utf-8"))


def _records(root: Path, relative: str) -> list[dict]:
    return [
        json.loads(line)
        for line in (root / relative).read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def test_connector_descriptor_declares_no_network_or_mutation() -> None:
    connector = ConversationArchiveConnector()
    descriptor = connector.describe()
    assert descriptor.id == "builtin.conversation-archive"
    assert descriptor.source_kinds == ("session",)
    assert descriptor.turn_schema_versions == ("1.0.0",)
    assert descriptor.document_schema_versions == ("1.0.0",)
    assert descriptor.network_access is False
    assert descriptor.mutates_sources is False
    registry = builtin_connector_registry()
    assert "builtin.conversation-archive" in registry.ids()
    assert isinstance(
        registry.resolve("builtin.conversation-archive"),
        ConversationArchiveConnector,
    )


def test_connector_network_guard_is_enforced_during_collection(
    repo_root: Path,
) -> None:
    archive = _archive_fixture(repo_root)
    with pytest.raises(base.NetworkAccessViolation):
        with base.network_guard(False):
            try:
                socket.create_connection(("127.0.0.1", 9), timeout=0.01)
            except OSError:
                raise
    batch = _collect(archive)
    assert batch.stats["network_attempts"] == 0


def test_fixture_projection_maps_sessions_turns_hashes_and_citations(
    repo_root: Path,
) -> None:
    archive = _archive_fixture(repo_root)
    manifest_bytes = (archive / "manifest.json").read_bytes()
    manifest_sha256 = hashlib.sha256(manifest_bytes).hexdigest()
    manifest = json.loads(manifest_bytes)
    batch = _collect(archive)

    assert batch.mode == "FULL_SNAPSHOT"
    assert batch.documents == ()
    assert len(batch.session_states) == 2
    assert len(batch.turns) == 6
    assert batch.warnings == ()
    assert batch.state.watermark == manifest_sha256
    assert batch.state.checkpoint_fingerprint is not None
    assert len(batch.state.checkpoint_fingerprint) == 64
    assert batch.state.dirty is False
    assert batch.state.resolved_revision is None
    assert batch.stats["manifest_sha256"] == manifest_sha256
    assert batch.stats["shards"] == 2
    assert batch.stats["conversations"] == 2
    assert batch.stats["turns"] == 6

    states = {state.session_id: state for state in batch.session_states}
    assert set(states) == {"archive-conv-001", "archive-conv-002"}
    assert states["archive-conv-001"].turn_count == 4
    assert states["archive-conv-002"].turn_count == 2
    assert states["archive-conv-001"].content_sha256 == CONVERSATION_ONE_HASH
    assert states["archive-conv-002"].content_sha256 == CONVERSATION_TWO_HASH
    assert states["archive-conv-001"].source_revision == manifest_sha256
    assert states["archive-conv-001"].complete is True
    assert states["archive-conv-001"].producer_id == "archive-main"

    by_session: dict[str, list] = {}
    for turn in batch.turns:
        parsed = parse_uri(turn.uri)
        assert isinstance(parsed, TurnURI)
        parsed_session = parse_uri(turn.session_uri)
        assert isinstance(parsed_session, SessionURI)
        assert turn.session_uri == f"ucsession:v1:silo-a:{turn.session_id}"
        assert turn.legacy_aliases == ()
        assert "session://" not in turn.uri
        assert "session://" not in turn.session_uri
        assert all("session://" not in alias for alias in turn.legacy_aliases)
        by_session.setdefault(turn.session_id, []).append(turn)

    assert [turn.uri for turn in by_session["archive-conv-001"]] == [
        "ucturn:v1:silo-a:archive-conv-001:id=node-001-u1",
        "ucturn:v1:silo-a:archive-conv-001:id=node-001-a1",
        "ucturn:v1:silo-a:archive-conv-001:id=node-001-u2",
        "ucturn:v1:silo-a:archive-conv-001:id=node-001-a2",
    ]
    parsed_first = parse_uri(by_session["archive-conv-001"][0].uri)
    assert isinstance(parsed_first, TurnURI)
    assert parsed_first.turn_id == "node-001-u1"
    assert parsed_first.turn_index is None
    first = by_session["archive-conv-001"][0]
    assert first.turn_id == "node-001-u1"
    assert first.content_sha256 == CONVERSATION_ONE_HASH
    assert first.prompt == "Synthetic question about alpha widget indexing."
    assert first.summary == ""
    assistant = by_session["archive-conv-001"][1]
    assert assistant.prompt == ""
    assert assistant.summary == (
        "Synthetic answer describing the alpha widget retrieval contract."
    )
    assert assistant.content_sha256 == CONVERSATION_ONE_HASH
    identifiers = {(item.kind, item.value) for item in first.identifiers}
    assert ("archive_record_id", "archive-conv-001") in identifiers
    assert ("archive_turn_id", "node-001-u1") in identifiers
    assert ("turn_id", "node-001-u1") in identifiers
    citations = [
        item.value
        for item in first.identifiers
        if item.kind == "archive_citation"
    ]
    assert len(citations) == 1
    citation = citations[0]
    shard = next(
        item for item in manifest["shards"]
        if item["file"] == "canonical/conversations-000.jsonl"
    )
    assert f"manifest.json#sha256={manifest_sha256}" in citation
    assert f"canonical/conversations-000.jsonl#sha256={shard['sha256']}" in citation
    assert "record=archive-conv-001" in citation
    assert "turn=node-001-u1" in citation
    # D7 helper has explicit fields and a round-trippable formatter.
    helper = ArchiveCitation(
        manifest_path="manifest.json",
        manifest_sha256=manifest_sha256,
        shard_path="canonical/conversations-000.jsonl",
        shard_sha256=shard["sha256"],
        record_id="archive-conv-001",
        turn_id="node-001-u1",
    )
    assert helper.format() == citation
    assert helper.to_dict()["record_id"] == "archive-conv-001"


def test_revision_pin_tracks_manifest_sha256(repo_root: Path, tmp_path: Path) -> None:
    archive = _copy_archive(repo_root, tmp_path)
    first = _collect(archive)
    first_manifest_sha = hashlib.sha256(
        (archive / "manifest.json").read_bytes()
    ).hexdigest()
    assert first.state.watermark == first_manifest_sha
    # Same manifest semantics, different bytes -> different revision pin.
    original = (archive / "manifest.json").read_text(encoding="utf-8")
    (archive / "manifest.json").write_text(original + "\n", encoding="utf-8")
    second_manifest_bytes = (archive / "manifest.json").read_bytes()
    second_manifest_sha = hashlib.sha256(second_manifest_bytes).hexdigest()
    assert second_manifest_sha != first_manifest_sha
    second = _collect(archive)
    assert second.state.watermark == second_manifest_sha
    assert second.state.checkpoint_fingerprint != first.state.checkpoint_fingerprint
    assert second.turns[0].uri == first.turns[0].uri
    assert second.turns[0].content_sha256 == first.turns[0].content_sha256
    assert (
        second.session_states[0].source_revision == second_manifest_sha
    )
    # The manifest sha256 is part of every fielded D7 citation.
    assert any(
        item.kind == "archive_citation"
        and f"manifest.json#sha256={second_manifest_sha}" in item.value
        for item in second.turns[0].identifiers
    )


@pytest.mark.parametrize(
    ("mutation", "expected_reason"),
    [
        ("missing_manifest", "MANIFEST_MISSING"),
        ("invalid_json", "MANIFEST_INVALID"),
        ("wrong_schema", "ARCHIVE_SCHEMA_UNSUPPORTED"),
        ("shard_hash_mismatch", "SHARD_HASH_MISMATCH"),
        ("shard_record_count_mismatch", "SHARD_RECORD_COUNT_MISMATCH"),
        ("manifest_count_mismatch", "MANIFEST_COUNT_MISMATCH"),
        ("manifest_turn_count_mismatch", "MANIFEST_COUNT_MISMATCH"),
        ("duplicate_conversation_id", "AMBIGUOUS_ARCHIVE_ID"),
        ("duplicate_turn_id", "DUPLICATE_ARCHIVE_TURN_ID"),
        ("invalid_content_hash", "ARCHIVE_CONTENT_HASH_INVALID"),
        ("content_hash_mismatch", "ARCHIVE_CONTENT_HASH_MISMATCH"),
        ("duplicate_shard_path", "DUPLICATE_SHARD_PATH"),
        ("manifest_assistant_turns_mismatch", "MANIFEST_COUNT_MISMATCH"),
        ("manifest_user_turns_mismatch", "MANIFEST_COUNT_MISMATCH"),
        ("manifest_context_turns_mismatch", "MANIFEST_COUNT_MISMATCH"),
        ("manifest_roles_mismatch", "MANIFEST_COUNT_MISMATCH"),
        ("manifest_duplicate_count_mismatch", "MANIFEST_COUNT_MISMATCH"),
        ("manifest_duplicate_list_mismatch", "MANIFEST_COUNT_MISMATCH"),
        ("manifest_attachment_count_mismatch", "MANIFEST_COUNT_MISMATCH"),
        ("record_turn_count_mismatch", "ARCHIVE_RECORD_METADATA_MISMATCH"),
        ("record_text_chars_mismatch", "ARCHIVE_RECORD_METADATA_MISMATCH"),
        ("record_assistant_chars_mismatch", "ARCHIVE_RECORD_METADATA_MISMATCH"),
        ("record_user_chars_mismatch", "ARCHIVE_RECORD_METADATA_MISMATCH"),
        ("turn_id_separator_injection", "ARCHIVE_RECORD_INVALID"),
        ("record_id_separator_injection", "ARCHIVE_RECORD_INVALID"),
        ("invalid_attachment", "ARCHIVE_RECORD_INVALID"),
    ],
)
def test_manifest_and_shard_fail_closed(
    repo_root: Path,
    tmp_path: Path,
    mutation: str,
    expected_reason: str,
) -> None:
    archive = _copy_archive(repo_root, tmp_path)
    manifest = _manifest(archive)
    if mutation == "missing_manifest":
        (archive / "manifest.json").unlink()
    elif mutation == "invalid_json":
        (archive / "manifest.json").write_text("{not-json", encoding="utf-8")
    elif mutation == "wrong_schema":
        manifest["schema_version"] = "conversation-archive-v2"
        (archive / "manifest.json").write_text(json.dumps(manifest))
    elif mutation == "shard_hash_mismatch":
        shard = archive / "canonical" / "conversations-000.jsonl"
        shard.write_text(shard.read_text() + "\n", encoding="utf-8")
    elif mutation == "shard_record_count_mismatch":
        # Manifest self-consistent (records sum equals counts) but shard lines
        # disagree with the declared per-shard record count.
        manifest["shards"][0]["records"] = 2
        manifest["counts"]["canonical_conversations"] = 3
        (archive / "manifest.json").write_text(
            json.dumps(manifest, indent=2, sort_keys=True) + "\n"
        )
    elif mutation == "manifest_count_mismatch":
        manifest["counts"]["canonical_conversations"] = 5
        (archive / "manifest.json").write_text(json.dumps(manifest))
    elif mutation == "manifest_turn_count_mismatch":
        manifest["counts"]["turns_total"] = 99
        (archive / "manifest.json").write_text(json.dumps(manifest))
    elif mutation == "duplicate_conversation_id":
        first = _records(archive, "canonical/conversations-000.jsonl")[0]
        _write_shard_and_manifest(
            archive,
            manifest,
            {
                "canonical/conversations-000.jsonl": [first],
                "canonical/conversations-001.jsonl": [dict(first)],
            },
        )
        manifest = _manifest(archive)
        manifest["counts"]["turns_total"] = 8
        (archive / "manifest.json").write_text(
            json.dumps(manifest, indent=2, sort_keys=True) + "\n"
        )
    elif mutation == "duplicate_turn_id":
        record = _records(archive, "canonical/conversations-000.jsonl")[0]
        record["turns"][1]["turn_id"] = record["turns"][0]["turn_id"]
        _write_shard_and_manifest(
            archive,
            manifest,
            {"canonical/conversations-000.jsonl": [record]},
        )
    elif mutation == "invalid_content_hash":
        record = _records(archive, "canonical/conversations-000.jsonl")[0]
        record["content_hash"] = "not-a-sha256"
        _write_shard_and_manifest(
            archive,
            manifest,
            {"canonical/conversations-000.jsonl": [record]},
        )
    elif mutation == "content_hash_mismatch":
        record = _records(archive, "canonical/conversations-000.jsonl")[0]
        # Same length and metadata, different content: shard hash is
        # recomputed but the canonical content_hash is stale.
        record["turns"][0]["text"] = record["turns"][0]["text"].replace(
            "alpha", "kappa"
        )
        _write_shard_and_manifest(
            archive,
            manifest,
            {"canonical/conversations-000.jsonl": [record]},
        )
    elif mutation == "duplicate_shard_path":
        manifest["shards"][1]["file"] = manifest["shards"][0]["file"]
        (archive / "manifest.json").write_text(json.dumps(manifest))
    elif mutation == "manifest_assistant_turns_mismatch":
        manifest["counts"]["assistant_turns"] = 999
        (archive / "manifest.json").write_text(json.dumps(manifest))
    elif mutation == "manifest_user_turns_mismatch":
        manifest["counts"]["user_turns"] = 0
        (archive / "manifest.json").write_text(json.dumps(manifest))
    elif mutation == "manifest_context_turns_mismatch":
        manifest["counts"]["context_turns"] = 1
        (archive / "manifest.json").write_text(json.dumps(manifest))
    elif mutation == "manifest_roles_mismatch":
        manifest["counts"]["roles"]["assistant"] = 999
        (archive / "manifest.json").write_text(json.dumps(manifest))
    elif mutation == "manifest_duplicate_count_mismatch":
        manifest["counts"]["duplicate_source_ids"] = 1
        (archive / "manifest.json").write_text(json.dumps(manifest))
    elif mutation == "manifest_duplicate_list_mismatch":
        manifest["duplicate_source_ids"] = ["archive-conv-001"]
        (archive / "manifest.json").write_text(json.dumps(manifest))
    elif mutation == "manifest_attachment_count_mismatch":
        manifest["counts"]["attachments_referenced"] = 1
        manifest["counts"]["attachments_resolved"] = 1
        (archive / "manifest.json").write_text(json.dumps(manifest))
    elif mutation in {
        "record_turn_count_mismatch",
        "record_text_chars_mismatch",
        "record_assistant_chars_mismatch",
        "record_user_chars_mismatch",
        "turn_id_separator_injection",
        "record_id_separator_injection",
        "invalid_attachment",
    }:
        record = _records(archive, "canonical/conversations-000.jsonl")[0]
        if mutation == "record_turn_count_mismatch":
            record["turn_count"] = 999
        elif mutation == "record_text_chars_mismatch":
            record["text_chars"] = 1
        elif mutation == "record_assistant_chars_mismatch":
            record["assistant_text_chars"] = 1
        elif mutation == "record_user_chars_mismatch":
            record["user_text_chars"] = 1
        elif mutation == "turn_id_separator_injection":
            record["turns"][0]["turn_id"] = "node;record=evil\nline"
        elif mutation == "record_id_separator_injection":
            record["source_id"] = "archive;evil"
        elif mutation == "invalid_attachment":
            record["attachments"] = [
                {"asset_pointer": "file-service://file-missing-ref"}
            ]
        _write_shard_and_manifest(
            archive,
            manifest,
            {"canonical/conversations-000.jsonl": [record]},
        )
    else:  # pragma: no cover - parametrization is exhaustive
        raise AssertionError(mutation)

    with pytest.raises(CoreError) as excinfo:
        _collect(archive)
    assert excinfo.value.reason == expected_reason


def test_raw_export_directory_is_refused_and_never_read(
    repo_root: Path, tmp_path: Path
) -> None:
    raw = tmp_path / "raw-export"
    raw.mkdir()
    (raw / "conversations-000.json").write_text(
        json.dumps([{"conversation_id": "raw-conv", "mapping": {}}])
    )
    (raw / "conversations-001.json").write_text("[]")
    with pytest.raises(CoreError) as excinfo:
        _collect(raw)
    assert excinfo.value.reason == "RAW_EXPORT_REFUSED"

    # Raw export-looking decoys adjacent to a real canonical archive are not
    # opened or mapped.
    archive = _copy_archive(repo_root, tmp_path)
    (archive / "conversations-000.json").write_text(
        json.dumps([{"conversation_id": "raw-decoy", "secret": "not-read"}])
    )
    batch = _collect(archive)
    assert {turn.session_id for turn in batch.turns} == {
        "archive-conv-001",
        "archive-conv-002",
    }
    assert all(
        "raw-decoy" not in turn.session_id
        and "raw-decoy" not in turn.prompt
        and "raw-decoy" not in turn.summary
        for turn in batch.turns
    )


def test_shard_path_traversal_and_noncanonical_paths_fail_closed(
    repo_root: Path, tmp_path: Path
) -> None:
    for index, (bad_path, reason) in enumerate(
        (
            ("../conversations-000.jsonl", "SHARD_PATH_INVALID"),
            ("conversations-000.jsonl", "SHARD_PATH_INVALID"),
            ("canonical/../conversations-000.jsonl", "SHARD_PATH_INVALID"),
            ("/canonical/conversations-000.jsonl", "SHARD_PATH_INVALID"),
            ("canonical/conversations-000.json", "SHARD_PATH_INVALID"),
        )
    ):
        archive = _copy_archive(repo_root, tmp_path / f"case-{index}")
        manifest = _manifest(archive)
        manifest["shards"][0]["file"] = bad_path
        (archive / "manifest.json").write_text(json.dumps(manifest))
        with pytest.raises(CoreError) as excinfo:
            _collect(archive)
        assert excinfo.value.reason == reason


def test_symlinked_shard_escape_is_contained(
    repo_root: Path, tmp_path: Path
) -> None:
    archive = _copy_archive(repo_root, tmp_path)
    outside = tmp_path / "outside.jsonl"
    shard = archive / "canonical" / "conversations-000.jsonl"
    shutil.copyfile(shard, outside)
    shard.unlink()
    shard.symlink_to(outside)
    with pytest.raises(CoreError) as excinfo:
        _collect(archive)
    assert excinfo.value.reason == "SOURCE_CONTAINMENT"


def test_archive_citation_rejects_separator_and_control_fields() -> None:
    valid = {
        "manifest_path": "manifest.json",
        "manifest_sha256": "0" * 64,
        "shard_path": "canonical/conversations-000.jsonl",
        "shard_sha256": "1" * 64,
        "record_id": "archive-conv-001",
        "turn_id": "node-001-u1",
    }
    ArchiveCitation(**valid)
    for field_name, value in (
        ("manifest_path", "manifest;json"),
        ("shard_path", "canonical/a#b.jsonl"),
        ("record_id", "archive=evil"),
        ("turn_id", "node\nline"),
        ("turn_id", "node;record=evil"),
    ):
        bad = dict(valid)
        bad[field_name] = value
        with pytest.raises(ValueError):
            ArchiveCitation(**bad)


def test_tombstone_store_load_errors_fail_closed(
    repo_root: Path, tmp_path: Path
) -> None:
    archive = _archive_fixture(repo_root)
    malformed = tmp_path / "malformed.json"
    malformed.write_text("{not-json", encoding="utf-8")
    malformed.chmod(0o600)
    with pytest.raises(ValueError):
        _collect(archive, tombstones=TombstoneStore(malformed))

    bad_mode = tmp_path / "bad-mode.json"
    TombstoneStore(bad_mode).add("silo-a", "archive-conv-001")
    bad_mode.chmod(0o644)
    with pytest.raises(ValueError):
        _collect(archive, tombstones=TombstoneStore(bad_mode))


def test_tombstoned_corrupt_payload_is_skipped_before_validation(
    repo_root: Path, tmp_path: Path
) -> None:
    archive = _copy_archive(repo_root, tmp_path)
    manifest = _manifest(archive)
    record = _records(archive, "canonical/conversations-000.jsonl")[0]
    record["content_hash"] = "not-a-sha256"
    record["title"] = 123
    _write_shard_and_manifest(
        archive,
        manifest,
        {"canonical/conversations-000.jsonl": [record]},
    )
    tombstones = TombstoneStore(tmp_path / "tombstones.json")
    tombstones.add("silo-a", "archive-conv-001", reason="fixture-tombstone")
    batch = _collect(archive, tombstones=tombstones)
    assert {turn.session_id for turn in batch.turns} == {"archive-conv-002"}
    assert batch.stats["tombstoned_sessions"] == 1
    assert batch.warnings == ("TOMBSTONED_SESSION_SKIPPED",)


def test_delta_mode_is_rejected_with_typed_source_mode_error(
    repo_root: Path,
) -> None:
    archive = _archive_fixture(repo_root)
    policy = load_profile("generic-v1").policy
    delta_source = SourceConfig(
        id="archive-main",
        kind="session",
        root=archive,
        options={"mode": "DELTA"},
    )
    with pytest.raises(CoreError) as excinfo:
        collect_source(
            delta_source,
            silo="silo-a",
            policy=policy,
            limits=LimitsConfig(),
        )
    assert excinfo.value.reason == "SOURCE_MODE_UNSUPPORTED"
    assert excinfo.value.to_dict()["error"]["details"]["field"] == "source.options.mode"

    invalid_source = SourceConfig(
        id="archive-main",
        kind="session",
        root=archive,
        options={"mode": "UNKNOWN"},
    )
    with pytest.raises(CoreError) as excinfo:
        collect_source(
            invalid_source,
            silo="silo-a",
            policy=policy,
            limits=LimitsConfig(),
        )
    assert excinfo.value.reason == "SOURCE_MODE_INVALID"


def test_attachments_map_to_turn_artifacts(
    repo_root: Path, tmp_path: Path
) -> None:
    archive = _copy_archive(repo_root, tmp_path)
    manifest = _manifest(archive)
    record = _records(archive, "canonical/conversations-000.jsonl")[0]
    record["attachments"] = [
        {
            "asset_pointer": "file-service://file-synthetic-001",
            "ref": "file-synthetic-001.dat",
            "file_id": "file-synthetic-001",
            "scheme": "file-service",
            "content_type": "image/png",
            "size_bytes": 12,
        }
    ]
    _write_shard_and_manifest(
        archive,
        manifest,
        {"canonical/conversations-000.jsonl": [record]},
    )
    manifest = _manifest(archive)
    manifest["counts"]["attachments_referenced"] = 1
    manifest["counts"]["attachments_resolved"] = 1
    manifest["counts"]["attachments_unresolved"] = 0
    (archive / "manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n"
    )
    batch = _collect(archive)
    for turn in batch.turns:
        if turn.session_id == "archive-conv-001":
            assert turn.artifacts == ("file-synthetic-001.dat",)
        else:
            assert turn.artifacts == ()


def test_fixture_projection_rollback_and_tombstone_canary(
    repo_root: Path, tmp_path: Path
) -> None:
    profile = load_profile("generic-v1")
    archive = _copy_archive(repo_root, tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    config = _config(work, archive)

    full_batch = _collect(archive)
    first_path = _build_generation(
        profile, full_batch, work, "archive-one", config
    )
    activation = SQLiteActivation(config, work, policy=profile.policy)
    result = activation.activate("archive-one")
    assert result.status == "ACTIVATED"

    reader = SQLiteIndexReader(work / "context_index.db", policy=profile.policy)
    try:
        assert reader.document_count() == 0
        assert len(reader.get_session("silo-a", "archive-conv-001")) == 4
        assert len(reader.get_session("silo-a", "archive-conv-002")) == 2
        states = reader.session_source_states()
        assert {state.session_id for state in states} == {
            "archive-conv-001",
            "archive-conv-002",
        }
        assert all(state.source_revision == full_batch.state.watermark for state in states)
        assert all("session://" not in alias for turn in reader.all_turns() for alias in turn.legacy_aliases)
        hits = reader.session_search("alpha widget retrieval")
        assert hits and hits[0].session_id == "archive-conv-001"
    finally:
        reader.close()

    # Build a second generation from a manifest/tombstone-filtered view, then
    # roll back to the first generation through the generation activation API.
    tombstones = TombstoneStore(config.sessions.tombstones_path)
    tombstoned = tombstones.add(
        "silo-a", "archive-conv-001", reason="fixture-tombstone"
    )
    assert tombstoned.key == ("silo-a", "archive-conv-001")
    filtered_batch = _collect(archive, tombstones=tombstones)
    assert filtered_batch.stats["tombstoned_sessions"] == 1
    assert {turn.session_id for turn in filtered_batch.turns} == {
        "archive-conv-002"
    }
    assert {state.session_id for state in filtered_batch.session_states} == {
        "archive-conv-002"
    }
    second_path = _build_generation(
        profile, filtered_batch, work, "archive-two", config
    )
    result = activation.activate("archive-two")
    assert result.status == "ACTIVATED"
    reader = SQLiteIndexReader(work / "context_index.db", policy=profile.policy)
    try:
        assert reader.get_session("silo-a", "archive-conv-001") == ()
        assert len(reader.get_session("silo-a", "archive-conv-002")) == 2
    finally:
        reader.close()

    # Rollback to the pre-deletion generation must pass through the tombstone
    # reconciler: direct activation is refused and a filtered replacement is
    # produced while the original generation stays byte-identical.
    reconciler = TombstoneReconciler(
        config, tombstones, work, policy=profile.policy
    )
    assert reconciler.inspect_generation(first_path) == (
        ("silo-a", "archive-conv-001"),
    )
    with pytest.raises(CoreError) as excinfo:
        reconciler.assert_direct_activation_allowed("archive-one")
    assert excinfo.value.reason == "TOMBSTONED_SESSION"
    original_hash = file_sha256(first_path)
    reconciled = reconciler.reconcile_generation(
        "archive-one", target=first_path
    )
    assert reconciled.status == "FILTERED_REPLACEMENT"
    assert reconciled.replacement_validated is True
    assert reconciled.original_unchanged is True
    assert file_sha256(first_path) == original_hash
    replacement = SQLiteIndexReader(reconciled.replacement_path, policy=None)
    try:
        assert replacement.get_session("silo-a", "archive-conv-001") == ()
        assert len(replacement.get_session("silo-a", "archive-conv-002")) == 2
    finally:
        replacement.close()

    # The plain rollback pointer flip (no tombstone target) restores the first
    # generation's projection, proving rollback works for archive generations.
    rollback_result = reconciler.activate(
        "archive-one", activation, rollback=True
    )
    assert rollback_result.activation_status == "ROLLED_BACK"
    reader = SQLiteIndexReader(work / "context_index.db", policy=profile.policy)
    try:
        # The replacement excludes the tombstoned session even on rollback.
        assert reader.get_session("silo-a", "archive-conv-001") == ()
        assert len(reader.get_session("silo-a", "archive-conv-002")) == 2
    finally:
        reader.close()


def test_turn_text_is_policy_redacted_before_indexing_and_post_build_scan_passes(
    repo_root: Path, tmp_path: Path
) -> None:
    profile = load_profile("generic-v1")
    archive = _copy_archive(repo_root, tmp_path)
    manifest = _manifest(archive)
    relative = "canonical/conversations-000.jsonl"
    record = _records(archive, relative)[0]
    secret = "ghp_" + "A1b2C3d4" * 4
    record["title"] = f"{secret} Synthetic Archive Conversation One"
    record["turns"][0]["text"] += f" token {secret} must be redacted."
    record["turns"][1]["text"] += f" assigned {secret} must be redacted."
    record["attachments"] = [
        {
            "asset_pointer": f"file-service://{secret}",
            "ref": f"{secret}-attachment.bin",
            "file_id": secret,
            "scheme": "file-service",
            "content_type": "application/octet-stream",
            "size_bytes": 12,
        }
    ]
    # Canonical metadata stays bound to the raw archive payload.
    digest = hashlib.sha256()
    user_chars = 0
    assistant_chars = 0
    for turn in record["turns"]:
        role = str(turn["role"])
        text = str(turn["text"])
        digest.update(role.encode("utf-8"))
        digest.update(b"\0")
        digest.update(text.encode("utf-8"))
        digest.update(b"\0")
        if role == "user":
            user_chars += len(text)
        elif role == "assistant":
            assistant_chars += len(text)
    record["user_text_chars"] = user_chars
    record["assistant_text_chars"] = assistant_chars
    record["text_chars"] = user_chars + assistant_chars
    record["content_hash"] = digest.hexdigest()
    _write_shard_and_manifest(archive, manifest, {relative: [record]})
    manifest = _manifest(archive)
    manifest["counts"]["attachments_referenced"] = 1
    manifest["counts"]["attachments_resolved"] = 1
    manifest["counts"]["attachments_unresolved"] = 0
    (archive / "manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n"
    )
    assert secret in (archive / relative).read_text(encoding="utf-8")

    batch = _collect(archive)
    session_turns = [
        turn for turn in batch.turns if turn.session_id == "archive-conv-001"
    ]
    assert len(session_turns) == 4
    user_turn = session_turns[0]
    assistant_turn = session_turns[1]
    assert secret not in user_turn.title
    assert "[REDACTED" in user_turn.title
    assert secret not in user_turn.prompt
    assert "[REDACTED" in user_turn.prompt
    assert secret not in assistant_turn.summary
    assert "[REDACTED" in assistant_turn.summary
    assert user_turn.artifacts
    assert all(secret not in ref for ref in user_turn.artifacts)
    assert all("[REDACTED" in ref for ref in user_turn.artifacts)
    assert user_turn.content_sha256 == record["content_hash"]
    assert user_turn.turn_id == "node-001-u1"
    citations = [
        item.value
        for item in user_turn.identifiers
        if item.kind == "archive_citation"
    ]
    assert len(citations) == 1
    parsed_citation = ArchiveCitation.parse(citations[0])
    assert parsed_citation.record_id == "archive-conv-001"
    assert parsed_citation.turn_id == "node-001-u1"
    state = next(
        item
        for item in batch.session_states
        if item.session_id == "archive-conv-001"
    )
    assert state.content_sha256 == record["content_hash"]

    work = tmp_path / "work"
    work.mkdir()
    config = _config(work, archive)
    path = _build_generation(profile, batch, work, "archive-redaction", config)
    reader = SQLiteIndexReader(path, policy=profile.policy)
    try:
        built_turns = reader.all_turns()
        assert len(built_turns) == 6
        rendered = json.dumps(
            [turn.to_dict() for turn in built_turns], sort_keys=True
        )
        for fragment in (secret, "ghp_", "A1b2C3d4"):
            assert fragment not in rendered
        built_user = next(
            turn for turn in built_turns if turn.turn_id == "node-001-u1"
        )
        assert built_user.content_sha256 == record["content_hash"]
        assert "[REDACTED" in built_user.prompt
    finally:
        reader.close()


def test_turn_redaction_fails_closed_on_unsafe_result_or_scan_violation(
    repo_root: Path, tmp_path: Path
) -> None:
    from unified_context_core.policy.base import RedactionResult, Violation

    base_policy = load_profile("generic-v1").policy

    class _UnsafePolicy:
        def redact(self, record, context):
            result = base_policy.redact(record, context)
            return RedactionResult(
                record=result.record,
                replacement_count=result.replacement_count,
                applied_rule_ids=result.applied_rule_ids,
                safe=False,
            )

        def __getattr__(self, name):
            return getattr(base_policy, name)

    class _LeakyScanPolicy:
        def scan(self, record, secrets):
            return (
                Violation(
                    rule_id="residual-secret-shape",
                    field_path="record",
                    message="synthetic residual",
                ),
            )

        def __getattr__(self, name):
            return getattr(base_policy, name)

    source = _source(_archive_fixture(repo_root))
    for policy, expected_reason in (
        (_UnsafePolicy(), "POLICY_UNSAFE_RECORD"),
        (_LeakyScanPolicy(), "POLICY_LEAK_DETECTED"),
    ):
        with pytest.raises(CoreError) as excinfo:
            collect_source(
                source,
                silo="silo-a",
                policy=policy,
                limits=LimitsConfig(),
            )
        assert excinfo.value.reason == expected_reason
