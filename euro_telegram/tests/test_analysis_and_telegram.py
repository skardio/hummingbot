from __future__ import annotations

import logging
import traceback
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pandas as pd
import pytest
import requests
from euro.analyzer import EuroAnalyzer
from euro.backtest import run_walk_forward_backtest
from euro.database import DrawDatabase
from euro.logging_setup import RedactingFormatter
from euro.main import generate_message, main, run_telegram_command_bot, send_weekly_message
from euro.models import Combination
from euro.prizes import analytical_prize_probabilities
from euro.scheduler import run_weekly
from euro.simulation import run_monte_carlo
from euro.telegram_bot import TelegramCommandBot
from euro.telegram_client import TelegramClient, TelegramNetworkError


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


def test_telegram_token_is_absent_from_exception_and_formatted_log(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    token = "fake-bot-token-redaction-test"
    request_error = requests.ConnectionError(
        f"POST https://api.telegram.org/bot{token}/sendMessage"
    )
    monkeypatch.setattr("euro.telegram_client.requests.post", Mock(side_effect=request_error))

    client = TelegramClient(token, "123")
    with pytest.raises(TelegramNetworkError) as raised:
        client.send_message_to("123", "hello")

    rendered_exception = "".join(traceback.format_exception(raised.value))
    assert token not in rendered_exception
    assert raised.value.__cause__ is None

    formatter = RedactingFormatter(
        "%(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        sensitive_values=(token,),
    )
    record = logging.LogRecord(
        "urllib3.connectionpool",
        logging.DEBUG,
        __file__,
        1,
        "POST /bot%s/sendMessage",
        (token,),
        None,
    )
    assert token not in formatter.format(record)
    assert "[REDACTED]" in formatter.format(record)


@pytest.mark.parametrize("command", ["/generate", "/gen", "generate"])
def test_telegram_generate_commands_receive_four_strategy_groups(
    command: str,
) -> None:
    client = Mock()
    database = DrawDatabase(Path(__file__).parents[1] / "data/euro.sqlite")
    bot = TelegramCommandBot(
        client,
        "123",
        Path("unused"),
        lambda _chat: generate_message(database, count=2, strategy="all", seed=12),
    )

    bot._handle_update(
        {"update_id": 1, "message": {"chat": {"id": 123}, "text": command}}
    )

    reply = client.send_message_to.call_args.args[1]
    assert reply.count("Hot Numbers:") == 1
    assert reply.count("Cold Numbers:") == 1
    assert reply.count("Pure Random:") == 1
    assert reply.count("Smart Spread:") == 1


@pytest.mark.parametrize("command", ["/start", "/help", "help"])
def test_telegram_help_mentions_four_strategies_and_configured_count(command: str) -> None:
    client = Mock()
    bot = TelegramCommandBot(
        client,
        "123",
        Path("unused"),
        lambda _chat: "reply",
        combinations_per_strategy=7,
    )

    bot._handle_update(
        {"update_id": 1, "message": {"chat": {"id": 123}, "text": command}}
    )

    help_text = client.send_message_to.call_args.args[1]
    assert "vier strategieën" in help_text
    assert "Hot Numbers" in help_text
    assert "Cold Numbers" in help_text
    assert "Pure Random" in help_text
    assert "Smart Spread" in help_text
    assert "7 combinaties per strategie" in help_text


def test_standard_routes_use_all_four_groups(monkeypatch: pytest.MonkeyPatch) -> None:
    database = DrawDatabase(Path(__file__).parents[1] / "data/euro.sqlite")
    generated = generate_message(database, count=2, strategy="all", seed=4)
    assert generated.count("Hot Numbers:") == 1
    assert generated.count("Cold Numbers:") == 1
    assert generated.count("Pure Random:") == 1
    assert generated.count("Smart Spread:") == 1

    class Client:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def send_message(self, text: str) -> None:
            assert text == generated

    monkeypatch.setattr("euro.main.generate_message", lambda *_args, **_kwargs: generated)
    monkeypatch.setattr("euro.main.refresh_data_smart", lambda *_args, **_kwargs: 0)
    monkeypatch.setattr("euro.main.TelegramClient", Client)
    config = Mock()
    send_weekly_message(config, database, count=2, refresh_first=False)
    send_weekly_message(config, database, count=2, refresh_first=True)

    bot = Mock()
    monkeypatch.setattr("euro.main.TelegramClient", Mock(return_value=bot))
    monkeypatch.setattr("euro.main.TelegramCommandBot", Mock(return_value=bot))
    bot.run_forever.return_value = None
    config.telegram_chat_id = "123"
    config.bot_state_path = Path("unused")
    run_telegram_command_bot(config, database, 2, False, 1, False)
    constructor = __import__("euro.main", fromlist=["TelegramCommandBot"]).TelegramCommandBot
    assert constructor.call_args.kwargs["combinations_per_strategy"] == 2


def test_explicit_strategy_only_generates_requested_group() -> None:
    database = DrawDatabase(Path(__file__).parents[1] / "data/euro.sqlite")
    generated = generate_message(database, count=1, strategy="random", seed=1)
    assert "Pure Random:" in generated
    assert "Hot Numbers:" not in generated
    assert "Cold Numbers:" not in generated
    assert "Smart Spread:" not in generated


def test_standard_message_fits_telegram_limit() -> None:
    database = DrawDatabase(Path(__file__).parents[1] / "data/euro.sqlite")
    message = generate_message(database, count=10, strategy="all", seed=42)
    assert len(message) <= 4096


def test_telegram_client_rejects_oversized_message(monkeypatch: pytest.MonkeyPatch) -> None:
    post = Mock()
    monkeypatch.setattr("euro.telegram_client.requests.post", post)
    client = TelegramClient("token", "123")

    with pytest.raises(RuntimeError, match="exceeds 4096"):
        client.send_message_to("123", "x" * 4097)

    post.assert_not_called()


def test_cli_standard_routes_keep_four_groups(monkeypatch: pytest.MonkeyPatch) -> None:
    message = "Hot Numbers:\nCold Numbers:\nPure Random:\nSmart Spread:\n"
    config = SimpleNamespace(
        log_file=Path("test.log"),
        telegram_bot_token="token",
        telegram_chat_id="123",
        bot_state_path=Path("offset"),
        run_day="friday",
        run_time="10:00",
        db_path=Path("test.sqlite"),
    )

    class Database:
        def __init__(self, _path: Path) -> None:
            pass

        def initialize(self) -> None:
            return None

    generated_calls: list[int] = []

    def fake_generate(_database, count: int, strategy: str = "all") -> str:
        assert strategy == "all"
        generated_calls.append(count)
        return message

    client = Mock()
    bot = Mock()
    scheduled_jobs = []
    monkeypatch.setattr("euro.main.load_config", lambda _path: config)
    monkeypatch.setattr("euro.main.setup_logging", lambda *_args, **_kwargs: None)
    monkeypatch.setattr("euro.main.DrawDatabase", Database)
    monkeypatch.setattr("euro.main.generate_message", fake_generate)
    monkeypatch.setattr("euro.main.refresh_data_smart", lambda *_args, **_kwargs: 0)
    monkeypatch.setattr("euro.main.TelegramClient", Mock(return_value=client))
    monkeypatch.setattr("euro.main.run_weekly", lambda _day, _time, job: scheduled_jobs.append(job))
    monkeypatch.setattr(
        "euro.main.TelegramCommandBot",
        Mock(return_value=bot),
    )

    assert main(["send", "--count", "3", "--no-refresh"]) == 0
    assert main(["once", "--count", "3"]) == 0
    assert main(["schedule", "--count", "3"]) == 0
    assert len(scheduled_jobs) == 1
    scheduled_jobs[0]()
    assert main(["bot", "--count", "3", "--no-refresh"]) == 0
    assert generated_calls == [3, 3, 3]

    bot_class = __import__("euro.main", fromlist=["TelegramCommandBot"]).TelegramCommandBot
    bot_callback = bot_class.call_args.kwargs["generate_callback"]
    assert bot_callback("123") == message
    assert generated_calls == [3, 3, 3, 3]
    assert bot_class.call_args.kwargs["combinations_per_strategy"] == 3


def test_scheduler_continues_after_job_network_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import schedule

    schedule.clear()
    calls = 0

    def failing_job() -> None:
        nonlocal calls
        calls += 1
        raise TelegramNetworkError("ReadTimeout")

    monkeypatch.setattr("euro.scheduler.schedule.run_pending", lambda: schedule.jobs[0].run())
    monkeypatch.setattr(
        "euro.scheduler.time.sleep",
        Mock(side_effect=KeyboardInterrupt),
    )

    with pytest.raises(KeyboardInterrupt):
        run_weekly("friday", "10:00", failing_job)

    assert calls == 1
    schedule.clear()
