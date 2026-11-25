"""CLI utility to migrate EDM-Auditor data from SQLite to PostgreSQL (+ optional RAG index)."""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import UTC, datetime
import json
from pathlib import Path
import sqlite3
import sys
from typing import Any

from sqlalchemy import Boolean, DateTime, Engine, Integer, inspect, text

from .connection import create_engine_for, normalize_database_url
from .models import Base, UtcDateTime


@dataclass(slots=True)
class MigrationReport:
    """Row counts copied per table during migration."""

    table_counts: dict[str, int] = field(default_factory=dict)
    rag_vectors_copied: int = 0


def _coerce_value(column: Any, value: Any) -> Any:
    if value is None:
        return None
    col_type = column.type
    if isinstance(col_type, Boolean):
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return bool(value)
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "yes", "t"}
        return bool(value)
    if isinstance(col_type, (DateTime, UtcDateTime)):
        if isinstance(value, datetime):
            return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
        if isinstance(value, str):
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
    return value


def _reset_pg_sequences(conn: Any) -> None:
    for table in Base.metadata.sorted_tables:
        pk_cols = list(table.primary_key.columns)
        if len(pk_cols) != 1:
            continue
        pk = pk_cols[0]
        if not isinstance(pk.type, Integer):
            continue
        seq_name = conn.execute(
            text("SELECT pg_get_serial_sequence(:tbl, :col)"),
            {"tbl": table.name, "col": pk.name},
        ).scalar()
        if not seq_name:
            continue
        max_id = conn.execute(
            text(f'SELECT MAX("{pk.name}") FROM "{table.name}"')
        ).scalar()
        if max_id is None:
            conn.execute(text("SELECT setval(:seq, 1, false)"), {"seq": seq_name})
        else:
            conn.execute(
                text("SELECT setval(:seq, :val, true)"),
                {"seq": seq_name, "val": int(max_id)},
            )


def _migrate_legacy_rag_sqlite(
    target_engine: Engine,
    rag_source_path: Path,
) -> int:
    if not rag_source_path.exists():
        raise FileNotFoundError(f"RAG SQLite index not found: {rag_source_path}")
    with sqlite3.connect(rag_source_path) as src:
        meta = dict(src.execute("SELECT key, value FROM index_metadata").fetchall())
        rows = src.execute(
            "SELECT chunk_id, legal_act_id, rule_id, text, chunk_index, "
            "start_char, end_char, chunking_version, source_hash, vector FROM vectors"
        ).fetchall()

    if not meta or not rows:
        return 0

    from edm_auditor.rag.models import TextChunk
    from edm_auditor.rag.pg_vector_store import PgVectorStore

    if target_engine.dialect.name != "postgresql":
        return 0

    store = PgVectorStore(
        target_engine,
        embedding_model=str(meta["embedding_model"]),
        dimension=int(meta["dimension"]),
        chunking_version=str(meta["chunking_version"]),
        check_metadata=False,
    )
    entries = []
    for row in rows:
        chunk = TextChunk(
            chunk_id=str(row[0]),
            legal_act_id=int(row[1]),
            rule_id=int(row[2]) if row[2] is not None else None,
            text=str(row[3]),
            chunk_index=int(row[4]),
            start_char=int(row[5]),
            end_char=int(row[6]),
            chunking_version=str(row[7]),
            source_hash=str(row[8]),
        )
        vector = tuple(float(v) for v in json.loads(row[9]))
        entries.append((chunk, vector))
    store.replace(entries)
    return len(entries)


def migrate_sqlite_to_postgres(
    source_url: str,
    target_url: str,
    *,
    truncate_target: bool = False,
    rag_source_path: Path | None = None,
) -> MigrationReport:
    """Copy all EDM-Auditor tables from a SQLite database into a target database."""
    src_engine = create_engine_for(normalize_database_url(source_url))
    dst_engine = create_engine_for(normalize_database_url(target_url))

    try:
        src_inspector = inspect(src_engine)
        dst_inspector = inspect(dst_engine)
        src_tables = set(src_inspector.get_table_names())
        dst_tables = set(dst_inspector.get_table_names())

        missing_dst = [
            t.name
            for t in Base.metadata.sorted_tables
            if t.name not in dst_tables
        ]
        if missing_dst:
            raise RuntimeError(
                "Target database is missing required tables "
                f"({', '.join(missing_dst)}). Run 'alembic upgrade head' on the target first."
            )

        report = MigrationReport()

        with src_engine.connect() as src_conn, dst_engine.begin() as dst_conn:
            if truncate_target:
                if dst_engine.dialect.name == "postgresql":
                    table_names = ", ".join(
                        f'"{t.name}"' for t in reversed(Base.metadata.sorted_tables)
                    )
                    dst_conn.execute(
                        text(f"TRUNCATE TABLE {table_names} RESTART IDENTITY CASCADE")
                    )
                else:
                    for table in reversed(Base.metadata.sorted_tables):
                        dst_conn.execute(table.delete())
            else:
                non_empty: list[str] = []
                for table in Base.metadata.sorted_tables:
                    cnt = dst_conn.execute(
                        text(f'SELECT COUNT(*) FROM "{table.name}"')
                    ).scalar_one()
                    if int(cnt) > 0:
                        non_empty.append(f"{table.name}={cnt}")
                if non_empty:
                    raise RuntimeError(
                        "Target database is not empty ("
                        + ", ".join(non_empty)
                        + "). Pass --truncate to replace existing target rows."
                    )

            for table in Base.metadata.sorted_tables:
                if table.name not in src_tables:
                    report.table_counts[table.name] = 0
                    continue
                src_col_names = {c["name"] for c in src_inspector.get_columns(table.name)}
                shared_cols = [c for c in table.columns if c.name in src_col_names]
                if not shared_cols:
                    report.table_counts[table.name] = 0
                    continue

                col_list = ", ".join(f'"{c.name}"' for c in shared_cols)
                rows = src_conn.execute(
                    text(f'SELECT {col_list} FROM "{table.name}"')
                ).fetchall()
                if not rows:
                    report.table_counts[table.name] = 0
                    continue

                payload = [
                    {
                        col.name: _coerce_value(col, row[idx])
                        for idx, col in enumerate(shared_cols)
                    }
                    for row in rows
                ]
                dst_conn.execute(table.insert(), payload)
                report.table_counts[table.name] = len(payload)

            if dst_engine.dialect.name == "postgresql":
                _reset_pg_sequences(dst_conn)

        if rag_source_path is not None:
            report.rag_vectors_copied = _migrate_legacy_rag_sqlite(
                dst_engine, rag_source_path
            )
        return report
    finally:
        src_engine.dispose()
        dst_engine.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Migrate EDM-Auditor data from SQLite to PostgreSQL"
    )
    parser.add_argument(
        "--source",
        required=True,
        help="Source SQLite URL or file path (e.g. sqlite:///data/edm_auditor.sqlite3)",
    )
    parser.add_argument(
        "--target",
        required=True,
        help="Target PostgreSQL URL (e.g. postgresql+psycopg://edm:edm@localhost:5432/edm_auditor)",
    )
    parser.add_argument(
        "--truncate",
        action="store_true",
        help="Truncate existing rows in target tables before copying",
    )
    parser.add_argument(
        "--rag-source",
        type=Path,
        default=None,
        help="Optional path to legacy rag-index.sqlite3 to copy vectors into pgvector",
    )
    args = parser.parse_args(argv)

    source_url = args.source
    if "://" not in source_url:
        source_url = f"sqlite:///{Path(source_url)}"

    try:
        report = migrate_sqlite_to_postgres(
            source_url,
            args.target,
            truncate_target=args.truncate,
            rag_source_path=args.rag_source,
        )
    except Exception as exc:
        print(f"Migration failed: {exc}", file=sys.stderr)
        return 1

    total = sum(report.table_counts.values())
    print(f"Migrated {total} rows across {len(report.table_counts)} tables:")
    for name, count in report.table_counts.items():
        if count:
            print(f"  {name}: {count}")
    if report.rag_vectors_copied:
        print(f"  rag_vectors (from legacy RAG SQLite): {report.rag_vectors_copied}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
