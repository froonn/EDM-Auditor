"""PostgreSQL + pgvector backed vector store."""

from collections.abc import Iterable, Sequence
from math import isfinite, sqrt

from sqlalchemy import Engine, text

from .exceptions import IndexConfigurationError, VectorStoreError
from .models import IndexMetadata, SearchResult, TextChunk

HNSW_INDEX_NAME = "ix_rag_vectors_embedding_hnsw"
MAX_VECTOR_HNSW_DIM = 2000
MAX_HALFVEC_HNSW_DIM = 4000


def _format_vector(values: Sequence[float]) -> str:
    formatted: list[str] = []
    for v in values:
        fv = float(v)
        if not isfinite(fv):
            raise VectorStoreError("vector values must be finite numbers")
        formatted.append(repr(fv))
    return "[" + ",".join(formatted) + "]"


class PgVectorStore:
    """Persist chunks and embeddings in PostgreSQL using pgvector with HNSW indexing."""

    def __init__(
        self,
        engine: Engine,
        *,
        embedding_model: str,
        dimension: int,
        chunking_version: str,
        check_metadata: bool = True,
        manage_hnsw_index: bool = True,
    ) -> None:
        if dimension <= 0:
            raise ValueError("dimension must be positive")
        self.engine = engine
        self.metadata = IndexMetadata(embedding_model, dimension, chunking_version)
        self._manage_hnsw_index = manage_hnsw_index
        self._initialize(check_metadata=check_metadata)

    def _expected_metadata(self) -> dict[str, str]:
        return {
            "embedding_model": self.metadata.embedding_model,
            "dimension": str(self.metadata.dimension),
            "chunking_version": self.metadata.chunking_version,
        }

    def _initialize(self, *, check_metadata: bool) -> None:
        expected = self._expected_metadata()
        with self.engine.begin() as conn:
            rows = conn.execute(text("SELECT key, value FROM rag_index_metadata")).fetchall()
            stored = {str(r[0]): str(r[1]) for r in rows}
            if check_metadata and stored and stored != expected:
                raise IndexConfigurationError(
                    f"index metadata {stored} does not match expected {expected}"
                )
            if not stored:
                self._write_metadata(conn, expected)
                if self._manage_hnsw_index:
                    self._ensure_hnsw_index(conn)

    @staticmethod
    def _write_metadata(conn, metadata: dict[str, str]) -> None:
        for key, value in metadata.items():
            conn.execute(
                text(
                    "INSERT INTO rag_index_metadata (key, value) VALUES (:k, :v) "
                    "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
                ),
                {"k": key, "v": value},
            )

    def _hnsw_expression(self) -> tuple[str, str] | None:
        dim = self.metadata.dimension
        if dim <= MAX_VECTOR_HNSW_DIM:
            return f"(embedding::vector({dim}))", "vector_cosine_ops"
        if dim <= MAX_HALFVEC_HNSW_DIM:
            return f"(embedding::halfvec({dim}))", "halfvec_cosine_ops"
        return None

    def _ensure_hnsw_index(self, conn) -> None:
        spec = self._hnsw_expression()
        if spec is None:
            conn.execute(text(f"DROP INDEX IF EXISTS {HNSW_INDEX_NAME}"))
            return
        expr, opclass = spec
        existing = conn.execute(
            text(
                "SELECT indexdef FROM pg_indexes "
                "WHERE tablename = 'rag_vectors' AND indexname = :name"
            ),
            {"name": HNSW_INDEX_NAME},
        ).scalar()
        expected_marker = f"({self.metadata.dimension})"
        if existing and opclass in existing and expected_marker in existing:
            return
        conn.execute(text(f"DROP INDEX IF EXISTS {HNSW_INDEX_NAME}"))
        conn.execute(
            text(
                f"CREATE INDEX {HNSW_INDEX_NAME} ON rag_vectors "
                f"USING hnsw ({expr} {opclass})"
            )
        )

    def count(self) -> int:
        with self.engine.connect() as conn:
            return int(conn.execute(text("SELECT COUNT(*) FROM rag_vectors")).scalar_one())

    def clear(self) -> None:
        """Remove all entries from the index."""
        with self.engine.begin() as conn:
            conn.execute(text("DELETE FROM rag_vectors"))

    def delete_legal_act(self, legal_act_id: int) -> int:
        """Delete all chunks belonging to one legal act."""
        with self.engine.begin() as conn:
            result = conn.execute(
                text("DELETE FROM rag_vectors WHERE legal_act_id = :legal_act_id"),
                {"legal_act_id": legal_act_id},
            )
            return int(result.rowcount or 0)

    def _validate_entries(
        self, entries: tuple[tuple[TextChunk, tuple[float, ...]], ...]
    ) -> list[dict[str, object]]:
        rows: list[dict[str, object]] = []
        for chunk, vector in entries:
            if len(vector) != self.metadata.dimension:
                raise VectorStoreError(
                    f"all vectors must have dimension {self.metadata.dimension}"
                )
            rows.append(
                {
                    "chunk_id": chunk.chunk_id,
                    "legal_act_id": chunk.legal_act_id,
                    "rule_id": chunk.rule_id,
                    "text": chunk.text,
                    "chunk_index": chunk.chunk_index,
                    "start_char": chunk.start_char,
                    "end_char": chunk.end_char,
                    "chunking_version": chunk.chunking_version,
                    "source_hash": chunk.source_hash,
                    "embedding": _format_vector(vector),
                }
            )
        return rows

    def upsert(self, entries: Iterable[tuple[TextChunk, tuple[float, ...]]]) -> None:
        """Insert or replace entries with stable chunk IDs."""
        batch = self._validate_entries(tuple(entries))
        if not batch:
            return
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO rag_vectors "
                    "(chunk_id, legal_act_id, rule_id, text, chunk_index, start_char, "
                    "end_char, chunking_version, source_hash, embedding) "
                    "VALUES (:chunk_id, :legal_act_id, :rule_id, :text, :chunk_index, "
                    ":start_char, :end_char, :chunking_version, :source_hash, "
                    "CAST(:embedding AS vector)) "
                    "ON CONFLICT (chunk_id) DO UPDATE SET "
                    "legal_act_id = EXCLUDED.legal_act_id, "
                    "rule_id = EXCLUDED.rule_id, "
                    "text = EXCLUDED.text, "
                    "chunk_index = EXCLUDED.chunk_index, "
                    "start_char = EXCLUDED.start_char, "
                    "end_char = EXCLUDED.end_char, "
                    "chunking_version = EXCLUDED.chunking_version, "
                    "source_hash = EXCLUDED.source_hash, "
                    "embedding = EXCLUDED.embedding"
                ),
                batch,
            )

    def replace(self, entries: Iterable[tuple[TextChunk, tuple[float, ...]]]) -> None:
        """Atomically replace all indexed chunks, metadata, and the HNSW index."""
        batch = self._validate_entries(tuple(entries))
        with self.engine.begin() as conn:
            if self._manage_hnsw_index:
                conn.execute(text(f"DROP INDEX IF EXISTS {HNSW_INDEX_NAME}"))
            # TRUNCATE drops dead tuples from previous dimensions so rebuilding a typed
            # HNSW expression index (e.g. 768 -> 3072) does not scan old-dimension rows.
            conn.execute(text("TRUNCATE TABLE rag_vectors"))
            if batch:
                conn.execute(
                    text(
                        "INSERT INTO rag_vectors "
                        "(chunk_id, legal_act_id, rule_id, text, chunk_index, start_char, "
                        "end_char, chunking_version, source_hash, embedding) "
                        "VALUES (:chunk_id, :legal_act_id, :rule_id, :text, :chunk_index, "
                        ":start_char, :end_char, :chunking_version, :source_hash, "
                        "CAST(:embedding AS vector))"
                    ),
                    batch,
                )
            self._write_metadata(conn, self._expected_metadata())
            if self._manage_hnsw_index:
                self._ensure_hnsw_index(conn)

    def search(
        self,
        query_vector: tuple[float, ...],
        *,
        k: int = 5,
        threshold: float = 0.0,
        legal_act_id: int | None = None,
        rule_id: int | None = None,
        document_types: Sequence[str] | None = None,
        active_rules_only: bool = False,
    ) -> list[SearchResult]:
        if k <= 0:
            raise ValueError("k must be positive")
        if not -1.0 <= threshold <= 1.0:
            raise ValueError("threshold must be between -1 and 1")
        if len(query_vector) != self.metadata.dimension:
            raise VectorStoreError(
                f"query vector must have dimension {self.metadata.dimension}"
            )
        query_norm = sqrt(sum(value * value for value in query_vector))
        if query_norm == 0:
            raise VectorStoreError("query vector must not be zero")

        dim = self.metadata.dimension
        query_lit = _format_vector(query_vector)
        if dim <= MAX_VECTOR_HNSW_DIM:
            order_expr = f"(v.embedding::vector({dim}) <=> CAST(:q AS vector({dim})))"
        elif dim <= MAX_HALFVEC_HNSW_DIM:
            order_expr = f"(v.embedding::halfvec({dim}) <=> CAST(:q AS halfvec({dim})))"
        else:
            order_expr = "(v.embedding <=> CAST(:q AS vector))"

        where_clauses = ["1=1"]
        params: dict[str, object] = {"q": query_lit, "k": k}
        if legal_act_id is not None:
            where_clauses.append("v.legal_act_id = :legal_act_id")
            params["legal_act_id"] = legal_act_id
        if rule_id is not None:
            where_clauses.append("v.rule_id = :rule_id")
            params["rule_id"] = rule_id
        if active_rules_only:
            where_clauses.append(
                "(v.rule_id IS NULL OR EXISTS ("
                "SELECT 1 FROM audit_rules r WHERE r.id = v.rule_id AND r.is_active = TRUE"
                "))"
            )
        if document_types:
            cleaned_types = [code for code in document_types if code]
            if cleaned_types:
                where_clauses.append(
                    "("
                    "(v.rule_id IS NOT NULL AND ("
                    "EXISTS (SELECT 1 FROM rule_document_types rdt "
                    "WHERE rdt.rule_id = v.rule_id AND rdt.document_type_code = ANY(:doc_types)) "
                    "OR EXISTS (SELECT 1 FROM audit_rules r "
                    "WHERE r.id = v.rule_id AND r.applicability_scope = 'universal')"
                    ")) "
                    "OR (v.rule_id IS NULL AND ("
                    "EXISTS (SELECT 1 FROM legal_act_document_types ldt "
                    "WHERE ldt.legal_act_id = v.legal_act_id AND ldt.document_type_code = ANY(:doc_types)) "
                    "OR NOT EXISTS (SELECT 1 FROM legal_act_document_types ldt "
                    "WHERE ldt.legal_act_id = v.legal_act_id)"
                    "))"
                    ")"
                )
                params["doc_types"] = cleaned_types

        sql = (
            "SELECT v.chunk_id, v.legal_act_id, v.rule_id, v.text, v.chunk_index, "
            "v.start_char, v.end_char, v.chunking_version, v.source_hash, "
            "1.0 - (v.embedding <=> CAST(:q AS vector)) AS score "
            "FROM rag_vectors v "
            f"WHERE {' AND '.join(where_clauses)} "
            f"ORDER BY {order_expr} ASC, v.chunk_id ASC "
            "LIMIT :k"
        )
        with self.engine.connect() as conn:
            rows = conn.execute(text(sql), params).fetchall()

        results: list[SearchResult] = []
        for row in rows:
            score = float(row[9]) if row[9] is not None else 0.0
            if not isfinite(score):
                score = 0.0
            if score >= threshold:
                results.append(
                    SearchResult(
                        TextChunk(
                            chunk_id=str(row[0]),
                            legal_act_id=int(row[1]),
                            rule_id=int(row[2]) if row[2] is not None else None,
                            text=str(row[3]),
                            chunk_index=int(row[4]),
                            start_char=int(row[5]),
                            end_char=int(row[6]),
                            chunking_version=str(row[7]),
                            source_hash=str(row[8]),
                        ),
                        score,
                    )
                )
        return sorted(results, key=lambda item: (-item.score, item.chunk.chunk_id))
