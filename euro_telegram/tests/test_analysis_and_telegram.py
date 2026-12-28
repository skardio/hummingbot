from __future__ import annotations

from pathlib import Path
from unittest.mock import Mock, patch

import pandas as pd
import pytest
from euro.analyzer import EuroAnalyzer
from euro.backtest import run_walk_forward_backtest
from euro.models import Combination
from euro.prizes import analytical_prize_probabilities
from euro.simulation import run_monte_carlo
from euro.telegram_bot import TelegramCommandBot
from euro.telegram_client import TelegramNetworkError


def _draw_frame() -> pd.DataFrame:
    rows = []
    for index in range(12):
        draw_date = pd.Timestamp("2026-10-02") + pd.Timedelta(days=7 * index)
        rows.append(
            {
                "draw_date": draw_date.date().isoformat(),
                "main_1": 1,
                "main_2": 10,
                "main_3": 20,
                "main_4": 30,
                "main_5": 40,
                "euro_1": 1,
                "euro_2": 2,
                "source_year": 2026,
                "source_url": "test",
                "scraped_at": "test",
            }
        )
    return pd.DataFrame(rows)


def test_monte_carlo_is_reproducible_and_has_analytical_control() -> None:
    analyzer = EuroAnalyzer(draws=_draw_frame())
    first = run_monte_carlo(
        analyzer,
        simulations=200,
        combinations_per_set=2,
        sets_per_strategy=2,
        seed=3,
        chunk_size=50,
    )
    second = run_monte_carlo(
        analyzer,
        simulations=200,
        combinations_per_set=2,
        sets_per_strategy=2,
        seed=3,
        chunk_size=50,
    )
    assert first == second
    assert first["analytical_control"]["single_ticket_any_prize"] == pytest.approx(
        sum(analytical_prize_probabilities().values())
    )
    assert first["smart_spread_candidates_per_choice"] == 50
    assert "independent simulated draws" in first["uncertainty_design"]
    assert "between_set_prize_ci95" in first["strategies"]["random"]
    for pool_size in (8, 10, 12):
        assert str(pool_size) in first["analytical_control"][
            "historical_category_probabilities"
        ]


def test_backtest_uses_only_prior_draws(monkeypatch: pytest.MonkeyPatch) -> None:
    frame = _draw_frame()
    history_lengths: list[int] = []

    class RecordingGenerator:
        def __init__(self, analyzer: EuroAnalyzer, seed: int) -> None:
            history_lengths.append(len(analyzer.dataframe()))

        def generate(
            self,
            count: int,
            strategy: str,
            euro_pool_size: int = 12,
        ) -> list[Combination]:
            return [Combination((1, 2, 3, 4, 5 + index), (1, 2)) for index in range(count)]

    monkeypatch.setattr("euro.backtest.CombinationGenerator", RecordingGenerator)
    result = run_walk_forward_backtest(
        frame,
        combinations_per_strategy=2,
        seeds=1,
        minimum_training_draws=len(frame) - 2,
    )
    assert result["tested_draws"] == 2
    assert history_lengths == [10] * 4 + [11] * 4
    assert result["smart_spread_candidates_per_choice"] == 50
    assert result["method"]["hac_lags"] > 0
    assert "Newey-West" in result["method"]["significance"]


def test_failed_telegram_send_does_not_advance_offset(tmp_path: Path) -> None:
    state_path = tmp_path / "telegram_offset.txt"
    state_path.write_text("41", encoding="utf-8")
    update = {
        "update_id": 41,
        "message": {"chat": {"id": 123}, "text": "/generate"},
    }
    client = Mock()
    client.delete_webhook.return_value = None
    client.get_updates.side_effect = [[update], KeyboardInterrupt]
    client.send_message_to.side_effect = TelegramNetworkError("ReadTimeout")
    bot = TelegramCommandBot(client, "123", state_path, lambda _chat: "generated")

    with patch("euro.telegram_bot.time.sleep"):
        with pytest.raises(KeyboardInterrupt):
            bot.run_forever()

    assert state_path.read_text(encoding="utf-8") == "41"


def test_crash_before_offset_write_leaves_update_replayable(tmp_path: Path) -> None:
    state_path = tmp_path / "telegram_offset.txt"
    state_path.write_text("80", encoding="utf-8")
    update = {
        "update_id": 80,
        "message": {"chat": {"id": 123}, "text": " /generate "},
    }
    client = Mock()
    client.delete_webhook.return_value = None
    client.get_updates.return_value = [update]
    bot = TelegramCommandBot(client, "123", state_path, lambda _chat: "generated")
    bot._save_offset = Mock(side_effect=KeyboardInterrupt)  # type: ignore[method-assign]

    with pytest.raises(KeyboardInterrupt):
        bot.run_forever()

    assert state_path.read_text(encoding="utf-8") == "80"
