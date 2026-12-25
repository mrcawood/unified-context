"""Core-owned compatibility retrieval for frozen adapter profiles.

The adapter must not own a second retrieval engine.  This module reproduces
the frozen legacy retrieval semantics over an in-memory projection of
normalized core records, using core policy values for lexical extraction,
ranking multipliers, and presentation-independent scoring.  It imports no
adapter code and contains no silo-specific roots or identifiers.
"""

from __future__ import annotations

from dataclasses import dataclass
import re
import sqlite3
from typing import Mapping, Sequence

from ..models import Document, Turn
from ..policy.base import PolicyPack
from .rrf import rrf_scores

# The compatibility projection deliberately mirrors the legacy v2 table
# shape so SQLite FTS5 tokenization/bm25 behavior is identical.  It is an
# in-memory read model only; it never writes source data or indexes.
_COMPATIBILITY_SCHEMA = """
CREATE TABLE index_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE identifiers (
    identifier TEXT NOT NULL,
    doc_id INTEGER NOT NULL,
    kind TEXT NOT NULL,
    UNIQUE(identifier, doc_id)
);
CREATE TABLE kb_docs (
    id INTEGER PRIMARY KEY,
    source TEXT NOT NULL,
    path TEXT NOT NULL UNIQUE,
    title TEXT,
    body TEXT NOT NULL,
    temporal TEXT,
    status TEXT,
    updated TEXT
);
CREATE VIRTUAL TABLE context_fts USING fts5(
    title, body, source, content='kb_docs', content_rowid='id'
);
CREATE TRIGGER kb_docs_ai AFTER INSERT ON kb_docs BEGIN
    INSERT INTO context_fts(rowid, title, body, source)
    VALUES (new.id, new.title, new.body, new.source);
END;
CREATE TABLE session_turns (
    id INTEGER PRIMARY KEY,
    uri TEXT UNIQUE,
    silo TEXT,
    session_id TEXT,
    turn_index INTEGER,
    ts TEXT,
    title TEXT,
    prompt TEXT,
    summary TEXT,
    files TEXT,
    artifacts TEXT,
    low_value INTEGER,
    interrupted INTEGER
);
CREATE VIRTUAL TABLE session_fts USING fts5(
    title, prompt, summary, files,
    content='session_turns', content_rowid='id'
);
CREATE TRIGGER session_turns_ai AFTER INSERT ON session_turns BEGIN
    INSERT INTO session_fts(rowid, title, prompt, summary, files)
    VALUES (new.id, new.title, new.prompt, new.summary, new.files);
END;
CREATE TABLE session_identifiers (
    identifier TEXT NOT NULL,
    turn_id INTEGER NOT NULL,
    kind TEXT NOT NULL,
    UNIQUE(identifier, turn_id)
);
"""


def _document_values(document: Document) -> dict[str, object]:
    metadata = dict(document.metadata)
    return {
        "source": document.source_kind,
        "path": str(metadata.get("legacy_path", document.display_path)),
        "title": document.title,
        "body": document.body,
        "temporal": str(metadata.get("legacy_temporal", document.temporal)),
        "status": str(metadata.get("legacy_status", document.status)),
        "updated": str(metadata.get("legacy_updated", document.updated_at or "")),
        "identifiers": tuple(
            (identifier.value, identifier.kind)
            for identifier in document.identifiers
        ),
    }


def _turn_values(turn: Turn) -> dict[str, object]:
    legacy_uri = turn.legacy_aliases[0] if turn.legacy_aliases else (
        f"session://{turn.silo}/{turn.session_id}/{turn.turn_index}"
    )
    return {
        "id": legacy_uri,
        "uri": legacy_uri,
        "silo": turn.silo,
        "session_id": turn.session_id,
        "turn_index": turn.turn_index,
        "ts": turn.timestamp,
        "title": turn.title,
        "prompt": turn.prompt,
        "summary": turn.summary,
        "files": " ".join(turn.files),
        "artifacts": ", ".join(turn.artifacts),
        "low_value": turn.low_value,
        "interrupted": turn.interrupted,
        "identifiers": tuple(
            (identifier.value, identifier.kind)
            for identifier in turn.identifiers
        ),
    }


class CompatibilityProjection:
    """In-memory legacy-shaped projection of normalized core records."""

    def __init__(
        self,
        documents: Sequence[Document] = (),
        turns: Sequence[Turn] = (),
        metadata: Mapping[str, object] | None = None,
    ) -> None:
        self.connection = sqlite3.connect(":memory:")
        self.connection.executescript(_COMPATIBILITY_SCHEMA)
        for document in documents:
            values = _document_values(document)
            cursor = self.connection.execute(
                "INSERT INTO kb_docs("
                "source,path,title,body,temporal,status,updated"
                ") VALUES(?,?,?,?,?,?,?)",
                tuple(
                    values[key]
                    for key in (
                        "source",
                        "path",
                        "title",
                        "body",
                        "temporal",
                        "status",
                        "updated",
                    )
                ),
            )
            for identifier, kind in values["identifiers"]:  # type: ignore[union-attr]
                self.connection.execute(
                    "INSERT OR IGNORE INTO identifiers VALUES(?,?,?)",
                    (identifier, cursor.lastrowid, kind),
                )
        for turn in turns:
            values = _turn_values(turn)
            cursor = self.connection.execute(
                "INSERT INTO session_turns("
                "uri,silo,session_id,turn_index,ts,title,prompt,summary,"
                "files,artifacts,low_value,interrupted"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    values["id"],
                    values["silo"],
                    values["session_id"],
                    values["turn_index"],
                    values["ts"],
                    values["title"],
                    values["prompt"],
                    values["summary"],
                    values["files"],
                    values["artifacts"],
                    1 if values["low_value"] else 0,
                    1 if values["interrupted"] else 0,
                ),
            )
            for identifier, kind in values["identifiers"]:  # type: ignore[union-attr]
                self.connection.execute(
                    "INSERT OR IGNORE INTO session_identifiers VALUES(?,?,?)",
                    (identifier, cursor.lastrowid, kind),
                )
        self.connection.executemany(
            "INSERT OR REPLACE INTO index_meta VALUES(?, ?)",
            [
                (str(key), str(value))
                for key, value in dict(metadata or {}).items()
            ],
        )
        self.connection.commit()

    @classmethod
    def from_reader(
        cls,
        reader: object,
        metadata: Mapping[str, object] | None = None,
    ) -> "CompatibilityProjection":
        return cls(
            tuple(reader.all_documents()),  # type: ignore[attr-defined]
            tuple(reader.all_turns()),  # type: ignore[attr-defined]
            metadata,
        )

    def close(self) -> None:
        self.connection.close()


@dataclass(frozen=True)
class CompatibilitySearchResponse:
    """Legacy-shaped results plus index metadata for compatibility callers."""

    results: tuple[dict[str, object], ...]
    meta: Mapping[str, object]


class CompatibilityRetriever:
    """Frozen legacy retrieval semantics over a compatibility projection."""

    def __init__(
        self,
        projection: CompatibilityProjection | sqlite3.Connection,
        policy: PolicyPack,
    ) -> None:
        self.connection = (
            projection.connection
            if isinstance(projection, CompatibilityProjection)
            else projection
        )
        self.policy = policy

    # -- lexical policy surfaces -----------------------------------------
    def _terms(self, query: str) -> list[str]:
        return list(self.policy.query_terms(query))

    def _phrases(self, query: str) -> list[str]:
        return list(self.policy.query_phrases(query))

    def _identifiers(self, text: str) -> list[str]:
        return [
            identifier.value
            for identifier in self.policy.extract_identifiers(text)
        ]

    @staticmethod
    def _fts_query(terms: Sequence[str]) -> str:
        if not terms:
            return '""'
        return " OR ".join(
            '"' + term.replace('"', '""') + '"' for term in terms
        )

    @staticmethod
    def _phrase_query(phrase: str) -> str:
        return '"' + phrase.replace('"', '""') + '"'

    # -- legacy-shaped SQL primitives ------------------------------------
    def _search(self, query: str, limit: int) -> list[dict[str, object]]:
        rows = self.connection.execute(
            "SELECT d.id,d.source,d.path,d.title,d.body,d.temporal,"
            "d.status,d.updated,bm25(context_fts) AS rank "
            "FROM context_fts JOIN kb_docs d ON d.id=context_fts.rowid "
            "WHERE context_fts MATCH ? ORDER BY rank LIMIT ?",
            (query, limit),
        ).fetchall()
        return [
            dict(
                zip(
                    (
                        "id",
                        "source",
                        "path",
                        "title",
                        "body",
                        "temporal",
                        "status",
                        "updated",
                        "rank",
                    ),
                    row,
                )
            )
            for row in rows
        ]

    def _identifier_search(
        self, identifier: str, limit: int
    ) -> list[dict[str, object]]:
        rows = self.connection.execute(
            "SELECT d.id,d.source,d.path,d.title,d.body,d.temporal,"
            "d.status,d.updated,1.0 AS rank "
            "FROM identifiers i JOIN kb_docs d ON d.id=i.doc_id "
            "WHERE i.identifier=? "
            "ORDER BY (CASE WHEN d.source = 'workstream' "
            "AND d.status = 'active' THEN 0 ELSE 1 END),"
            "(CASE WHEN d.temporal = 'head' THEN 0 "
            "WHEN d.temporal = 'living' THEN 1 ELSE 2 END), d.id "
            "LIMIT ?",
            (identifier, limit),
        ).fetchall()
        results = [
            dict(
                zip(
                    (
                        "id",
                        "source",
                        "path",
                        "title",
                        "body",
                        "temporal",
                        "status",
                        "updated",
                        "rank",
                    ),
                    row,
                )
            )
            for row in rows
        ]
        for result in results:
            result["tier"] = 1
            result["is_identifier_hit"] = True
            result["matched_identifier"] = identifier
            if (
                result.get("source") == "workstream"
                and result.get("status") == "active"
            ):
                result["pinned_tier1"] = True
        return results

    def _session_search(
        self, query: str, limit: int
    ) -> list[dict[str, object]]:
        rows = self.connection.execute(
            "SELECT t.id,t.uri,t.silo,t.session_id,t.turn_index,t.ts,"
            "t.title,t.prompt,t.summary,t.files,t.artifacts,t.low_value,"
            "t.interrupted,bm25(session_fts) AS rank "
            "FROM session_fts JOIN session_turns t "
            "ON t.id=session_fts.rowid "
            "WHERE session_fts MATCH ? ORDER BY rank LIMIT ?",
            (query, limit),
        ).fetchall()
        columns = (
            "id",
            "uri",
            "silo",
            "session_id",
            "turn_index",
            "ts",
            "title",
            "prompt",
            "summary",
            "files",
            "artifacts",
            "low_value",
            "interrupted",
            "rank",
        )
        return [dict(zip(columns, row)) for row in rows]

    def _session_identifier_search(
        self, identifier: str, limit: int
    ) -> list[dict[str, object]]:
        rows = self.connection.execute(
            "SELECT t.id,t.uri,t.silo,t.session_id,t.turn_index,t.ts,"
            "t.title,t.prompt,t.summary,t.files,t.artifacts,t.low_value,"
            "t.interrupted,1.0 AS rank "
            "FROM session_identifiers i "
            "JOIN session_turns t ON t.id=i.turn_id "
            "WHERE i.identifier=? "
            "ORDER BY t.low_value ASC, t.id DESC LIMIT ?",
            (identifier, limit),
        ).fetchall()
        columns = (
            "id",
            "uri",
            "silo",
            "session_id",
            "turn_index",
            "ts",
            "title",
            "prompt",
            "summary",
            "files",
            "artifacts",
            "low_value",
            "interrupted",
            "rank",
        )
        results = [dict(zip(columns, row)) for row in rows]
        for result in results:
            result["is_identifier_hit"] = True
            result["matched_identifier"] = identifier
        return results

    def _meta(self) -> dict[str, object]:
        rows = self.connection.execute(
            "SELECT key, value FROM index_meta"
        ).fetchall()
        return {str(key): value for key, value in rows}

    # -- fusion -----------------------------------------------------------
    @staticmethod
    def _fuse(
        result_lists: Sequence[Sequence[dict[str, object]]],
    ) -> list[dict[str, object]]:
        key_lists: list[list[object]] = []
        documents: dict[object, dict[str, object]] = {}
        for results in result_lists:
            keys: list[object] = []
            for item in results:
                key = item.get("id", item.get("path", str(item)))
                keys.append(key)
                if key not in documents or item.get("tier") == 1:
                    documents[key] = dict(item)
            key_lists.append(keys)
        scores = rrf_scores(key_lists, k=60)
        return [
            dict(documents[key], rrf_score=score)
            for key, score in scores.items()
        ]

    def _document_results(
        self, query: str, limit: int
    ) -> list[dict[str, object]]:
        exact: list[dict[str, object]] = []
        exact.extend(self._identifier_search(query.strip(), limit))
        for identifier in self._identifiers(query):
            if identifier.strip().lower() != query.strip().lower():
                exact.extend(self._identifier_search(identifier, limit))
        dedup_exact: list[dict[str, object]] = []
        seen_exact: set[object] = set()
        for result in exact:
            if result["id"] not in seen_exact:
                seen_exact.add(result["id"])
                dedup_exact.append(result)

        phrase_hits: list[dict[str, object]] = []
        for phrase in self._phrases(query):
            for hit in self._search(
                self._phrase_query(phrase), limit * 2
            ):
                hit["phrase_hit"] = True
                phrase_hits.append(hit)
        dedup_phrase: list[dict[str, object]] = []
        seen_phrase: set[object] = set()
        for hit in phrase_hits:
            if hit["id"] not in seen_phrase:
                seen_phrase.add(hit["id"])
                dedup_phrase.append(hit)

        lexical = self._search(
            self._fts_query(self._terms(query)), max(50, limit * 3)
        )
        lists: list[Sequence[dict[str, object]]] = [dedup_exact]
        if dedup_phrase:
            lists.append(dedup_phrase)
        lists.append(lexical)
        fused = self._fuse(lists)

        ranking = self.policy.ranking()
        pool = fused[: max(25, limit * 2)]
        terms_lower = [term.lower() for term in self._terms(query)]
        patterns = [
            re.compile(r"\b" + re.escape(term) + r"\b")
            for term in terms_lower
        ]
        for item in pool:
            text_lower = (
                str(item.get("title", ""))
                + " "
                + str(item.get("body", ""))
            ).lower()
            title_lower = str(item.get("title", "")).lower()
            matched = [
                term
                for term, pattern in zip(terms_lower, patterns)
                if term in text_lower
                and (term in title_lower or pattern.search(text_lower))
            ]
            total_terms = len(terms_lower)
            ratio = len(matched) / total_terms if total_terms else 1.0
            item["matched_terms"] = len(matched)
            item["total_query_terms"] = total_terms
            item["match_ratio"] = ratio
            if ratio >= ranking.strong_ratio or (
                item.get("phrase_hit")
                and ratio >= ranking.phrase_strong_ratio
            ):
                item["match_strength"] = "strong"
            elif ratio >= ranking.moderate_ratio:
                item["match_strength"] = "moderate"
            else:
                item["match_strength"] = "weak"
            item["rrf_score"] = float(item.get("rrf_score", 0)) * (
                ranking.overlap_base + ranking.overlap_factor * ratio
            )
            if item.get("pinned_tier1"):
                item["rrf_score"] = ranking.active_pin_score

        def multiplied(item: dict[str, object]) -> dict[str, object]:
            temporal = str(item.get("temporal", ""))
            status = str(item.get("status", ""))
            item["rrf_score"] = float(item.get("rrf_score", 0)) * float(
                ranking.temporal_multipliers.get(temporal, 1.0)
            ) * float(ranking.status_multipliers.get(status, 1.0))
            return item

        ranked = [multiplied(item) for item in pool]
        ranked.sort(key=lambda item: item.get("rrf_score", 0), reverse=True)
        ranked.sort(
            key=lambda item: (
                1 if item.get("pinned_tier1") else 0,
                item.get("rrf_score", 0),
            ),
            reverse=True,
        )
        return ranked[:limit]

    def _session_results(
        self, query: str, limit: int
    ) -> list[dict[str, object]]:
        exact: list[dict[str, object]] = []
        exact.extend(self._session_identifier_search(query.strip(), 10))
        for identifier in self._identifiers(query):
            if identifier.strip().lower() != query.strip().lower():
                exact.extend(
                    self._session_identifier_search(identifier, 10)
                )
        dedup_exact: list[dict[str, object]] = []
        seen_exact: set[object] = set()
        for result in exact:
            if result["id"] not in seen_exact:
                seen_exact.add(result["id"])
                dedup_exact.append(result)

        phrase_hits: list[dict[str, object]] = []
        for phrase in self._phrases(query):
            for hit in self._session_search(
                self._phrase_query(phrase), max(25, limit * 4)
            ):
                hit["phrase_hit"] = True
                phrase_hits.append(hit)
        dedup_phrase: list[dict[str, object]] = []
        seen_phrase: set[object] = set()
        for hit in phrase_hits:
            if hit["id"] not in seen_phrase:
                seen_phrase.add(hit["id"])
                dedup_phrase.append(hit)

        lexical = self._session_search(
            self._fts_query(self._terms(query)), max(50, limit * 5)
        )
        lists: list[Sequence[dict[str, object]]] = [dedup_exact]
        if dedup_phrase:
            lists.append(dedup_phrase)
        lists.append(lexical)
        fused = self._fuse(lists)

        terms_lower = [term.lower() for term in self._terms(query)]
        patterns = [
            re.compile(r"\b" + re.escape(term) + r"\b")
            for term in terms_lower
        ]
        for item in fused:
            session_text = (
                str(item.get("title", ""))
                + " "
                + str(item.get("prompt", ""))
                + " "
                + str(item.get("summary", ""))
                + " "
                + str(item.get("files", ""))
            ).lower()
            session_title_lower = str(item.get("title", "")).lower()
            matched = [
                term
                for term, pattern in zip(terms_lower, patterns)
                if term in session_text
                and (
                    term in session_title_lower
                    or pattern.search(session_text)
                )
            ]
            ratio = (
                len(matched) / len(terms_lower) if terms_lower else 1.0
            )
            item["rrf_score"] = float(item.get("rrf_score", 0)) * (
                0.4 + 0.6 * ratio
            )
            if item.get("low_value"):
                item["rrf_score"] = float(item["rrf_score"]) * 0.3

        # Session identity is (silo, session_id); equal native IDs in
        # different silos are never merged.
        by_session: dict[tuple[object, object], list[dict[str, object]]] = {}
        for item in fused:
            key = (item.get("silo"), item.get("session_id"))
            by_session.setdefault(key, []).append(item)

        scored_sessions: list[
            tuple[float, tuple[object, object], list[dict[str, object]]]
        ] = []
        for key, turns in by_session.items():
            turns.sort(
                key=lambda value: value.get("rrf_score", 0), reverse=True
            )
            top1 = float(turns[0].get("rrf_score", 0))
            top2 = (
                float(turns[1].get("rrf_score", 0))
                if len(turns) > 1
                else 0.0
            )
            scored_sessions.append((top1 + 0.25 * top2, key, turns[:2]))
        scored_sessions.sort(key=lambda value: value[0], reverse=True)

        session_results: list[dict[str, object]] = []
        if len(scored_sessions) >= 3:
            for _score, _key, turns in scored_sessions[:3]:
                session_results.extend(turns[:1])
        else:
            for _score, _key, turns in scored_sessions[:3]:
                session_results.extend(turns[:2])
        return session_results

    def search(
        self, query: object, limit: object = 10
    ) -> CompatibilitySearchResponse:
        if not isinstance(query, str):
            raise ValueError("query must be a string")
        if len(query) > 4096:
            raise ValueError("query exceeds the configured maximum")
        if (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or limit < 1
            or limit > 50
        ):
            raise ValueError("limit must be between 1 and 50")
        results = self._document_results(query, limit)
        meta = self._meta()
        meta["session_results"] = self._session_results(query, limit)
        return CompatibilitySearchResponse(
            results=tuple(results), meta=meta
        )


__all__ = [
    "CompatibilityProjection",
    "CompatibilityRetriever",
    "CompatibilitySearchResponse",
]