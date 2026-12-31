"""Test-only builders that use the public core contracts."""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

from unified_context_core.connectors.base import FULL_SNAPSHOT


def abs_path(*parts: str) -> str:
    """Build an absolute path without embedding a private path literal."""

    return os.sep.join(("", *parts))


def make_turn(silo: str, session_id: str, index: int, marker: str):
    from unified_context_core.conformance.runner import _security_make_turn

    return _security_make_turn(silo, session_id, index, marker)


def make_service(config, policy, reader):
    """A minimal duck-typed service matching the MCP tool facade."""

    return SimpleNamespace(
        core=SimpleNamespace(config=config),
        policy=policy,
        reader=lambda: reader,
    )


def config_for(work: Path):
    from unified_context_core.models import (
        CoreConfig,
        IndexConfig,
        PolicyConfig,
        SourceConfig,
    )

    work.mkdir(parents=True, exist_ok=True)
    return CoreConfig(
        config_version="1.0.0",
        silo="silo-a",
        index=IndexConfig(path=work / "context_index.db"),
        sources=(
            SourceConfig(id="kb-main", kind="kb", root=work / "kb"),
            SourceConfig(id="git-main", kind="git", root=work / "git"),
            SourceConfig(
                id="workstreams-main",
                kind="workstream",
                root=work / "workstreams",
            ),
        ),
        policy_scopes={"default": PolicyConfig(builtin="generic-v1")},
        default_policy_ref="default",
    )


def build_index(profile, documents, work: Path, *, build_id: str = "test-build"):
    from unified_context_core.conformance.runner import _make_batch
    from unified_context_core.storage.conformance import (
        _build_generation,
        _config,
    )
    from unified_context_core.storage.registry import builtin_registry
    from unified_context_core.storage.sqlite import SQLiteIndexReader

    work = Path(work)
    work.mkdir(parents=True, exist_ok=True)
    by_source: dict[str, list] = {}
    for document in documents:
        by_source.setdefault(document.source_instance, []).append(document)
    batches = tuple(
        _make_batch(source_id, FULL_SNAPSHOT, tuple(docs))
        for source_id, docs in sorted(by_source.items())
    )
    index_path, plan, metadata, receipt = _build_generation(
        profile=profile,
        work=work,
        documents=documents,
        batches=batches,
        build_id=build_id,
        backend_factory=builtin_registry().resolve("sqlite"),
        config=_config(work),
    )
    reader = SQLiteIndexReader(index_path, policy=profile.policy)
    return index_path, plan, metadata, reader, receipt


def run_docs(profile, work: Path, *, build_id: str = "run-build"):
    from unified_context_core.conformance.fixtures.generator import (
        write_synthetic_corpus,
    )
    from unified_context_core.conformance.runner import collect_profile_documents

    work = Path(work)
    if not (work / "fixture-manifest.json").is_file():
        write_synthetic_corpus(work)
    documents, _batches = collect_profile_documents(profile, work)
    return build_index(profile, documents, work, build_id=build_id)


def secret_provider(secret: str):
    class _Provider:
        def generation(self) -> str:
            return "synthetic-secret-generation"

        def contains_known_secret(self, text: str) -> bool:
            return secret in text

    return _Provider()
