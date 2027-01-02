from __future__ import annotations

import sqlite3
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from euro.database import DrawDatabase
from euro.main import main, refresh_data
from euro.models import Draw
from euro.rules import expected_draw_dates
from euro.scraper import EuroScraper, ScrapeError


class DrawDate(date):
    @classmethod
    def today(cls) -> date:
        return cls(2026, 12, 30)


class NewYearDate(date):
    @classmethod
    def today(cls) -> date:
        return cls(2027, 1, 1)


class AfterFirstDrawDate(date):
    @classmethod
    def today(cls) -> date:
        return cls(2027, 1, 2)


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


def test_current_year_without_completed_draw_skips_unavailable_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scraper = EuroScraper()
    fetch = Mock(side_effect=AssertionError("empty year page must not be fetched"))
    monkeypatch.setattr("euro.scraper.date", NewYearDate)
    monkeypatch.setattr(scraper, "_fetch", fetch)

    assert scraper.scrape_year(2027) == []
    fetch.assert_not_called()


def test_current_year_with_completed_draw_still_requires_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scraper = EuroScraper()
    fetch = Mock(side_effect=ScrapeError("404"))
    monkeypatch.setattr("euro.scraper.date", AfterFirstDrawDate)
    monkeypatch.setattr(scraper, "_fetch", fetch)

    with pytest.raises(ScrapeError, match="404"):
        scraper.scrape_year(2027)
    fetch.assert_called_once()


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


def _insert_raw_dates(database: DrawDatabase, draw_dates: list[str | None]) -> None:
    with database.connect() as conn:
        conn.executemany(
            """
            INSERT INTO draws (
                draw_date,
                main_1, main_2, main_3, main_4, main_5,
                euro_1, euro_2,
                source_year, source_url, scraped_at
            ) VALUES (?, 1, 2, 3, 4, 5, 1, 2, 2012, 'test', 'test')
            """,
            [(draw_date,) for draw_date in draw_dates],
        )


@pytest.mark.parametrize("invalid_date", ["not-an-iso-date", "", None])
def test_quality_report_handles_individual_invalid_dates(
    tmp_path: Path,
    invalid_date: str | None,
) -> None:
    database = DrawDatabase(tmp_path / "euro.sqlite")
    database.initialize()
    _insert_raw_dates(database, [invalid_date])

    report = database.data_quality_report(as_of=date(2012, 3, 30))

    assert report["rows"] == 1
    assert report["valid_dates"] == 0
    assert report["first_draw"] is None
    assert report["latest_draw"] is None
    assert len(report["invalid_rows"]) == 1


def test_quality_report_uses_valid_dates_and_reports_all_invalid_rows(
    tmp_path: Path,
) -> None:
    database = DrawDatabase(tmp_path / "euro.sqlite")
    database.initialize()
    _insert_raw_dates(database, ["2012-03-23", "bad-date", "", None])

    report = database.data_quality_report(
        as_of=date(2012, 3, 30),
        publication_grace_days=0,
    )

    assert report["rows"] == 4
    assert report["valid_dates"] == 1
    assert report["first_draw"] == "2012-03-23"
    assert report["latest_draw"] == "2012-03-23"
    assert report["missing_draw_dates"] == ["2012-03-30"]
    assert len(report["invalid_rows"]) == 3


def test_quality_report_returns_report_when_all_dates_are_invalid(tmp_path: Path) -> None:
    database = DrawDatabase(tmp_path / "euro.sqlite")
    database.initialize()
    _insert_raw_dates(database, ["bad-date", "", None])

    report = database.data_quality_report(as_of=date(2012, 3, 30))

    assert report["rows"] == 3
    assert report["empty_database"] is False
    assert report["valid_dates"] == 0
    assert report["first_draw"] is None
    assert report["latest_draw"] is None
    assert len(report["invalid_rows"]) == 3


def test_check_data_rejects_partial_history_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = SimpleNamespace(
        log_file=Path("test.log"),
        telegram_bot_token=None,
        db_path=Path("test.sqlite"),
    )
    quality = {
        "empty_database": False,
        "stale": False,
        "invalid_rows": [],
        "missing_draw_dates": [],
        "partial_history": True,
    }

    class PartialDatabase:
        def __init__(self, _path: Path) -> None:
            pass

        def initialize(self) -> None:
            return None

        def data_quality_report(self) -> dict:
            return quality

    monkeypatch.setattr("euro.main.load_config", lambda _path: config)
    monkeypatch.setattr("euro.main.setup_logging", lambda *_args, **_kwargs: None)
    monkeypatch.setattr("euro.main.DrawDatabase", PartialDatabase)

    assert main(["check-data"]) == 1
    assert main(["check-data", "--allow-partial-history"]) == 0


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
