"""Chunking, indexing, and semantic search for legal text."""

from .chunking import chunk_text, normalize_source_text
from .config import RAGSettings
from .embeddings import EmbeddingProvider
from .indexer import IndexSource, RAGIndexer
from .ingestion import DatabaseIndexSourceLoader, TextLegalActIngestor
from .models import SearchResult, TextChunk
from .pg_vector_store import PgVectorStore
from .search import RAGSearch
from .vector_store import SQLiteVectorStore, VectorStore

__all__ = [
    "DatabaseIndexSourceLoader",
    "EmbeddingProvider",
    "IndexSource",
    "PgVectorStore",
    "RAGIndexer",
    "RAGSettings",
    "RAGSearch",
    "SQLiteVectorStore",
    "SearchResult",
    "TextLegalActIngestor",
    "TextChunk",
    "VectorStore",
    "chunk_text",
    "normalize_source_text",
]
