"""Semantic search service."""

from collections.abc import Sequence

from .embeddings import EmbeddingProvider
from .models import SearchResult
from .pg_vector_store import PgVectorStore
from .vector_store import VectorStore


class RAGSearch:
    """Embed a query and search the configured vector store."""

    def __init__(self, store: VectorStore, provider: EmbeddingProvider) -> None:
        self.store = store
        self.provider = provider

    def search(
        self,
        query: str,
        *,
        k: int = 5,
        threshold: float = 0.0,
        legal_act_id: int | None = None,
        rule_id: int | None = None,
        document_types: Sequence[str] | None = None,
        active_rules_only: bool = False,
    ) -> list[SearchResult]:
        if not query.strip():
            raise ValueError("query must not be empty")
        vector = self.provider.embed_query(query)
        if isinstance(self.store, PgVectorStore):
            return self.store.search(
                vector,
                k=k,
                threshold=threshold,
                legal_act_id=legal_act_id,
                rule_id=rule_id,
                document_types=document_types,
                active_rules_only=active_rules_only,
            )
        return self.store.search(
            vector,
            k=k,
            threshold=threshold,
            legal_act_id=legal_act_id,
            rule_id=rule_id,
        )
