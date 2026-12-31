"""Synthetic config shape; relative paths only."""

import os
from dataclasses import dataclass
from pathlib import Path

ROOT_ENV = "UNIFIED_CONTEXT_ROOT"


@dataclass(frozen=True)
class LocalConfig:
    silo: str
    repo_root: Path
    kb_root: Path
    workstreams_root: Path
    git_root: Path
    sessions_enabled: bool = False


def _source_repo_root() -> Path | None:
    """Derive the repository root only from the source layout.

    Source layout:
    ``<root>/examples/adapter_skeleton/src/example_context_adapter``.
    Installed wheels have no such parent, so callers must pass ``root`` or
    set ``UNIFIED_CONTEXT_ROOT``.
    """

    for parent in Path(__file__).resolve().parents:
        if (
            (parent / "conformance" / "fixtures").is_dir()
            and (parent / "examples" / "adapter_skeleton").is_dir()
        ):
            return parent
    return None


def resolve_repo_root(root: str | Path | None = None) -> Path:
    if root is not None:
        resolved = Path(root).expanduser().resolve()
    else:
        configured = os.environ.get(ROOT_ENV)
        if configured:
            resolved = Path(configured).expanduser().resolve()
        else:
            source_root = _source_repo_root()
            if source_root is None:
                raise RuntimeError(
                    "repository root is unknown; pass root=... or set "
                    f"{ROOT_ENV} to the repository root"
                )
            resolved = source_root
    fixtures = resolved / "conformance" / "fixtures"
    if not fixtures.is_dir():
        raise FileNotFoundError(
            f"fixtures not found at {fixtures}; set {ROOT_ENV} "
            "to the repository root or pass root=..."
        )
    return resolved


def load_example(root: str | Path | None = None) -> LocalConfig:
    resolved = resolve_repo_root(root)
    base = resolved / "conformance" / "fixtures"
    return LocalConfig(
        silo="silo-a",
        repo_root=resolved,
        kb_root=base / "kb",
        workstreams_root=base / "workstreams",
        git_root=base / "git",
    )
