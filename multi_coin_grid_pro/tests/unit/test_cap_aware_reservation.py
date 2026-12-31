import sqlite3
from decimal import Decimal as D
from types import MethodType, SimpleNamespace
from unittest.mock import Mock

import pytest

from hummingbot.client.config.client_config_map import ClientConfigMap, MarketDataCollectionConfigMap
from hummingbot.client.config.config_helpers import ClientConfigAdapter
from hummingbot.connector.markets_recorder import MarketsRecorder
from hummingbot.connector.trading_rule import TradingRule
from hummingbot.core.data_type.common import TradeType
from hummingbot.model.sql_connection_manager import SQLConnectionManager, SQLConnectionType
from hummingbot.strategy_v2.executors.grid_executor.data_types import GridExecutorConfig
from hummingbot.strategy_v2.executors.grid_executor.grid_executor import GridExecutor
from hummingbot.strategy_v2.executors.position_executor.data_types import TripleBarrierConfig
from hummingbot.strategy_v2.models.base import RunnableStatus
from hummingbot.strategy_v2.models.executors import TrackedOrder
from multi_coin_grid_pro.core.risk_buckets import MarketMetrics
from multi_coin_grid_pro.logic.cap_aware_reservation import (
    CapAwareGridPlan,
    calculate_grid_plan,
    financial_reservation_for_levels,
    minimum_quantized_level_quote,
)
from multi_coin_grid_pro.observability.event_logger import compute_config_hash
from multi_coin_grid_pro.spot_bitget.config_manager import SpotGridBitgetConfigManager
from multi_coin_grid_pro.spot_bitget.config_schema import SpotGridBitgetConfig
from multi_coin_grid_pro.spot_bitget.controller import SpotGridBitgetController
from multi_coin_grid_pro.tests.unit.test_capital_adaptive_risk import bitget_config, ready


@pytest.mark.parametrize("cap,expected_levels,expected_reservation", [
    (1, 1, D("18.21")),
    (2, 2, D("36.42")),
    (3, 3, D("54.63")),
    (4, 4, D("72.84")),
    (7, 7, D("127.47")),
    (100, 7, D("127.47")),
    (None, 7, D("127.47")),
])
def test_grid_plan_reservation_follows_effective_cap(cap, expected_levels, expected_reservation):
    plan = calculate_grid_plan(
        total_amount_quote=D("127.5"),
        min_order_amount_quote=D("10"),
        min_notional_size=D("1"),
        min_base_amount_increment=D("0.0001"),
        min_price_increment=D("0.01"),
        start_price=D("96"),
        end_price=D("104"),
        min_spread_between_orders=D("0.005"),
        price=D("100"),
        planned_levels=7,
        buy_cap=cap,
    )
    assert isinstance(plan, CapAwareGridPlan)
    assert plan.theoretical_grid_budget == D("127.5")
    assert plan.level_count == 7
    assert plan.executable_buy_levels == expected_levels
    assert plan.financial_reservation == expected_reservation
    cfg = GridExecutorConfig(
        id="plan",
        timestamp=1,
        connector_name="bitget",
        trading_pair="DOT-USDT",
        start_price=D("96"),
        end_price=D("104"),
        limit_price=D("91.2"),
        side=TradeType.BUY,
        total_amount_quote=D("127.5"),
        min_order_amount_quote=D("10"),
        min_spread_between_orders=D("0.005"),
        max_open_orders=7,
        max_executed_open_orders=cap,
        triple_barrier_config=TripleBarrierConfig(
            take_profit=D("0.01"),
            stop_loss=D("0.05"),
        ),
        custom_info={"planned_grid_levels": 7},
    )
    rule = TradingRule(
        trading_pair="DOT-USDT",
        min_order_size=D("0.0001"),
        min_notional_size=D("1"),
        min_price_increment=D("0.01"),
        min_base_amount_increment=D("0.0001"),
    )
    levels, quote, grid_range = GridExecutor.level_sizing(cfg, rule, D("100"))
    assert levels == plan.level_count
    assert quote == plan.quote_amount_per_level
    assert grid_range == plan.grid_range


def test_dynamic_minimum_grid_budget_uses_exchange_quantization():
    min_quote = minimum_quantized_level_quote(
        price=D("100"),
        min_order_amount_quote=D("10"),
        min_notional_size=D("1"),
        min_base_amount_increment=D("0.0001"),
    )
    assert min_quote == D("10.50")
    assert min_quote * D("3") == D("31.50")


@pytest.mark.parametrize("start,end,spread,minimum_levels", [
    (D("99"), D("101"), D("0.005"), True),
    (D("98"), D("102"), D("0.01"), True),
    (D("99.5"), D("100.5"), D("0.03"), False),
])
def test_minimum_grid_plan_respects_range_and_spacing(
    start, end, spread, minimum_levels
):
    plan = calculate_grid_plan(
        total_amount_quote=D("100"),
        min_order_amount_quote=D("10"),
        min_notional_size=D("1"),
        min_base_amount_increment=D("0.0001"),
        min_price_increment=D("0.01"),
        start_price=start,
        end_price=end,
        min_spread_between_orders=spread,
        price=D("100"),
        planned_levels=7,
        buy_cap=2,
    )
    assert (plan.level_count >= 3) is minimum_levels
    assert plan.minimum_grid_budget == D("31.5")


@pytest.mark.parametrize("budget,expected_levels", [
    (D("30"), 2),
    (D("31.5"), 3),
])
def test_level_plan_observes_quantized_minimum_grid_budget(budget, expected_levels):
    plan = calculate_grid_plan(
        total_amount_quote=budget,
        min_order_amount_quote=D("10"),
        min_notional_size=D("1"),
        min_base_amount_increment=D("0.0001"),
        min_price_increment=D("0.01"),
        start_price=D("96"),
        end_price=D("104"),
        min_spread_between_orders=D("0.005"),
        price=D("100"),
        planned_levels=7,
        buy_cap=2,
    )
    assert plan.level_count == expected_levels
    assert plan.minimum_grid_budget == D("31.5")


def test_strk_style_plan_reserves_two_quantized_levels():
    plan = calculate_grid_plan(
        total_amount_quote=D("42.55501242"),
        min_order_amount_quote=D("10"),
        min_notional_size=D("1"),
        min_base_amount_increment=D("0.01"),
        min_price_increment=D("0.00001"),
        start_price=D("0.06"),
        end_price=D("0.07"),
        min_spread_between_orders=D("0.005"),
        price=D("0.06375"),
        planned_levels=4,
        buy_cap=2,
    )
    assert plan.level_count == 4
    assert plan.executable_buy_levels == 2
    assert plan.financial_reservation == plan.quote_amount_per_level * 2
    assert plan.financial_reservation < plan.theoretical_grid_budget


def test_variable_level_amounts_reserve_largest_cap_commits():
    assert financial_reservation_for_levels(
        (D("10"), D("30"), D("20"), D("15")),
        2,
    ) == D("50")
    assert financial_reservation_for_levels(
        (D("10"), D("30"), D("20"), D("15")),
        100,
    ) == D("75")


def test_bitget_flag_defaults_true_only_from_live_yaml():
    cfg = SpotGridBitgetConfig(**SpotGridBitgetConfigManager().load_config())
    assert cfg.cap_aware_reservation_enabled is True
    assert SpotGridBitgetConfig().cap_aware_reservation_enabled is False
    assert compute_config_hash(cfg) != compute_config_hash(
        cfg.model_copy(update={"cap_aware_reservation_enabled": False})
    )


def test_registration_uses_financial_reservation_when_enabled():
    ctrl = ready(bitget_config, "USDT", D("425"))
    action = SimpleNamespace(executor_config=SimpleNamespace(
        id="exec",
        trading_pair="DOT-USDT",
        total_amount_quote=D("127.5"),
        max_executed_open_orders=2,
        custom_info={
            "controller_entry_price": "100",
            "cap_aware_reservation_enabled": True,
            "financial_reservation": str(D("42.552")),
            "minimum_grid_budget": str(D("31.5")),
            "effective_buy_cap": 2,
        },
    ))
    ctrl.config.cap_aware_reservation_enabled = True
    ctrl.entry_price_store = None
    ctrl.pair_volumes["DOT-USDT"] = 50_000_000
    ctrl.pair_spreads["DOT-USDT"] = 0.001
    ctrl.budget_allocator.reserve = Mock(return_value=True)

    assert ctrl._register_grid_reservations("DOT-USDT", action, 1000.0) is True
    assert ctrl.budget_allocator.reserve.call_args.kwargs["amount"] == D("42.552")
    assert ctrl.current_exposure_per_coin["DOT-USDT"] == D("42.552")
    custom = action.executor_config.custom_info
    assert custom["entry_risk_bucket"] == "L2"
    assert "manual override" in custom["entry_bucket_classification_reason"]
    assert custom["entry_bucket_volume_24h_quote"] == 50_000_000.0
    assert custom["entry_bucket_spread_pct"] == 0.1
    assert custom["entry_bucket_limit_pct"] == 40.0
    assert custom["entry_bucket_limit_quote"] == 170.0
    assert custom["entry_bucket_exposure_before"] == 0.0
    assert custom["entry_bucket_exposure_after"] == 42.552
    assert custom["entry_bucket_available_before"] == 170.0
    assert custom["entry_bucket_available_after"] == pytest.approx(127.448)
    assert custom["entry_theoretical_grid_budget"] == "127.5"
    assert custom["entry_financial_reservation"] == "42.552"
    assert custom["entry_effective_buy_cap"] == 2
    assert custom["entry_portfolio_reference"] == 425.0
    assert custom["entry_bucket_timestamp"] == 1000.0
    assert "exec" in ctrl._pending_create_rollback_states
    ctrl.commit_create_action(action)
    assert "exec" not in ctrl._pending_create_rollback_states


def test_registration_preserves_full_budget_when_feature_disabled():
    ctrl = ready(bitget_config, "USDT", D("425"))
    action = SimpleNamespace(executor_config=SimpleNamespace(
        id="exec",
        trading_pair="DOT-USDT",
        total_amount_quote=D("127.5"),
        custom_info={
            "controller_entry_price": "100",
            "financial_reservation": str(D("42.552")),
        },
    ))
    ctrl.config.cap_aware_reservation_enabled = False
    ctrl.entry_price_store = None
    ctrl.budget_allocator.reserve = Mock(return_value=True)

    assert ctrl._register_grid_reservations("DOT-USDT", action, 1000.0) is True
    assert ctrl.budget_allocator.reserve.call_args.kwargs["amount"] == D("127.5")


def test_entry_bucket_snapshot_round_trips_through_executor_sqlite(tmp_path):
    from multi_coin_grid_pro.tests.unit.test_min_viable_grid_live import _executor

    ctrl = ready(bitget_config, "USDT", D("425"))
    action = SimpleNamespace(executor_config=SimpleNamespace(
        id="persistent-entry",
        trading_pair="DOT-USDT",
        total_amount_quote=D("127.5"),
        max_executed_open_orders=2,
        custom_info={
            "controller_entry_price": "100",
            "cap_aware_reservation_enabled": True,
            "financial_reservation": str(D("42.552")),
            "minimum_grid_budget": str(D("31.5")),
            "effective_buy_cap": 2,
        },
    ))
    ctrl.config.cap_aware_reservation_enabled = True
    ctrl.entry_price_store = None
    ctrl.pair_volumes["DOT-USDT"] = 50_000_000
    ctrl.pair_spreads["DOT-USDT"] = 0.001
    ctrl.budget_allocator.reserve = Mock(return_value=True)

    assert ctrl._register_grid_reservations(
        "DOT-USDT", action, 1000.0
    ) is True
    original = {
        key: value
        for key, value in action.executor_config.custom_info.items()
        if key.startswith("entry_")
    }
    executor, _levels = _executor(
        "127.5",
        open_order_cap=2,
        custom_info=dict(action.executor_config.custom_info),
    )
    executor.config.id = "persistent-entry"
    executor.config.trading_pair = "DOT-USDT"

    executor.config.custom_info["entry_risk_bucket"] = "BLOCKED"
    assert {
        key: value
        for key, value in executor.get_custom_info().items()
        if key.startswith("entry_")
    } == original

    config_adapter = ClientConfigAdapter(ClientConfigMap())
    db_path = tmp_path / "bucket-entry.sqlite"
    manager = SQLConnectionManager(
        config_adapter,
        SQLConnectionType.TRADE_FILLS,
        db_path=str(db_path),
    )
    recorder = MarketsRecorder(
        sql=manager,
        markets=[],
        config_file_path="test_config",
        strategy_name="test_strategy",
        market_data_collection=MarketDataCollectionConfigMap(
            market_data_collection_enabled=False,
            market_data_collection_interval=60,
            market_data_collection_depth=20,
        ),
    )
    recorder.store_or_update_executor(executor)
    executor._status = RunnableStatus.TERMINATED
    recorder.store_or_update_executor(executor)
    legacy_executor, _legacy_levels = _executor("100")
    legacy_executor.config.id = "legacy-entry"
    legacy_executor._status = RunnableStatus.TERMINATED
    recorder.store_or_update_executor(legacy_executor)

    manager.engine.dispose()
    reloaded_manager = SQLConnectionManager(
        config_adapter,
        SQLConnectionType.TRADE_FILLS,
        db_path=str(db_path),
    )
    reloaded_recorder = MarketsRecorder(
        sql=reloaded_manager,
        markets=[],
        config_file_path="test_config",
        strategy_name="test_strategy",
        market_data_collection=MarketDataCollectionConfigMap(
            market_data_collection_enabled=False,
            market_data_collection_interval=60,
            market_data_collection_depth=20,
        ),
    )
    persisted = reloaded_recorder.get_all_executors()

    assert len(persisted) == 2
    persisted_entry = next(
        item for item in persisted if item.id == "persistent-entry"
    )
    legacy_entry = next(item for item in persisted if item.id == "legacy-entry")
    assert persisted_entry.custom_info["entry_risk_bucket"] == "L2"
    assert persisted_entry.config.custom_info["entry_risk_bucket"] == "L2"
    assert {
        key: value
        for key, value in persisted_entry.custom_info.items()
        if key.startswith("entry_")
    } == original
    assert legacy_entry.custom_info.get("entry_risk_bucket") is None
    with sqlite3.connect(db_path) as sqlite_db:
        legacy_bucket = sqlite_db.execute(
            "SELECT json_extract(custom_info, '$.entry_risk_bucket') "
            "FROM Executors WHERE id = 'legacy-entry'"
        ).fetchone()[0]
    assert legacy_bucket is None


def test_failed_persisted_creation_rolls_back_all_controller_reservations():
    ctrl = ready(bitget_config, "USDT", D("425"))
    action = SimpleNamespace(executor_config=SimpleNamespace(
        id="persistence-failed",
        trading_pair="DOT-USDT",
        total_amount_quote=D("127.5"),
        max_executed_open_orders=2,
        custom_info={
            "controller_entry_price": "100",
            "cap_aware_reservation_enabled": True,
            "financial_reservation": str(D("42.552")),
            "minimum_grid_budget": str(D("31.5")),
            "effective_buy_cap": 2,
        },
    ))
    ctrl.config.cap_aware_reservation_enabled = True
    entry_price_store = Mock()
    entry_price_store.get_record.return_value = {
        "price": D("89"),
        "timestamp": 700.0,
        "executor_id": "prior-executor",
        "updated_at": 700.0,
    }
    ctrl.entry_price_store = entry_price_store
    ctrl.pair_volumes["DOT-USDT"] = 50_000_000
    ctrl.pair_spreads["DOT-USDT"] = 0.001
    ctrl.budget_allocator.reserve = Mock(return_value=True)
    ctrl.budget_allocator.release = Mock(return_value=D("42.552"))
    ctrl.risk_manager.release_allocation = Mock()
    ctrl.coin_performance["DOT-USDT"] = 0.75
    ctrl.last_grid_creation_time = 900.0
    ctrl.last_grid_price["DOT-USDT"] = D("99")
    ctrl.last_switch_time = 850.0
    ctrl.active_coin = "OLD-USDT"
    ctrl.active_executor_id = "old-executor"
    ctrl._active_executor_notional = D("12")
    ctrl._next_allocation_quote = D("20")
    ctrl.professional_risk_manager.position_high_water_marks["DOT-USDT"] = 111.0
    ctrl.entry_prices["DOT-USDT"] = D("89")

    assert ctrl._register_grid_reservations(
        "DOT-USDT", action, 1000.0, primary=True
    ) is True

    assert ctrl.rollback_failed_create_action(action) is True
    assert ctrl.current_exposure_per_coin == {}
    assert ctrl.active_coins == {}
    assert ctrl.entry_prices == {"DOT-USDT": D("89")}
    assert ctrl.total_exposure == D("0")
    ctrl.budget_allocator.release.assert_called_once_with(
        "persistence-failed"
    )
    ctrl.risk_manager.release_allocation.assert_called_once_with("DOT-USDT")
    assert ctrl.active_executor_id == "old-executor"
    assert ctrl.active_coin == "OLD-USDT"
    assert ctrl._active_executor_notional == D("12")
    assert ctrl._next_allocation_quote == D("20")
    assert ctrl.coin_performance["DOT-USDT"] == 0.75
    assert ctrl.last_grid_creation_time == 900.0
    assert ctrl.last_grid_price["DOT-USDT"] == D("99")
    assert ctrl.last_switch_time == 850.0
    assert (
        ctrl.professional_risk_manager.position_high_water_marks["DOT-USDT"]
        == 111.0
    )
    entry_price_store.save.assert_called_with(
        "DOT-USDT",
        D("89"),
        executor_id="prior-executor",
        timestamp=700.0,
    )


def test_final_risk_checks_use_reservation_without_shrinking_grid_budget():
    ctrl = ready(bitget_config, "USDT", D("425"))
    ctrl.entry_price_store = None
    ctrl.config.cap_aware_reservation_enabled = True
    ctrl._professional_risk_allows = Mock(return_value=True)
    ctrl.session_edge_detector.should_avoid_session = Mock(return_value=False)
    ctrl.entry_gateway.can_enter = Mock(
        return_value=SimpleNamespace(allowed=True, reason="ok")
    )
    ctrl.pair_volumes["DOT-USDT"] = 50_000_000
    ctrl.pair_spreads["DOT-USDT"] = 0.001
    action = SimpleNamespace(executor_config=SimpleNamespace(
        id="exec",
        trading_pair="DOT-USDT",
        total_amount_quote=D("127.5"),
        max_executed_open_orders=2,
        custom_info={
            "controller_entry_price": "100",
            "cap_aware_reservation_enabled": True,
            "financial_reservation": str(D("36.42")),
            "minimum_grid_budget": str(D("31.5")),
        },
    ))
    ctrl.bucket_tracker.can_add = Mock(return_value=(True, "ok"))
    ctrl.budget_allocator.check_budget = Mock(
        return_value=SimpleNamespace(is_allowed=True, reason="ok")
    )

    approved = ctrl._finalize_entry_notional(
        "DOT-USDT",
        D("127.5"),
        D("425"),
        grid_action=action,
    )

    assert approved == D("127.5")
    assert ctrl.entry_gateway.can_enter.call_args.kwargs["requested_notional"] == D("36.42")
    assert ctrl.bucket_tracker.can_add.call_args.args[1] == pytest.approx(36.42)
    assert ctrl.budget_allocator.check_budget.call_args.kwargs["required_quote"] == D("36.42")


def test_final_risk_rejects_when_cap_commitment_exceeds_bucket_headroom():
    ctrl = ready(bitget_config, "USDT", D("425"))
    ctrl.entry_price_store = None
    ctrl.config.cap_aware_reservation_enabled = True
    ctrl._professional_risk_allows = Mock(return_value=True)
    ctrl.session_edge_detector.should_avoid_session = Mock(return_value=False)
    ctrl.pair_volumes["NEW-USDT"] = 1_000_000
    ctrl.pair_spreads["NEW-USDT"] = 0.001
    ctrl.bucket_tracker.set_pending(
        "OTHER-USDT",
        30.0,
        metrics=MarketMetrics(1_000_000, 0.1),
    )
    action = SimpleNamespace(executor_config=SimpleNamespace(
        id="exec",
        trading_pair="NEW-USDT",
        total_amount_quote=D("127.5"),
        max_executed_open_orders=2,
        custom_info={
            "controller_entry_price": "100",
            "cap_aware_reservation_enabled": True,
            "financial_reservation": str(D("36.42")),
            "minimum_grid_budget": str(D("31.5")),
        },
    ))

    assert ctrl._finalize_entry_notional(
        "NEW-USDT",
        D("127.5"),
        D("425"),
        grid_action=action,
    ) is None


def test_restart_restore_uses_persisted_financial_reservation():
    ctrl = ready(bitget_config, "USDT", D("425"))
    ctrl.config.cap_aware_reservation_enabled = True
    executor = SimpleNamespace(
        id="exec",
        is_active=True,
        config=SimpleNamespace(
            trading_pair="DOT-USDT",
            total_amount_quote=D("127.5"),
            max_open_orders=7,
            timestamp=1000.0,
            custom_info={
                "cap_aware_reservation_enabled": True,
                "financial_reservation": str(D("36.42")),
                "minimum_grid_budget": str(D("31.5")),
            },
        ),
    )
    ctrl.executors_info = [executor]
    ctrl.pair_volumes["DOT-USDT"] = 50_000_000
    ctrl.pair_spreads["DOT-USDT"] = 0.001

    ctrl._restore_bucket_tracker_state()

    assert ctrl.current_exposure_per_coin["DOT-USDT"] == D("36.42")
    assert ctrl.budget_allocator.total_reserved == D("36.42")
    assert ctrl.risk_manager.total_open_notional == D("36.42")


def test_bitget_grid_action_embeds_exact_cap_aware_plan():
    ctrl = ready(bitget_config, "USDT", D("425"))
    ctrl.config.cap_aware_reservation_enabled = True
    ctrl.config.id = "spot_grid_bitget"
    ctrl.monitored_coins = ["DOT-USDT"]
    ctrl._dynamic_num_grids = 7
    ctrl._calculate_volatility_based_grid_count = Mock(return_value=7)
    ctrl._entry_pool_allows = Mock(return_value=True)
    ctrl._check_position_limits = Mock(return_value=True)
    ctrl._approve_grid_book = Mock(return_value=True)
    ctrl._calculate_atr = Mock(return_value=D("1.0"))
    ctrl._get_regime_timeouts = Mock(return_value=(1800, 3600))
    ctrl.market_data_provider.get_candles_df = Mock(
        return_value=SimpleNamespace(empty=True)
    )
    ctrl.market_data_provider.time = Mock(return_value=1000.0)
    ctrl.trend_calculator.get_trend = Mock(return_value=SimpleNamespace(
        current_price=D("100"),
        volatility=0.02,
        candles=[],
        consensus_trend_pct=0.0,
        trend_pct=0.0,
        trend_score=0.0,
    ))
    ctrl.connector.trading_rules = {
        "DOT-USDT": TradingRule(
            trading_pair="DOT-USDT",
            min_order_size=D("0.0001"),
            min_notional_size=D("1"),
            min_price_increment=D("0.01"),
            min_base_amount_increment=D("0.0001"),
        )
    }
    ctrl._executor_open_order_cap = MethodType(
        SpotGridBitgetController._executor_open_order_cap,
        ctrl,
    )
    ctrl.config.connector_name = "bitget"
    ctrl.config.quote_asset = "USDT"
    ctrl.config.max_executed_buy_orders_per_executor = 2
    ctrl.config.buy_cap_activation_timestamp_utc = "1970-01-01T00:00:00+00:00"

    action = ctrl._create_grid_action("DOT-USDT", D("127.5"))

    assert action is not None
    info = action.executor_config.custom_info
    assert info["cap_aware_reservation_enabled"] is True
    assert info["adaptive_buy_enabled"] is True
    assert info["adaptive_buy_start_number"] == 2
    assert info["adaptive_buy_recheck_interval_seconds"] == 30
    assert info["adaptive_buy_max_defer_seconds"] == 300
    assert info["adaptive_buy_open_recheck_seconds"] == 30
    assert D(info["theoretical_grid_budget"]) == D("127.5")
    assert D(info["financial_reservation"]) == D("36.42")
    assert info["executable_buy_levels"] == 2
    assert len(info["buy_level_commitments"]) == 7


def test_determine_route_registers_the_exact_cap_plan_that_was_approved():
    ctrl = ready(bitget_config, "USDT", D("425"))
    ctrl.config.cap_aware_reservation_enabled = True
    ctrl.config.paper_trading = True
    ctrl.config.use_multi_timeframe = False
    ctrl.monitored_coins = ["DOT-USDT"]
    ctrl.executors_info = []
    ctrl.active_coins = {}
    ctrl.active_coin = None
    ctrl.active_executor_id = None
    ctrl._last_detected_regime = "CHOP"
    ctrl._sync_risk_state = Mock()
    ctrl._reconcile_stale_exposure = Mock()
    ctrl._run_adaptive_buy_shadow = Mock()
    ctrl._check_professional_exit_signals = Mock(return_value=[])
    ctrl._startup_exposure_gate = Mock(return_value=True)
    ctrl._ensure_risk_reference = Mock(return_value=True)
    ctrl._get_current_max_slots = Mock(return_value=1)
    ctrl._purge_expired_blacklist = Mock()
    ctrl._prefetch_orderbooks_shadow = Mock()
    ctrl._entry_candidate_allowed = Mock(return_value=True)
    ctrl._check_multi_timeframe_buy = Mock(return_value=True)
    ctrl._should_create_new_grid = Mock(return_value=True)
    ctrl._get_quote_balances_for_allocation = Mock(return_value=(
        D("425"), D("425"), D("0"),
    ))
    ctrl._calculate_entry_notional = Mock(return_value=D("127.5"))
    ctrl._release_capital_skipped_monitoring = Mock()
    ctrl._register_grid_reservations = Mock(return_value=True)
    ctrl._log_selection_trace = Mock()
    ctrl._log_momentum_candidates_detect_only = Mock()
    ctrl._entry_pool_allows = Mock(return_value=True)
    ctrl.trend_calculator.get_top_n_coins = Mock(return_value=["DOT-USDT"])
    ctrl.trend_calculator.validate_trend = Mock(return_value=None)
    ctrl.trend_calculator.get_trend = Mock(return_value=SimpleNamespace(
        trend_1440m=2.0,
        trend_240m=1.5,
        trend_60m=1.0,
        price_history=[100.0],
        has_sufficient_data=True,
        current_price=D("100"),
    ))
    ctrl.trend_calculator.trends = {
        "DOT-USDT": ctrl.trend_calculator.get_trend.return_value,
    }
    ctrl.trend_calculator._debug_info = {
        "sufficient": 1,
        "total": 1,
        "all_count": 1,
        "min_trend": 0,
        "top_10": [("DOT-USDT", 2.0)],
        "best": ("DOT-USDT", 2.0),
    }
    ctrl.dynamic_slot_manager.calculate_optimal_allocation = Mock(
        return_value=SimpleNamespace(
            is_feasible=True,
            reason="ok",
            available_capital=D("425"),
            num_coins=1,
            num_grids=7,
            amount_per_grid_level=D("18.21"),
            capital_per_coin=D("127.5"),
        )
    )
    approved = SimpleNamespace(
        executor_config=SimpleNamespace(
            id="approved",
            trading_pair="DOT-USDT",
            total_amount_quote=D("127.5"),
            max_executed_open_orders=2,
            custom_info={
                "controller_entry_price": "100",
                "cap_aware_reservation_enabled": True,
                "financial_reservation": "36.42",
                "minimum_grid_budget": "31.50",
            },
        )
    )
    changed = SimpleNamespace(
        executor_config=SimpleNamespace(
            id="changed",
            trading_pair="DOT-USDT",
            total_amount_quote=D("127.5"),
            max_executed_open_orders=2,
            custom_info={
                "controller_entry_price": "100.01",
                "cap_aware_reservation_enabled": True,
                "financial_reservation": "36.44",
                "minimum_grid_budget": "31.50",
            },
        )
    )
    ctrl._create_grid_action = Mock(side_effect=[approved, changed])
    ctrl._finalize_entry_notional = Mock(return_value=D("127.5"))

    actions = ctrl.determine_executor_actions()

    assert list(actions) == [approved]
    assert ctrl._create_grid_action.call_count == 1
    assert ctrl._finalize_entry_notional.call_args.kwargs["grid_action"] is approved
    assert ctrl._register_grid_reservations.call_args.args[1] is approved


def test_late_fill_after_cancel_remains_owned_and_consumes_buy_cap():
    from multi_coin_grid_pro.tests.unit.test_min_viable_grid_live import _executor

    executor, _levels = _executor("127.5", open_order_cap=2)
    order_id = "late-filled"
    level = executor.grid_levels[0]
    level.active_open_order = TrackedOrder(order_id=order_id)
    executor.update_grid_levels()
    executor._record_regime_fill = Mock()
    executor.get_in_flight_order = Mock(return_value=None)
    executor._executed_open_order_ids = {"already-filled"}

    executor.process_order_canceled_event(
        None,
        executor.connectors["bitget"],
        SimpleNamespace(order_id=order_id),
    )
    late_fill = SimpleNamespace(
        timestamp=1234567891,
        order_id=order_id,
        trading_pair="SOL-USDT",
        trade_type=TradeType.BUY,
        price=D("100"),
        amount=D("0.1"),
        trade_fee=SimpleNamespace(
            percent=D("0"),
            percent_token=None,
            flat_fees=[],
        ),
        exchange_trade_id="late-trade-1",
    )
    executor.process_order_filled_event(
        None, executor.connectors["bitget"], late_fill
    )
    executor.process_order_filled_event(
        None, executor.connectors["bitget"], late_fill
    )

    assert executor._order_belongs_to_this_executor(order_id)
    assert order_id in executor._executed_open_order_ids
    assert executor._cancelled_open_fill_base == D("0.1")
    assert executor._cancelled_open_fill_cost_quote == D("10")
    assert len(executor._filled_orders) == 1
    assert D(executor._filled_orders[0]["executed_amount_base"]) == D("0.1")
    assert D(executor._filled_orders[0]["executed_amount_quote"]) == D("10")
    assert executor.get_open_orders_to_create() == []


def test_canceled_unfilled_buy_keeps_cap_commitment_until_late_fill():
    from multi_coin_grid_pro.tests.unit.test_min_viable_grid_live import _executor

    executor, _levels = _executor("127.5", open_order_cap=2)
    executor._executed_open_order_ids = {"BUY-A"}
    canceled_level = executor.grid_levels[0]
    canceled_level.active_open_order = TrackedOrder(order_id="BUY-B")
    executor.update_grid_levels()
    executor.get_in_flight_order = Mock(return_value=None)
    executor._record_regime_fill = Mock()

    executor.process_order_canceled_event(
        None,
        executor.connectors["bitget"],
        SimpleNamespace(order_id="BUY-B"),
    )

    assert executor.get_open_orders_to_create() == []
    assert executor._buy_cap_counts() == (1, 0, 1)

    replacement_level = executor.grid_levels[1]
    replacement_level.active_open_order = TrackedOrder(order_id="BUY-C")
    executor.update_grid_levels()
    executor.process_order_filled_event(
        None,
        executor.connectors["bitget"],
        SimpleNamespace(
            timestamp=1234567892,
            order_id="BUY-B",
            trading_pair="SOL-USDT",
            trade_type=TradeType.BUY,
            price=D("100"),
            amount=D("0.1"),
            trade_fee=SimpleNamespace(
                percent=D("0"),
                percent_token=None,
                flat_fees=[],
            ),
            exchange_trade_id="B1",
        ),
    )

    assert executor._buy_cap_counts()[0] == 2
    assert executor._get_buy_cap_order_ids_to_cancel() == ["BUY-C"]


def test_fully_committed_but_not_executed_cap_does_not_cancel_active_buys():
    from multi_coin_grid_pro.tests.unit.test_min_viable_grid_live import _executor

    executor, _levels = _executor("127.5", open_order_cap=2)
    executor.grid_levels[0].active_open_order = TrackedOrder(order_id="BUY-A")
    executor.grid_levels[1].active_open_order = TrackedOrder(order_id="BUY-B")
    executor.update_grid_levels()

    assert executor._buy_cap_counts() == (0, 2, 2)
    assert executor._get_buy_cap_order_ids_to_cancel() == []
    assert executor.get_open_orders_to_create() == []


def test_cap_overflow_cancels_newest_active_order_not_last_grid_level():
    from multi_coin_grid_pro.tests.unit.test_min_viable_grid_live import _executor

    executor, _levels = _executor("127.5", open_order_cap=2)
    newest = TrackedOrder(order_id="BUY-NEW")
    newest.order = SimpleNamespace(
        creation_timestamp=300.0,
        executed_amount_base=D("0"),
        is_filled=False,
    )
    oldest = TrackedOrder(order_id="BUY-OLD")
    oldest.order = SimpleNamespace(
        creation_timestamp=100.0,
        executed_amount_base=D("0"),
        is_filled=False,
    )
    middle = TrackedOrder(order_id="BUY-MIDDLE")
    middle.order = SimpleNamespace(
        creation_timestamp=200.0,
        executed_amount_base=D("0"),
        is_filled=False,
    )
    executor.grid_levels[0].active_open_order = newest
    executor.grid_levels[1].active_open_order = oldest
    executor.grid_levels[2].active_open_order = middle

    assert executor._buy_cap_counts() == (0, 3, 3)
    assert executor._get_buy_cap_order_ids_to_cancel() == ["BUY-NEW"]


def test_cap_overflow_prefers_submission_sequence_over_exchange_timestamp():
    from multi_coin_grid_pro.tests.unit.test_min_viable_grid_live import _executor

    executor, _levels = _executor("127.5", open_order_cap=2)
    oldest_submission = TrackedOrder(order_id="BUY-OLD")
    oldest_submission.order = SimpleNamespace(
        creation_timestamp=400.0,
        executed_amount_base=D("0"),
        is_filled=False,
    )
    newest_submission = TrackedOrder(order_id="BUY-NEW")
    newest_submission.order = SimpleNamespace(
        creation_timestamp=100.0,
        executed_amount_base=D("0"),
        is_filled=False,
    )
    middle = TrackedOrder(order_id="BUY-MIDDLE")
    middle.order = SimpleNamespace(
        creation_timestamp=200.0,
        executed_amount_base=D("0"),
        is_filled=False,
    )
    executor.grid_levels[0].active_open_order = oldest_submission
    executor.grid_levels[1].active_open_order = newest_submission
    executor.grid_levels[2].active_open_order = middle
    executor._open_order_submission_sequence = {
        "BUY-OLD": 1,
        "BUY-MIDDLE": 2,
        "BUY-NEW": 3,
    }

    assert executor._get_buy_cap_order_ids_to_cancel() == ["BUY-NEW"]


def test_retired_snapshot_fill_is_deduplicated_against_same_trade_event():
    from multi_coin_grid_pro.tests.unit.test_min_viable_grid_live import _executor

    executor, _levels = _executor("127.5", open_order_cap=2)
    order_id = "BUY-B"
    level = executor.grid_levels[0]
    tracked = level.active_open_order = TrackedOrder(order_id=order_id)
    order = SimpleNamespace(
        executed_amount_base=D("166.73"),
        executed_amount_quote=D("166.73"),
        average_executed_price=D("1"),
        cum_fees_base=D("0"),
        cumulative_fee_paid_quote=D("0"),
        is_filled=False,
        base_asset="SOL",
        quote_asset="USDT",
    )
    payload = {
        "client_order_id": order_id,
        "trading_pair": "SOL-USDT",
        "trade_type": TradeType.BUY.name,
        "executed_amount_base": "166.73",
        "executed_amount_quote": "166.73",
        "cumulative_fee_paid_quote": "0",
        "order_fills": {
            "B1": {
                "trade_id": "B1",
                "fill_timestamp": 1234567891000,
                "fill_price": "1",
                "fill_base_amount": "166.73",
                "fill_quote_amount": "166.73",
                "fee": {
                    "fee_type": "DeductedFromReturns",
                    "percent": "0",
                    "percent_token": None,
                    "flat_fees": [],
                },
            }
        },
    }
    order.to_json = Mock(return_value=payload)
    tracked.order = order
    executor.update_grid_levels()
    executor.get_in_flight_order = Mock(return_value=order)
    executor._record_regime_fill = Mock()

    executor.process_order_canceled_event(
        None,
        executor.connectors["bitget"],
        SimpleNamespace(order_id=order_id),
    )
    event = SimpleNamespace(
        timestamp=1234567891,
        order_id=order_id,
        trading_pair="SOL-USDT",
        trade_type=TradeType.BUY,
        price=D("1"),
        amount=D("166.73"),
        trade_fee=SimpleNamespace(
            percent=D("0"),
            percent_token=None,
            flat_fees=[],
        ),
        exchange_trade_id="B1",
    )
    executor.process_order_filled_event(
        None, executor.connectors["bitget"], event
    )

    assert executor._cancelled_open_fill_base == D("166.73")
    assert executor._filled_orders[0]["executed_amount_base"] == "166.73"
    assert D(executor._filled_orders[0]["executed_amount_quote"]) == D("166.73")


@pytest.mark.parametrize("trade_id", ["B1", ""])
def test_repeated_late_trade_is_idempotent_with_and_without_exchange_id(trade_id):
    from multi_coin_grid_pro.tests.unit.test_min_viable_grid_live import _executor

    executor, _levels = _executor("127.5", open_order_cap=2)
    executor._retired_open_orders["BUY-B"] = TrackedOrder(order_id="BUY-B")
    executor._canceled_orders.append("BUY-B")
    executor._record_regime_fill = Mock()
    executor.get_in_flight_order = Mock(return_value=None)
    event = SimpleNamespace(
        timestamp=1234567891,
        order_id="BUY-B",
        trading_pair="SOL-USDT",
        trade_type=TradeType.BUY,
        price=D("1"),
        amount=D("1.25"),
        trade_fee=SimpleNamespace(
            percent=D("0"),
            percent_token=None,
            flat_fees=[],
        ),
        exchange_trade_id=trade_id,
    )

    executor.process_order_filled_event(
        None, executor.connectors["bitget"], event
    )
    executor.process_order_filled_event(
        None, executor.connectors["bitget"], event
    )

    assert executor._cancelled_open_fill_base == D("1.25")
    assert len(executor._filled_orders) == 1
    assert len(executor._filled_orders[0]["order_fills"]) == 1
    assert D(executor._filled_orders[0]["executed_amount_base"]) == D("1.25")


def test_multiple_distinct_late_trades_accumulate_and_completion_is_idempotent():
    from hummingbot.core.event.events import BuyOrderCompletedEvent
    from multi_coin_grid_pro.tests.unit.test_min_viable_grid_live import _executor

    executor, _levels = _executor("127.5", open_order_cap=2)
    executor._retired_open_orders["BUY-B"] = TrackedOrder(order_id="BUY-B")
    executor._canceled_orders.append("BUY-B")
    executor._record_regime_fill = Mock()
    executor.get_in_flight_order = Mock(return_value=None)

    for trade_id, amount in (("B1", D("1")), ("B2", D("0.25"))):
        executor.process_order_filled_event(
            None,
            executor.connectors["bitget"],
            SimpleNamespace(
                timestamp=1234567891,
                order_id="BUY-B",
                trading_pair="SOL-USDT",
                trade_type=TradeType.BUY,
                price=D("2"),
                amount=amount,
                trade_fee=SimpleNamespace(
                    percent=D("0"),
                    percent_token=None,
                    flat_fees=[],
                ),
                exchange_trade_id=trade_id,
            ),
        )
    executor.process_order_completed_event(
        None,
        executor.connectors["bitget"],
        BuyOrderCompletedEvent(
            timestamp=1234567892,
            order_id="BUY-B",
            base_asset="SOL",
            quote_asset="USDT",
            base_asset_amount=D("1.25"),
            quote_asset_amount=D("2.5"),
            order_type=Mock(),
        ),
    )

    assert executor._cancelled_open_fill_base == D("1.25")
    assert D(executor._filled_orders[0]["executed_amount_base"]) == D("1.25")
    assert len(executor._filled_orders[0]["order_fills"]) == 2


def test_distinct_trade_ids_with_identical_fill_shape_are_both_processed():
    from multi_coin_grid_pro.tests.unit.test_min_viable_grid_live import _executor

    executor, _levels = _executor("127.5", open_order_cap=2)
    executor._retired_open_order_ids.add("BUY-B")
    executor._canceled_orders.append("BUY-B")
    executor._record_regime_fill = Mock()
    executor.get_in_flight_order = Mock(return_value=None)

    for trade_id in ("B1", "B2"):
        executor.process_order_filled_event(
            None,
            executor.connectors["bitget"],
            SimpleNamespace(
                timestamp=1234567891,
                order_id="BUY-B",
                trading_pair="SOL-USDT",
                trade_type=TradeType.BUY,
                price=D("2"),
                amount=D("1"),
                trade_fee=SimpleNamespace(
                    percent=D("0"),
                    percent_token=None,
                    flat_fees=[],
                ),
                exchange_trade_id=trade_id,
            ),
        )

    assert executor._cancelled_open_fill_base == D("2")
    assert len(executor._filled_orders[0]["order_fills"]) == 2
    assert D(executor._filled_orders[0]["executed_amount_base"]) == D("2")


def test_same_fill_without_id_then_with_id_is_processed_once():
    from multi_coin_grid_pro.tests.unit.test_min_viable_grid_live import _executor

    executor, _levels = _executor("127.5", open_order_cap=2)
    executor._retired_open_order_ids.add("BUY-B")
    executor._canceled_orders.append("BUY-B")
    executor._record_regime_fill = Mock()
    executor.get_in_flight_order = Mock(return_value=None)
    base_event = {
        "timestamp": 1234567891.123,
        "order_id": "BUY-B",
        "trading_pair": "SOL-USDT",
        "trade_type": TradeType.BUY,
        "price": D("2"),
        "amount": D("1"),
        "trade_fee": SimpleNamespace(
            percent=D("0"),
            percent_token=None,
            flat_fees=[],
        ),
    }

    executor.process_order_filled_event(
        None,
        executor.connectors["bitget"],
        SimpleNamespace(**base_event, exchange_trade_id=""),
    )
    executor.process_order_filled_event(
        None,
        executor.connectors["bitget"],
        SimpleNamespace(**base_event, exchange_trade_id="B1"),
    )

    assert executor._cancelled_open_fill_base == D("1")
    assert len(executor._filled_orders[0]["order_fills"]) == 1
    assert D(
        executor._filled_orders[0]["executed_amount_base"]
    ) == D("1")


def test_no_cumulative_data_preserves_b2_after_missing_id_then_b1():
    from multi_coin_grid_pro.tests.unit.test_min_viable_grid_live import _executor

    executor, _levels = _executor("127.5", open_order_cap=2)
    executor._retired_open_order_ids.add("BUY-B")
    executor._canceled_orders.append("BUY-B")
    executor._record_regime_fill = Mock()
    executor.get_in_flight_order = Mock(return_value=None)
    base_event = {
        "timestamp": 1_798_363_946.204,
        "order_id": "BUY-B",
        "trading_pair": "SOL-USDT",
        "trade_type": TradeType.BUY,
        "price": D("2"),
        "amount": D("1"),
        "trade_fee": SimpleNamespace(
            percent=D("0"),
            percent_token=None,
            flat_fees=[],
        ),
    }

    for trade_id in ("", "B1", "B2"):
        executor.process_order_filled_event(
            None,
            executor.connectors["bitget"],
            SimpleNamespace(**base_event, exchange_trade_id=trade_id),
        )

    assert executor._cancelled_open_fill_base == D("2")
    assert D(
        executor._filled_orders[0]["executed_amount_base"]
    ) == D("2")
    assert "B2" in executor._filled_orders[0]["order_fills"]


def test_late_retired_fill_accounts_base_and_quote_fees_once():
    from multi_coin_grid_pro.tests.unit.test_min_viable_grid_live import _executor

    executor, _levels = _executor(
        "127.5", open_order_cap=2, deduct_base_fees=True
    )
    executor._retired_open_orders["BUY-B"] = TrackedOrder(order_id="BUY-B")
    executor._canceled_orders.append("BUY-B")
    executor._record_regime_fill = Mock()
    executor.get_in_flight_order = Mock(return_value=None)
    event = SimpleNamespace(
        timestamp=1234567891,
        order_id="BUY-B",
        trading_pair="SOL-USDT",
        trade_type=TradeType.BUY,
        price=D("2"),
        amount=D("10"),
        trade_fee=SimpleNamespace(
            percent=D("0.01"),
            percent_token="SOL",
            flat_fees=[
                SimpleNamespace(token="SOL", amount=D("0.1")),
                SimpleNamespace(token="USDT", amount=D("0.2")),
            ],
        ),
        exchange_trade_id="B-FEE",
    )

    executor.process_order_filled_event(
        None, executor.connectors["bitget"], event
    )
    executor.process_order_filled_event(
        None, executor.connectors["bitget"], event
    )

    assert executor._cancelled_open_fill_base == D("9.8")
    assert executor._cancelled_open_fill_cost_quote == D("20.2")
    fill = executor._filled_orders[0]
    assert D(fill["executed_amount_base"]) == D("10")
    assert D(fill["cumulative_fee_paid_quote"]) == D("0.6")


def test_late_retired_fill_preserves_base_when_fee_deduction_is_disabled():
    from multi_coin_grid_pro.tests.unit.test_min_viable_grid_live import _executor

    executor, _levels = _executor(
        "127.5", open_order_cap=2, deduct_base_fees=False
    )
    executor._retired_open_order_ids.add("BUY-B")
    executor._canceled_orders.append("BUY-B")
    executor._record_regime_fill = Mock()
    executor.get_in_flight_order = Mock(return_value=None)
    executor.process_order_filled_event(
        None,
        executor.connectors["bitget"],
        SimpleNamespace(
            timestamp=1234567891,
            order_id="BUY-B",
            trading_pair="SOL-USDT",
            trade_type=TradeType.BUY,
            price=D("2"),
            amount=D("10"),
            trade_fee=SimpleNamespace(
                percent=D("0.02"),
                percent_token="SOL",
                flat_fees=[],
            ),
            exchange_trade_id="B1",
        ),
    )

    assert executor._cancelled_open_fill_base == D("10")
    assert executor._cancelled_open_fill_cost_quote == D("20")
    assert executor._open_fee_in_base is False


@pytest.mark.parametrize(
    "deduct_base_fees, expected_base",
    [(False, D("10")), (True, D("9.8"))],
)
def test_legacy_snapshot_without_fill_details_respects_fee_policy(
    deduct_base_fees, expected_base
):
    from multi_coin_grid_pro.tests.unit.test_min_viable_grid_live import _executor

    executor, _levels = _executor(
        "85.0808",
        open_order_cap=2,
        deduct_base_fees=deduct_base_fees,
        custom_info={
            "cap_aware_reservation_enabled": True,
            "financial_reservation": "36.42",
            "planned_grid_levels": 7,
            "quote_per_level": "12.1544",
            "retired_open_order_ids": ["BUY-B"],
            "filled_orders": [{
                "client_order_id": "BUY-B",
                "trading_pair": "SOL-USDT",
                "trade_type": TradeType.BUY.name,
                "executed_amount_base": "10",
                "executed_amount_quote": "20",
                "cumulative_fee_paid_base": "0.2",
                "cumulative_fee_paid_quote": "0.6",
                "order_fills": {},
            }],
        },
    )

    assert executor._cancelled_open_fill_base == expected_base
    assert executor._cancelled_open_fill_cost_quote == D("20.2")
    if deduct_base_fees:
        base_fee, base_fee_quote = executor._buy_base_fee_deducted(
            executor._filled_orders
        )
        assert base_fee == D("0.2")
        assert base_fee_quote == D("0.4")
        executor._filled_orders.append({
            "client_order_id": "SELL-B",
            "trading_pair": "SOL-USDT",
            "trade_type": TradeType.SELL.name,
            "executed_amount_base": "9.8",
            "executed_amount_quote": "19.6",
            "cumulative_fee_paid_quote": "0",
            "cumulative_fee_paid_base": "0",
            "order_fills": {},
        })
        executor.update_realized_pnl_metrics()
        assert executor.realized_pnl_quote == D("-0.6")


def test_runtime_retired_snapshot_without_fill_details_uses_legacy_fee_fallback():
    from multi_coin_grid_pro.tests.unit.test_min_viable_grid_live import _executor

    executor, _levels = _executor(
        "127.5", open_order_cap=2, deduct_base_fees=True
    )
    tracked = TrackedOrder(order_id="BUY-B")
    order = SimpleNamespace(
        executed_amount_base=D("10"),
        executed_amount_quote=D("20"),
        average_executed_price=D("2"),
        is_filled=False,
    )
    order.to_json = Mock(return_value={
        "client_order_id": "BUY-B",
        "trading_pair": "SOL-USDT",
        "trade_type": TradeType.BUY.name,
        "executed_amount_base": "10",
        "executed_amount_quote": "20",
        "cumulative_fee_paid_base": "0.2",
        "cumulative_fee_paid_quote": "0.6",
        "order_fills": {},
    })
    tracked.order = order
    executor._retired_open_orders["BUY-B"] = tracked
    executor._retired_open_order_ids.add("BUY-B")

    assert executor._record_retired_open_fill("BUY-B") is True
    assert executor._cancelled_open_fill_base == D("9.8")
    assert executor._cancelled_open_fill_cost_quote == D("20.2")


def test_event_before_snapshot_reconciles_to_higher_cumulative_amount_once():
    from multi_coin_grid_pro.tests.unit.test_min_viable_grid_live import _executor

    executor, _levels = _executor("127.5", open_order_cap=2)
    order_id = "BUY-B"
    level = executor.grid_levels[0]
    tracked = level.active_open_order = TrackedOrder(order_id=order_id)
    executor._retired_open_order_ids.add(order_id)
    executor._canceled_orders.append(order_id)
    executor._record_regime_fill = Mock()
    executor.get_in_flight_order = Mock(return_value=None)
    executor.process_order_filled_event(
        None,
        executor.connectors["bitget"],
        SimpleNamespace(
            timestamp=1234567891,
            order_id=order_id,
            trading_pair="SOL-USDT",
            trade_type=TradeType.BUY,
            price=D("1"),
            amount=D("1"),
            trade_fee=SimpleNamespace(
                percent=D("0"),
                percent_token=None,
                flat_fees=[],
            ),
            exchange_trade_id="B1",
        ),
    )

    order = SimpleNamespace(
        executed_amount_base=D("3"),
        executed_amount_quote=D("3"),
        average_executed_price=D("1"),
        cum_fees_base=D("0"),
        cumulative_fee_paid_quote=D("0"),
        is_filled=False,
    )
    order.to_json = Mock(return_value={
        "client_order_id": order_id,
        "trading_pair": "SOL-USDT",
        "trade_type": TradeType.BUY.name,
        "executed_amount_base": "3",
        "executed_amount_quote": "3",
        "cumulative_fee_paid_quote": "0",
        "cumulative_fee_paid_base": "0",
        "order_fills": {
            "B1": {
                "trade_id": "B1",
                "fill_timestamp": 1234567891000,
                "fill_price": "1",
                "fill_base_amount": "1",
                "fill_quote_amount": "1",
                "fee": {
                    "fee_type": "DeductedFromReturns",
                    "percent": "0",
                    "percent_token": None,
                    "flat_fees": [],
                },
            },
            "B2": {
                "trade_id": "B2",
                "fill_timestamp": 1234567892000,
                "fill_price": "1",
                "fill_base_amount": "2",
                "fill_quote_amount": "2",
                "fee": {
                    "fee_type": "DeductedFromReturns",
                    "percent": "0",
                    "percent_token": None,
                    "flat_fees": [],
                },
            },
        },
    })
    executor._retired_open_orders[order_id] = tracked
    tracked.order = order

    assert executor._record_retired_open_fill(order_id) is True
    assert executor._record_retired_open_fill(order_id) is False
    assert executor._cancelled_open_fill_base == D("3")
    assert executor._cancelled_open_fill_cost_quote == D("3")
    assert len(executor._filled_orders) == 1
    assert len(executor._filled_orders[0]["order_fills"]) == 2
    assert D(executor._filled_orders[0]["executed_amount_base"]) == D("3")


@pytest.mark.parametrize("commitments", [None, {}, {"L0": "NaN"}, {"L0": "0"}])
def test_cap_aware_buy_fails_closed_without_valid_level_commitment(commitments):
    level = SimpleNamespace(
        id="L0",
        side=TradeType.BUY,
        amount_quote=D("18.21"),
        reset_open_order=Mock(),
    )
    executor = Mock()
    executor.config = SimpleNamespace(
        id="exec",
        connector_name="bitget",
        trading_pair="DOT-USDT",
        custom_info={
            "cap_aware_reservation_enabled": True,
            "buy_level_commitments": commitments,
        },
        triple_barrier_config=SimpleNamespace(open_order_type=Mock()),
    )
    executor.connectors = {"bitget": Mock()}
    executor._buy_book_ready = Mock(return_value=True)
    executor._get_open_order_candidate = Mock(return_value=SimpleNamespace(
        amount=D("0.1"),
        price=D("100"),
        order_side=TradeType.BUY,
    ))
    executor.adjust_order_candidates = Mock(
        side_effect=lambda _name, candidates: candidates
    )
    executor.connectors["bitget"].quantize_order_price = Mock(
        return_value=D("100")
    )
    executor._validated_place_order = Mock()

    GridExecutor.adjust_and_place_open_order(executor, level)

    executor._validated_place_order.assert_not_called()


def test_cap_aware_commitment_guard_does_not_block_sell_grid():
    level = SimpleNamespace(
        id="L0",
        side=TradeType.SELL,
        amount_quote=D("18.21"),
        reset_open_order=Mock(),
    )
    executor = Mock()
    executor.config = SimpleNamespace(
        id="exec",
        connector_name="bitget",
        trading_pair="DOT-USDT",
        custom_info={
            "cap_aware_reservation_enabled": True,
            "buy_level_commitments": None,
        },
        triple_barrier_config=SimpleNamespace(open_order_type=Mock()),
    )
    executor.connectors = {"bitget": Mock()}
    executor._buy_book_ready = Mock(return_value=True)
    executor._get_open_order_candidate = Mock(return_value=SimpleNamespace(
        amount=D("0.1"),
        price=D("100"),
        order_side=TradeType.SELL,
    ))
    executor.adjust_order_candidates = Mock(
        side_effect=lambda _name, candidates: candidates
    )
    executor.connectors["bitget"].quantize_order_price = Mock(
        return_value=D("100")
    )
    executor._colliding_open_buy_order_id = Mock(return_value=None)
    executor._validated_place_order = Mock(return_value="SELL-1")
    executor._ensure_pending_open_order_prices = Mock(return_value={})

    GridExecutor.adjust_and_place_open_order(executor, level)

    executor._validated_place_order.assert_called_once()


def test_restart_restores_retired_buy_reservation_and_fill_deduplication():
    from multi_coin_grid_pro.tests.unit.test_min_viable_grid_live import _executor

    order_id = "BUY-B"
    custom_info = {
        "cap_aware_reservation_enabled": True,
        "financial_reservation": "36.42",
        "planned_grid_levels": 7,
        "quote_per_level": "12.1544",
        "buy_level_commitments": {
            f"L{index}": "12.1544" for index in range(7)
        },
        "executed_open_order_ids": ["BUY-A"],
        "retired_open_order_ids": [order_id],
        "filled_orders": [],
    }

    executor, _levels = _executor(
        "85.0808",
        open_order_cap=2,
        custom_info=custom_info,
    )

    assert executor._buy_cap_counts() == (1, 0, 1)
    assert executor.get_open_orders_to_create() == []
    assert executor._entry_custom_info_snapshot == {
        key: value
        for key, value in custom_info.items()
        if key.startswith("entry_")
    }


def test_restart_legacy_canceled_ids_are_not_invented_as_buy_commitments():
    from multi_coin_grid_pro.tests.unit.test_min_viable_grid_live import _executor

    executor, _levels = _executor(
        "85.0808",
        open_order_cap=2,
        custom_info={
            "cap_aware_reservation_enabled": True,
            "financial_reservation": "36.42",
            "planned_grid_levels": 7,
            "quote_per_level": "12.1544",
            "executed_open_order_ids": ["BUY-A"],
            "canceled_orders": ["BUY-B"],
        },
    )

    assert executor._retired_open_order_ids == set()
    assert executor._buy_cap_counts() == (1, 0, 0)


def test_restart_legacy_failed_ids_are_not_invented_as_buy_commitments():
    from multi_coin_grid_pro.tests.unit.test_min_viable_grid_live import _executor

    executor, _levels = _executor(
        "85.0808",
        open_order_cap=2,
        custom_info={
            "cap_aware_reservation_enabled": True,
            "financial_reservation": "36.42",
            "planned_grid_levels": 7,
            "quote_per_level": "12.1544",
            "executed_open_order_ids": ["BUY-A"],
            "failed_orders": ["BUY-B"],
        },
    )

    assert executor._retired_open_order_ids == set()
    assert executor._buy_cap_counts() == (1, 0, 0)


def test_restart_restores_retired_fill_inventory_fees_and_trade_deduplication():
    from multi_coin_grid_pro.tests.unit.test_min_viable_grid_live import _executor

    filled_payload = {
        "client_order_id": "BUY-B",
        "trading_pair": "SOL-USDT",
        "trade_type": TradeType.BUY.name,
        "executed_amount_base": "10",
        "executed_amount_quote": "20",
        "cumulative_fee_paid_base": "0.2",
        "cumulative_fee_paid_quote": "0.2",
        "order_fills": {
            "B1": {
                "trade_id": "B1",
                "fill_timestamp": 1234567891000,
                "fill_price": "2",
                "fill_base_amount": "10",
                "fill_quote_amount": "20",
                "fee": {
                    "fee_type": "AddedToCost",
                    "percent": "0.02",
                    "percent_token": "SOL",
                    "flat_fees": [
                        {"token": "USDT", "amount": "0.2"}
                    ],
                },
            }
        },
    }
    executor, _levels = _executor(
        "85.0808",
        open_order_cap=2,
        deduct_base_fees=True,
        custom_info={
            "cap_aware_reservation_enabled": True,
            "financial_reservation": "36.42",
            "planned_grid_levels": 7,
            "quote_per_level": "12.1544",
            "executed_open_order_ids": [],
            "retired_open_order_ids": ["BUY-B"],
            "filled_orders": [filled_payload],
        },
    )
    executor._record_regime_fill = Mock()
    executor.get_in_flight_order = Mock(return_value=None)
    event = SimpleNamespace(
        timestamp=1234567891,
        order_id="BUY-B",
        trading_pair="SOL-USDT",
        trade_type=TradeType.BUY,
        price=D("2"),
        amount=D("10"),
        trade_fee=SimpleNamespace(
            percent=D("0.02"),
            percent_token="SOL",
            flat_fees=[],
        ),
        exchange_trade_id="B1",
    )

    executor.process_order_filled_event(
        None, executor.connectors["bitget"], event
    )

    assert executor._buy_cap_counts()[0] == 1
    assert executor._buy_cap_counts()[2] == 0
    assert executor._cancelled_open_fill_base == D("9.8")
    assert executor._cancelled_open_fill_cost_quote == D("20.2")
    assert executor._filled_orders == [filled_payload]


def test_missing_trade_id_fill_survives_restart_without_duplicate():
    from multi_coin_grid_pro.tests.unit.test_min_viable_grid_live import _executor

    event = SimpleNamespace(
        timestamp=1234567891.123,
        order_id="BUY-B",
        trading_pair="SOL-USDT",
        trade_type=TradeType.BUY,
        price=D("1"),
        amount=D("1"),
        trade_fee=SimpleNamespace(
            percent=D("0"),
            percent_token=None,
            flat_fees=[],
        ),
        exchange_trade_id="",
    )
    first, _levels = _executor("127.5", open_order_cap=2)
    first._retired_open_order_ids.add("BUY-B")
    first._canceled_orders.append("BUY-B")
    first._record_regime_fill = Mock()
    first.get_in_flight_order = Mock(return_value=None)
    first.process_order_filled_event(
        None, first.connectors["bitget"], event
    )

    restored, _restored_levels = _executor(
        "85.0808",
        open_order_cap=2,
        custom_info={
            "cap_aware_reservation_enabled": True,
            "financial_reservation": "36.42",
            "planned_grid_levels": 7,
            "quote_per_level": "12.1544",
            "executed_open_order_ids": ["BUY-B"],
            "retired_open_order_ids": ["BUY-B"],
            "filled_orders": first._filled_orders,
        },
    )
    restored._record_regime_fill = Mock()
    restored.get_in_flight_order = Mock(return_value=None)
    restored.process_order_filled_event(
        None, restored.connectors["bitget"], event
    )

    assert restored._cancelled_open_fill_base == D("1")
    assert restored._cancelled_open_fill_cost_quote == D("1")
    assert D(
        restored._filled_orders[0]["executed_amount_base"]
    ) == D("1")
    assert len(restored._filled_orders[0]["order_fills"]) == 1


def test_cumulative_snapshot_deduplicates_event_with_different_time_units():
    from multi_coin_grid_pro.tests.unit.test_min_viable_grid_live import _executor

    executor, _levels = _executor("127.5", open_order_cap=2)
    tracked = TrackedOrder(order_id="BUY-B")
    order = SimpleNamespace(
        executed_amount_base=D("166.73"),
        executed_amount_quote=D("166.73"),
        average_executed_price=D("1"),
        cum_fees_base=D("0"),
        cumulative_fee_paid_quote=D("0"),
        is_filled=False,
    )
    order.to_json = Mock(return_value={
        "client_order_id": "BUY-B",
        "trading_pair": "SOL-USDT",
        "trade_type": TradeType.BUY.name,
        "executed_amount_base": "166.73",
        "executed_amount_quote": "166.73",
        "cumulative_fee_paid_base": "0",
        "cumulative_fee_paid_quote": "0",
        "order_fills": {
            "B1": {
                "trade_id": "B1",
                "fill_timestamp": 1_798_363_946_005,
                "fill_price": "1",
                "fill_base_amount": "166.73",
                "fill_quote_amount": "166.73",
                "fee": {
                    "fee_type": "DeductedFromReturns",
                    "percent": "0",
                    "percent_token": None,
                    "flat_fees": [],
                },
            }
        },
    })
    tracked.order = order
    executor._retired_open_orders["BUY-B"] = tracked
    executor._retired_open_order_ids.add("BUY-B")
    executor._canceled_orders.append("BUY-B")
    executor._record_retired_open_fill("BUY-B")
    executor.get_in_flight_order = Mock(return_value=order)
    executor._record_regime_fill = Mock()

    executor.process_order_filled_event(
        None,
        executor.connectors["bitget"],
        SimpleNamespace(
            timestamp=1_798_363_946.204,
            order_id="BUY-B",
            trading_pair="SOL-USDT",
            trade_type=TradeType.BUY,
            price=D("1"),
            amount=D("166.73"),
            trade_fee=SimpleNamespace(
                percent=D("0"),
                percent_token=None,
                flat_fees=[],
            ),
            exchange_trade_id="",
        ),
    )

    assert executor._cancelled_open_fill_base == D("166.73")
    assert D(
        executor._filled_orders[0]["executed_amount_base"]
    ) == D("166.73")


def test_recovered_snapshot_without_inflight_dedups_199ms_event_and_keeps_b2():
    from multi_coin_grid_pro.tests.unit.test_min_viable_grid_live import _executor

    filled_snapshot = {
        "client_order_id": "BUY-B",
        "trading_pair": "SOL-USDT",
        "trade_type": TradeType.BUY.name,
        "executed_amount_base": "166.73",
        "executed_amount_quote": "166.73",
        "cumulative_fee_paid_base": "0",
        "cumulative_fee_paid_quote": "0",
        "order_fills": {
            "SNAPSHOT-B1": {
                "trade_id": "",
                "fill_timestamp": 1_798_363_946_005,
                "fill_price": "1",
                "fill_base_amount": "166.73",
                "fill_quote_amount": "166.73",
                "fee": {
                    "fee_type": "DeductedFromReturns",
                    "percent": "0",
                    "percent_token": None,
                    "flat_fees": [],
                },
            }
        },
    }
    custom_info = {
        "cap_aware_reservation_enabled": True,
        "financial_reservation": "36.42",
        "planned_grid_levels": 7,
        "quote_per_level": "12.1544",
        "executed_open_order_ids": ["BUY-B"],
        "retired_open_order_ids": ["BUY-B"],
        "filled_orders": [filled_snapshot],
    }
    executor, _levels = _executor(
        "85.0808", open_order_cap=2, custom_info=custom_info
    )
    executor.get_in_flight_order = Mock(return_value=None)
    executor._record_regime_fill = Mock()

    base_event = {
        "timestamp": 1_798_363_946.204,
        "order_id": "BUY-B",
        "trading_pair": "SOL-USDT",
        "trade_type": TradeType.BUY,
        "price": D("1"),
        "amount": D("166.73"),
        "trade_fee": SimpleNamespace(
            percent=D("0"),
            percent_token=None,
            flat_fees=[],
        ),
    }
    executor.process_order_filled_event(
        None,
        executor.connectors["bitget"],
        SimpleNamespace(**base_event, exchange_trade_id=""),
    )
    executor.process_order_filled_event(
        None,
        executor.connectors["bitget"],
        SimpleNamespace(**base_event, exchange_trade_id="B1"),
    )
    executor.process_order_filled_event(
        None,
        executor.connectors["bitget"],
        SimpleNamespace(**base_event, exchange_trade_id="B2"),
    )

    assert executor._cancelled_open_fill_base == D("333.46")
    assert D(
        executor._filled_orders[0]["executed_amount_base"]
    ) == D("333.46")
    assert any(
        fill.get("trade_id") == "B1"
        for fill in executor._filled_orders[0]["order_fills"].values()
    )
    assert "B2" in executor._filled_orders[0]["order_fills"]


def test_b1_snapshot_deduplicates_missing_id_event_with_bitget_time_units():
    from multi_coin_grid_pro.tests.unit.test_min_viable_grid_live import _executor

    filled_snapshot = {
        "client_order_id": "BUY-B",
        "trading_pair": "STRK-USDT",
        "trade_type": TradeType.BUY.name,
        "executed_amount_base": "166.73",
        "executed_amount_quote": str(D("166.73") * D("0.06375")),
        "cumulative_fee_paid_base": "0",
        "cumulative_fee_paid_quote": "0",
        "order_fills": {
            "B1": {
                "trade_id": "B1",
                "fill_timestamp": 1_798_363_946_005,
                "fill_price": "0.06375",
                "fill_base_amount": "166.73",
                "fill_quote_amount": str(D("166.73") * D("0.06375")),
                "fee": {
                    "fee_type": "DeductedFromReturns",
                    "percent": "0",
                    "percent_token": None,
                    "flat_fees": [],
                },
            }
        },
    }
    executor, _levels = _executor(
        "85.0808",
        open_order_cap=2,
        custom_info={
            "cap_aware_reservation_enabled": True,
            "financial_reservation": "36.42",
            "planned_grid_levels": 7,
            "quote_per_level": "12.1544",
            "executed_open_order_ids": ["BUY-B"],
            "retired_open_order_ids": ["BUY-B"],
            "filled_orders": [filled_snapshot],
        },
    )
    executor.config.trading_pair = "STRK-USDT"
    executor.get_in_flight_order = Mock(return_value=None)
    executor._record_regime_fill = Mock()

    executor.process_order_filled_event(
        None,
        executor.connectors["bitget"],
        SimpleNamespace(
            timestamp=1_798_363_946.204,
            order_id="BUY-B",
            trading_pair="STRK-USDT",
            trade_type=TradeType.BUY,
            price=D("0.06375"),
            amount=D("166.73"),
            trade_fee=SimpleNamespace(
                percent=D("0"),
                percent_token=None,
                flat_fees=[],
            ),
            exchange_trade_id="",
        ),
    )

    assert executor._cancelled_open_fill_base == D("166.73")
    assert D(
        executor._filled_orders[0]["executed_amount_base"]
    ) == D("166.73")
    assert len(executor._filled_orders[0]["order_fills"]) == 1


def test_retired_placeholder_without_inflight_uses_recovered_snapshot():
    from multi_coin_grid_pro.tests.unit.test_min_viable_grid_live import _executor

    filled_snapshot = {
        "client_order_id": "BUY-B",
        "trading_pair": "SOL-USDT",
        "trade_type": TradeType.BUY.name,
        "executed_amount_base": "166.73",
        "executed_amount_quote": "166.73",
        "cumulative_fee_paid_base": "0",
        "cumulative_fee_paid_quote": "0",
        "order_fills": {
            "B1": {
                "trade_id": "B1",
                "fill_timestamp": 1_798_363_946_005,
                "fill_price": "1",
                "fill_base_amount": "166.73",
                "fill_quote_amount": "166.73",
                "fee": {
                    "fee_type": "DeductedFromReturns",
                    "percent": "0",
                    "percent_token": None,
                    "flat_fees": [],
                },
            }
        },
    }
    executor, _levels = _executor(
        "85.0808",
        open_order_cap=2,
        custom_info={
            "cap_aware_reservation_enabled": True,
            "financial_reservation": "36.42",
            "planned_grid_levels": 7,
            "quote_per_level": "12.1544",
            "executed_open_order_ids": ["BUY-B"],
            "retired_open_order_ids": ["BUY-B"],
            "filled_orders": [filled_snapshot],
        },
    )
    executor._retired_open_orders["BUY-B"] = TrackedOrder(
        order_id="BUY-B"
    )
    executor.get_in_flight_order = Mock(return_value=None)
    executor._record_regime_fill = Mock()

    executor.process_order_filled_event(
        None,
        executor.connectors["bitget"],
        SimpleNamespace(
            timestamp=1_798_363_946.204,
            order_id="BUY-B",
            trading_pair="SOL-USDT",
            trade_type=TradeType.BUY,
            price=D("1"),
            amount=D("166.73"),
            trade_fee=SimpleNamespace(
                percent=D("0"),
                percent_token=None,
                flat_fees=[],
            ),
            exchange_trade_id="",
        ),
    )

    assert executor._cancelled_open_fill_base == D("166.73")
    assert D(
        executor._filled_orders[0]["executed_amount_base"]
    ) == D("166.73")


def test_b2_with_new_fingerprint_survives_missing_id_then_b1_alias():
    from multi_coin_grid_pro.tests.unit.test_min_viable_grid_live import _executor

    filled_snapshot = {
        "client_order_id": "BUY-B",
        "trading_pair": "SOL-USDT",
        "trade_type": TradeType.BUY.name,
        "executed_amount_base": "166.73",
        "executed_amount_quote": "166.73",
        "cumulative_fee_paid_base": "0",
        "cumulative_fee_paid_quote": "0",
        "order_fills": {
            "SNAPSHOT-B1": {
                "trade_id": "",
                "fill_timestamp": 1_798_363_946_000,
                "fill_price": "1",
                "fill_base_amount": "166.73",
                "fill_quote_amount": "166.73",
                "fee": {
                    "fee_type": "DeductedFromReturns",
                    "percent": "0",
                    "percent_token": None,
                    "flat_fees": [],
                },
            }
        },
    }
    executor, _levels = _executor(
        "85.0808",
        open_order_cap=2,
        custom_info={
            "cap_aware_reservation_enabled": True,
            "financial_reservation": "36.42",
            "planned_grid_levels": 7,
            "quote_per_level": "12.1544",
            "executed_open_order_ids": ["BUY-B"],
            "retired_open_order_ids": ["BUY-B"],
            "filled_orders": [filled_snapshot],
        },
    )
    executor.get_in_flight_order = Mock(return_value=None)
    executor._record_regime_fill = Mock()

    for timestamp, trade_id in (
        (1_798_363_946.100, ""),
        (1_798_363_946.200, "B1"),
    ):
        executor.process_order_filled_event(
            None,
            executor.connectors["bitget"],
            SimpleNamespace(
                timestamp=timestamp,
                order_id="BUY-B",
                trading_pair="SOL-USDT",
                trade_type=TradeType.BUY,
                price=D("1"),
                amount=D("166.73"),
                trade_fee=SimpleNamespace(
                    percent=D("0"),
                    percent_token=None,
                    flat_fees=[],
                ),
                exchange_trade_id=trade_id,
            ),
        )

    restored, _restored_levels = _executor(
        "85.0808",
        open_order_cap=2,
        custom_info={
            "cap_aware_reservation_enabled": True,
            "financial_reservation": "36.42",
            "planned_grid_levels": 7,
            "quote_per_level": "12.1544",
            "executed_open_order_ids": ["BUY-B"],
            "retired_open_order_ids": ["BUY-B"],
            "filled_orders": executor._filled_orders,
        },
    )
    restored.get_in_flight_order = Mock(return_value=None)
    restored._record_regime_fill = Mock()
    restored.process_order_filled_event(
        None,
        restored.connectors["bitget"],
        SimpleNamespace(
            timestamp=1_798_363_946.300,
            order_id="BUY-B",
            trading_pair="SOL-USDT",
            trade_type=TradeType.BUY,
            price=D("1"),
            amount=D("166.73"),
            trade_fee=SimpleNamespace(
                percent=D("0"),
                percent_token=None,
                flat_fees=[],
            ),
            exchange_trade_id="B2",
        ),
    )

    assert restored._cancelled_open_fill_base == D("333.46")
    assert D(
        restored._filled_orders[0]["executed_amount_base"]
    ) == D("333.46")
    trade_ids = {
        fill.get("trade_id")
        for fill in restored._filled_orders[0]["order_fills"].values()
    }
    assert {"B1", "B2"}.issubset(trade_ids)


def test_idless_snapshot_first_explicit_b2_is_not_claimed_as_alias():
    from multi_coin_grid_pro.tests.unit.test_min_viable_grid_live import _executor

    filled_snapshot = {
        "client_order_id": "BUY-B",
        "trading_pair": "SOL-USDT",
        "trade_type": TradeType.BUY.name,
        "executed_amount_base": "166.73",
        "executed_amount_quote": "166.73",
        "cumulative_fee_paid_base": "0",
        "cumulative_fee_paid_quote": "0",
        "order_fills": {
            "SNAPSHOT": {
                "trade_id": "",
                "fill_timestamp": 1_798_363_946_000,
                "fill_price": "1",
                "fill_base_amount": "166.73",
                "fill_quote_amount": "166.73",
                "fee": {
                    "fee_type": "DeductedFromReturns",
                    "percent": "0",
                    "percent_token": None,
                    "flat_fees": [],
                },
            }
        },
    }
    executor, _levels = _executor(
        "85.0808",
        open_order_cap=2,
        custom_info={
            "cap_aware_reservation_enabled": True,
            "financial_reservation": "36.42",
            "planned_grid_levels": 7,
            "quote_per_level": "12.1544",
            "executed_open_order_ids": ["BUY-B"],
            "retired_open_order_ids": ["BUY-B"],
            "filled_orders": [filled_snapshot],
        },
    )
    executor.get_in_flight_order = Mock(return_value=None)
    executor._record_regime_fill = Mock()

    executor.process_order_filled_event(
        None,
        executor.connectors["bitget"],
        SimpleNamespace(
            timestamp=1_798_363_946.300,
            order_id="BUY-B",
            trading_pair="SOL-USDT",
            trade_type=TradeType.BUY,
            price=D("1"),
            amount=D("166.73"),
            trade_fee=SimpleNamespace(
                percent=D("0"),
                percent_token=None,
                flat_fees=[],
            ),
            exchange_trade_id="B2",
        ),
    )

    assert executor._cancelled_open_fill_base == D("333.46")
    assert D(
        executor._filled_orders[0]["executed_amount_base"]
    ) == D("333.46")
    assert "B2" in executor._filled_orders[0]["order_fills"]


def test_b1_alias_reconciles_after_b2_and_restart_with_multiple_fills():
    from multi_coin_grid_pro.tests.unit.test_min_viable_grid_live import _executor

    filled_snapshot = {
        "client_order_id": "BUY-B",
        "trading_pair": "SOL-USDT",
        "trade_type": TradeType.BUY.name,
        "executed_amount_base": "2",
        "executed_amount_quote": "2",
        "cumulative_fee_paid_base": "0",
        "cumulative_fee_paid_quote": "0",
        "order_fills": {
            "SNAPSHOT-B1": {
                "trade_id": "",
                "fill_timestamp": 1_798_363_946_000,
                "fill_price": "1",
                "fill_base_amount": "1",
                "fill_quote_amount": "1",
                "missing_trade_id_seen": True,
                "fee": {
                    "fee_type": "DeductedFromReturns",
                    "percent": "0",
                    "percent_token": None,
                    "flat_fees": [],
                },
            },
            "B2": {
                "trade_id": "B2",
                "fill_timestamp": 1_798_363_946_100,
                "fill_price": "1",
                "fill_base_amount": "1",
                "fill_quote_amount": "1",
                "fee": {
                    "fee_type": "DeductedFromReturns",
                    "percent": "0",
                    "percent_token": None,
                    "flat_fees": [],
                },
            },
        },
    }
    executor, _levels = _executor(
        "85.0808",
        open_order_cap=2,
        custom_info={
            "cap_aware_reservation_enabled": True,
            "financial_reservation": "36.42",
            "planned_grid_levels": 7,
            "quote_per_level": "12.1544",
            "executed_open_order_ids": ["BUY-B"],
            "retired_open_order_ids": ["BUY-B"],
            "filled_orders": [filled_snapshot],
        },
    )
    executor.get_in_flight_order = Mock(return_value=None)
    executor._record_regime_fill = Mock()

    executor.process_order_filled_event(
        None,
        executor.connectors["bitget"],
        SimpleNamespace(
            timestamp=1_798_363_946.204,
            order_id="BUY-B",
            trading_pair="SOL-USDT",
            trade_type=TradeType.BUY,
            price=D("1"),
            amount=D("1"),
            trade_fee=SimpleNamespace(
                percent=D("0"),
                percent_token=None,
                flat_fees=[],
            ),
            exchange_trade_id="B1",
        ),
    )

    assert executor._cancelled_open_fill_base == D("2")
    ids = {
        fill.get("trade_id")
        for fill in executor._filled_orders[0]["order_fills"].values()
    }
    assert {"B1", "B2"}.issubset(ids)


def test_missing_id_then_b1_then_distinct_b2_same_shape_uses_cumulative_evidence():
    from multi_coin_grid_pro.tests.unit.test_min_viable_grid_live import _executor

    executor, _levels = _executor("127.5", open_order_cap=2)
    tracked = TrackedOrder(order_id="BUY-B")
    order = SimpleNamespace(
        executed_amount_base=D("1"),
        executed_amount_quote=D("2"),
        average_executed_price=D("2"),
        cum_fees_base=D("0"),
        cumulative_fee_paid_quote=D("0"),
        is_filled=False,
    )
    order.to_json = Mock(return_value={
        "client_order_id": "BUY-B",
        "trading_pair": "SOL-USDT",
        "trade_type": TradeType.BUY.name,
        "executed_amount_base": "1",
        "executed_amount_quote": "2",
        "cumulative_fee_paid_base": "0",
        "cumulative_fee_paid_quote": "0",
        "order_fills": {},
    })
    tracked.order = order
    executor._retired_open_orders["BUY-B"] = tracked
    executor._retired_open_order_ids.add("BUY-B")
    executor._canceled_orders.append("BUY-B")
    executor._record_regime_fill = Mock()
    executor.get_in_flight_order = Mock(return_value=order)
    base_event = {
        "timestamp": 1_798_363_946.204,
        "order_id": "BUY-B",
        "trading_pair": "SOL-USDT",
        "trade_type": TradeType.BUY,
        "price": D("2"),
        "amount": D("1"),
        "trade_fee": SimpleNamespace(
            percent=D("0"),
            percent_token=None,
            flat_fees=[],
        ),
    }

    executor.process_order_filled_event(
        None,
        executor.connectors["bitget"],
        SimpleNamespace(**base_event, exchange_trade_id=""),
    )
    executor.process_order_filled_event(
        None,
        executor.connectors["bitget"],
        SimpleNamespace(**base_event, exchange_trade_id="B1"),
    )

    order.executed_amount_base = D("2")
    order.executed_amount_quote = D("4")
    order.to_json.return_value = {
        **order.to_json.return_value,
        "executed_amount_base": "2",
        "executed_amount_quote": "4",
        "order_fills": {
            "B1": {
                "trade_id": "B1",
                "fill_timestamp": 1_798_363_946_204,
                "fill_price": "2",
                "fill_base_amount": "1",
                "fill_quote_amount": "2",
                "fee": {},
            },
            "B2": {
                "trade_id": "B2",
                "fill_timestamp": 1_798_363_946_204,
                "fill_price": "2",
                "fill_base_amount": "1",
                "fill_quote_amount": "2",
                "fee": {},
            },
        },
    }
    executor.process_order_filled_event(
        None,
        executor.connectors["bitget"],
        SimpleNamespace(**base_event, exchange_trade_id="B2"),
    )

    assert executor._cancelled_open_fill_base == D("2")
    assert D(
        executor._filled_orders[0]["executed_amount_base"]
    ) == D("2")


def test_two_zero_execution_cancel_events_keep_cap_reserved_until_shutdown():
    from multi_coin_grid_pro.tests.unit.test_min_viable_grid_live import _executor

    executor, _levels = _executor("127.5", open_order_cap=2)
    executor.get_in_flight_order = Mock(return_value=None)
    for index, order_id in enumerate(("BUY-A", "BUY-B")):
        executor.grid_levels[index].active_open_order = TrackedOrder(
            order_id=order_id
        )
    executor.update_grid_levels()

    for order_id in ("BUY-A", "BUY-B"):
        executor.process_order_canceled_event(
            None,
            executor.connectors["bitget"],
            SimpleNamespace(order_id=order_id),
        )

    assert executor._retired_open_order_ids == {"BUY-A", "BUY-B"}
    assert executor._buy_cap_counts() == (0, 0, 2)
    assert executor.get_open_orders_to_create() == []

    executor._start_timestamp = (
        executor._strategy.current_timestamp - 10_000
    )
    executor._status = RunnableStatus.RUNNING
    executor.config.custom_info = {"no_fill_timeout_sec": 1}
    executor.cancel_open_orders = Mock()
    executor.update_grid_levels()
    executor.open_liquidity_placed = D("0")
    executor.close_liquidity_placed = D("0")
    executor.position_size_base = D("0")
    assert executor._check_timeout_triggers() is True
    assert executor.status.name == "SHUTTING_DOWN"


def test_foreign_fill_on_same_connector_does_not_refresh_no_fill_timeout():
    from multi_coin_grid_pro.tests.unit.test_min_viable_grid_live import _executor

    executor_a, _levels_a = _executor("127.5", open_order_cap=2)
    executor_b, _levels_b = _executor("127.5", open_order_cap=2)
    executor_b.config.trading_pair = "DOT-USDT"
    executor_a._retired_open_order_ids = {"BUY-A1", "BUY-A2"}
    executor_a._order_belongs_to_this_executor = (
        GridExecutor._order_belongs_to_this_executor.__get__(executor_a)
    )
    executor_b._order_belongs_to_this_executor = (
        GridExecutor._order_belongs_to_this_executor.__get__(executor_b)
    )
    executor_b.grid_levels[0].active_open_order = TrackedOrder(
        order_id="BUY-B1"
    )
    executor_b.update_grid_levels()
    executor_b.get_in_flight_order = Mock(return_value=None)
    executor_a.get_in_flight_order = Mock(return_value=None)
    executor_a._record_regime_fill = Mock()
    executor_b._record_regime_fill = Mock()
    event = SimpleNamespace(
        timestamp=1_234_567_900.0,
        order_id="BUY-B1",
        trading_pair="DOT-USDT",
        trade_type=TradeType.BUY,
        price=D("2"),
        amount=D("1"),
        trade_fee=SimpleNamespace(
            percent=D("0"),
            percent_token=None,
            flat_fees=[],
        ),
        exchange_trade_id="B-FILL-1",
    )

    executor_a.process_order_filled_event(
        None, executor_a.connectors["bitget"], event
    )
    executor_b.process_order_filled_event(
        None, executor_b.connectors["bitget"], event
    )

    assert executor_a._last_fill_timestamp is None
    assert executor_b._last_fill_timestamp is not None
    executor_a._start_timestamp = (
        executor_a._strategy.current_timestamp - 3601
    )
    executor_a._status = RunnableStatus.RUNNING
    executor_a.config.custom_info = {"no_fill_timeout_sec": 3600}
    executor_a.cancel_open_orders = Mock()
    executor_a.update_position_metrics = Mock()
    executor_a.position_size_base = D("0")

    assert executor_a._check_timeout_triggers() is True
    assert executor_a.status == RunnableStatus.SHUTTING_DOWN
    executor_a.cancel_open_orders.assert_called_once()


def test_late_fill_cumulative_reconciliation_is_deduplicated_and_repriced():
    from multi_coin_grid_pro.tests.unit.test_min_viable_grid_live import _executor

    executor, _levels = _executor("127.5", open_order_cap=2)
    order_id = "cumulative-late-fill"
    level = executor.grid_levels[0]
    tracked = level.active_open_order = TrackedOrder(order_id=order_id)
    order = SimpleNamespace(
        executed_amount_base=D("1"),
        executed_amount_quote=D("100"),
        average_executed_price=D("100"),
        cum_fees_base=D("0"),
        cumulative_fee_paid_quote=D("0"),
        is_filled=False,
    )
    order.to_json = lambda: {
        "client_order_id": order_id,
        "trading_pair": "SOL-USDT",
        "trade_type": TradeType.BUY.name,
        "executed_amount_base": str(order.executed_amount_base),
        "executed_amount_quote": str(order.executed_amount_base * order.average_executed_price),
        "cumulative_fee_paid_quote": "0",
        "order_fills": {},
    }
    tracked.order = order
    executor.update_grid_levels()
    executor._record_regime_fill = Mock()
    executor.get_in_flight_order = Mock(return_value=order)
    executor.process_order_canceled_event(
        None,
        executor.connectors["bitget"],
        SimpleNamespace(order_id=order_id),
    )

    order.executed_amount_base = D("3")
    order.executed_amount_quote = D("270")
    order.average_executed_price = D("90")
    late_fill = SimpleNamespace(
        timestamp=1234567892,
        order_id=order_id,
        trading_pair="SOL-USDT",
        trade_type=TradeType.BUY,
        price=D("85"),
        amount=D("2"),
        trade_fee=SimpleNamespace(
            percent=D("0"),
            percent_token=None,
            flat_fees=[],
        ),
        exchange_trade_id="cumulative-trade-1",
    )
    executor.process_order_filled_event(
        None, executor.connectors["bitget"], late_fill
    )
    executor.process_order_filled_event(
        None, executor.connectors["bitget"], late_fill
    )

    assert executor._cancelled_open_fill_base == D("3")
    assert executor._cancelled_open_fill_cost_quote == D("270")
    assert len(executor._filled_orders) == 1
    assert D(executor._filled_orders[0]["executed_amount_base"]) == D("3")
    assert D(executor._filled_orders[0]["executed_amount_quote"]) == D("270")


def test_precheck_uses_cap_aware_minimum_commitment():
    ctrl = ready(bitget_config, "USDT", D("425"))
    ctrl.config.cap_aware_reservation_enabled = True
    ctrl.pair_volumes["NEW-USDT"] = 1_000_000
    ctrl.pair_spreads["NEW-USDT"] = 0.001
    ctrl.trend_calculator.get_trend = Mock(
        return_value=SimpleNamespace(current_price=D("100"))
    )
    ctrl.connector.trading_rules = {
        "NEW-USDT": TradingRule(
            trading_pair="NEW-USDT",
            min_order_size=D("0.0001"),
            min_notional_size=D("1"),
            min_price_increment=D("0.01"),
            min_base_amount_increment=D("0.0001"),
        )
    }
    ctrl._executor_open_order_cap = Mock(return_value=2)

    assert ctrl._risk_budget_admits_slot("NEW-USDT") is True

    ctrl.bucket_tracker.set_pending(
        "OTHER-USDT",
        22.0,
        metrics=MarketMetrics(1_000_000, 0.1),
    )
    assert ctrl._risk_budget_admits_slot("NEW-USDT") is False


@pytest.mark.asyncio
async def test_grid_executor_balance_check_uses_financial_reservation():
    from multi_coin_grid_pro.tests.unit.test_min_viable_grid_live import _executor

    executor, _levels = _executor("127.5", open_order_cap=2)
    executor.get_price = Mock(return_value=D("105"))
    executor.config.custom_info = {
        "cap_aware_reservation_enabled": True,
        "financial_reservation": "36.42",
    }
    checked_amount = {}
    connector = executor.connectors["bitget"]

    def adjust(candidates):
        checked_amount["quote"] = candidates[0].amount * candidates[0].price
        return candidates

    connector.budget_checker.adjust_candidates = Mock(side_effect=adjust)

    await executor.validate_sufficient_balance()

    assert checked_amount["quote"] == D("36.42")


def test_grid_executor_rejects_buy_above_registered_level_commitment():
    level = SimpleNamespace(
        id="L0",
        side=TradeType.BUY,
        amount_quote=D("18.21"),
        reset_open_order=Mock(),
    )
    executor = Mock()
    executor.config = SimpleNamespace(
        id="exec",
        connector_name="bitget",
        trading_pair="DOT-USDT",
        custom_info={
            "cap_aware_reservation_enabled": True,
            "buy_level_commitments": {"L0": "18.21"},
        },
        triple_barrier_config=SimpleNamespace(open_order_type=Mock()),
    )
    executor.connectors = {"bitget": Mock()}
    executor._buy_book_ready = Mock(return_value=True)
    executor._get_open_order_candidate = Mock(return_value=SimpleNamespace(
        amount=D("0.2"),
        price=D("100"),
        order_side=TradeType.BUY,
    ))
    executor.adjust_order_candidates = Mock(side_effect=lambda _name, candidates: candidates)
    executor.connectors["bitget"].quantize_order_price = Mock(return_value=D("100"))
    executor._validated_place_order = Mock()

    GridExecutor.adjust_and_place_open_order(executor, level)

    executor._validated_place_order.assert_not_called()


def test_grid_executor_uses_persisted_cap_plan_despite_price_drift():
    cfg = GridExecutorConfig(
        id="drift",
        timestamp=1,
        connector_name="bitget",
        trading_pair="DOT-USDT",
        start_price=D("96"),
        end_price=D("104"),
        limit_price=D("91.2"),
        side=TradeType.BUY,
        total_amount_quote=D("127.5"),
        min_order_amount_quote=D("10"),
        min_spread_between_orders=D("0.005"),
        max_open_orders=7,
        max_executed_open_orders=2,
        triple_barrier_config=TripleBarrierConfig(
            take_profit=D("0.01"),
            stop_loss=D("0.05"),
        ),
        custom_info={
            "cap_aware_reservation_enabled": True,
            "planned_grid_levels": 7,
            "quote_per_level": "12.1544",
            "financial_reservation": "24.3088",
        },
    )
    rule = TradingRule(
        trading_pair="DOT-USDT",
        min_order_size=D("0.0001"),
        min_notional_size=D("1"),
        min_price_increment=D("0.01"),
        min_base_amount_increment=D("0.0001"),
    )

    levels, quote, _grid_range = GridExecutor.level_sizing(
        cfg,
        rule,
        D("99.9"),
    )

    assert levels == 7
    assert quote == D("12.1544")


def test_feature_off_preserves_legacy_gridexecutor_level_sizing():
    cfg = GridExecutorConfig(
        id="legacy",
        timestamp=1,
        connector_name="kraken",
        trading_pair="DOT-USD",
        start_price=D("1"),
        end_price=D("1.2"),
        limit_price=D("0.95"),
        side=TradeType.BUY,
        total_amount_quote=D("205"),
        min_order_amount_quote=D("10"),
        min_spread_between_orders=D("0.005"),
        max_open_orders=25,
        max_executed_open_orders=None,
        triple_barrier_config=TripleBarrierConfig(
            take_profit=D("0.01"),
            stop_loss=D("0.05"),
        ),
        custom_info={"planned_grid_levels": 25},
    )
    rule = TradingRule(
        trading_pair="DOT-USD",
        min_order_size=D("0.001"),
        min_notional_size=D("1"),
        min_price_increment=D("0.0001"),
        min_base_amount_increment=D("0.001"),
    )

    levels, quote, _ = GridExecutor.level_sizing(cfg, rule, D("1.1"))

    assert levels == 19
    assert quote == D("10.7888")


@pytest.mark.parametrize("portfolio", [
    D("425"),
    D("1000"),
    D("5000"),
    D("20000"),
    D("50000"),
])
@pytest.mark.parametrize("cap", [1, 2, 3, 4, 7, 100, None])
def test_production_allocation_matrix_reservation_never_exceeds_theoretical(
    portfolio, cap
):
    ctrl = ready(bitget_config, "USDT", portfolio)
    allocation = ctrl.dynamic_slot_manager.calculate_optimal_allocation(
        available_balance=portfolio,
        min_order_amount=D(str(ctrl.config.min_order_amount_quote)),
        preferred_grids=ctrl.config.num_grids,
        max_coins=ctrl.max_simultaneous_coins,
        current_regime="CHOP",
    )
    plan = calculate_grid_plan(
        total_amount_quote=allocation.capital_per_coin,
        min_order_amount_quote=ctrl.config.min_order_amount_quote,
        min_notional_size=D("1"),
        min_base_amount_increment=D("0.0001"),
        min_price_increment=D("0.01"),
        start_price=D("96"),
        end_price=D("104"),
        min_spread_between_orders=D("0.005"),
        price=D("100"),
        planned_levels=allocation.num_grids,
        buy_cap=cap,
    )

    assert plan.financial_reservation <= plan.theoretical_grid_budget
    assert plan.executable_buy_levels == min(
        plan.level_count,
        cap if cap is not None else plan.level_count,
    )
    assert plan.level_count >= 3
    assert sum(plan.level_quote_amounts) <= plan.theoretical_grid_budget
