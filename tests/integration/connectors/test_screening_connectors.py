"""Cross-connector synthetic screening integration tests."""

from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess

import pytest

from tests.session_support import (
    synthetic_conversations,
    write_archive,
    write_config,
    write_citation_record,
    write_signing_key,
)
from unified_context_core.connectors.registry import collect_source
from unified_context_core.conformance.fixtures.generator import (
    FIXED_ENV,
    create_two_commit_repo,
)
from unified_context_core.conformance.runner import load_profile
from unified_context_core.errors import CoreError
from unified_context_core.models import LimitsConfig, SourceConfig
from unified_context_core.ops.archive_projection import (
    build_archive_projection,
    preflight_archive_projection,
)
from unified_context_core.ops.index_cycle import run_index_cycle
from unified_context_core.screening import (
    SCREENING_REASON_ACK_REQUIRED,
    SCREENING_REASON_PRESET_INVALID,
)
from unified_context_core.sessions.tombstones import TombstoneStore
from unified_context_core.storage.sqlite import SQLiteIndexReader


def _token() -> str:
    return "ghp_" + "A1b2C3d4" * 4


def _make_kb(root: Path, token: str) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "clean.md").write_text(
        "---\ntitle: Clean KB\n---\n# Clean KB\n\nOrdinary synthetic knowledge.\n",
        encoding="utf-8",
    )
    (root / "secret.md").write_text(
        "---\ntitle: Secret KB\ndescription: synthetic note\n---\n"
        f"# Secret KB\n\nSynthetic value {token} must be screened.\n",
        encoding="utf-8",
    )
    return root


def _make_workstream(root: Path, token: str) -> Path:
    for name, notes in (
        ("ws-clean", "Ordinary synthetic workstream notes."),
        ("ws-secret", f"Synthetic workstream notes with {token} inside."),
    ):
        directory = root / name
        directory.mkdir(parents=True, exist_ok=True)
        manifest = {
            "manifest_version": "1.0.0",
            "workstream_id": name,
            "title": f"Synthetic {name}",
            "status": "active",
            "git_branches": ["synthetic-branch"],
        }
        (directory / "workstream.json").write_text(
            json.dumps(manifest, sort_keys=True) + "\n", encoding="utf-8"
        )
        (directory / "notes.md").write_text(
            f"# Synthetic {name}\n\n{notes}\n", encoding="utf-8"
        )
    return root


def _make_git_repo(tmp_path: Path, token: str) -> Path:
    info = create_two_commit_repo(tmp_path / "repo")
    repo = Path(str(info["repository"]))
    env = dict(os.environ)
    env.update(FIXED_ENV)
    env["HOME"] = str(tmp_path / "git-home")
    env["XDG_CONFIG_HOME"] = str(tmp_path / "git-home" / ".config")
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "commit",
            "--allow-empty",
            "-q",
            "-m",
            f"synthetic commit carrying {token} marker",
        ],
        env=env,
        check=True,
        timeout=20,
    )
    return repo


def _record_hash(turns: list[dict[str, object]]) -> str:
    digest = hashlib.sha256()
    for turn in turns:
        digest.update(str(turn["role"]).encode("utf-8"))
        digest.update(b"\0")
        digest.update(str(turn["text"]).encode("utf-8"))
        digest.update(b"\0")
    return digest.hexdigest()


def _make_archive(
    tmp_path: Path, token: str, *, secret_id: str = "conv-secret-001"
) -> tuple[Path, dict[str, object]]:
    records = synthetic_conversations(include_excluded=True)
    secret_record = copy.deepcopy(records[0])
    secret_record["source_id"] = secret_id
    secret_record["title"] = f"Synthetic secret conversation {token}"
    for turn in secret_record["turns"]:
        turn["turn_id"] = str(turn["turn_id"]).replace(
            "conv-eligible-001", secret_id
        )
    secret_record["turns"][0]["text"] = (
        str(secret_record["turns"][0]["text"]) + f" Additional value {token}."
    )
    user_chars = sum(
        len(str(turn["text"]))
        for turn in secret_record["turns"]
        if turn["role"] == "user"
    )
    assistant_chars = sum(
        len(str(turn["text"]))
        for turn in secret_record["turns"]
        if turn["role"] == "assistant"
    )
    secret_record["user_text_chars"] = user_chars
    secret_record["assistant_text_chars"] = assistant_chars
    secret_record["text_chars"] = user_chars + assistant_chars
    secret_record["content_hash"] = _record_hash(secret_record["turns"])
    records.append(secret_record)
    root = tmp_path / "archive"
    write_archive(root, records=records)
    return root, secret_record


def _collect(kind: str, root: Path, *, options: dict[str, object] | None = None, tombstones=None):
    source = SourceConfig(
        id=f"{kind}-main",
        kind=kind,
        root=root,
        options=options or {},
    )
    return collect_source(
        source,
        silo="silo-a",
        policy=load_profile("generic-v1").policy,
        limits=LimitsConfig(),
        tombstones=tombstones,
    )


def _serialized(items: list[object]) -> str:
    return json.dumps(
        [item.to_dict() if hasattr(item, "to_dict") else item for item in items],
        sort_keys=True,
    )


def test_default_balanced_redacts_every_connector_family(tmp_path: Path) -> None:
    token = _token()
    kb = _make_kb(tmp_path / "kb", token)
    workstreams = _make_workstream(tmp_path / "workstreams", token)
    repo = _make_git_repo(tmp_path, token)
    archive, _secret = _make_archive(tmp_path, token)

    kb_batch = _collect("kb", kb)
    assert {document.native_id for document in kb_batch.documents} == {
        "clean.md",
        "secret.md",
    }
    assert kb_batch.stats["screening_preset"] == "balanced"
    kb_secret = next(doc for doc in kb_batch.documents if doc.native_id == "secret.md")
    assert token not in _serialized(list(kb_batch.documents))
    assert "[REDACTED_TOKEN]" in kb_secret.body
    assert kb_secret.redaction_count >= 1

    ws_batch = _collect("workstream", workstreams)
    assert {doc.metadata.get("workstream_id") for doc in ws_batch.documents} == {
        "ws-clean",
        "ws-secret",
    }
    assert token not in _serialized(list(ws_batch.documents))
    assert "[REDACTED_TOKEN]" in _serialized(list(ws_batch.documents))

    git_batch = _collect("git", repo)
    assert git_batch.stats["screening_preset"] == "balanced"
    assert len(git_batch.documents) >= 3
    assert token not in _serialized(list(git_batch.documents))
    assert "[REDACTED_TOKEN]" in _serialized(list(git_batch.documents))

    archive_batch = _collect("session", archive)
    assert "conv-secret-001" in {
        state.session_id for state in archive_batch.session_states
    }
    assert archive_batch.stats["screening_preset"] == "balanced"
    assert token not in _serialized(list(archive_batch.turns))
    assert "[REDACTED" in _serialized(list(archive_batch.turns))


def test_strict_excludes_restricted_records_cleanly_across_connectors(
    tmp_path: Path,
) -> None:
    token = _token()
    kb = _make_kb(tmp_path / "kb", token)
    workstreams = _make_workstream(tmp_path / "workstreams", token)
    repo = _make_git_repo(tmp_path, token)
    archive, _secret = _make_archive(tmp_path, token)
    options = {"screening_preset": "strict"}

    kb_batch = _collect("kb", kb, options=options)
    assert [doc.native_id for doc in kb_batch.documents] == ["clean.md"]
    assert kb_batch.stats["screening_preset"] == "strict"
    assert kb_batch.stats["screening_excluded"] == 1
    assert kb_batch.counters.skipped == 1

    ws_batch = _collect("workstream", workstreams, options=options)
    assert [doc.metadata.get("workstream_id") for doc in ws_batch.documents] == [
        "ws-clean"
    ]
    assert ws_batch.stats["screening_excluded"] == 1

    git_batch = _collect("git", repo, options=options)
    assert git_batch.stats["screening_preset"] == "strict"
    assert git_batch.stats["screening_excluded"] == 1
    assert token not in _serialized(list(git_batch.documents))
    assert len(git_batch.documents) == 2

    archive_batch = _collect("session", archive, options=options)
    assert archive_batch.stats["screening_preset"] == "strict"
    assert archive_batch.stats["screening_excluded_conversations"] == 1
    assert "conv-secret-001" not in {
        state.session_id for state in archive_batch.session_states
    }
    assert "conv-secret-001" not in {turn.session_id for turn in archive_batch.turns}
    assert token not in _serialized(list(archive_batch.turns))
    assert archive_batch.counters.skipped >= 1


def test_permissive_acknowledged_imports_raw_with_provenance_and_tombstones(
    tmp_path: Path,
) -> None:
    token = _token()
    kb = _make_kb(tmp_path / "kb", token)
    workstreams = _make_workstream(tmp_path / "workstreams", token)
    repo = _make_git_repo(tmp_path, token)
    archive, secret_record = _make_archive(tmp_path, token)
    options = {
        "screening_preset": "permissive",
        "screening_permissive_acknowledged": True,
    }

    kb_batch = _collect("kb", kb, options=options)
    kb_secret = next(doc for doc in kb_batch.documents if doc.native_id == "secret.md")
    assert token in kb_secret.body
    assert kb_secret.redaction_count == 0

    ws_batch = _collect("workstream", workstreams, options=options)
    assert token in _serialized(list(ws_batch.documents))

    git_batch = _collect("git", repo, options=options)
    assert token in _serialized(list(git_batch.documents))

    tombstones = TombstoneStore(tmp_path / "tombstones.json")
    tombstones.add("silo-a", "conv-eligible-001", reason="synthetic-tombstone")
    archive_batch = _collect(
        "session", archive, options=options, tombstones=tombstones
    )
    assert "conv-eligible-001" not in {
        state.session_id for state in archive_batch.session_states
    }
    secret_turns = [
        turn
        for turn in archive_batch.turns
        if turn.session_id == "conv-secret-001"
    ]
    assert secret_turns
    assert any(token in turn.prompt or token in turn.summary for turn in secret_turns)
    assert any(token in turn.title for turn in secret_turns)
    for turn in secret_turns:
        assert turn.content_sha256 == secret_record["content_hash"]
        assert any(
            identifier.kind == "archive_citation"
            for identifier in turn.identifiers
        )
    secret_state = next(
        state
        for state in archive_batch.session_states
        if state.session_id == "conv-secret-001"
    )
    assert secret_state.content_sha256 == secret_record["content_hash"]


def test_preset_resolution_fails_closed_for_every_connector(tmp_path: Path) -> None:
    token = _token()
    kb = _make_kb(tmp_path / "kb", token)
    workstreams = _make_workstream(tmp_path / "workstreams", token)
    repo = _make_git_repo(tmp_path, token)
    archive, _secret = _make_archive(tmp_path, token)
    cases = (
        ("kb", kb),
        ("workstream", workstreams),
        ("git", repo),
        ("session", archive),
    )
    for kind, root in cases:
        with pytest.raises(CoreError) as excinfo:
            _collect(kind, root, options={"screening_preset": "permissive"})
        assert excinfo.value.reason == SCREENING_REASON_ACK_REQUIRED
        with pytest.raises(CoreError) as excinfo:
            _collect(kind, root, options={"screening_preset": "relaxed"})
        assert excinfo.value.reason == SCREENING_REASON_PRESET_INVALID


def test_config_strict_preset_flows_through_index_build(tmp_path: Path) -> None:
    token = _token()
    kb = _make_kb(tmp_path / "kb", token)
    config = write_config(
        tmp_path,
        sources=[
            {
                "id": "kb-main",
                "kind": "kb",
                "root": str(kb),
                "options": {"screening_preset": "strict"},
            }
        ],
    )
    report = run_index_cycle(
        config_path=config,
        work_dir=tmp_path / "index-work",
        activate=False,
    )
    assert report["status"] == "BUILD_ONLY", report
    build_id = report["build_id"]
    reader = SQLiteIndexReader(
        tmp_path / "index-work" / "generations" / build_id / "context_index.db",
        policy=None,
    )
    try:
        documents = reader.all_documents()
    finally:
        reader.close()
    assert [document.native_id for document in documents] == ["clean.md"]
    assert token not in json.dumps(
        [document.to_dict() for document in documents], sort_keys=True
    )


def test_archive_screening_runs_before_reduction_with_separate_stats(
    repo_root: Path, tmp_path: Path
) -> None:
    token = _token()
    archive, _secret = _make_archive(tmp_path, token)
    reduction = str(
        repo_root / "examples" / "reduction" / "chatgpt-default-v1.json"
    )
    strict_batch = _collect(
        "session",
        archive,
        options={
            "reduction_policy": reduction,
            "screening_preset": "strict",
        },
    )
    assert strict_batch.stats["screening_excluded_conversations"] == 1
    assert strict_batch.stats["reduction_excluded_conversations"] == 1
    assert strict_batch.stats["conversations"] == 2
    assert strict_batch.stats["turns"] == 4
    assert {state.session_id for state in strict_batch.session_states} == {
        "conv-eligible-001",
        "conv-eligible-002",
    }
    assert strict_batch.counters.skipped == 2

    balanced_batch = _collect(
        "session",
        archive,
        options={"reduction_policy": reduction},
    )
    assert balanced_batch.stats["screening_preset"] == "balanced"
    assert balanced_batch.stats["screening_excluded_conversations"] == 0
    assert balanced_batch.stats["reduction_excluded_conversations"] == 1
    assert "conv-secret-001" in {
        state.session_id for state in balanced_batch.session_states
    }
    assert token not in _serialized(list(balanced_batch.turns))
    assert "[REDACTED" in _serialized(list(balanced_batch.turns))


def _run_kb_cycle(
    base: Path, *, options: dict[str, object]
) -> tuple[str, list[object], str]:
    token = _token()
    kb = _make_kb(base / "kb", token)
    config = write_config(
        base,
        sources=[
            {
                "id": "kb-main",
                "kind": "kb",
                "root": str(kb),
                "options": options,
            }
        ],
    )
    work = base / "index-work"
    report = run_index_cycle(config_path=config, work_dir=work, activate=False)
    assert report["status"] == "BUILD_ONLY", report
    reader = SQLiteIndexReader(
        work / "generations" / report["build_id"] / "context_index.db",
        policy=None,
    )
    try:
        documents = list(reader.all_documents())
    finally:
        reader.close()
    return token, documents, report["build_id"]


def test_index_cycle_kb_balanced_strict_and_permissive_build_end_to_end(
    tmp_path: Path,
) -> None:
    token, balanced_docs, _ = _run_kb_cycle(tmp_path / "balanced", options={})
    assert {doc.native_id for doc in balanced_docs} == {"clean.md", "secret.md"}
    rendered = _serialized(balanced_docs)
    assert token not in rendered
    assert "[REDACTED_TOKEN]" in rendered

    strict_docs: list[object] = []
    token, strict_docs, _ = _run_kb_cycle(
        tmp_path / "strict", options={"screening_preset": "strict"}
    )
    assert [doc.native_id for doc in strict_docs] == ["clean.md"]
    assert token not in _serialized(strict_docs)

    token, permissive_docs, _ = _run_kb_cycle(
        tmp_path / "permissive",
        options={
            "screening_preset": "permissive",
            "screening_permissive_acknowledged": True,
        },
    )
    assert {doc.native_id for doc in permissive_docs} == {"clean.md", "secret.md"}
    secret = next(doc for doc in permissive_docs if doc.native_id == "secret.md")
    assert token in secret.body
    assert secret.redaction_count == 0


def _run_session_cycle(
    base: Path, *, options: dict[str, object]
) -> tuple[str, list[object], set[str]]:
    token = _token()
    archive, _secret = _make_archive(base, token, secret_id="conv-sensitive-001")
    config = write_config(
        base,
        sources=[
            {
                "id": "session-main",
                "kind": "session",
                "root": str(archive),
                "options": options,
            }
        ],
        sessions={
            "enabled": False,
            "tombstones_path": str(base / "session" / "tombstones.json"),
        },
    )
    work = base / "index-work"
    report = run_index_cycle(config_path=config, work_dir=work, activate=False)
    assert report["status"] == "BUILD_ONLY", report
    reader = SQLiteIndexReader(
        work / "generations" / report["build_id"] / "context_index.db",
        policy=None,
    )
    try:
        turns = list(reader.all_turns())
        sessions = {state.session_id for state in reader.session_source_states()}
    finally:
        reader.close()
    return token, turns, sessions


def test_index_cycle_session_balanced_strict_and_permissive_build_end_to_end(
    tmp_path: Path,
) -> None:
    token, balanced_turns, balanced_sessions = _run_session_cycle(
        tmp_path / "balanced", options={}
    )
    assert "conv-sensitive-001" in balanced_sessions
    assert len(balanced_turns) == 8
    rendered = _serialized(balanced_turns)
    assert token not in rendered
    assert "[REDACTED_TOKEN]" in rendered

    token, strict_turns, strict_sessions = _run_session_cycle(
        tmp_path / "strict", options={"screening_preset": "strict"}
    )
    assert "conv-sensitive-001" not in strict_sessions
    assert strict_sessions == {
        "conv-eligible-001",
        "conv-eligible-002",
        "conv-excluded-003",
    }
    assert len(strict_turns) == 6
    assert token not in _serialized(strict_turns)

    token, permissive_turns, permissive_sessions = _run_session_cycle(
        tmp_path / "permissive",
        options={
            "screening_preset": "permissive",
            "screening_permissive_acknowledged": True,
        },
    )
    assert "conv-sensitive-001" in permissive_sessions
    assert len(permissive_turns) == 8
    assert token in _serialized(permissive_turns)


def test_archive_projection_permissive_build_and_screening_report_fields(
    repo_root: Path, tmp_path: Path
) -> None:
    token = _token()
    archive, _secret = _make_archive(tmp_path, token)
    config = write_config(
        tmp_path,
        sources=[
            {
                "id": "archive-main",
                "kind": "session",
                "root": str(archive),
                "options": {
                    "screening_preset": "permissive",
                    "screening_permissive_acknowledged": True,
                },
            }
        ],
        sessions={
            "enabled": False,
            "tombstones_path": str(tmp_path / "session" / "tombstones.json"),
        },
    )
    citation_record = write_citation_record(tmp_path / "citation_record.json")
    key = write_signing_key(tmp_path / "keys")
    reduction = str(
        repo_root / "examples" / "reduction" / "chatgpt-default-v1.json"
    )
    expected_screening = {
        "preset": "permissive",
        "permissive_acknowledged": True,
        "excluded_conversations": 0,
    }
    preflight = preflight_archive_projection(
        config,
        archive_root=archive,
        reduction_policy_path=reduction,
        citation_record_path=citation_record,
        source_id="archive-main",
        synthetic_only=True,
        key_file=key,
    )
    assert preflight["status"] == "PASS", preflight
    assert preflight["screening"] == expected_screening
    assert token not in json.dumps(preflight, sort_keys=True)

    work = tmp_path / "work"
    build = build_archive_projection(
        config,
        archive_root=archive,
        reduction_policy_path=reduction,
        citation_record_path=citation_record,
        work_dir=work,
        build_id="projection-permissive",
        authorize_reduction=True,
        built_at="2026-01-02T00:00:00+00:00",
        synthetic_only=True,
        key_file=key,
    )
    assert build["status"] == "BUILT", build
    assert build["screening"] == expected_screening
    assert token not in json.dumps(build, sort_keys=True)
    projection_manifest = json.loads(
        (work / "generations" / "projection-permissive" / "projection.json").read_text(
            encoding="utf-8"
        )
    )
    assert projection_manifest["screening"] == expected_screening
    reader = SQLiteIndexReader(
        work / "generations" / "projection-permissive" / "context_index.db",
        policy=None,
    )
    try:
        turns = list(reader.all_turns())
    finally:
        reader.close()
    assert any(token in turn.prompt or token in turn.summary for turn in turns)


def test_archive_projection_strict_excludes_and_reports_screening(
    repo_root: Path, tmp_path: Path
) -> None:
    token = _token()
    archive, _secret = _make_archive(tmp_path, token)
    config = write_config(
        tmp_path,
        sources=[
            {
                "id": "archive-main",
                "kind": "session",
                "root": str(archive),
                "options": {"screening_preset": "strict"},
            }
        ],
        sessions={
            "enabled": False,
            "tombstones_path": str(tmp_path / "session" / "tombstones.json"),
        },
    )
    citation_record = write_citation_record(tmp_path / "citation_record.json")
    key = write_signing_key(tmp_path / "keys")
    reduction = str(
        repo_root / "examples" / "reduction" / "chatgpt-default-v1.json"
    )
    expected_screening = {
        "preset": "strict",
        "permissive_acknowledged": False,
        "excluded_conversations": 1,
    }
    preflight = preflight_archive_projection(
        config,
        archive_root=archive,
        reduction_policy_path=reduction,
        citation_record_path=citation_record,
        source_id="archive-main",
        synthetic_only=True,
        key_file=key,
    )
    assert preflight["status"] == "PASS", preflight
    assert preflight["screening"] == expected_screening
    assert preflight["projection"]["conversations_post_tombstone"] == 3
    assert token not in json.dumps(preflight, sort_keys=True)

    work = tmp_path / "work"
    build = build_archive_projection(
        config,
        archive_root=archive,
        reduction_policy_path=reduction,
        citation_record_path=citation_record,
        work_dir=work,
        build_id="projection-strict",
        authorize_reduction=True,
        built_at="2026-01-02T00:00:00+00:00",
        synthetic_only=True,
        key_file=key,
    )
    assert build["status"] == "BUILT", build
    assert build["screening"] == expected_screening
    assert token not in json.dumps(build, sort_keys=True)
    reader = SQLiteIndexReader(
        work / "generations" / "projection-strict" / "context_index.db",
        policy=None,
    )
    try:
        turns = list(reader.all_turns())
        sessions = {state.session_id for state in reader.session_source_states()}
    finally:
        reader.close()
    assert "conv-secret-001" not in sessions
    assert token not in _serialized(turns)
