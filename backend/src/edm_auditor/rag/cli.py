"""Command-line operations for the EDM-Auditor RAG index (PostgreSQL pgvector or SQLite)."""

import argparse

from edm_auditor.database.config import DatabaseSettings
from edm_auditor.database.connection import create_engine_for, create_session_factory
from edm_auditor.legal_structure import STRUCTURE_VERSION
from edm_auditor.model_config import ModelSettings
from edm_auditor.model_providers import create_embedding_provider

from .config import RAGSettings
from .indexer import RAGIndexer
from .ingestion import DatabaseIndexSourceLoader
from .pg_vector_store import PgVectorStore
from .search import RAGSearch
from .vector_store import SQLiteVectorStore, VectorStore


def _components(*, check_metadata: bool = True):
    rag_settings = RAGSettings.from_env()
    database = DatabaseSettings.from_env()
    engine = create_engine_for(database.url)
    session_factory = create_session_factory(engine)
    provider = create_embedding_provider(ModelSettings.from_env().embedding)

    store: VectorStore
    target_path = None
    if engine.dialect.name == "postgresql":
        store = PgVectorStore(
            engine,
            embedding_model=provider.model_name,
            dimension=provider.dimension,
            chunking_version=STRUCTURE_VERSION,
            check_metadata=check_metadata,
        )
    else:
        store = SQLiteVectorStore(
            rag_settings.index_path,
            embedding_model=provider.model_name,
            dimension=provider.dimension,
            chunking_version=STRUCTURE_VERSION,
        )
        target_path = rag_settings.index_path
    return store, provider, session_factory, target_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Manage the EDM-Auditor RAG index")
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("build", help="rebuild the index from legal acts")
    subparsers.add_parser("count", help="show the number of indexed chunks")
    search = subparsers.add_parser("search", help="search indexed legal text")
    search.add_argument("query")
    search.add_argument("-k", type=int, default=5)
    search.add_argument("--threshold", type=float, default=0.0)
    args = parser.parse_args(argv)

    store, provider, session_factory, target_path = _components(
        check_metadata=args.command != "build"
    )
    if args.command == "build":
        count = RAGIndexer(store, provider).build_atomic(
            DatabaseIndexSourceLoader(session_factory).load(),
            target_path,
        )
        print(f"indexed chunks: {count}")
    elif args.command == "count":
        print(f"indexed chunks: {store.count()}")
    else:
        results = RAGSearch(store, provider).search(
            args.query, k=args.k, threshold=args.threshold
        )
        for result in results:
            chunk = result.chunk
            print(
                f"{result.score:.4f} legal_act={chunk.legal_act_id} "
                f"rule={chunk.rule_id or 'base'} range={chunk.start_char}:{chunk.end_char}"
            )
            print(chunk.text)
    return 0
