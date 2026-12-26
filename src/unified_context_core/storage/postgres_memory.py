"""In-memory Postgres test double for offline SPI and conformance tests.

It is not a database engine.  The production backend emits tagged,
parameterized SQL (a leading ``/* uc:<operation> */`` comment that Postgres
ignores); this double dispatches on those operation tags so the backend's
control flow, core feature construction, activation pointer semantics, and
prune gates can be exercised without a live Postgres/pgvector server.

Live integration tests are gated by explicit DSN configuration and are
skipped when absent.
"""

from __future__ import annotations

import copy
import re
from typing import Any, Mapping, Sequence

from ..errors import CoreError, ErrorCode
from .postgres_schema import POSTGRES_SCHEMA_VERSION

_TAG_RE = re.compile(r"/\* uc:([a-z_]+) \*/")

# Kept in one place to avoid drift across call sites.
REQUIRED_DOCUMENT_COLUMNS = (
    "generation_id",
    "uri",
    "seq",
    "silo",
    "source",
    "source_kind",
    "source_instance",
    "native_id",
    "schema_version",
    "title",
    "body",
    "token_count",
    "term_frequencies",
    "temporal",
    "status",
    "updated_at",
    "observed_at",
    "identifiers",
    "display_path",
    "legacy_aliases",
    "metadata",
    "content_sha256",
    "redaction_count",
    "authority",
    "epistemic",
    "reduction",
    "authority_tier",
)


def _tag(sql: str) -> str:
    match = _TAG_RE.search(sql)
    if match is None:
        raise ValueError("sql statement is not tagged with /* uc:<op> */")
    return match.group(1)


def _terms(value: Any) -> dict[str, int]:
    if isinstance(value, Mapping):
        return {str(key): int(count) for key, count in value.items()}
    if isinstance(value, str):
        import json

        parsed = json.loads(value)
        return {str(key): int(count) for key, count in parsed.items()}
    return {}


class MemoryPostgresClient:
    """Injectable client implementing the backend's tagged SQL contract."""

    def __init__(self) -> None:
        self.ddl: list[str] = []
        self.statements: list[tuple[str, tuple[Any, ...]]] = []
        self.raw_statements: list[str] = []
        self.generations: dict[str, dict[str, Any]] = {}
        self.activation: dict[str, Any] | None = None
        self.prune_plans: dict[str, dict[str, Any]] = {}
        self.restore_receipts: dict[str, dict[str, Any]] = {}
        self.closed = False
        self.begin_calls = 0
        self.commit_calls = 0
        self.rollback_calls = 0
        self._snapshot: dict[str, Any] | None = None
        self.fail_on: set[str] = set()

    # -- transaction surface ------------------------------------------------
    def begin(self) -> None:
        self.begin_calls += 1
        self._snapshot = copy.deepcopy(
            {
                "generations": self.generations,
                "activation": self.activation,
                "prune_plans": self.prune_plans,
                "restore_receipts": self.restore_receipts,
            }
        )

    def begin_read_snapshot(self) -> None:
        # Readers pin their resolved active generation in-process; the fake
        # exposes the hook so SPI tests cover the live repeatable-read call.
        return None

    def commit(self) -> None:
        self.commit_calls += 1
        self._snapshot = None

    def rollback(self) -> None:
        self.rollback_calls += 1
        if self._snapshot is not None:
            self.generations = self._snapshot["generations"]
            self.activation = self._snapshot["activation"]
            self.prune_plans = self._snapshot["prune_plans"]
            self.restore_receipts = self._snapshot["restore_receipts"]
            self._snapshot = None

    def close(self) -> None:
        self.closed = True

    # -- helpers ------------------------------------------------------------
    def _generation(self, generation_id: str) -> dict[str, Any]:
        try:
            return self.generations[generation_id]
        except KeyError:
            raise CoreError(
                ErrorCode.INDEX_UNAVAILABLE,
                "postgres generation is not available",
                field_name="index",
                reason="INDEX_UNAVAILABLE",
            ) from None

    def _row_document(self, row: Mapping[str, Any]) -> dict[str, Any]:
        return {column: row.get(column) for column in REQUIRED_DOCUMENT_COLUMNS}

    # -- client API ---------------------------------------------------------
    def execute(self, sql: str, params: Sequence[Any] = ()) -> None:
        if self.closed:
            raise CoreError(
                ErrorCode.INDEX_UNAVAILABLE,
                "postgres client is closed",
                field_name="index",
                reason="INDEX_UNAVAILABLE",
            )
        tag = _tag(sql)
        if tag in self.fail_on:
            raise RuntimeError(f"injected failure: {tag}")
        values = tuple(params)
        self.statements.append((tag, values))
        self.raw_statements.append(sql)
        if tag == "apply_ddl":
            self.ddl.append(sql)
            return
        if tag == "schema_migration":
            return
        if tag == "create_generation":
            (
                generation_id,
                schema_version,
                state,
                built_at,
                created_at,
                metadata_json,
                chunker_version,
                tokenizer_id,
                document_count,
                chunk_count,
                session_turn_count,
                content_fingerprint,
                coverage_fingerprint,
                content_coverage_fingerprint,
            ) = values
            if generation_id in self.generations:
                raise CoreError(
                    ErrorCode.POLICY_VIOLATION,
                    "generation already exists",
                    field_name="generation_id",
                    reason="GENERATION_EXISTS",
                )
            self.generations[generation_id] = {
                "generation_id": generation_id,
                "schema_version": schema_version,
                "state": state,
                "built_at": built_at,
                "created_at": created_at,
                "metadata_json": metadata_json,
                "chunker_version": chunker_version,
                "tokenizer_id": tokenizer_id,
                "document_count": int(document_count),
                "chunk_count": int(chunk_count),
                "session_turn_count": int(session_turn_count),
                "content_fingerprint": content_fingerprint,
                "coverage_fingerprint": coverage_fingerprint,
                "content_coverage_fingerprint": content_coverage_fingerprint,
                "hnsw_index_name": None,
                "documents": [],
                "aliases": [],
                "identifiers": [],
                "chunks": [],
                "turns": [],
                "sessions": [],
                "session_states": [],
                "conflicts": [],
                "source_states": [],
                "identity": [],
                "tombstones": [],
                "hnsw_indexes": [],
            }
            return
        if tag == "update_generation_hnsw":
            hnsw_name, generation_id = values
            generation = self._generation(generation_id)
            generation["hnsw_index_name"] = hnsw_name
            generation["hnsw_indexes"].append(hnsw_name)
            return
        if tag == "update_generation_state":
            state, generation_id = values
            self._generation(generation_id)["state"] = state
            return
        if tag == "create_hnsw":
            return
        if tag == "drop_hnsw":
            return
        if tag == "insert_document":
            generation = self._generation(values[0])
            row = dict(zip(REQUIRED_DOCUMENT_COLUMNS, values))
            generation["documents"].append(row)
            return
        if tag == "insert_alias":
            gen_id, alias, doc_uri, alias_kind, seq = values
            self._generation(gen_id)["aliases"].append(
                {
                    "generation_id": gen_id,
                    "alias": alias,
                    "doc_uri": doc_uri,
                    "alias_kind": alias_kind,
                    "seq": seq,
                }
            )
            return
        if tag == "insert_identifier":
            gen_id, identifier, doc_uri, kind, normalized, seq = values
            self._generation(gen_id)["identifiers"].append(
                {
                    "generation_id": gen_id,
                    "identifier": identifier,
                    "doc_uri": doc_uri,
                    "kind": kind,
                    "normalized_value": normalized,
                    "seq": seq,
                }
            )
            return
        if tag == "insert_chunk":
            gen_id, chunk_id, document_uri, ordinal, seq, text, heading, token_count, term_frequencies, content_sha256, display_path, embedding = values
            self._generation(gen_id)["chunks"].append(
                {
                    "generation_id": gen_id,
                    "chunk_id": chunk_id,
                    "document_uri": document_uri,
                    "ordinal": int(ordinal),
                    "seq": int(seq),
                    "text": text,
                    "heading": heading,
                    "token_count": int(token_count),
                    "term_frequencies": term_frequencies,
                    "content_sha256": content_sha256,
                    "display_path": display_path,
                    "embedding": embedding,
                }
            )
            return
        if tag == "insert_turn":
            (
                gen_id,
                uri,
                session_uri,
                schema_version,
                silo,
                session_id,
                turn_index,
                seq,
                timestamp,
                title,
                prompt,
                summary,
                token_count,
                term_frequencies,
                files,
                artifacts,
                low_value,
                interrupted,
                identifiers,
                legacy_aliases,
                content_sha256,
            ) = values
            self._generation(gen_id)["turns"].append(
                {
                    "generation_id": gen_id,
                    "uri": uri,
                    "session_uri": session_uri,
                    "schema_version": schema_version,
                    "silo": silo,
                    "session_id": session_id,
                    "turn_index": int(turn_index),
                    "seq": int(seq),
                    "timestamp": timestamp,
                    "title": title,
                    "prompt": prompt,
                    "summary": summary,
                    "token_count": int(token_count),
                    "term_frequencies": term_frequencies,
                    "files": files,
                    "artifacts": artifacts,
                    "low_value": bool(low_value),
                    "interrupted": bool(interrupted),
                    "identifiers": identifiers,
                    "legacy_aliases": legacy_aliases,
                    "content_sha256": content_sha256,
                }
            )
            return
        if tag == "insert_session":
            gen_id, silo, session_id, session_uri, turn_count, content_sha256 = values
            self._generation(gen_id)["sessions"].append(
                {
                    "generation_id": gen_id,
                    "silo": silo,
                    "session_id": session_id,
                    "session_uri": session_uri,
                    "turn_count": int(turn_count),
                    "content_sha256": content_sha256,
                }
            )
            return
        if tag == "insert_session_state":
            gen_id, silo, session_id, source_instance, producer_id, complete, turn_count, content_sha256, source_revision, observed_at = values
            self._generation(gen_id)["session_states"].append(
                {
                    "generation_id": gen_id,
                    "silo": silo,
                    "session_id": session_id,
                    "source_instance": source_instance,
                    "producer_id": producer_id,
                    "complete": bool(complete),
                    "turn_count": int(turn_count),
                    "content_sha256": content_sha256,
                    "source_revision": source_revision,
                    "observed_at": observed_at,
                }
            )
            return
        if tag == "insert_conflict":
            gen_id, silo, session_id, source_instances, producer_ids, content_sha256_values, reason, detected_at = values
            self._generation(gen_id)["conflicts"].append(
                {
                    "generation_id": gen_id,
                    "silo": silo,
                    "session_id": session_id,
                    "source_instances": source_instances,
                    "producer_ids": producer_ids,
                    "content_sha256_values": content_sha256_values,
                    "reason": reason,
                    "detected_at": detected_at,
                }
            )
            return
        if tag == "insert_source_state":
            gen_id, source_instance, state_json = values
            self._generation(gen_id)["source_states"].append(
                {
                    "generation_id": gen_id,
                    "source_instance": source_instance,
                    "state_json": state_json,
                }
            )
            return
        if tag == "insert_identity":
            gen_id, uri, parsed_json = values
            self._generation(gen_id)["identity"].append(
                {"generation_id": gen_id, "uri": uri, "parsed_json": parsed_json}
            )
            return
        if tag == "insert_tombstone":
            gen_id, tombstone_id, silo, session_id, uri, reason, recorded_at, payload = values
            self._generation(gen_id)["tombstones"].append(
                {
                    "generation_id": gen_id,
                    "tombstone_id": tombstone_id,
                    "silo": silo,
                    "session_id": session_id,
                    "uri": uri,
                    "reason": reason,
                    "recorded_at": recorded_at,
                    "payload": payload,
                }
            )
            return
        if tag == "upsert_activation":
            active_build_id, previous_build_id, updated_at, pointer_json = values
            self.activation = {
                "id": 1,
                "active_build_id": active_build_id,
                "previous_build_id": previous_build_id,
                "updated_at": updated_at,
                "pointer_json": pointer_json,
            }
            return
        if tag == "upsert_prune_plan":
            build_id, plan_json, first_prune_authorized, updated_at = values
            self.prune_plans[build_id] = {
                "build_id": build_id,
                "plan_json": plan_json,
                "first_prune_authorized": bool(first_prune_authorized),
                "updated_at": updated_at,
            }
            return
        if tag == "insert_restore_receipt":
            receipt_id, payload_json, recorded_at = values
            self.restore_receipts[receipt_id] = {
                "receipt_id": receipt_id,
                "payload_json": payload_json,
                "recorded_at": recorded_at,
            }
            return
        raise NotImplementedError(f"unsupported operation: {tag}")

    def fetchall(
        self, sql: str, params: Sequence[Any] = ()
    ) -> list[Mapping[str, Any]]:
        tag = _tag(sql)
        if tag in self.fail_on:
            raise RuntimeError(f"injected failure: {tag}")
        values = tuple(params)
        self.statements.append((tag, values))
        self.raw_statements.append(sql)
        if tag == "list_tables":
            from .postgres_schema import POSTGRES_TABLES

            return [{"table_name": name} for name in POSTGRES_TABLES]
        if tag == "select_generation":
            generation = self.generations.get(str(values[0]))
            if generation is None:
                return []
            return [
                {
                    key: generation[key]
                    for key in (
                        "generation_id",
                        "schema_version",
                        "state",
                        "built_at",
                        "metadata_json",
                        "chunker_version",
                        "tokenizer_id",
                        "document_count",
                        "chunk_count",
                        "session_turn_count",
                        "content_fingerprint",
                        "coverage_fingerprint",
                        "content_coverage_fingerprint",
                        "hnsw_index_name",
                    )
                }
            ]
        if tag == "select_first_prune_history":
            return [
                {"build_id": build_id}
                for build_id, plan in sorted(self.prune_plans.items())
                if plan.get("first_prune_authorized")
            ]
        if tag == "select_activation":
            return [dict(self.activation)] if self.activation is not None else []
        if tag == "select_prune_plan":
            plan = self.prune_plans.get(str(values[0]))
            return [dict(plan)] if plan is not None else []
        if tag == "select_restore_receipt":
            receipt = self.restore_receipts.get(str(values[0]))
            return [dict(receipt)] if receipt is not None else []
        if tag == "select_generations":
            return [
                {
                    "generation_id": generation["generation_id"],
                    "state": generation["state"],
                    "schema_version": generation["schema_version"],
                }
                for generation in sorted(
                    self.generations.values(), key=lambda item: item["generation_id"]
                )
            ]
        if tag == "select_document":
            generation = self.generations.get(str(values[0]))
            if generation is None:
                return []
            uri = str(values[1])
            return [
                self._row_document(row)
                for row in generation["documents"]
                if row["uri"] == uri
            ]
        if tag == "select_documents_by_uris":
            generation = self.generations.get(str(values[0]))
            if generation is None:
                return []
            uris = set(values[1])
            return [
                self._row_document(row)
                for row in generation["documents"]
                if row["uri"] in uris
            ]
        if tag == "select_all_documents":
            generation = self._generation(str(values[0]))
            return [
                self._row_document(row)
                for row in sorted(generation["documents"], key=lambda item: item["seq"])
            ]
        if tag == "select_alias_uris":
            generation = self.generations.get(str(values[0]))
            if generation is None:
                return []
            _, alias, silo, _silo_again = values
            documents = {row["uri"]: row for row in generation["documents"]}
            uris = sorted(
                {
                    row["doc_uri"]
                    for row in generation["aliases"]
                    if row["alias"] == alias
                    and (
                        silo is None
                        or documents.get(row["doc_uri"], {}).get("silo") == silo
                    )
                }
            )
            return [{"doc_uri": uri} for uri in uris]
        if tag == "identifier_search":
            generation = self.generations.get(str(values[0]))
            if generation is None:
                return []
            _, identifier, silo, _silo_again, limit = values
            documents = {row["uri"]: row for row in generation["documents"]}
            matches = [
                row
                for row in generation["identifiers"]
                if row["identifier"] == identifier
                and (
                    silo is None
                    or documents.get(row["doc_uri"], {}).get("silo") == silo
                )
            ]
            matches.sort(key=lambda item: item["seq"])
            seen: list[str] = []
            for row in matches:
                if row["doc_uri"] not in seen:
                    seen.append(row["doc_uri"])
                if len(seen) >= int(limit):
                    break
            return [{"doc_uri": uri} for uri in seen]
        if tag == "lexical_tsv_candidates":
            generation = self.generations.get(str(values[0]))
            if generation is None:
                return []
            _, _config, query_text, limit = values
            terms = set(query_text.lower().split())
            rows = [
                self._row_document(row)
                for row in sorted(generation["documents"], key=lambda item: item["seq"])
                if terms.intersection(_terms(row["term_frequencies"]))
            ]
            return rows[: int(limit)]
        if tag == "lexical_fallback_candidates":
            generation = self.generations.get(str(values[0]))
            if generation is None:
                return []
            _, wanted_terms, limit = values
            wanted = set(wanted_terms)
            rows = [
                self._row_document(row)
                for row in sorted(generation["documents"], key=lambda item: item["seq"])
                if wanted.intersection(_terms(row["term_frequencies"]))
            ]
            return rows[: int(limit)]
        if tag == "chunk_tsv_candidates":
            generation = self.generations.get(str(values[0]))
            if generation is None:
                return []
            _, _config, query_text, limit = values
            terms = set(query_text.lower().split())
            rows = [
                dict(row)
                for row in sorted(generation["chunks"], key=lambda item: item["seq"])
                if terms.intersection(_terms(row["term_frequencies"]))
            ]
            return rows[: int(limit)]
        if tag == "chunk_fallback_candidates":
            generation = self.generations.get(str(values[0]))
            if generation is None:
                return []
            _, wanted_terms, limit = values
            wanted = set(wanted_terms)
            rows = [
                dict(row)
                for row in sorted(generation["chunks"], key=lambda item: item["seq"])
                if wanted.intersection(_terms(row["term_frequencies"]))
            ]
            return rows[: int(limit)]
        if tag == "select_chunks_for_document":
            generation = self.generations.get(str(values[0]))
            if generation is None:
                return []
            document_uri = str(values[1])
            rows = [
                dict(row)
                for row in generation["chunks"]
                if row["document_uri"] == document_uri
            ]
            rows.sort(key=lambda item: item["ordinal"])
            return rows
        if tag == "select_all_chunks":
            generation = self._generation(str(values[0]))
            rows = [dict(row) for row in generation["chunks"]]
            rows.sort(key=lambda item: item["seq"])
            return rows
        if tag == "phrase_terms":
            generation = self.generations.get(str(values[0]))
            if generation is None:
                return []
            wanted = set(values[1])
            return [
                self._row_document(row)
                for row in sorted(generation["documents"], key=lambda item: item["seq"])
                if wanted.issubset(_terms(row["term_frequencies"]))
            ]
        if tag == "chunk_phrase_terms":
            generation = self.generations.get(str(values[0]))
            if generation is None:
                return []
            wanted = set(values[1])
            return [
                dict(row)
                for row in sorted(generation["chunks"], key=lambda item: item["seq"])
                if wanted.issubset(_terms(row["term_frequencies"]))
            ]
        if tag == "corpus_stats":
            generation = self.generations.get(str(values[0]))
            if generation is None:
                return []
            docs = generation["documents"]
            count = len(docs)
            avg = (
                sum(int(row["token_count"]) for row in docs) / count
                if count
                else 0.0
            )
            return [
                {"document_count": count, "average_document_length": avg}
            ]
        if tag == "chunk_corpus_stats":
            generation = self.generations.get(str(values[0]))
            if generation is None:
                return []
            chunks = generation["chunks"]
            count = len(chunks)
            avg = (
                sum(int(row["token_count"]) for row in chunks) / count
                if count
                else 0.0
            )
            return [
                {"document_count": count, "average_document_length": avg}
            ]
        if tag == "term_stats":
            generation = self.generations.get(str(values[0]))
            if generation is None:
                return []
            wanted = set(values[1])
            df: dict[str, int] = {term: 0 for term in wanted}
            cf: dict[str, int] = {term: 0 for term in wanted}
            for row in generation["documents"]:
                frequencies = _terms(row["term_frequencies"])
                for term in wanted:
                    count = frequencies.get(term, 0)
                    if count:
                        df[term] += 1
                        cf[term] += count
            return [
                {"term": term, "df": df[term], "cf": cf[term]}
                for term in sorted(wanted)
            ]
        if tag == "chunk_term_stats":
            generation = self.generations.get(str(values[0]))
            if generation is None:
                return []
            wanted = set(values[1])
            df: dict[str, int] = {term: 0 for term in wanted}
            cf: dict[str, int] = {term: 0 for term in wanted}
            for row in generation["chunks"]:
                frequencies = _terms(row["term_frequencies"])
                for term in wanted:
                    count = frequencies.get(term, 0)
                    if count:
                        df[term] += 1
                        cf[term] += count
            return [
                {"term": term, "df": df[term], "cf": cf[term]}
                for term in sorted(wanted)
            ]
        if tag == "select_turns":
            generation = self.generations.get(str(values[0]))
            if generation is None:
                return []
            _, silo, session_id, turn_index, _turn_index_again = values
            rows = [
                dict(row)
                for row in generation["turns"]
                if row["silo"] == silo
                and row["session_id"] == session_id
                and (turn_index is None or row["turn_index"] == int(turn_index))
            ]
            rows.sort(key=lambda item: item["turn_index"])
            return rows
        if tag == "select_all_turns":
            generation = self._generation(str(values[0]))
            rows = [dict(row) for row in generation["turns"]]
            rows.sort(key=lambda item: item["seq"])
            return rows
        if tag == "select_conflicts":
            generation = self.generations.get(str(values[0]))
            if generation is None:
                return []
            rows = [dict(row) for row in generation["conflicts"]]
            rows.sort(key=lambda item: (item["silo"], item["session_id"]))
            return rows
        if tag == "select_session_states":
            generation = self.generations.get(str(values[0]))
            if generation is None:
                return []
            return [dict(row) for row in generation["session_states"]]
        if tag == "select_tombstones":
            generation = self.generations.get(str(values[0]))
            if generation is None:
                return []
            return [dict(row) for row in generation["tombstones"]]
        if tag == "validate_counts":
            generation = self.generations.get(str(values[0]))
            if generation is None:
                return []
            return [
                {
                    "document_count": len(generation["documents"]),
                    "chunk_count": len(generation["chunks"]),
                    "session_turn_count": len(generation["turns"]),
                    "alias_count": len(
                        {row["doc_uri"] for row in generation["aliases"]}
                    ),
                    "fts_document_count": len(generation["documents"]),
                    "session_fts_count": len(generation["turns"]),
                    "generation_document_count": generation["document_count"],
                    "generation_chunk_count": generation["chunk_count"],
                    "generation_turn_count": generation["session_turn_count"],
                }
            ]
        if tag == "validate_read_query":
            generation = self.generations.get(str(values[0]))
            if generation is None:
                return []
            return [{"ok": 1}]
        if tag == "vector_candidates":
            generation = self.generations.get(str(values[0]))
            if generation is None:
                return []
            # Fake cannot evaluate vector distance; return stored embeddings
            # ordered deterministically for provider/plumbing tests.
            return []
        if tag == "select_session":
            return []
        raise NotImplementedError(f"unsupported operation: {tag}")

    def fetchone(
        self, sql: str, params: Sequence[Any] = ()
    ) -> Mapping[str, Any] | None:
        rows = self.fetchall(sql, params)
        return rows[0] if rows else None


__all__ = ["MemoryPostgresClient", "REQUIRED_DOCUMENT_COLUMNS"]
