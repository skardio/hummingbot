from __future__ import annotations

import logging
import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pandas as pd

from .models import ComboKey, Draw
from .rules import FIRST_DRAW, expected_draw_dates, validate_draw_numbers

LOGGER = logging.getLogger(__name__)

DRAW_COLUMNS = (
    "draw_date",
    "main_1",
    "main_2",
    "main_3",
    "main_4",
    "main_5",
    "euro_1",
    "euro_2",
    "source_year",
    "source_url",
    "scraped_at",
)


class DrawDatabase:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path

    def connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def initialize(self) -> Path | None:
        with self.connect() as conn:
            table_exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='draws'"
            ).fetchone()
            if not table_exists:
                self._create_draws_table(conn, "draws")
                self._create_index(conn)
                return None

            if not self._has_combination_unique_constraint(conn):
                self._create_index(conn)
                return None

        backup_path = self._backup_before_migration()
        self._migrate_remove_combination_unique_constraint()
        return backup_path

    @staticmethod
    def _create_draws_table(conn: sqlite3.Connection, table_name: str) -> None:
        conn.execute(
            f"""
            CREATE TABLE {table_name} (
                draw_date TEXT PRIMARY KEY,
                main_1 INTEGER NOT NULL,
                main_2 INTEGER NOT NULL,
                main_3 INTEGER NOT NULL,
                main_4 INTEGER NOT NULL,
                main_5 INTEGER NOT NULL,
                euro_1 INTEGER NOT NULL,
                euro_2 INTEGER NOT NULL,
                source_year INTEGER NOT NULL,
                source_url TEXT NOT NULL,
                scraped_at TEXT NOT NULL
            )
            """
        )

    @staticmethod
    def _create_index(conn: sqlite3.Connection) -> None:
        conn.execute("CREATE INDEX IF NOT EXISTS idx_draws_source_year ON draws(source_year)")

    @staticmethod
    def _has_combination_unique_constraint(conn: sqlite3.Connection) -> bool:
        expected = ("main_1", "main_2", "main_3", "main_4", "main_5", "euro_1", "euro_2")
        indexes = conn.execute("PRAGMA index_list(draws)").fetchall()
        for index in indexes:
            if not index["unique"]:
                continue
            columns = tuple(
                row["name"] for row in conn.execute(f"PRAGMA index_info('{index['name']}')")
            )
            if columns == expected:
                return True
        return False

    def _backup_before_migration(self) -> Path:
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        backup_dir = self.db_path.parent / "backups"
        backup_dir.mkdir(parents=True, exist_ok=True)
        backup_path = backup_dir / f"{self.db_path.name}.pre-combination-constraint.{timestamp}.bak"
        with self.connect() as source, sqlite3.connect(backup_path) as destination:
            source.backup(destination)
        with sqlite3.connect(backup_path) as backup:
            result = backup.execute("PRAGMA quick_check").fetchone()
        if not result or result[0] != "ok":
            raise RuntimeError(f"Backup integrity check failed: {backup_path}")
        LOGGER.info("Database backup created before migration: %s", backup_path)
        return backup_path

    def _migrate_remove_combination_unique_constraint(self) -> None:
        column_list = ", ".join(DRAW_COLUMNS)
        with self.connect() as conn:
            try:
                conn.execute("BEGIN IMMEDIATE")
                before_rows = conn.execute(
                    f"SELECT {column_list} FROM draws ORDER BY draw_date"
                ).fetchall()
                conn.execute("DROP TABLE IF EXISTS draws_new")
                self._create_draws_table(conn, "draws_new")
                conn.execute(f"INSERT INTO draws_new ({column_list}) SELECT {column_list} FROM draws")
                after_rows = conn.execute(
                    f"SELECT {column_list} FROM draws_new ORDER BY draw_date"
                ).fetchall()
                if [tuple(row) for row in after_rows] != [tuple(row) for row in before_rows]:
                    raise RuntimeError("Database migration content check failed")
                conn.execute("DROP TABLE draws")
                conn.execute("ALTER TABLE draws_new RENAME TO draws")
                self._create_index(conn)
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        LOGGER.info("Removed obsolete unique constraint on full number combinations")

    def upsert_draws(self, draws: list[Draw]) -> int:
        if not draws:
            raise ValueError("No draws were returned; refusing to report a successful refresh")

        dates = [draw.draw_date for draw in draws]
        if len(dates) != len(set(dates)):
            raise ValueError("Duplicate draw dates in refresh batch")
        for draw in draws:
            validate_draw_numbers(draw.draw_date, draw.main_numbers, draw.euro_numbers)
            if draw.source_year != draw.draw_date.year:
                raise ValueError(f"source_year does not match draw date: {draw.draw_date}")

        scraped_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        rows = [
            (
                draw.draw_date.isoformat(),
                *draw.main_numbers,
                *draw.euro_numbers,
                draw.source_year,
                draw.source_url,
                scraped_at,
            )
            for draw in draws
        ]

        with self.connect() as conn:
            conn.executemany(
                """
                INSERT INTO draws (
                    draw_date,
                    main_1, main_2, main_3, main_4, main_5,
                    euro_1, euro_2,
                    source_year, source_url, scraped_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(draw_date) DO UPDATE SET
                    main_1=excluded.main_1,
                    main_2=excluded.main_2,
                    main_3=excluded.main_3,
                    main_4=excluded.main_4,
                    main_5=excluded.main_5,
                    euro_1=excluded.euro_1,
                    euro_2=excluded.euro_2,
                    source_year=excluded.source_year,
                    source_url=excluded.source_url,
                    scraped_at=excluded.scraped_at
                """,
                rows,
            )
        LOGGER.info("Stored/updated %s Euro draws in %s", len(rows), self.db_path)
        return len(rows)

    def draw_count(self) -> int:
        with self.connect() as conn:
            row = conn.execute("SELECT COUNT(*) AS n FROM draws").fetchone()
        return int(row["n"])

    def latest_draw_date(self) -> date | None:
        with self.connect() as conn:
            row = conn.execute("SELECT MAX(draw_date) AS latest FROM draws").fetchone()
        if not row["latest"]:
            return None
        return date.fromisoformat(row["latest"])

    def load_dataframe(self) -> pd.DataFrame:
        with self.connect() as conn:
            return pd.read_sql_query(
                """
                SELECT
                    draw_date,
                    main_1, main_2, main_3, main_4, main_5,
                    euro_1, euro_2,
                    source_year,
                    source_url,
                    scraped_at
                FROM draws
                ORDER BY draw_date
                """,
                conn,
            )

    def data_quality_report(
        self,
        as_of: date | None = None,
        publication_grace_days: int = 2,
    ) -> dict[str, Any]:
        if publication_grace_days < 0:
            raise ValueError("publication_grace_days must be zero or greater")
        cutoff = (as_of or date.today()) - timedelta(days=publication_grace_days)
        df = self.load_dataframe()
        errors: list[str] = []
        duplicates = 0
        valid_dates: set[date] = set()
        if not df.empty:
            duplicates = int(df.duplicated("draw_date").sum())
            for row in df.itertuples(index=False):
                try:
                    draw_date = date.fromisoformat(row.draw_date)
                except (TypeError, ValueError) as exc:
                    errors.append(f"invalid draw_date {row.draw_date!r}: {exc}")
                    continue

                valid_dates.add(draw_date)
                try:
                    validate_draw_numbers(
                        draw_date,
                        (row.main_1, row.main_2, row.main_3, row.main_4, row.main_5),
                        (row.euro_1, row.euro_2),
                    )
                    if row.source_year != draw_date.year:
                        raise ValueError("source_year does not match draw date")
                except (TypeError, ValueError) as exc:
                    errors.append(f"{row.draw_date}: {exc}")

        first = min(valid_dates) if valid_dates else None
        latest = max(valid_dates) if valid_dates else None
        expected_completed: list[date] = []
        missing: list[date] = []
        if first:
            expected_completed = expected_draw_dates(first, cutoff)
            missing = [draw_date for draw_date in expected_completed if draw_date not in valid_dates]
        expected_latest = max(expected_completed) if expected_completed else None
        pending = [
            draw_date
            for draw_date in expected_draw_dates(first or cutoff, cutoff + timedelta(days=publication_grace_days))
            if first and draw_date not in valid_dates and draw_date > cutoff
        ]
        return {
            "rows": len(df),
            "valid_dates": len(valid_dates),
            "empty_database": df.empty,
            "partial_history": bool(first and first > FIRST_DRAW),
            "stale": bool(expected_latest and (latest is None or latest < expected_latest)),
            "as_of": (as_of or date.today()).isoformat(),
            "publication_grace_days": publication_grace_days,
            "first_draw": first.isoformat() if first else None,
            "latest_draw": latest.isoformat() if latest else None,
            "expected_latest_draw": expected_latest.isoformat() if expected_latest else None,
            "duplicate_draw_dates": duplicates,
            "missing_draw_dates": [value.isoformat() for value in missing],
            "pending_publication_draw_dates": [value.isoformat() for value in pending],
            "invalid_rows": errors,
        }

    def existing_combinations(self) -> set[ComboKey]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT main_1, main_2, main_3, main_4, main_5, euro_1, euro_2
                FROM draws
                """
            ).fetchall()
        return {
            (
                tuple(row[f"main_{idx}"] for idx in range(1, 6)),
                tuple(row[f"euro_{idx}"] for idx in range(1, 3)),
            )
            for row in rows
        }
