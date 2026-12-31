"""archive projection preflight/build/rollback/drop/canary tests.

All tests use synthetic temporary archives and configs only.  No production
archive, raw ChatGPT export, live host path, or personal data is read.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil

import pytest

from unified_context_core.connectors.conversation_archive import (
    ArchiveCitation,
)
from unified_context_core.errors import CoreError
from unified_context_core.ops.archive_projection import (
    build_archive_projection,
    drop_archive_generation,
    load_citation_decision,
    preflight_archive_projection,
    rollback_archive_generation,
    run_tombstone_canary,
    validate_citation_decision,
)
from unified_context_core.report_auth import (
    ReportAuthenticationError,
    load_report_signing_key,
)
from unified_context_core.storage.sqlite import SQLiteIndexReader

from tests.session_support import (
    CITATION_FIXTURE,
    SECRET_BODY_MARKER,
    SECRET_TITLE_MARKER,
    synthetic_conversations,
    write_archive,
    write_config,
    write_citation_record,
    write_signing_key,
)

REDUCTION = "examples/reduction/chatgpt-default-v1.json"


def _setup(
    repo_root: Path,
    tmp_path: Path,
    *,
    shard_count: int = 2,
    include_excluded: bool = True,
):
    archive = tmp_path / "archive"
    manifest = write_archive(
        archive,
        records=synthetic_conversations(include_excluded=include_excluded),
        shard_count=shard_count,
    )
    config = write_config(tmp_path)
    citation_record = write_citation_record(tmp_path / "citation_record.json")
    reduction = repo_root / REDUCTION
    key = write_signing_key(tmp_path / "keys")
    return archive, manifest, config, citation_record, reduction, key


def test_citation_decision_schema_and_example_are_validated(repo_root: Path, tmp_path: Path) -> None:
    example = load_citation_decision(repo_root / "examples" / "archive" / "citation-decision.example.json")
    assert example["decision_id"] == "archive-citation"
    assert example["status"] == "ACCEPTED"
    assert set(("manifest_path", "shard_sha256", "record_id")) <= set(example["scheme"])
    assert len(example["record_fingerprint"]) == 64
    with pytest.raises(CoreError) as excinfo:
        load_citation_decision(None)
    assert excinfo.value.reason == "CITATION_RECORD_REQUIRED"
    for mutation, expected in (
        ({"status": "PROPOSED"}, "CITATION_RECORD_INVALID"),
        ({"decision_id": "wrong-citation-decision"}, "CITATION_RECORD_INVALID"),
        ({"scheme": ["manifest_path", "record_id"]}, "CITATION_RECORD_INVALID"),
        ({"scheme": ["manifest_path", "shard_sha256", "record_id", "bogus"]}, "CITATION_RECORD_INVALID"),
        ({"scheme": ["manifest_path", "shard_sha256", "record_id", "record_id"]}, "CITATION_RECORD_INVALID"),
        ({"citation_format": "sha256="}, "CITATION_RECORD_INVALID"),
        ({"recorded_by": None}, "CITATION_RECORD_INVALID"),
        ({"recorded_by": ""}, "CITATION_RECORD_INVALID"),
        ({"recorded_at": "2026-12-25"}, "CITATION_RECORD_INVALID"),
        ({"recorded_at": "2099-01-01T00:00:00+00:00"}, "CITATION_RECORD_INVALID"),
        ({"recorded_at": "not-a-timestamp"}, "CITATION_RECORD_INVALID"),
        ({"kind": "other"}, "CITATION_RECORD_INVALID"),
        ({"record_fingerprint": "0" * 64}, "CITATION_RECORD_INVALID"),
    ):
        payload = dict(CITATION_FIXTURE)
        payload.update(mutation)
        with pytest.raises(CoreError) as excinfo:
            validate_citation_decision(payload)
        assert excinfo.value.reason == expected
    # Injectable clock proves future timestamps are rejected deterministically.
    boundary = dict(CITATION_FIXTURE)
    boundary["recorded_at"] = "2026-12-26T12:00:00+00:00"
    accepted = validate_citation_decision(
        boundary, now=datetime(2026, 12, 26, 12, 5, tzinfo=timezone.utc)
    )
    assert accepted["recorded_at"] == "2026-12-26T12:00:00+00:00"
    with pytest.raises(CoreError) as excinfo:
        validate_citation_decision(
            boundary, now=datetime(2026, 12, 26, 11, 0, tzinfo=timezone.utc)
        )
    assert excinfo.value.reason == "CITATION_RECORD_INVALID"


def test_archive_citation_parse_roundtrip_and_rejects_malformed() -> None:
    citation = ArchiveCitation(
        manifest_path="manifest.json",
        manifest_sha256="a" * 64,
        shard_path="canonical/conversations-000.jsonl",
        shard_sha256="b" * 64,
        record_id="conv-eligible-001",
        turn_id="conv-eligible-001-u1",
    )
    parsed = ArchiveCitation.parse(citation.format())
    assert parsed.to_dict() == citation.to_dict()
    for bad in (
        "",
        "manifest.json;record=x",
        "manifest.json#sha256=nothex;canonical/a.jsonl#sha256=" + "b" * 64 + ";record=x",
        citation.format() + ";extra=1",
    ):
        with pytest.raises(ValueError):
            ArchiveCitation.parse(bad)


def test_preflight_is_read_only_and_reduces_synthetic_archive(
    repo_root: Path, tmp_path: Path
) -> None:
    archive, manifest, config, citation_record, reduction, key = _setup(repo_root, tmp_path)
    before_archive = sorted(
        (path.relative_to(archive).as_posix(), path.stat().st_size)
        for path in archive.rglob("*")
        if path.is_file()
    )
    before_config = config.read_bytes()
    report = preflight_archive_projection(
        config,
        archive_root=archive,
        reduction_policy_path=reduction,
        citation_record_path=citation_record,
        source_id="archive-main",
        expected_conversations=3,
        expected_turns=6,
        synthetic_only=True,
        key_file=key,
    )
    assert report["kind"] == "archive-projection-preflight"
    assert report["status"] == "PASS"
    assert report["mutation"] is False
    assert report["dry_run"] is True
    assert report["content_safe"] is True
    assert report["synthetic_only"] is True
    assert report["citation"]["decision_id"] == "archive-citation"
    assert report["archive"]["manifest_path"] == "manifest.json"
    assert report["archive"]["manifest_sha256"] == hashlib.sha256(
        (archive / "manifest.json").read_bytes()
    ).hexdigest()
    assert len(report["archive"]["shards"]) == 2
    assert report["archive"]["shards"] == [
        {
            "file": shard["file"],
            "sha256": shard["sha256"],
            "records": shard["records"],
        }
        for shard in manifest["shards"]
    ]
    assert report["projection"]["conversations_total"] == 3
    assert report["projection"]["conversations_post_tombstone"] == 3
    assert report["projection"]["conversations_included_planned"] == 2
    assert report["projection"]["conversations_excluded_planned"] == 1
    assert report["projection"]["turns_indexed_planned"] == 4
    assert report["reduction"]["dry_run"] is True
    assert report["reduction"]["enforced"] is False
    assert report["reduction"]["operator_gate_required"] is True
    assert report["reduction"]["eligible_records"] == 2
    assert report["reduction"]["excluded_records"] == 1
    assert report["expected_match"] is True
    assert report["citations"]["manifest_path"] == "manifest.json"
    assert report["citations"]["manifest_sha256"] == report["archive"]["manifest_sha256"]
    assert report["citations"]["record_count"] == 3
    sample = report["citations"]["sample"][0]
    assert set(("manifest_path", "shard_sha256", "record_id")) <= set(sample)
    assert sample["manifest_path"] == "manifest.json"
    assert sample["shard_sha256"] in {
        shard["sha256"] for shard in manifest["shards"]
    }
    # Read-only preflight: archive bytes/sizes and config bytes untouched.
    after_archive = sorted(
        (path.relative_to(archive).as_posix(), path.stat().st_size)
        for path in archive.rglob("*")
        if path.is_file()
    )
    assert after_archive == before_archive
    assert config.read_bytes() == before_config
    rendered = json.dumps(report, sort_keys=True)
    assert SECRET_TITLE_MARKER not in rendered
    assert SECRET_BODY_MARKER not in rendered

    mismatch = preflight_archive_projection(
        config,
        archive_root=archive,
        reduction_policy_path=reduction,
        citation_record_path=citation_record,
        expected_conversations=99,
        expected_turns=6,
        key_file=key,
    )
    assert mismatch["status"] == "BLOCKED"
    assert mismatch["reason"] == "EXPECTED_COUNT_MISMATCH"
    assert mismatch["expected_match"] is False
    assert mismatch["mutation"] is False


def test_preflight_refuses_raw_export_and_missing_citation_record(
    repo_root: Path, tmp_path: Path
) -> None:
    archive, manifest, config, citation_record, reduction, key = _setup(repo_root, tmp_path)
    with pytest.raises(CoreError) as excinfo:
        preflight_archive_projection(
            config,
            archive_root=archive,
            reduction_policy_path=reduction,
            citation_record_path=None,
            key_file=key,
        )
    assert excinfo.value.reason == "CITATION_RECORD_REQUIRED"
    raw = tmp_path / "raw-export"
    raw.mkdir()
    (raw / "conversations-000.json").write_text(
        json.dumps([{"conversation_id": "raw-only", "mapping": {}}]),
        encoding="utf-8",
    )
    with pytest.raises(CoreError) as excinfo:
        preflight_archive_projection(
            config,
            archive_root=raw,
            reduction_policy_path=reduction,
            citation_record_path=citation_record,
            key_file=key,
        )
    assert excinfo.value.reason == "RAW_EXPORT_REFUSED"


def test_build_produces_reduced_generation_with_citation_citations_no_leak(
    repo_root: Path, tmp_path: Path
) -> None:
    archive, manifest, config, citation_record, reduction, key = _setup(repo_root, tmp_path)
    work = tmp_path / "work-build"
    with pytest.raises(CoreError) as excinfo:
        build_archive_projection(
            config,
            archive_root=archive,
            reduction_policy_path=reduction,
            citation_record_path=citation_record,
            work_dir=work,
            build_id="projection-one",
            authorize_reduction=False,
            key_file=key,
        )
    assert excinfo.value.reason == "REDUCTION_OPERATOR_GATE_REQUIRED"
    assert not work.exists()
    assert not (work / "generations" / "projection-one" / "context_index.db").exists()

    report = build_archive_projection(
        config,
        archive_root=archive,
        reduction_policy_path=reduction,
        citation_record_path=citation_record,
        work_dir=work,
        build_id="projection-one",
        authorize_reduction=True,
        built_at="2026-01-02T00:00:00+00:00",
        synthetic_only=True,
        key_file=key,
    )
    assert report["kind"] == "archive-projection-build"
    assert report["status"] == "BUILT"
    assert report["build_passed"] is True
    assert report["reduction"]["enforced"] is True
    assert report["reduction"]["eligible_records"] == 2
    assert report["reduction"]["excluded_records"] == 1
    assert report["projection"]["conversations_included"] == 2
    assert report["projection"]["conversations_excluded"] == 1
    assert report["projection"]["turns_indexed"] == 4
    assert report["generation"]["build_id"] == "projection-one"
    assert report["generation"]["validation"]["valid"] is True
    citation_by_id = {
        item["record_id"]: item for item in report["citations"]
    }
    assert set(citation_by_id) == {"conv-eligible-001", "conv-eligible-002"}
    shard_by_file = {shard["file"]: shard for shard in manifest["shards"]}
    manifest_sha = report["archive"]["manifest_sha256"]
    for record_id, citation in citation_by_id.items():
        assert citation["manifest_path"] == "manifest.json"
        assert citation["manifest_sha256"] == manifest_sha
        shard = shard_by_file[citation["shard_path"]]
        assert citation["shard_sha256"] == shard["sha256"]
        assert citation["record_id"] == record_id
        assert citation["turn_ids"]
    assert [item["record_id"] for item in report["excluded_records"]] == [
        "conv-excluded-003"
    ]
    manifest_path = (
        work / "generations" / "projection-one" / "projection.json"
    )
    projection_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert projection_manifest["kind"] == "archive-projection-manifest"
    assert projection_manifest["build_id"] == "projection-one"
    assert projection_manifest["citations"] == report["citations"]
    assert projection_manifest["citation"]["decision_id"] == "archive-citation"
    assert projection_manifest["generation"]["db_sha256"] == report["generation"][
        "db_sha256"
    ]
    for artifact_name, payload in (
        ("report", report),
        ("projection_manifest", projection_manifest),
    ):
        rendered = json.dumps(payload, sort_keys=True)
        assert SECRET_TITLE_MARKER not in rendered, artifact_name
        assert SECRET_BODY_MARKER not in rendered, artifact_name
        assert "prompt" not in rendered
        assert "\"text\"" not in rendered
        assert "\"title\"" not in rendered

    reader = SQLiteIndexReader(
        work / "generations" / "projection-one" / "context_index.db",
        policy=None,
    )
    try:
        assert reader.get_session("silo-a", "conv-eligible-001")
        assert reader.get_session("silo-a", "conv-eligible-002")
        assert reader.get_session("silo-a", "conv-excluded-003") == ()
        turns = reader.all_turns()
        assert len(turns) == 4
    finally:
        reader.close()
    for turn in turns:
        citation_values = [
            identifier.value
            for identifier in turn.identifiers
            if identifier.kind == "archive_citation"
        ]
        assert len(citation_values) == 1
        parsed = ArchiveCitation.parse(citation_values[0])
        assert parsed.manifest_path == "manifest.json"
        assert parsed.manifest_sha256 == manifest_sha
        assert parsed.record_id == turn.session_id
        assert parsed.turn_id == turn.turn_id
        assert parsed.shard_sha256 == shard_by_file[parsed.shard_path]["sha256"]


def test_build_is_deterministic_and_rollback_drop_are_safe(
    repo_root: Path, tmp_path: Path
) -> None:
    archive, manifest, config, citation_record, reduction, key = _setup(repo_root, tmp_path)
    work = tmp_path / "work-rollback"
    built_at = "2026-01-02T00:00:00+00:00"
    first = build_archive_projection(
        config,
        archive_root=archive,
        reduction_policy_path=reduction,
        citation_record_path=citation_record,
        work_dir=work,
        build_id="gen-a",
        authorize_reduction=True,
        activate=True,
        built_at=built_at,
        key_file=key,
    )
    assert first["status"] == "ACTIVATED"
    second = build_archive_projection(
        config,
        archive_root=archive,
        reduction_policy_path=reduction,
        citation_record_path=citation_record,
        work_dir=work,
        build_id="gen-b",
        authorize_reduction=True,
        activate=True,
        built_at=built_at,
        key_file=key,
    )
    assert second["status"] == "ACTIVATED"
    assert first["generation"]["projection_digest"] != second["generation"][
        "projection_digest"
    ]  # build_id differs by design

    rollback = rollback_archive_generation(
        config,
        work_dir=work,
        build_id="gen-a",
        synthetic_only=True,
        key_file=key,
    )
    assert rollback["kind"] == "archive-projection-rollback"
    assert rollback["status"] == "ROLLED_BACK"
    assert rollback["rollback_passed"] is True
    assert rollback["archive"]["manifest_sha256"] == first["archive"][
        "manifest_sha256"
    ]
    assert rollback["citation"]["record_fingerprint"] == first["citation"]["record_fingerprint"]

    # Deterministic rebuild: drop non-active gen-b, rebuild same id/inputs.
    with pytest.raises(CoreError) as excinfo:
        drop_archive_generation(
            config,
            work_dir=work,
            build_id="gen-b",
            confirm_drop=False,
            key_file=key,
        )
    assert excinfo.value.reason == "DROP_CONFIRMATION_REQUIRED"
    dropped = drop_archive_generation(
        config,
        work_dir=work,
        build_id="gen-b",
        confirm_drop=True,
        synthetic_only=True,
        key_file=key,
    )
    assert dropped["status"] == "DROPPED"
    assert dropped["db_sha256"] == second["generation"]["db_sha256"]
    assert not (work / "generations" / "gen-b").exists()
    with pytest.raises(CoreError) as excinfo:
        drop_archive_generation(
            config,
            work_dir=work,
            build_id="gen-a",
            confirm_drop=True,
            key_file=key,
        )
    assert excinfo.value.reason == "ACTIVE_GENERATION_NOT_DROPPABLE"

    rebuilt = build_archive_projection(
        config,
        archive_root=archive,
        reduction_policy_path=reduction,
        citation_record_path=citation_record,
        work_dir=work,
        build_id="gen-b",
        authorize_reduction=True,
        built_at=built_at,
        key_file=key,
    )
    assert rebuilt["status"] == "BUILT"
    assert rebuilt["generation"]["db_sha256"] == second["generation"]["db_sha256"]
    assert rebuilt["generation"]["projection_digest"] == second["generation"][
        "projection_digest"
    ]
    assert rebuilt["generation"]["projection_manifest_sha256"] == second[
        "generation"
    ]["projection_manifest_sha256"]
    # Same archive/config/build-id/built_at in a different work dir yields the
    # same deterministic generation bytes and projection digest.
    other_work = tmp_path / "work-other"
    cross = build_archive_projection(
        config,
        archive_root=archive,
        reduction_policy_path=reduction,
        citation_record_path=citation_record,
        work_dir=other_work,
        build_id="gen-a",
        authorize_reduction=True,
        built_at=built_at,
        key_file=key,
    )
    assert cross["generation"]["projection_digest"] == first["generation"][
        "projection_digest"
    ]
    assert cross["generation"]["db_sha256"] == first["generation"]["db_sha256"]
    assert cross["generation"]["projection_manifest_sha256"] == first[
        "generation"
    ]["projection_manifest_sha256"]
    for payload in (first, second, rollback, dropped, rebuilt, cross):
        rendered = json.dumps(payload, sort_keys=True)
        assert SECRET_TITLE_MARKER not in rendered
        assert SECRET_BODY_MARKER not in rendered


def test_tombstone_canary_passes_and_requires_isolated_workdir(
    repo_root: Path, tmp_path: Path
) -> None:
    archive, manifest, config, citation_record, reduction, key = _setup(repo_root, tmp_path)
    work = tmp_path / "canary-work"
    with pytest.raises(CoreError) as excinfo:
        run_tombstone_canary(
            config,
            archive_root=archive,
            reduction_policy_path=reduction,
            citation_record_path=citation_record,
            work_dir=work,
            authorize_reduction=False,
            key_file=key,
        )
    assert excinfo.value.reason == "REDUCTION_OPERATOR_GATE_REQUIRED"
    assert not work.exists()
    report = run_tombstone_canary(
        config,
        archive_root=archive,
        reduction_policy_path=reduction,
        citation_record_path=citation_record,
        work_dir=work,
        authorize_reduction=True,
        canary_session_id="conv-eligible-001",
        built_at="2026-01-02T00:00:00+00:00",
        synthetic_only=True,
        key_file=key,
    )
    assert report["kind"] == "archive-projection-tombstone-canary"
    assert report["status"] == "PASS"
    assert report["canary_passed"] is True
    assert report["canary_session_id"] == "conv-eligible-001"
    assert report["baseline_turns"] == 2
    assert report["filtered_turns"] == 2
    assert report["remaining_sessions"] == ["conv-eligible-002"]
    assert all(report["checks"].values())
    assert report["failures"] == []
    assert report["rollback"]["status"] == "ROLLED_BACK"
    assert report["rollback"]["tombstone_filtered"] is True
    assert report["rollback"]["direct_activation_refused"] is True
    assert report["rollback"]["original_unchanged"] is True
    assert report["archive"]["manifest_sha256"] == hashlib.sha256(
        (archive / "manifest.json").read_bytes()
    ).hexdigest()
    assert report["citation"]["decision_id"] == "archive-citation"
    rendered = json.dumps(report, sort_keys=True)
    assert SECRET_TITLE_MARKER not in rendered
    assert SECRET_BODY_MARKER not in rendered
    assert (work / "tombstones.json").is_file()
    assert (work / "generations" / "canary-baseline" / "context_index.db").is_file()
    assert (work / "generations" / "canary-filtered" / "context_index.db").is_file()

    with pytest.raises(CoreError) as excinfo:
        run_tombstone_canary(
            config,
            archive_root=archive,
            reduction_policy_path=reduction,
            citation_record_path=citation_record,
            work_dir=work,
            authorize_reduction=True,
            key_file=key,
        )
    assert excinfo.value.reason == "CANARY_WORKDIR_NOT_ISOLATED"

    fresh = tmp_path / "canary-work-bad-session"
    with pytest.raises(CoreError) as excinfo:
        run_tombstone_canary(
            config,
            archive_root=archive,
            reduction_policy_path=reduction,
            citation_record_path=citation_record,
            work_dir=fresh,
            authorize_reduction=True,
            canary_session_id="conv-excluded-003",
            key_file=key,
        )
    assert excinfo.value.reason == "CANARY_SESSION_NOT_ELIGIBLE"


def test_rollback_and_drop_require_projection_manifest(
    repo_root: Path, tmp_path: Path
) -> None:
    archive, manifest, config, citation_record, reduction, key = _setup(repo_root, tmp_path)
    work = tmp_path / "work-no-gen"
    work.mkdir()
    with pytest.raises(CoreError) as excinfo:
        rollback_archive_generation(
            config, work_dir=work, build_id="missing", key_file=key
        )
    assert excinfo.value.reason == "PROJECTION_MANIFEST_MISSING"
    with pytest.raises(CoreError) as excinfo:
        drop_archive_generation(
            config,
            work_dir=work,
            build_id="missing",
            confirm_drop=True,
            key_file=key,
        )
    assert excinfo.value.reason == "PROJECTION_MANIFEST_MISSING"


def test_rollback_refuses_swapped_or_reforged_generation_hash(
    repo_root: Path, tmp_path: Path
) -> None:
    archive, manifest, config, citation_record, reduction, key = _setup(repo_root, tmp_path)
    work = tmp_path / "work-rollback-hash"
    built_at = "2026-01-02T00:00:00+00:00"
    for build_id in ("gen-a", "gen-b", "gen-c"):
        report = build_archive_projection(
            config,
            archive_root=archive,
            reduction_policy_path=reduction,
            citation_record_path=citation_record,
            work_dir=work,
            build_id=build_id,
            authorize_reduction=True,
            activate=True,
            built_at=built_at,
            synthetic_only=True,
            key_file=key,
        )
        assert report["status"] == "ACTIVATED"
    gen_a = work / "generations" / "gen-a"
    gen_a_db = gen_a / "context_index.db"
    gen_b_db = work / "generations" / "gen-b" / "context_index.db"
    os.chmod(gen_a_db, 0o600)
    shutil.copyfile(gen_b_db, gen_a_db)
    os.chmod(gen_a_db, 0o400)
    replaced_sha = hashlib.sha256(gen_a_db.read_bytes()).hexdigest()
    # Re-forge the generation-local manifest so SQLite validation passes.
    build_manifest_path = gen_a / "build-manifest.json"
    os.chmod(build_manifest_path, 0o600)
    build_manifest = json.loads(build_manifest_path.read_text(encoding="utf-8"))
    build_manifest["db_sha256"] = replaced_sha
    build_manifest["build_id"] = "gen-b"
    build_manifest_path.write_text(
        json.dumps(build_manifest, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )
    os.chmod(build_manifest_path, 0o400)
    with pytest.raises(CoreError) as excinfo:
        rollback_archive_generation(
            config,
            work_dir=work,
            build_id="gen-a",
            synthetic_only=True,
            key_file=key,
        )
    assert excinfo.value.reason == "GENERATION_HASH_MISMATCH"

    # Re-forging the projection manifest db hash still fails the identity and
    # generation-manifest checks; swapped content is never activated.
    projection_path = gen_a / "projection.json"
    os.chmod(projection_path, 0o600)
    projection_manifest = json.loads(projection_path.read_text(encoding="utf-8"))
    projection_manifest["generation"]["db_sha256"] = replaced_sha
    projection_path.write_text(
        json.dumps(projection_manifest, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )
    os.chmod(projection_path, 0o400)
    with pytest.raises(CoreError) as excinfo:
        rollback_archive_generation(
            config,
            work_dir=work,
            build_id="gen-a",
            synthetic_only=True,
            key_file=key,
        )
    assert excinfo.value.reason == "GENERATION_HASH_MISMATCH"


def test_rollback_refuses_projection_manifest_digest_tamper(
    repo_root: Path, tmp_path: Path
) -> None:
    archive, manifest, config, citation_record, reduction, key = _setup(repo_root, tmp_path)
    work = tmp_path / "work-rollback-digest"
    built_at = "2026-01-02T00:00:00+00:00"
    for build_id in ("gen-a", "gen-b"):
        build_archive_projection(
            config,
            archive_root=archive,
            reduction_policy_path=reduction,
            citation_record_path=citation_record,
            work_dir=work,
            build_id=build_id,
            authorize_reduction=True,
            activate=True,
            built_at=built_at,
            synthetic_only=True,
            key_file=key,
        )
    projection_path = work / "generations" / "gen-a" / "projection.json"
    os.chmod(projection_path, 0o600)
    payload = json.loads(projection_path.read_text(encoding="utf-8"))
    payload["generation"]["db_sha256"] = "0" * 64
    projection_path.write_text(
        json.dumps(payload, sort_keys=True, indent=2) + "\n", encoding="utf-8"
    )
    os.chmod(projection_path, 0o400)
    with pytest.raises(CoreError) as excinfo:
        rollback_archive_generation(
            config, work_dir=work, build_id="gen-a", key_file=key
        )
    assert excinfo.value.reason == "GENERATION_HASH_MISMATCH"


def test_rollback_refuses_tampered_projection_manifest_metadata(
    repo_root: Path, tmp_path: Path
) -> None:
    archive, manifest, config, citation_record, reduction, key = _setup(repo_root, tmp_path)
    built_at = "2026-01-02T00:00:00+00:00"
    for mutation in (
        lambda payload: payload["generation"].__setitem__("projection_digest", "f" * 64),
        lambda payload: payload["archive"].__setitem__("manifest_sha256", "9" * 64),
        lambda payload: payload["citation"].__setitem__("record_fingerprint", "8" * 64),
    ):
        work = tmp_path / f"work-manifest-tamper-{os.urandom(4).hex()}"
        for build_id in ("gen-a", "gen-b"):
            build_archive_projection(
                config,
                archive_root=archive,
                reduction_policy_path=reduction,
                citation_record_path=citation_record,
                work_dir=work,
                build_id=build_id,
                authorize_reduction=True,
                activate=True,
                built_at=built_at,
                synthetic_only=True,
                key_file=key,
            )
        projection_path = work / "generations" / "gen-a" / "projection.json"
        os.chmod(projection_path, 0o600)
        payload = json.loads(projection_path.read_text(encoding="utf-8"))
        mutation(payload)
        projection_path.write_text(
            json.dumps(payload, sort_keys=True, indent=2) + "\n", encoding="utf-8"
        )
        os.chmod(projection_path, 0o400)
        with pytest.raises(CoreError) as excinfo:
            rollback_archive_generation(
                config, work_dir=work, build_id="gen-a", key_file=key
            )
        assert excinfo.value.reason == "PROJECTION_MANIFEST_SIGNATURE_INVALID"
        # Wrong key is also rejected.
        wrong_key = write_signing_key(tmp_path / "wrong-keys")
        with pytest.raises(CoreError) as excinfo:
            rollback_archive_generation(
                config, work_dir=work, build_id="gen-a", key_file=wrong_key
            )
        assert excinfo.value.reason == "PROJECTION_MANIFEST_SIGNATURE_INVALID"


def test_archive_tools_require_private_signing_key(
    repo_root: Path, tmp_path: Path
) -> None:
    archive, manifest, config, citation_record, reduction, key = _setup(repo_root, tmp_path)
    with pytest.raises(CoreError) as excinfo:
        preflight_archive_projection(
            config,
            archive_root=archive,
            reduction_policy_path=reduction,
            citation_record_path=citation_record,
        )
    assert excinfo.value.reason == "REPORT_SIGNING_KEY_REQUIRED"

    loose = write_signing_key(tmp_path / "loose-keys")
    os.chmod(loose, 0o644)
    with pytest.raises(CoreError) as excinfo:
        preflight_archive_projection(
            config,
            archive_root=archive,
            reduction_policy_path=reduction,
            citation_record_path=citation_record,
            key_file=loose,
        )
    assert excinfo.value.reason == "REPORT_SIGNING_KEY_PERMISSIONS_UNSAFE"

    link_dir = tmp_path / "link-keys"
    link_dir.mkdir()
    link = link_dir / "signing.key"
    os.symlink(key, link)
    with pytest.raises(CoreError) as excinfo:
        preflight_archive_projection(
            config,
            archive_root=archive,
            reduction_policy_path=reduction,
            citation_record_path=citation_record,
            key_file=link,
        )
    assert excinfo.value.reason == "REPORT_SIGNING_KEY_INVALID"

    # A key signed report verifies only with the same key; legacy unkeyed
    # self-hash is rejected by gates (covered in session enablement tests).
    os.chmod(key, 0o400)
    report = preflight_archive_projection(
        config,
        archive_root=archive,
        reduction_policy_path=reduction,
        citation_record_path=citation_record,
        key_file=key,
    )
    assert report["status"] == "PASS"
    assert len(report["report_fingerprint"]) == 64


def test_report_signing_key_owner_empty_and_mode_checks(
    repo_root: Path, tmp_path: Path, monkeypatch
) -> None:
    archive, manifest, config, citation_record, reduction, key = _setup(repo_root, tmp_path)
    empty = tmp_path / "empty-key"
    empty.write_bytes(b"")
    os.chmod(empty, 0o600)
    with pytest.raises(ReportAuthenticationError) as excinfo:
        load_report_signing_key(empty)
    assert excinfo.value.reason == "REPORT_SIGNING_KEY_INVALID"

    real_geteuid = os.geteuid
    monkeypatch.setattr(
        "unified_context_core.report_auth.os.geteuid",
        lambda: real_geteuid() + 1,
    )
    with pytest.raises(ReportAuthenticationError) as excinfo:
        load_report_signing_key(key)
    assert excinfo.value.reason == "REPORT_SIGNING_KEY_OWNER_INVALID"
    monkeypatch.setattr(
        "unified_context_core.report_auth.os.geteuid",
        real_geteuid,
    )
    assert load_report_signing_key(key)
    os.chmod(key, 0o400)
    assert load_report_signing_key(key)
