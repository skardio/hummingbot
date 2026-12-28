from __future__ import annotations

import sqlite3
from datetime import date
from pathlib import Path

import pytest
from euro.database import DrawDatabase
from euro.main import refresh_data
from euro.models import Draw
from euro.rules import expected_draw_dates
from euro.scraper import EuroScraper, ScrapeError


class DrawDate(date):
    @classmethod
    def today(cls) -> date:
        return cls(2026, 12, 30)


def _create_old_database(path: Path) -> None:
    with sqlite3.connect(path) as conn:
        conn.execute(
            """
            CREATE TABLE draws (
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
                scraped_at TEXT NOT NULL,
                UNIQUE(main_1, main_2, main_3, main_4, main_5, euro_1, euro_2)
            )
            """
        )
        conn.execute(
            "INSERT INTO draws VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("2012-03-23", 5, 8, 21, 37, 46, 6, 8, 2012, "old", "old"),
        )


def test_migration_preserves_content_and_allows_repeated_combination(tmp_path: Path) -> None:
    path = tmp_path / "euro.sqlite"
    _create_old_database(path)
    database = DrawDatabase(path)
    before = database.load_dataframe()

    backup = database.initialize()
    after = database.load_dataframe()

    assert backup is not None and backup.exists()
    assert before.equals(after)
    database.upsert_draws(
        [Draw(date(2012, 3, 30), (5, 8, 21, 37, 46), (6, 8), 2012, "test")]
    )
    assert database.draw_count() == 2
    assert database.initialize() is None


def test_partial_scrape_failure_is_not_success(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    database = DrawDatabase(tmp_path / "euro.sqlite")
    database.initialize()

    class FailingScraper:
        def scrape_years(self, years: list[int]) -> list[Draw]:
            raise ScrapeError("2026 failed")

    monkeypatch.setattr("euro.main.EuroScraper", FailingScraper)
    with pytest.raises(ScrapeError):
        refresh_data(object(), database, [2025, 2026])  # type: ignore[arg-type]
    assert database.draw_count() == 0


def test_complete_year_refresh_is_allowed_on_new_partial_database(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    database = DrawDatabase(tmp_path / "euro.sqlite")
    database.initialize()
    dates = expected_draw_dates(date(2025, 1, 1), date(2025, 12, 31))
    draws = [
        Draw(draw_date, (1, 2, 3, 4, 5), (1, 2), 2025, "test")
        for draw_date in dates
    ]

    class CompleteYearScraper:
        def scrape_years(self, years: list[int]) -> list[Draw]:
            assert years == [2025]
            return draws

    monkeypatch.setattr("euro.main.EuroScraper", CompleteYearScraper)
    assert refresh_data(object(), database, [2025]) == len(draws)  # type: ignore[arg-type]
    assert database.draw_count() == len(draws)


def test_scraper_refuses_partial_year_collection(monkeypatch: pytest.MonkeyPatch) -> None:
    scraper = EuroScraper()

    def scrape_year(year: int) -> list[Draw]:
        if year == 2026:
            raise ScrapeError("network")
        return []

    monkeypatch.setattr(scraper, "scrape_year", scrape_year)
    with pytest.raises(ScrapeError, match="incomplete"):
        scraper.scrape_years([2025, 2026])


def test_quality_report_detects_empty_stale_and_partial_history(tmp_path: Path) -> None:
    database = DrawDatabase(tmp_path / "euro.sqlite")
    database.initialize()
    empty = database.data_quality_report(as_of=date(2026, 12, 30))
    assert empty["empty_database"] is True
    assert empty["stale"] is False

    stale_dates = expected_draw_dates(date(2025, 1, 1), date(2026, 12, 18))
    database.upsert_draws(
        [
            Draw(draw_date, (1, 2, 3, 4, 5), (1, 2), draw_date.year, "test")
            for draw_date in stale_dates
        ]
    )
    stale = database.data_quality_report(as_of=date(2026, 12, 30))
    assert stale["partial_history"] is True
    assert stale["stale"] is True
    assert stale["expected_latest_draw"] == "2026-12-25"
    assert "2026-12-22" in stale["missing_draw_dates"]
    assert "2026-12-25" in stale["missing_draw_dates"]


def test_quality_report_allows_recent_delayed_publication(tmp_path: Path) -> None:
    database = DrawDatabase(tmp_path / "euro.sqlite")
    database.initialize()
    database.upsert_draws(
        [Draw(date(2026, 12, 25), (1, 2, 3, 4, 5), (1, 2), 2026, "test")]
    )
    report = database.data_quality_report(as_of=date(2026, 12, 30))
    assert report["stale"] is False
    assert report["pending_publication_draw_dates"] == ["2026-12-29"]
    assert report["missing_draw_dates"] == []


def test_delayed_publication_is_not_reported_as_success(monkeypatch: pytest.MonkeyPatch) -> None:
    scraper = EuroScraper()
    monkeypatch.setattr("euro.scraper.date", DrawDate)
    monkeypatch.setattr(
        "euro.scraper.expected_draw_dates",
        lambda start, end: [date(2026, 12, 29)],
    )
    monkeypatch.setattr(scraper, "_fetch", lambda _url: "page")
    monkeypatch.setattr(scraper, "_parse_results_page", lambda *_args, **_kwargs: [])

    with pytest.raises(ScrapeError, match="2026-12-29"):
        scraper.scrape_year(2026)
