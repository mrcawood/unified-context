"""WP-I end-to-end canary prune using a produced restore receipt."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path

from unified_context_core.cli import main
from unified_context_core.conformance.runner import load_profile
from unified_context_core.ops.restore import (
    RestoreCheckResult,
    produce_restore_receipt,
)
from unified_context_core.storage.sqlite import SQLiteIndexReader

TOC = """1234; 0 16384 TABLE public uc_generation postgres
1235; 0 16384 TABLE public uc_document postgres
1236; 0 16384 TABLE public uc_chunk postgres
1237; 0 16384 TABLE public uc_activation postgres
"""


class _CanaryAdapter:
    def __init__(self, documents: int, chunks: int) -> None:
        self.result = RestoreCheckResult("PASS", "PASS", documents, chunks)

    def list_dump(self, dump_path: Path) -> str:
        return TOC

    def check(self, restore_target: str) -> RestoreCheckResult:
        return self.result


def _config(tmp_path: Path) -> Path:
    corpus = tmp_path / "corpus"
    (corpus / "kb").mkdir(parents=True, exist_ok=True)
    (corpus / "git").mkdir(parents=True, exist_ok=True)
    (corpus / "workstreams").mkdir(parents=True, exist_ok=True)
    (corpus / "kb" / "alpha.md").write_text(
        "# Alpha Decision\n\nThe alpha canary stays indexed.\n"
    )
    (corpus / "kb" / "beta.md").write_text(
        "# Beta Canary\n\nThe beta canary must be pruned after restore proof.\n"
    )
    receipts = tmp_path / "receipts"
    receipts.mkdir(mode=0o700)
    config = {
        "config_version": "1.0.0",
        "silo": "silo-a",
        "index": {"path": str(tmp_path / "index" / "context_index.db")},
        "sources": [
            {"id": "kb-main", "kind": "kb", "root": str(corpus / "kb")},
        ],
        "policy_scopes": {"default": {"builtin": "generic-v1"}},
        "default_policy_ref": "default",
        "restore_receipts_dir": str(receipts),
    }
    path = tmp_path / "config.json"
    path.write_text(json.dumps(config))
    return path


def _run_json(capsys, argv: list[str]) -> tuple[int, dict]:
    code = main(argv)
    output = capsys.readouterr().out.strip().splitlines()
    payload = json.loads(output[-1]) if output else {}
    return code, payload


def test_restore_receipt_canary_prune_end_to_end(tmp_path: Path, capsys) -> None:
    config = _config(tmp_path)
    work = tmp_path / "index"

    code, build_one = _run_json(
        capsys,
        [
            "index",
            "build",
            "--config",
            str(config),
            "--work-dir",
            str(work),
            "--json",
        ],
    )
    assert code == 0, build_one
    code, activated_one = _run_json(
        capsys,
        [
            "index",
            "activate",
            "--config",
            str(config),
            "--work-dir",
            str(work),
            "--build-id",
            build_one["build_id"],
            "--json",
        ],
    )
    assert code == 0, activated_one
    assert activated_one["status"] == "ACTIVATED"

    # Remove the canary document from the source snapshot and build a new
    # side-by-side generation that plans an absence deletion.
    (tmp_path / "corpus" / "kb" / "beta.md").unlink()
    code, build_two = _run_json(
        capsys,
        [
            "index",
            "build",
            "--config",
            str(config),
            "--work-dir",
            str(work),
            "--json",
        ],
    )
    assert code == 0, build_two
    assert build_two["absence_candidates"] >= 1
    assert build_two["build_id"] != build_one["build_id"]

    dump = tmp_path / "unified-context.dump"
    dump.write_bytes(b"PGDMP-synthetic-canary-dump")
    adapter = _CanaryAdapter(
        documents=int(build_two["document_count"]),
        chunks=1,
    )
    produced = produce_restore_receipt(
        dump_path=dump,
        source_build_id=build_two["build_id"],
        restore_target="synthetic-restore-canary",
        owner="synthetic-owner",
        covered_store_ids=["context-index"],
        covered_realm_ids=["silo-a"],
        receipts_dir=tmp_path / "receipts",
        adapter=adapter,
        verified_at=datetime.now(timezone.utc).replace(microsecond=0),
        ttl_seconds=3600,
        receipt_id="receipt-canary-prune-1",
    )
    assert produced.path is not None

    # Without the receipt, source-driven removal stays blocked.
    code, blocked = _run_json(
        capsys,
        [
            "index",
            "prune",
            "--config",
            str(config),
            "--work-dir",
            str(work),
            "--build-id",
            build_two["build_id"],
            "--authorize-first-prune",
            "--json",
        ],
    )
    assert code == 2
    assert blocked["error"]["code"] == "PRUNE_BLOCKED"
    assert blocked["prune_outcome"]["status"] == "BLOCKED_NO_RESTORE_RECEIPT"

    # A tampered receipt (wrong realm coverage) is also blocked.
    tampered = json.loads(Path(produced.path).read_text())
    tampered["receipt_id"] = "receipt-tampered"
    tampered["covered_realm_ids"] = ["silo-b"]
    tampered["store_checks"][0]["realm_id"] = "silo-b"
    tampered_path = tmp_path / "receipts" / "receipt-tampered.json"
    tampered_path.write_text(json.dumps(tampered))
    tampered_path.chmod(0o600)
    code, blocked_tampered = _run_json(
        capsys,
        [
            "index",
            "prune",
            "--config",
            str(config),
            "--work-dir",
            str(work),
            "--build-id",
            build_two["build_id"],
            "--restore-receipt",
            str(tampered_path),
            "--authorize-first-prune",
            "--json",
        ],
    )
    assert code == 2
    assert blocked_tampered["prune_outcome"]["status"] == "BLOCKED_COVERAGE"

    # Produced receipt lets the canary prune proceed.
    code, pruned = _run_json(
        capsys,
        [
            "index",
            "prune",
            "--config",
            str(config),
            "--work-dir",
            str(work),
            "--build-id",
            build_two["build_id"],
            "--restore-receipt",
            str(produced.path),
            "--authorize-first-prune",
            "--json",
        ],
    )
    assert code == 0, pruned
    assert pruned["status"] == "PRUNED"
    assert pruned["removed_document_count"] >= 1
    pruned_build_id = pruned["build_id"]

    code, activated = _run_json(
        capsys,
        [
            "index",
            "activate",
            "--config",
            str(config),
            "--work-dir",
            str(work),
            "--build-id",
            pruned_build_id,
            "--restore-receipt",
            str(produced.path),
            "--authorize-first-prune",
            "--json",
        ],
    )
    assert code == 0, activated
    assert activated["status"] in {"ACTIVATED", "PRUNED"}

    policy = load_profile("generic-v1").policy
    reader = SQLiteIndexReader(work / "context_index.db", policy=policy)
    try:
        documents = reader.all_documents()
        uris = {document.uri for document in documents}
        titles = {document.title for document in documents}
    finally:
        reader.close()
    assert any("Alpha Decision" in title for title in titles)
    assert all("Beta Canary" not in title for title in titles)
    assert all("beta" not in uri for uri in uris)
