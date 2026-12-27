import copy
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from bidict import bidict

from hummingbot.connector.exchange.bitget import bitget_constants as CONSTANTS
from hummingbot.connector.exchange.bitget.bitget_api_order_book_data_source import BitgetAPIOrderBookDataSource
from multi_coin_grid_pro.controllers.multi_coin_grid_controller import MultiCoinGridController
from multi_coin_grid_pro.observability.decision_logger import DecisionLogger
from multi_coin_grid_pro.observability.event_logger import compute_config_hash
from multi_coin_grid_pro.scripts.multi_coin_grid_v2 import MultiCoinGridStrategyV2
from multi_coin_grid_pro.spot_bitget.config_manager import SpotGridBitgetConfigManager
from multi_coin_grid_pro.spot_bitget.config_schema import SpotGridBitgetConfig
from multi_coin_grid_pro.spot_bitget.controller import SpotGridBitgetController
from multi_coin_grid_pro.utils.dynamic_pair_manager import normalize_bitget_pair
from scripts.spot_grid_bitget import BitgetSpotGridStrategy


def test_bitget_recovery_sampling_starts_after_first_completed_buy():
    config = SpotGridBitgetConfig(**SpotGridBitgetConfigManager().load_config())

    assert config.post_fill_sampling_start_fill == 1
    assert config.soft_risk_baseline_fills == 4
    assert config.max_executed_buy_orders_per_executor == 2
    assert config.buy_cap_config_version == "bitget-buy-cap-v2"
    assert config.adaptive_buy_shadow_mode is True

    defaults = SpotGridBitgetConfig()
    assert defaults.adaptive_buy_shadow_mode is False


def test_bitget_quote_volume_uses_one_effective_threshold():
    config = SpotGridBitgetConfig(**SpotGridBitgetConfigManager().load_config())

    assert config.min_24h_volume_eur == Decimal("1000000")
    assert config.min_24h_volume_usdt == Decimal("1000000")

    defaults = SpotGridBitgetConfig(min_24h_volume_quote=Decimal("750000"))
    assert defaults.min_24h_volume_eur == defaults.min_24h_volume_usdt == Decimal("750000")
    usdt_only = SpotGridBitgetConfig(min_24h_volume_usdt=Decimal("3000000"))
    assert usdt_only.min_24h_volume_eur == usdt_only.min_24h_volume_usdt == Decimal("3000000")
    schema_defaults = SpotGridBitgetConfig()
    assert schema_defaults.min_24h_volume_eur == schema_defaults.min_24h_volume_usdt == Decimal("2000000")


def test_bitget_conflicting_volume_fields_fail_fast():
    with pytest.raises(ValueError, match="must equal"):
        SpotGridBitgetConfig(
            min_24h_volume_quote=Decimal("2000000"),
            min_24h_volume_usdt=Decimal("1000000"),
        )


def test_other_exchange_volume_semantics_are_not_rebased():
    controller = MultiCoinGridController.__new__(MultiCoinGridController)
    controller.config = SimpleNamespace(
        connector_name="okx",
        quote_asset="USDC",
        min_24h_volume_eur=Decimal("2000000"),
        min_24h_volume_usdt=Decimal("1000000"),
    )
    assert controller._minimum_quote_volume() == Decimal("1000000")


def test_cap_and_shadow_settings_participate_in_config_hash():
    base = SpotGridBitgetConfig(max_executed_buy_orders_per_executor=2)
    cap4 = base.model_copy(update={"max_executed_buy_orders_per_executor": 4})
    shadow = base.model_copy(update={"adaptive_buy_shadow_mode": True})

    assert compute_config_hash(base) != compute_config_hash(cap4)
    assert compute_config_hash(base) != compute_config_hash(shadow)


def test_bitget_config_activates_decision_logger(tmp_path):
    config = SpotGridBitgetConfig(**SpotGridBitgetConfigManager().load_config())
    observability = config.observability

    assert observability["structured_events_enabled"] is True
    logger = DecisionLogger(
        enabled=observability["structured_events_enabled"],
        output_dir=tmp_path,
    )
    assert logger.enabled is True
    snapshot = logger.create_snapshot("adaptive_buy_shadow", "TEST-USDT", "bitget")
    logger.log(snapshot)
    logger.close()
    assert list(tmp_path.glob("decisions_*.jsonl"))


def test_buy_cap_is_disabled_without_activation_timestamp():
    config = SpotGridBitgetConfig()
    assert config.max_executed_buy_orders_per_executor == 4
    assert not config.buy_cap_is_active(2_000_000_000)


def test_buy_cap_activates_only_at_configured_utc_time():
    config = SpotGridBitgetConfig(buy_cap_activation_timestamp_utc="2030-01-01T00:00:00Z")
    activation = datetime(2030, 1, 1, tzinfo=timezone.utc).timestamp()
    assert not config.buy_cap_is_active(activation - 0.001)
    assert config.buy_cap_is_active(activation)


def test_buy_cap_rejects_naive_activation_timestamp():
    with pytest.raises(ValueError, match="UTC offset"):
        SpotGridBitgetConfig(buy_cap_activation_timestamp_utc="2030-01-01T00:00:00")


def test_controller_hook_scopes_cap_to_new_bitget_usdt_after_activation():
    activation = datetime(2030, 1, 1, tzinfo=timezone.utc).timestamp()
    controller = object.__new__(SpotGridBitgetController)
    controller.config = SpotGridBitgetConfig(buy_cap_activation_timestamp_utc="2030-01-01T00:00:00Z")
    assert controller._executor_open_order_cap(activation - 1) is None
    assert controller._executor_open_order_cap(activation) == 4

    controller.config = SpotGridBitgetConfig(
        connector_name="kraken", buy_cap_activation_timestamp_utc="2030-01-01T00:00:00Z"
    )
    assert controller._executor_open_order_cap(activation) is None

    controller.config = SpotGridBitgetConfig(
        paper_trading=True,
        connector_name="bitget_paper_trade",
        buy_cap_activation_timestamp_utc="2030-01-01T00:00:00Z",
        max_executed_buy_orders_per_executor=3,
    )
    assert controller._executor_open_order_cap(activation) == 3


def _shadow_executor(buy_count=2):
    completed_levels = [
        {
            "id": f"L{index}",
            "price": str(100 - index * 2),
            "amount_quote": "10",
            "active_open_order": f"buy-{index}",
            "active_close_order": f"sell-{index}",
        }
        for index in range(buy_count)
    ]
    active_buy_orders = [
        {
            "client_order_id": f"buy-{index}",
            "trade_type": "BUY",
            "amount": "10",
            "executed_amount_base": "10",
            "executed_amount_quote": "10",
            "price": str(100 - index * 2),
            "order_fills": {
                f"trade-{index}": {
                    "fill_timestamp": 1_800_000_000_000 + index * 1000,
                    "fill_quote_amount": "10",
                }
            },
        }
        for index in range(buy_count)
    ]
    return SimpleNamespace(
        id="adaptive-shadow-executor",
        is_active=True,
        config=SimpleNamespace(
            type="grid_executor",
            trading_pair="TEST-USDT",
            total_amount_quote=Decimal("40"),
            max_executed_open_orders=2,
            triple_barrier_config=SimpleNamespace(stop_loss=Decimal("0.02")),
        ),
        custom_info={
            # GridExecutor normally archives a BUY only after the level's SELL
            # completes. Live completed BUYs remain in level state.
            "filled_orders": [],
            "held_position_orders": [],
            "active_buy_orders": active_buy_orders,
            "levels_by_state": {
                "OPEN_ORDER_FILLED": [
                    {**completed_levels[0], "active_close_order": None}
                ] if completed_levels else [],
                "CLOSE_ORDER_PLACED": completed_levels[1:],
                "NOT_ACTIVE": [
                    {
                        "id": "L3",
                        "price": "94",
                        "amount_quote": "10",
                    }
                ]
            },
            "entry_trend_score": 4.0,
            "entry_grid_score": {"composite": 0.7},
            "entry_regime": "CHOP",
            "break_even_price": "100",
            "position_pnl_pct": Decimal("-0.005"),
            "position_size_quote": Decimal("20"),
            "executed_open_order_count": buy_count,
            "reserved_open_order_count": 0,
            "executed_open_order_ids": [f"buy-{index}" for index in range(buy_count)],
        },
    )


def _shadow_controller(executor):
    controller = object.__new__(SpotGridBitgetController)
    controller.config = SimpleNamespace(
        adaptive_buy_shadow_mode=True,
        connector_name="bitget",
        use_multi_timeframe_buy=True,
        use_multi_timeframe=True,
        price_update_interval=30,
        risk_reference_balance=Decimal("200"),
        max_exposure_per_coin_pct=0.5,
        paper_trading=False,
    )
    controller.executors_info = [executor]
    controller._adaptive_buy_shadow_states = {}
    controller.trend_calculator = MagicMock()
    controller.trend_calculator.get_trend.return_value = SimpleNamespace(
        current_price=Decimal("96"),
        last_updated=1_800_000_012,
        candles=[SimpleNamespace()] * 288,
        trend_score=3.5,
        trend_60m=0.5,
        trend_240m=0.4,
        trend_1440m=1.0,
        trend_pct=0.5,
        consensus_trend_pct=0.8,
        volatility=1.2,
        price_history=[1] * 100,
    )
    controller._last_detected_regime = "CHOP"
    controller.market_data_provider = MagicMock()
    controller.market_data_provider.time.return_value = 1_800_000_012
    controller.staleness_guard = MagicMock()
    controller.staleness_guard.is_data_fresh.return_value = SimpleNamespace(
        is_fresh=True,
        reason=SimpleNamespace(value="FRESH"),
        details="fresh",
    )
    controller.grid_suitability_scorer = MagicMock()
    controller.grid_suitability_scorer.min_grid_score = 0.5
    controller.grid_suitability_scorer.score_coin.return_value = SimpleNamespace(
        score=0.72,
        range_efficiency=0.2,
        mean_reversion=0.8,
        bounce_rate=0.6,
        atr_consistency=0.7,
    )
    controller._evaluate_smart_entry_v2 = MagicMock(return_value={
        "allowed": True,
        "reason_code": None,
        "reason": "allowed",
        "trace": None,
        "indicators": SimpleNamespace(rsi_14=50.0, atr_pct=1.0, wick_ratio=0.5),
    })
    controller._check_multi_timeframe_buy = MagicMock(return_value=True)
    controller._check_multi_timeframe_buy_conditions = MagicMock(return_value=True)
    controller.risk_guard_v2 = SimpleNamespace(trading_enabled=True)
    controller.current_exposure_per_coin = {"TEST-USDT": Decimal("40")}
    controller.decision_logger = MagicMock()
    controller.decision_logger.enabled = True
    controller.decision_logger.create_snapshot.return_value = SimpleNamespace()
    controller.bot_start_time = 1_699_999_000
    controller.circuit_breaker_active = False
    controller.api_error_paused = False
    controller.risk_manager = SimpleNamespace(
        daily_loss_pct=0.0,
        remaining_daily_notional=Decimal("100"),
    )
    controller.drawdown_tracker = None
    controller.actions_queue = MagicMock()
    controller.logger = MagicMock()
    return controller


def test_adaptive_buy_shadow_is_read_only_and_cap_is_not_a_risk_block():
    executor = _shadow_executor()
    original = copy.deepcopy(executor.custom_info)
    controller = _shadow_controller(executor)

    assert controller._run_adaptive_buy_shadow() is None

    snapshot = controller.decision_logger.create_snapshot.return_value
    assert snapshot.outcome == "HYPOTHETICAL_ALLOW"
    assert snapshot.strategy["hard_cap_would_block"] is True
    assert snapshot.strategy["hard_cap_reason_code"] == "HARD_BUY_CAP_2"
    assert snapshot.strategy["completed_buy_count"] == 2
    assert snapshot.strategy["executor_id"] == executor.id
    assert snapshot.strategy["position"]["executed_quote"] == "20"
    assert snapshot.strategy["position"]["executed_quote_is_complete"] is True
    assert snapshot.strategy["completed_buy_timestamp"] == 1_800_000_001
    assert snapshot.strategy["shadow_evaluation_latency_sec"] == 11
    assert [item["executed_quote"] for item in snapshot.strategy["completed_buy_orders"]] == ["10", "10"]
    assert [item["last_fill_timestamp"] for item in snapshot.strategy["completed_buy_orders"]] == [
        1_800_000_000_000,
        1_800_000_001_000,
    ]
    assert snapshot.strategy["position"]["incremental_exposure_quote"] == "0"
    assert snapshot.strategy["position"]["projected_pair_exposure"] == "40"
    assert executor.custom_info == original
    controller._evaluate_smart_entry_v2.assert_called_once_with(
        "TEST-USDT",
        side_effect_free=True,
        order_size_quote=10.0,
    )
    controller.actions_queue.put_nowait.assert_not_called()
    controller._check_multi_timeframe_buy_conditions.assert_called_once_with(
        "TEST-USDT",
        fail_open_on_error=False,
    )


def test_adaptive_shadow_does_not_count_partial_buy_as_complete():
    executor = _shadow_executor()
    executor.custom_info["levels_by_state"]["OPEN_ORDER_PLACED"] = [{
        "id": "L2",
        "price": "96",
        "amount_quote": "10",
        "active_open_order": "partial-buy",
        "active_close_order": None,
    }]
    executor.custom_info["executed_open_order_ids"].append("partial-buy")
    controller = _shadow_controller(executor)

    completed = controller._completed_buy_orders(executor)

    assert {item["client_order_id"] for item in completed} == {"buy-0", "buy-1"}


def test_adaptive_shadow_deduplicates_live_levels_and_archived_buy_orders():
    executor = _shadow_executor()
    executor.custom_info["filled_orders"] = [{
        "client_order_id": "buy-0",
        "trade_type": "BUY",
        "amount": "10",
        "executed_amount_base": "10",
        "executed_amount_quote": "10",
        "price": "100",
        "last_update_timestamp": 1_800_000_000_000,
    }]

    completed = SpotGridBitgetController._completed_buy_orders(executor)

    assert len(completed) == 2
    assert {item["client_order_id"] for item in completed} == {"buy-0", "buy-1"}


def test_adaptive_shadow_marks_level_only_fill_measurements_missing():
    executor = _shadow_executor()
    executor.custom_info["active_buy_orders"] = []

    completed = SpotGridBitgetController._completed_buy_orders(executor)

    assert len(completed) == 2
    assert all(item["fill_measurement_available"] is False for item in completed)
    assert all(item["measured_executed_quote"] is None for item in completed)
    assert all(item["first_fill_timestamp"] is None for item in completed)


def test_adaptive_shadow_missing_fill_measurements_are_not_planned_values():
    executor = _shadow_executor()
    executor.custom_info["active_buy_orders"] = []
    controller = _shadow_controller(executor)

    controller._run_adaptive_buy_shadow()

    snapshot = controller.decision_logger.create_snapshot.return_value
    assert snapshot.outcome == "DATA_UNAVAILABLE"
    assert "BUY_FILL_MEASUREMENTS_INCOMPLETE" in snapshot.strategy["data_missing"]
    assert snapshot.strategy["position"]["executed_quote"] == "0"
    assert snapshot.strategy["position"]["executed_quote_is_complete"] is False
    assert snapshot.strategy["missing_fill_measurements"] == 2
    assert all(
        item["executed_quote"] is None
        for item in snapshot.strategy["completed_buy_orders"]
    )


def test_adaptive_shadow_keeps_risk_blocks_when_fill_data_missing():
    executor = _shadow_executor()
    executor.custom_info["active_buy_orders"] = []
    controller = _shadow_controller(executor)
    controller._evaluate_smart_entry_v2.return_value = {
        "allowed": False,
        "reason_code": "ACCEL_FALLING_KNIFE",
        "reason": "blocked",
        "trace": None,
        "indicators": SimpleNamespace(rsi_14=50.0, atr_pct=1.0, wick_ratio=0.5),
    }

    controller._run_adaptive_buy_shadow()

    snapshot = controller.decision_logger.create_snapshot.return_value
    assert snapshot.outcome == "DATA_UNAVAILABLE"
    assert "SMART_ENTRY_BLOCK" in snapshot.strategy["risk_blocks"]
    assert "BUY_FILL_MEASUREMENTS_INCOMPLETE" in snapshot.strategy["data_missing"]


def test_adaptive_shadow_rechecks_stable_level_after_downward_crossing():
    executor = _shadow_executor()
    controller = _shadow_controller(executor)

    controller._run_adaptive_buy_shadow()
    controller.trend_calculator.get_trend.return_value.current_price = Decimal("93")
    controller._run_adaptive_buy_shadow()

    assert controller.decision_logger.log.call_count == 2
    snapshots = [
        call.args[0]
        for call in controller.decision_logger.log.call_args_list
    ]
    assert snapshots[0].strategy["next_level_id"] == "L3"
    assert snapshots[1].strategy["next_level_id"] == "L3"
    assert snapshots[1].strategy["trigger"] == "NEXT_LEVEL_TOUCHED"


@pytest.mark.parametrize("reason_code", [
    "DATA_INSUFFICIENT",
    "DATA_UNAVAILABLE",
    "EVALUATION_ERROR",
])
def test_adaptive_shadow_data_errors_never_allow(reason_code):
    executor = _shadow_executor()
    controller = _shadow_controller(executor)
    controller._evaluate_smart_entry_v2.return_value = {
        "allowed": False,
        "reason_code": reason_code,
        "reason": reason_code,
        "trace": None,
        "indicators": None,
    }

    controller._run_adaptive_buy_shadow()

    snapshot = controller.decision_logger.create_snapshot.return_value
    assert snapshot.outcome == "DATA_UNAVAILABLE"
    assert reason_code in snapshot.strategy["data_missing"]


def test_adaptive_shadow_blocks_stale_trend_even_if_smart_entry_allows():
    executor = _shadow_executor()
    controller = _shadow_controller(executor)
    controller.trend_calculator.get_trend.return_value.last_updated -= 91

    controller._run_adaptive_buy_shadow()

    snapshot = controller.decision_logger.create_snapshot.return_value
    assert snapshot.outcome == "DATA_UNAVAILABLE"
    assert "TREND_STALE" in snapshot.strategy["data_missing"]


def test_adaptive_shadow_missing_smart_entry_metrics_never_allow():
    executor = _shadow_executor()
    controller = _shadow_controller(executor)
    controller._evaluate_smart_entry_v2.return_value = {
        "allowed": True,
        "reason_code": "SMART_ENTRY_OK",
        "reason": "allowed without metrics",
        "trace": None,
        "indicators": None,
    }

    controller._run_adaptive_buy_shadow()

    snapshot = controller.decision_logger.create_snapshot.return_value
    assert snapshot.outcome == "DATA_UNAVAILABLE"
    assert "SMART_ENTRY_DATA_UNAVAILABLE" in snapshot.strategy["data_missing"]


def test_adaptive_buy_shadow_does_not_invent_a_buy4_under_cap2():
    executor = _shadow_executor(buy_count=3)
    controller = _shadow_controller(executor)

    controller._run_adaptive_buy_shadow()

    controller.decision_logger.log.assert_not_called()
    controller._evaluate_smart_entry_v2.assert_not_called()


def test_config_manager_uses_explicit_file_override(monkeypatch, tmp_path: Path):
    config_path = tmp_path / "cap3.yaml"
    config_path.write_text("paper_trading: true\n", encoding="utf-8")
    monkeypatch.setenv("MULTI_COIN_GRID_CONFIG_FILE", str(config_path))

    manager = SpotGridBitgetConfigManager()

    assert manager.get_config_path() == config_path
    assert manager.load_config() == {"paper_trading": True}


def test_config_manager_rejects_missing_explicit_file(monkeypatch, tmp_path: Path):
    monkeypatch.setenv(
        "MULTI_COIN_GRID_CONFIG_FILE",
        str(tmp_path / "missing.yaml"),
    )

    with pytest.raises(FileNotFoundError, match="Explicit config override"):
        SpotGridBitgetConfigManager().load_config()


@pytest.mark.parametrize("paper_trading,archive_called", [(False, True), (True, False)])
def test_log_archiving_requires_proven_live_mode(monkeypatch, paper_trading, archive_called):
    manager = MagicMock()
    manager.load_config.return_value = {"paper_trading": paper_trading}
    monkeypatch.setattr(
        BitgetSpotGridStrategy,
        "CONFIG_MANAGER_CLASS",
        MagicMock(return_value=manager),
    )
    archive = MagicMock()
    monkeypatch.setattr("scripts.spot_grid_bitget.archive_bot_logs", archive)
    parent_init = MagicMock()
    monkeypatch.setattr(MultiCoinGridStrategyV2, "__init__", parent_init)

    BitgetSpotGridStrategy({}, MagicMock())

    assert archive.called is archive_called
    parent_init.assert_called_once()


def test_base_grid_script_does_not_archive_kraken_logs_for_bitget_subclass(monkeypatch):
    manager = MagicMock()
    manager.load_config.return_value = {"paper_trading": False}
    monkeypatch.setattr(
        BitgetSpotGridStrategy,
        "_get_config_manager_instance",
        MagicMock(return_value=manager),
    )
    archive = MagicMock()
    monkeypatch.setattr("multi_coin_grid_pro.scripts.multi_coin_grid_v2.archive_bot_logs", archive)
    strategy = SimpleNamespace(
        CONFIG_NAME=BitgetSpotGridStrategy.CONFIG_NAME,
        _get_config_manager_instance=MagicMock(return_value=manager),
    )

    MultiCoinGridStrategyV2._archive_owned_logs_if_live(strategy)

    archive.assert_not_called()
    manager.load_config.assert_not_called()


@pytest.mark.parametrize("paper_trading,archive_called", [(False, True), (True, False)])
def test_base_grid_script_preserves_only_proven_kraken_live_archiving(
    monkeypatch, paper_trading, archive_called
):
    manager = MagicMock()
    manager.load_config.return_value = {"paper_trading": paper_trading}
    strategy = SimpleNamespace(
        CONFIG_NAME=MultiCoinGridStrategyV2.CONFIG_NAME,
        _get_config_manager_instance=MagicMock(return_value=manager),
    )
    archive = MagicMock()
    monkeypatch.setattr("multi_coin_grid_pro.scripts.multi_coin_grid_v2.archive_bot_logs", archive)

    MultiCoinGridStrategyV2._archive_owned_logs_if_live(strategy)

    assert archive.called is archive_called


@pytest.mark.parametrize("pair,allowed", [("rSPY-USDT", False), ("BTC-USDT", True), ("rV2-USDT", True)])
def test_live_entry_and_grid_factory_block_only_v3_pairs(pair, allowed):
    controller = object.__new__(SpotGridBitgetController)
    controller.config = SpotGridBitgetConfig(paper_trading=False)
    controller.monitored_coins = [pair]
    source = object.__new__(BitgetAPIOrderBookDataSource)
    source._v3_pairs = {"rSPY-USDT"}
    source._v2_pairs = {"BTC-USDT", "rV2-USDT"}
    controller.connector = SimpleNamespace(order_book_tracker=SimpleNamespace(_data_source=source))
    controller.logger = MagicMock(return_value=MagicMock())
    with patch.object(MultiCoinGridController, "_check_smart_entry_filter", return_value=True) as entry, \
            patch.object(MultiCoinGridController, "_create_grid_action", return_value="action") as create:
        assert controller._check_smart_entry_filter(pair) is allowed
        assert controller._create_grid_action(pair) == ("action" if allowed else None)
        assert entry.called is allowed
        assert create.called is allowed
    if not allowed:
        controller.logger().warning.assert_called_once()


def test_unknown_order_book_source_blocks_live_and_paper_entry():
    controller = object.__new__(SpotGridBitgetController)
    controller.config = SpotGridBitgetConfig(paper_trading=False)
    controller.connector = SimpleNamespace(order_book_tracker=None)
    controller.logger = MagicMock(return_value=MagicMock())
    assert not controller._entry_market_supported("BTC-USDT")
    controller.config.paper_trading = True
    controller.config.connector_name = "bitget_paper_trade"
    assert not controller._entry_market_supported("BTC-USDT")


@pytest.mark.asyncio
async def test_paper_symbol_map_uses_underlying_bitget_connector():
    symbol_map = bidict({"BTCUSDT": "BTC-USDT"})
    base_connector = MagicMock()
    base_connector.trading_pair_symbol_map_ready.return_value = True
    base_connector.trading_pair_symbol_map = AsyncMock(return_value=symbol_map)
    controller = object.__new__(SpotGridBitgetController)
    controller.config = SpotGridBitgetConfig(paper_trading=True)
    controller.connector = SimpleNamespace(
        order_book_tracker=SimpleNamespace(
            data_source=SimpleNamespace(_connector=base_connector)
        )
    )

    assert controller._connector_symbol_map_ready() is True
    assert await controller._connector_symbol_map() == symbol_map


@pytest.mark.parametrize("paper", [False, True])
def test_bitget_entry_uses_same_route_source_for_live_and_paper(paper):
    controller = object.__new__(SpotGridBitgetController)
    controller.config = SpotGridBitgetConfig(
        paper_trading=paper,
        connector_name="bitget_paper_trade" if paper else "bitget",
    )
    source = object.__new__(BitgetAPIOrderBookDataSource)
    source._v3_pairs = {"rSPY-USDT"}
    source._v2_pairs = {"BTC-USDT"}
    controller.connector = SimpleNamespace(
        order_book_tracker=SimpleNamespace(_data_source=source)
    )
    controller.monitored_coins = ["BTC-USDT", "rSPY-USDT"]
    controller.logger = MagicMock(return_value=MagicMock())

    assert controller._live_bitget_order_book_source() is source
    assert controller._entry_market_supported("BTC-USDT") is True
    assert controller._entry_market_supported("rSPY-USDT") is False
    assert controller._monitoring_market_supported("BTC-USDT") is True
    assert controller._monitoring_route_rejected("rSPY-USDT") is True


def test_bitget_entry_rejects_unknown_route_even_when_not_proven_v3():
    controller = object.__new__(SpotGridBitgetController)
    controller.config = SpotGridBitgetConfig(paper_trading=False)
    controller.monitored_coins = ["UNKNOWN-USDT"]
    source = object.__new__(BitgetAPIOrderBookDataSource)
    source._v2_pairs = set()
    source._v3_pairs = set()
    controller.connector = SimpleNamespace(
        order_book_tracker=SimpleNamespace(_data_source=source)
    )
    controller.logger = MagicMock(return_value=MagicMock())

    assert controller._entry_market_supported("UNKNOWN-USDT") is False


@pytest.mark.parametrize("paper,source_kind,pair,expected", [
    (False, "bitget", "rSPY-USDT", False),
    (False, "bitget", "BTC-USDT", True),
    (False, "bitget", "NEW-USDT", False),  # unproven route is not admitted live
    (True, "bitget", "rSPY-USDT", False),
    (True, "bitget", "NEW-USDT", False),
    (False, "unknown", "rSPY-USDT", False),
])
def test_monitoring_pool_admits_only_proven_v2_routes_live(paper, source_kind, pair, expected):
    controller = object.__new__(SpotGridBitgetController)
    controller.config = SpotGridBitgetConfig(
        paper_trading=paper,
        connector_name="bitget_paper_trade" if paper else "bitget",
    )
    source = route_source(v3={"rSPY-USDT"}, v2={"BTC-USDT"})
    tracker = SimpleNamespace(_data_source=source) if source_kind == "bitget" else None
    controller.connector = SimpleNamespace(order_book_tracker=tracker)
    assert controller._monitoring_market_supported(pair) is expected


def route_source(v3=(), v2=(), truth=None, fail=False):
    """Real data source whose snapshot negotiation is replaced by a deterministic route oracle."""
    source = object.__new__(BitgetAPIOrderBookDataSource)
    source._v3_pairs, source._v2_pairs = set(v3), set(v2)
    source._route_probe_failures = {}
    source._snapshot_rate_limit_until = 0.0

    async def negotiate(pair):
        if fail:
            raise IOError(f"Bitget order book HTTP 429 for {pair}")
        (source._v3_pairs if pair.startswith("r") else source._v2_pairs).add(pair)
        return {}

    source._request_order_book_snapshot = AsyncMock(side_effect=negotiate)
    return source


def pool_controller(source, max_coins=3, paper=False):
    controller = object.__new__(SpotGridBitgetController)
    controller.config = SpotGridBitgetConfig(paper_trading=paper, max_coins_to_monitor=max_coins)
    controller.connector = SimpleNamespace(order_book_tracker=SimpleNamespace(_data_source=source))
    controller.logger = MagicMock(return_value=MagicMock())
    controller.active_coins = {}
    controller.current_exposure_per_coin = {}
    return controller


TOP30_V3 = [f"rS{i}-USDT" for i in range(30)]
NORMALS = [f"N{i}-USDT" for i in range(5)]


async def build_pool(controller, candidates):
    await controller._prepare_monitoring_candidates(candidates)
    return controller._bounded_monitored_coins(candidates)


@pytest.mark.asyncio
async def test_v3_only_top30_is_classified_before_admission_and_normals_fill_pool():
    source = route_source()
    controller = pool_controller(source)
    assert await build_pool(controller, TOP30_V3 + NORMALS) == NORMALS[:3]
    probed = [c.args[0] for c in source._request_order_book_snapshot.await_args_list]
    assert probed == TOP30_V3 + NORMALS[:3]  # rank order, stops once the pool can be filled
    assert source._v3_pairs == set(TOP30_V3)


@pytest.mark.asyncio
async def test_paper_monitoring_pool_applies_live_route_classification():
    source = route_source()
    controller = pool_controller(source, max_coins=3, paper=True)
    controller.config.connector_name = "bitget_paper_trade"

    assert await build_pool(controller, TOP30_V3 + NORMALS) == NORMALS[:3]
    assert len(source._v3_pairs) == len(TOP30_V3)


@pytest.mark.asyncio
async def test_known_routes_are_not_probed_again_and_higher_ranked_unknown_is_checked():
    source = route_source(v3=TOP30_V3, v2=NORMALS)
    controller = pool_controller(source)
    assert await build_pool(controller, TOP30_V3 + NORMALS) == NORMALS[:3]
    source._request_order_book_snapshot.assert_not_awaited()
    assert await build_pool(controller, ["NEW-USDT"] + NORMALS) == ["NEW-USDT"] + NORMALS[:2]
    assert [c.args[0] for c in source._request_order_book_snapshot.await_args_list] == ["NEW-USDT"]


@pytest.mark.asyncio
async def test_protected_v3_executor_and_exposure_stay_without_consuming_probes():
    source = route_source(v3={"rE-USDT", "rX-USDT"})
    controller = pool_controller(source, max_coins=3)
    controller.current_exposure_per_coin = {"rX-USDT": Decimal("5")}
    controller.executors_info = [SimpleNamespace(is_done=False, trading_pair="rE-USDT")]
    assert await build_pool(controller, ["rE-USDT", "rX-USDT"] + TOP30_V3[:2] + NORMALS) == [
        "rE-USDT", "rX-USDT", NORMALS[0]]
    probed = [c.args[0] for c in source._request_order_book_snapshot.await_args_list]
    assert "rE-USDT" not in probed and "rX-USDT" not in probed


@pytest.mark.asyncio
async def test_failed_or_rate_limited_probes_fail_closed_without_looping():
    source = route_source(fail=True)
    controller = pool_controller(source)
    assert await build_pool(controller, TOP30_V3 + NORMALS) == []
    assert source._request_order_book_snapshot.await_count == 3
    controller.logger().warning.assert_called_once()


@pytest.mark.asyncio
async def test_probe_budget_bounds_requests_per_pool_build():
    source = route_source()
    controller = pool_controller(source)
    with patch.object(CONSTANTS, "ORDERBOOK_ROUTE_PROBE_LIMIT", 5):
        assert await build_pool(controller, TOP30_V3 + NORMALS) == []
    assert source._request_order_book_snapshot.await_count == 5


@pytest.mark.asyncio
async def test_paper_mode_probes_and_applies_same_pool_route_rules_as_live():
    source = route_source()
    controller = pool_controller(source, paper=True)
    controller.config.connector_name = "bitget_paper_trade"
    assert await build_pool(controller, TOP30_V3 + NORMALS) == NORMALS[:3]
    assert source._request_order_book_snapshot.await_count == len(TOP30_V3) + 3


def blacklisted_pool_controller(source, blacklist, max_coins=3):
    controller = pool_controller(source, max_coins=max_coins)
    controller.config = SpotGridBitgetConfig(max_coins_to_monitor=max_coins, blacklist=list(blacklist))
    return controller


@pytest.mark.asyncio
async def test_blacklisted_v2_pairs_are_not_probed_nor_fill_live_slots():
    source = route_source(v2={"BTC-USDT"})
    controller = blacklisted_pool_controller(source, ["BTC-USDT", "N0-USDT"])
    pool = await build_pool(controller, ["BTC-USDT"] + TOP30_V3[:2] + NORMALS)
    assert pool == NORMALS[1:4]  # freed slots go to the next admissible pairs
    probed = [c.args[0] for c in source._request_order_book_snapshot.await_args_list]
    assert "BTC-USDT" not in probed and "N0-USDT" not in probed


@pytest.mark.asyncio
async def test_blacklisted_protected_executor_and_exposure_stay_monitored():
    source = route_source(v2={"BTC-USDT", "ETH-USDT"})
    controller = blacklisted_pool_controller(source, ["BTC-USDT", "ETH-USDT"])
    controller.current_exposure_per_coin = {"ETH-USDT": Decimal("5")}
    controller.executors_info = [SimpleNamespace(is_done=False, trading_pair="BTC-USDT")]
    assert await build_pool(controller, NORMALS) == ["BTC-USDT", "ETH-USDT", NORMALS[0]]


@pytest.mark.asyncio
async def test_pool_stays_smaller_than_limit_without_enough_admissible_pairs():
    source = route_source(v2={"BTC-USDT"})
    controller = blacklisted_pool_controller(source, ["BTC-USDT"], max_coins=30)
    assert await build_pool(controller, ["BTC-USDT"] + TOP30_V3 + NORMALS[:2]) == NORMALS[:2]


@pytest.mark.asyncio
async def test_failed_probe_batch_reports_reasons():
    source = route_source(fail=True)
    controller = pool_controller(source)
    await build_pool(controller, NORMALS)
    args = controller.logger().warning.call_args.args
    assert "reasons=" in args[0] and args[-1] == {"http_429": 3}


@pytest.mark.parametrize("message, rate_limited, expected", [
    ("Bitget order book request in backoff for X-USDT", True, "shared_rate_limit_backoff"),
    ("Bitget order book request in backoff for X-USDT", False, "pair_error_backoff"),
    ("Bitget order book HTTP 429 for X-USDT", False, "http_429"),
    ("Bitget order book rate limited for X-USDT", False, "http_429"),
    ("Bitget order book request failed for X-USDT: HTTP 500, {}", False, "http_error"),
    ("Invalid Bitget order book JSON for X-USDT", False, "OSError"),
])
def test_route_probe_failure_reason_distinguishes_shared_backoff(message, rate_limited, expected):
    source = route_source()
    source._time = MagicMock(return_value=100.0)
    source._snapshot_rate_limit_until = 130.0 if rate_limited else 0.0
    assert source._route_probe_failure_reason(IOError(message)) == expected


@pytest.mark.asyncio
async def test_route_probe_failure_is_cleared_after_success():
    source = route_source()
    source._route_probe_failures["N0-USDT"] = "http_429"
    assert await source.classify_order_book_route("N0-USDT") == "v2"
    assert source.route_probe_failure_summary(["N0-USDT"]) == {}


TOP100_V3 = [f"rT{i}-USDT" for i in range(100)]


async def run_bitget_discovery_cycle(controller, ranked_pairs, tickers=None, keep_pool=False):
    """One real first-run discovery cycle: volume rank -> spread -> route probe -> bounded pool."""
    if not keep_pool:
        controller.monitored_coins = []
    controller.all_available_pairs = []
    controller.config.quote_asset = "USDT"
    controller.config = controller.config.model_copy(update={
        "min_24h_volume_eur": Decimal("0"),
        "min_24h_volume_usdt": Decimal("0"),
    })
    controller.config.manual_trading_pairs = None
    controller.connector.trading_pair_symbol_map_ready = lambda: True
    controller.connector.trading_pair_symbol_map = AsyncMock(
        return_value={pair.replace("-", ""): pair for pair in ranked_pairs})

    async def call(func, *args):
        return await func(*args)

    controller._api_call_with_error_handling = call
    controller._get_ticker_data_safe = AsyncMock(return_value=tickers or {
        normalize_bitget_pair(pair): {"a": ["1.001"], "b": ["1.0"]} for pair in ranked_pairs})
    controller._ticker_pair_metrics = MagicMock(return_value=(
        {pair: 10_000_000 - i for i, pair in enumerate(ranked_pairs)}, {}))
    controller.coin_discovery_refresh_interval = 0
    try:
        await controller.update_processed_data()
    except Exception:
        pass  # only the discovery prefix is under test; later stages need a full controller
    return controller.monitored_coins


@pytest.mark.asyncio
async def test_discovery_reaches_v2_pairs_behind_100_v3_candidates():
    source = route_source()
    controller = pool_controller(source)
    ranked = TOP100_V3 + NORMALS
    assert await run_bitget_discovery_cycle(controller, ranked) == []
    assert source._v3_pairs == set(TOP100_V3)  # bounded: exactly the 100-probe budget was used
    assert source._request_order_book_snapshot.await_count == CONSTANTS.ORDERBOOK_ROUTE_PROBE_LIMIT

    assert await run_bitget_discovery_cycle(controller, ranked) == NORMALS[:3]
    probed = [c.args[0] for c in source._request_order_book_snapshot.await_args_list[100:]]
    assert probed == NORMALS[:3]  # proven V3 pairs are neither re-probed nor occupying the window
    assert controller._monitoring_candidates == NORMALS


@pytest.mark.asyncio
async def test_discovery_respects_shared_backoff_and_resumes_afterwards():
    source = route_source(v3=TOP100_V3)
    clock = {"now": 100.0}
    source._time = lambda: clock["now"]
    source._snapshot_rate_limit_until = 130.0  # shared 429 backoff active until t=130

    async def negotiate(pair):
        source._v2_pairs.add(pair)
        return {}

    source._request_order_book_snapshot = AsyncMock(side_effect=negotiate)
    controller = pool_controller(source)
    ranked = TOP100_V3 + NORMALS
    assert await run_bitget_discovery_cycle(controller, ranked) == []  # unknown routes stay excluded
    source._request_order_book_snapshot.assert_not_awaited()  # no probe while backoff is active
    assert all(source.order_book_route(pair) is None for pair in NORMALS)

    clock["now"] = 129.9
    assert await run_bitget_discovery_cycle(controller, ranked) == []
    source._request_order_book_snapshot.assert_not_awaited()

    clock["now"] = 130.0  # backoff expired: resume at the first unproven ranked candidates
    assert await run_bitget_discovery_cycle(controller, ranked) == NORMALS[:3]
    probed = [c.args[0] for c in source._request_order_book_snapshot.await_args_list]
    assert probed == NORMALS[:3]


@pytest.mark.asyncio
async def test_discovery_stops_probing_once_a_probe_hits_429():
    source = route_source()
    clock = {"now": 100.0}
    source._time = lambda: clock["now"]

    async def negotiate(pair):
        if pair == "N1-USDT" and source._snapshot_rate_limit_until == 0.0:
            source._snapshot_rate_limit_until = clock["now"] + 30.0
            raise IOError(f"Bitget order book HTTP 429 for {pair}")
        source._v2_pairs.add(pair)
        return {}

    source._request_order_book_snapshot = AsyncMock(side_effect=negotiate)
    controller = pool_controller(source)
    assert await build_pool(controller, NORMALS) == ["N0-USDT", "N2-USDT"]
    assert source._request_order_book_snapshot.await_count == 3  # N1 is not retried within the backoff
    assert source.order_book_route("N1-USDT") is None and source.order_book_route("N3-USDT") is None

    clock["now"] = 130.0
    assert await build_pool(controller, NORMALS) == NORMALS[:3]
    assert [c.args[0] for c in source._request_order_book_snapshot.await_args_list[3:]] == ["N1-USDT"]


@pytest.mark.asyncio
async def test_discovery_window_keeps_blacklist_spread_and_kraken_unchanged():
    source = route_source(v3=TOP100_V3)
    controller = blacklisted_pool_controller(source, ["N0-USDT"])
    ranked = TOP100_V3 + NORMALS
    tickers = {normalize_bitget_pair(pair): {"a": ["1.001"], "b": ["1.0"]} for pair in ranked}
    tickers["N1-USDT"] = {"a": ["1.1"], "b": ["1.0"]}  # spread > 0.5%
    pool = await run_bitget_discovery_cycle(controller, ranked)
    controller._get_ticker_data_safe = AsyncMock(return_value=tickers)
    controller.monitored_coins = []
    try:
        await controller.update_processed_data()
    except Exception:
        pass
    assert pool == NORMALS[1:4]
    assert controller.monitored_coins == NORMALS[2:5]
    assert not MultiCoinGridController._monitoring_route_rejected(controller, TOP100_V3[0])


@pytest.mark.asyncio
async def test_discovery_reaches_v2_pairs_behind_100_wide_spread_unprobed_pairs():
    wide = [f"W{i}-USDT" for i in range(150)]  # route unknown, spread 1% -> never probed
    ranked = wide + NORMALS
    tickers = {normalize_bitget_pair(pair): {"a": ["1.01"], "b": ["1.0"]} for pair in wide}
    tickers.update({normalize_bitget_pair(pair): {"a": ["1.001"], "b": ["1.0"]} for pair in NORMALS})
    source = route_source()
    controller = pool_controller(source)
    assert await run_bitget_discovery_cycle(controller, ranked, tickers) == NORMALS[:3]
    assert controller._monitoring_candidates == NORMALS  # spread filter unchanged: no wide pair admitted
    probed = [c.args[0] for c in source._request_order_book_snapshot.await_args_list]
    assert probed == NORMALS[:3]


@pytest.mark.asyncio
async def test_empty_discovery_does_not_overwrite_pool_set_by_concurrent_pair_scan():
    source = route_source(v3=TOP100_V3)
    controller = pool_controller(source)
    scan_pool = ["BGB-USDT", "NEAR-USDT"]

    async def probes_while_pair_scan_runs(candidates):
        controller.monitored_coins = list(scan_pool)  # US-007 rotation lands during the await

    controller._prepare_monitoring_candidates = probes_while_pair_scan_runs
    controller._bounded_monitored_coins = MagicMock(return_value=[])
    assert await run_bitget_discovery_cycle(controller, TOP100_V3 + NORMALS) == scan_pool
    errors = [c.args[0] for c in controller.logger.return_value.error.call_args_list]
    assert "❌ No coins discovered!" not in errors
