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
        "ucturn:v1:silo-a:archive-conv-001:0",
        "ucturn:v1:silo-a:archive-conv-001:1",
        "ucturn:v1:silo-a:archive-conv-001:2",
        "ucturn:v1:silo-a:archive-conv-001:3",
    ]
    first = by_session["archive-conv-001"][0]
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
        ("duplicate_shard_path", "DUPLICATE_SHARD_PATH"),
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
    elif mutation == "duplicate_shard_path":
        manifest["shards"][1]["file"] = manifest["shards"][0]["file"]
        (archive / "manifest.json").write_text(json.dumps(manifest))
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
