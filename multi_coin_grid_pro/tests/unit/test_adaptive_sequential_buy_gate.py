"""Regression tests for generic adaptive sequential BUY gating."""
from types import SimpleNamespace
from unittest.mock import Mock

from hummingbot.strategy_v2.models.executors import TrackedOrder
from multi_coin_grid_pro.tests.unit.test_min_viable_grid_live import _executor


def _adaptive_executor(cap=2, **custom_overrides):
    custom = {
        "adaptive_buy_enabled": True,
        "adaptive_buy_start_number": 2,
        "adaptive_buy_recheck_interval_seconds": 30,
        "adaptive_buy_max_defer_seconds": 300,
        "adaptive_buy_open_recheck_seconds": 30,
    }
    custom.update(custom_overrides)
    executor, _levels = _executor("65", open_order_cap=cap, custom_info=custom)
    executor.config.max_orders_per_batch = 2
    executor._filter_levels_by_activation_bounds = Mock(return_value=executor.grid_levels)
    executor._sort_levels_by_proximity = Mock(return_value=executor.grid_levels)
    executor._close_price_unreliable = Mock(return_value=False)
    executor.update_grid_levels()
    return executor, executor.grid_levels


def test_adaptive_gate_selects_only_one_initial_buy_and_blocks_next_tick():
    executor, _levels = _adaptive_executor()

    first = executor.get_open_orders_to_create()
    assert len(first) == 1

    first[0].active_open_order = TrackedOrder(order_id="BUY-1")
    executor.update_grid_levels()

    assert executor.get_open_orders_to_create() == []


def test_unconfigured_adaptive_gate_preserves_existing_batch_behavior():
    executor, _levels = _executor("65", open_order_cap=2)
    executor._filter_levels_by_activation_bounds = Mock(return_value=executor.grid_levels)
    executor._sort_levels_by_proximity = Mock(return_value=executor.grid_levels)
    executor._close_price_unreliable = Mock(return_value=False)
    executor.update_grid_levels()

    assert len(executor.get_open_orders_to_create()) == 2


def test_partial_buy_one_still_blocks_buy_two():
    executor, _levels = _adaptive_executor()
    first_level = executor.grid_levels[0]
    first_level.active_open_order = TrackedOrder(order_id="BUY-1")
    first_level.active_open_order.order = SimpleNamespace(
        creation_timestamp=1.0,
        executed_amount_base=0.1,
        is_filled=False,
        is_cancelled=False,
        is_failure=False,
    )
    executor.update_grid_levels()

    assert executor.get_open_orders_to_create() == []


def _controller_for(executor, decision="ALLOW", reason="ADAPTIVE_BUY_QUALITY_PASS"):
    controller = Mock()
    controller.evaluate_adaptive_buy.return_value = {"decision": decision, "reason_code": reason}
    executor.config.controller_id = "main"
    executor._strategy.controllers = {"main": controller}
    return controller


def _set_clock(executor, timestamp):
    from unittest.mock import PropertyMock

    type(executor._strategy).current_timestamp = PropertyMock(return_value=timestamp)


def _prepare_buy_two(executor, level_id="L0"):
    executor._executed_open_order_ids = {"BUY-1"}
    executor._filled_orders = [{
        "trade_type": "BUY",
        "client_order_id": "BUY-1",
        "executed_amount_base": "0.1",
        "executed_amount_quote": "10.8255",
        "order_fills": {"F1": {"fill_timestamp": 1234567000000}},
    }]
    executor.update_grid_levels()


def test_controller_allow_authorizes_exactly_one_buy_two():
    executor, levels = _adaptive_executor()
    _prepare_buy_two(executor)
    controller = _controller_for(executor)

    selected = executor.get_open_orders_to_create()
    assert len(selected) == 1
    assert executor._adaptive_buy_authorization["buy_number"] == 2
    assert executor._adaptive_buy_authorization["level_id"] == selected[0].id

    executor._buy_book_ready = Mock(return_value=True)
    executor._get_open_order_candidate = Mock(return_value=SimpleNamespace(
        amount=0.1,
        price=selected[0].price,
        order_side=selected[0].side,
    ))
    executor.adjust_order_candidates = Mock()
    executor.connectors["bitget"].quantize_order_price = Mock(return_value=selected[0].price)
    executor._colliding_open_buy_order_id = Mock(return_value=None)
    executor._validated_place_order = Mock(return_value="BUY-2")
    executor.adjust_and_place_open_order(selected[0])

    executor._validated_place_order.assert_called_once()
    assert executor._adaptive_buy_order_numbers["BUY-2"] == 2
    assert executor._adaptive_buy_authorization is None
    assert controller.evaluate_adaptive_buy.call_count == 1


def test_defer_then_recovery_uses_single_deadline_and_bounded_interval():
    executor, _levels = _adaptive_executor()
    _prepare_buy_two(executor)
    controller = _controller_for(executor, "DEFER", "FRESHNESS_TEMPORARY")

    assert executor.get_open_orders_to_create() == []
    assert controller.evaluate_adaptive_buy.call_count == 1
    assert executor.get_open_orders_to_create() == []
    assert controller.evaluate_adaptive_buy.call_count == 1

    _set_clock(executor, 1234567920)
    controller.evaluate_adaptive_buy.return_value = {"decision": "ALLOW", "reason_code": "RECOVERED"}
    assert len(executor.get_open_orders_to_create()) == 1
    assert controller.evaluate_adaptive_buy.call_count == 2
    state = executor._adaptive_buy_gate_states["2"]
    assert state["first_defer_at"] == 1234567890
    assert state["decision"] == "ALLOW"


def test_defer_timeout_blocks_without_switching_to_another_level():
    executor, _levels = _adaptive_executor()
    _prepare_buy_two(executor)
    controller = _controller_for(executor, "DEFER", "MARKET_TEMPORARY")
    assert executor.get_open_orders_to_create() == []
    first_level = executor._adaptive_buy_gate_states["2"]["level_id"]

    _set_clock(executor, 1234568191)
    assert executor.get_open_orders_to_create() == []
    state = executor._adaptive_buy_gate_states["2"]
    assert state["decision"] == "BLOCK"
    assert state["reason_code"] == "ADAPTIVE_BUY_DEFER_EXPIRED"
    assert state["level_id"] == first_level
    assert controller.evaluate_adaptive_buy.call_count == 1


def test_old_allow_cannot_be_reused_after_clock_advance():
    executor, levels = _adaptive_executor()
    _prepare_buy_two(executor)
    _controller_for(executor)
    selected = executor.get_open_orders_to_create()
    _set_clock(executor, 1234567892)

    assert executor._consume_adaptive_buy_authorization(selected[0], 2) is False


def test_missing_controller_defers_and_callback_exception_is_fail_closed():
    executor, _levels = _adaptive_executor()
    _prepare_buy_two(executor)
    executor.config.controller_id = "missing"
    executor._strategy.controllers = {}
    assert executor.get_open_orders_to_create() == []
    assert executor._adaptive_buy_gate_states["2"]["reason_code"] == "ADAPTIVE_BUY_CONTROLLER_UNAVAILABLE"

    executor._strategy.controllers = {"missing": Mock()}
    executor._strategy.controllers["missing"].evaluate_adaptive_buy.side_effect = RuntimeError("boom")
    _set_clock(executor, 1234567921)
    assert executor.get_open_orders_to_create() == []
    assert executor._adaptive_buy_gate_states["2"]["reason_code"] == "ADAPTIVE_BUY_EVALUATION_ERROR"


def test_terminal_partial_fill_counts_as_executed_buy_and_allows_next_candidate():
    executor, _levels = _adaptive_executor(cap=2)
    _prepare_buy_two(executor)
    executor._executed_open_order_ids = {"BUY-1"}
    executor._retired_open_order_ids = {"BUY-1"}
    executor._retired_open_orders["BUY-1"] = TrackedOrder(order_id="BUY-1")
    controller = _controller_for(executor)

    assert len(executor.get_open_orders_to_create()) == 1
    assert controller.evaluate_adaptive_buy.call_args.args[0]["buy_number"] == 2


def test_active_partial_buy_supplies_first_fill_timestamp_without_filled_snapshot():
    executor, _levels = _adaptive_executor(cap=2)
    order = TrackedOrder(order_id="BUY-1")
    order.order = Mock()
    order.order.to_json.return_value = {
        "client_order_id": "BUY-1",
        "trade_type": "BUY",
        "executed_amount_base": "0.1",
        "order_fills": {"F1": {"fill_timestamp": 1234567000000}},
    }
    executor.grid_levels[0].active_open_order = order
    executor._filled_orders = []
    executor._executed_open_order_ids = {"BUY-1"}

    assert executor._adaptive_buy_first_fill_timestamp() == 1234567000.0


def test_canceled_unfilled_buy_without_execution_keeps_sequential_slot_blocked():
    executor, _levels = _adaptive_executor(cap=2)
    canceled = TrackedOrder(order_id="BUY-1")
    executor.grid_levels[0].active_open_order = canceled
    executor._retired_open_order_ids = {"BUY-1"}
    executor.update_grid_levels()

    assert executor.get_open_orders_to_create() == []
    assert executor._buy_cap_counts() == (0, 1, 1)


def test_cap_one_never_selects_buy_two():
    executor, _levels = _adaptive_executor(cap=1)
    _prepare_buy_two(executor)
    _controller_for(executor)

    assert executor.get_open_orders_to_create() == []


def test_cap_three_and_four_reassess_each_number_independently():
    for cap, expected_number in ((3, 3), (4, 4)):
        executor, _levels = _adaptive_executor(cap=cap)
        executor._executed_open_order_ids = {f"BUY-{i}" for i in range(1, cap)}
        controller = _controller_for(executor)
        selected = executor.get_open_orders_to_create()
        assert len(selected) == 1
        request = controller.evaluate_adaptive_buy.call_args.args[0]
        assert request["buy_number"] == expected_number
        assert str(expected_number) in executor._adaptive_buy_gate_states


def test_restart_restores_block_per_buy_without_cross_level_bypass():
    custom = {
        "adaptive_buy_enabled": True,
        "adaptive_buy_start_number": 2,
        "adaptive_buy_recheck_interval_seconds": 30,
        "adaptive_buy_max_defer_seconds": 300,
        "adaptive_buy_gate_states": {
            "2": {
                "buy_number": 2,
                "decision": "BLOCK",
                "reason_code": "MTF_PROTECTION_BLOCK",
                "level_id": "L0",
            }
        },
        "executed_open_order_ids": ["BUY-1"],
    }
    executor, levels = _executor("65", open_order_cap=2, custom_info=custom)
    executor.config.max_orders_per_batch = 2
    executor._filter_levels_by_activation_bounds = Mock(return_value=levels)
    executor._sort_levels_by_proximity = Mock(return_value=list(levels))
    executor._close_price_unreliable = Mock(return_value=False)
    _controller_for(executor)

    assert executor.get_open_orders_to_create() == []
    assert executor._adaptive_buy_gate_states["2"]["level_id"] == "L0"


def test_open_additional_buy_recheck_cancels_only_on_block_and_dedupes():
    executor, _levels = _adaptive_executor()
    _prepare_buy_two(executor)
    controller = _controller_for(executor, "BLOCK", "FALLING_KNIFE")
    order = TrackedOrder(order_id="BUY-2")
    order.order = SimpleNamespace(is_filled=False, is_pending_cancel_confirmation=False)
    executor.grid_levels[0].active_open_order = order
    executor._adaptive_buy_order_numbers["BUY-2"] = 2
    executor._strategy.cancel = Mock()
    executor.update_grid_levels()

    writer = Mock()
    executor._decision_telemetry = writer
    executor._review_adaptive_open_buys()
    executor._strategy.cancel.assert_called_once_with(
        connector_name="bitget", trading_pair="SOL-USDT", order_id="BUY-2"
    )
    assert "BUY-2" in executor._adaptive_buy_cancel_requested_ids
    executor._review_adaptive_open_buys()
    assert executor._strategy.cancel.call_count == 1
    assert controller.evaluate_adaptive_buy.call_count == 1

    executor.process_order_canceled_event(
        None, executor.connectors["bitget"], SimpleNamespace(order_id="BUY-2")
    )
    terminal_event = next(
        call.args[0]
        for call in writer.emit.call_args_list
        if call.args[0].event_type == "BUY_ORDER_CANCEL_CONFIRMED"
    )
    assert terminal_event.reason_code == "ADAPTIVE_BUY_RECHECK_BLOCK"
    assert "BUY-2" not in executor._adaptive_buy_cancel_requested_ids


def test_open_additional_buy_defer_does_not_cancel_or_replace_order():
    executor, _levels = _adaptive_executor()
    _prepare_buy_two(executor)
    _controller_for(executor, "DEFER", "STALE_MARKET_DATA")
    order = TrackedOrder(order_id="BUY-2")
    order.order = SimpleNamespace(is_filled=False, is_pending_cancel_confirmation=False)
    executor.grid_levels[0].active_open_order = order
    executor._adaptive_buy_order_numbers["BUY-2"] = 2
    executor._strategy.cancel = Mock()
    executor.update_grid_levels()

    executor._review_adaptive_open_buys()
    executor._strategy.cancel.assert_not_called()
    assert executor.grid_levels[0].active_open_order.order_id == "BUY-2"


def test_open_buy_recheck_never_touches_sell_levels():
    executor, _levels = _adaptive_executor()
    _prepare_buy_two(executor)
    _controller_for(executor, "BLOCK", "MTF_BLOCK")
    sell = TrackedOrder(order_id="SELL-1")
    sell.order = SimpleNamespace(is_filled=False, is_pending_cancel_confirmation=False)
    executor.grid_levels[0].active_close_order = sell
    executor._adaptive_buy_order_numbers["SELL-1"] = 2
    executor._strategy.cancel = Mock()
    executor.update_grid_levels()

    executor._review_adaptive_open_buys()
    executor._strategy.cancel.assert_not_called()


def _adaptive_request(**overrides):
    request = {
        "executor_id": "executor-2",
        "connector_name": "bitget",
        "trading_pair": "SOL-USDT",
        "buy_number": 2,
        "level_id": "L1",
        "candidate_price": "105",
        "candidate_amount_quote": "20",
        "first_buy_fill_timestamp": 1234567800.0,
        "executed_buy_order_count": 1,
        "configured_cap": 2,
        "financial_reservation": "40",
        "entry_bucket_limit_quote": "42",
        "entry_bucket_available_after": "2",
        "quote_per_level": "20",
        "planned_grid_levels": 6,
        "executable_buy_levels": 2,
        "buy_level_commitments": {"L0": "20", "L1": "20"},
        "position_size_quote": "20",
        "position_size_base": "0.2",
        "position_pnl_pct": "-0.001",
        "average_entry_price": "100",
        "effective_stop_loss_pct": "0.02",
    }
    request.update(overrides)
    return request


def _controller_for_live_evaluation():
    from multi_coin_grid_pro.tests.unit.test_capital_adaptive_risk import bitget_config, ready

    ctrl = ready(bitget_config, "USDT", 423)
    ctrl.active_coins["SOL-USDT"] = "executor-2"
    ctrl.pair_volumes["SOL-USDT"] = 2_000_000.0
    ctrl.pair_spreads["SOL-USDT"] = 0.0008
    ctrl.trend_calculator = Mock()
    ctrl.trend_calculator.get_trend.return_value = SimpleNamespace(
        current_price=105.0,
        candles=[object()],
        last_updated=float(ctrl.market_data_provider.time()),
    )
    ctrl.staleness_guard = Mock()
    ctrl.staleness_guard.is_data_fresh.return_value = SimpleNamespace(is_fresh=True, details="fresh")
    ctrl._evaluate_smart_entry_v2 = Mock(return_value={
        "allowed": True,
        "reason_code": None,
        "reason": "ok",
        "indicators": SimpleNamespace(
            rsi_14=45.0,
            atr_pct=0.8,
            wick_ratio=0.2,
            trend_1h_pct=0.2,
            trend_4h_pct=0.1,
            trend_24h_pct=1.0,
        ),
    })
    ctrl._check_multi_timeframe_buy = Mock(return_value=True)
    ctrl._check_multi_timeframe_buy_conditions = Mock(return_value=True)
    return ctrl


def test_controller_allows_buy_two_inside_existing_reservation_despite_low_bucket_headroom():
    ctrl = _controller_for_live_evaluation()
    result = ctrl.evaluate_adaptive_buy(_adaptive_request())

    assert result["decision"] == "ALLOW"
    assert result["incremental_exposure"] == "0"
    assert result["reservation"] == "40"
    assert result["smart_entry"]["allowed"] is True
    ctrl._evaluate_smart_entry_v2.assert_called_once_with(
        "SOL-USDT", side_effect_free=True, order_size_quote=20.0
    )
    ctrl._check_multi_timeframe_buy.assert_called_once_with("SOL-USDT")
    ctrl._check_multi_timeframe_buy_conditions.assert_called_once_with(
        "SOL-USDT", fail_open_on_error=False
    )


def test_controller_defers_stale_data_and_mtf_rejection():
    ctrl = _controller_for_live_evaluation()
    ctrl.staleness_guard.is_data_fresh.return_value = SimpleNamespace(
        is_fresh=False, details="stale orderbook"
    )
    assert ctrl.evaluate_adaptive_buy(_adaptive_request())["decision"] == "DEFER"

    ctrl = _controller_for_live_evaluation()
    ctrl._check_multi_timeframe_buy.return_value = False
    result = ctrl.evaluate_adaptive_buy(_adaptive_request())
    assert result["decision"] == "DEFER"
    assert result["reason_code"] == "MTF_PROTECTION_BLOCK"


def test_controller_blocks_ownership_cap_and_commitment_errors():
    ctrl = _controller_for_live_evaluation()
    assert ctrl.evaluate_adaptive_buy(_adaptive_request(executor_id="other"))["decision"] == "BLOCK"
    assert ctrl.evaluate_adaptive_buy(_adaptive_request(buy_number=3, configured_cap=2))["decision"] == "BLOCK"
    assert ctrl.evaluate_adaptive_buy(_adaptive_request(
        candidate_amount_quote="21", buy_level_commitments={"L1": "20"}
    ))["decision"] == "BLOCK"


def test_adaptive_buy_yaml_opt_in_is_bitget_only():
    from multi_coin_grid_pro.config.config_manager import ConfigManager
    from multi_coin_grid_pro.controllers.multi_coin_grid_config import MultiCoinGridConfig
    from multi_coin_grid_pro.spot_bitget.config_manager import SpotGridBitgetConfigManager
    from multi_coin_grid_pro.spot_bitget.config_schema import SpotGridBitgetConfig
    from multi_coin_grid_pro.spot_okx.config_manager import SpotGridOKXConfigManager
    from multi_coin_grid_pro.spot_okx.config_schema import SpotGridOKXConfig

    bitget = SpotGridBitgetConfig(**{
        **SpotGridBitgetConfigManager().load_config(), "telegram": {}
    })
    assert bitget.adaptive_buy_enabled is True
    assert bitget.adaptive_buy_start_number == 2
    assert bitget.adaptive_buy_recheck_interval_seconds == 30
    assert bitget.adaptive_buy_max_defer_seconds == 300

    kraken_configs = [
        ConfigManager().load_config("spot_grid_kraken_eur"),
        ConfigManager().load_config("spot_grid_kraken_usd"),
    ]
    okx = SpotGridOKXConfig(**{
        **SpotGridOKXConfigManager().load_config(), "telegram": {}
    })
    assert okx.adaptive_buy_enabled is False
    for raw in kraken_configs:
        cfg = MultiCoinGridConfig(**{**raw, "telegram": {}})
        assert cfg.adaptive_buy_enabled is False


def test_controller_defers_without_fill_timestamp_and_smart_entry_rejection():
    ctrl = _controller_for_live_evaluation()
    result = ctrl.evaluate_adaptive_buy(_adaptive_request(first_buy_fill_timestamp=None))
    assert result["decision"] == "DEFER"
    assert result["reason_code"] == "ADAPTIVE_BUY_FILL_TIME_UNAVAILABLE"

    ctrl = _controller_for_live_evaluation()
    ctrl._evaluate_smart_entry_v2.return_value = {
        "allowed": False,
        "reason_code": "ACCEL_FALLING_KNIFE",
        "reason": "falling knife",
        "indicators": SimpleNamespace(
            rsi_14=45.0, atr_pct=0.8, wick_ratio=0.2,
            trend_1h_pct=-2.0, trend_4h_pct=1.0, trend_24h_pct=3.0,
        ),
    }
    result = ctrl.evaluate_adaptive_buy(_adaptive_request())
    assert result["decision"] == "DEFER"
    assert result["reason_code"] == "SMART_ENTRY_ACCEL_FALLING_KNIFE"


def test_batch_size_one_still_does_not_bypass_open_buy_guard():
    executor, _levels = _adaptive_executor()
    executor.config.max_orders_per_batch = 1
    assert len(executor.get_open_orders_to_create()) == 1
    executor.grid_levels[0].active_open_order = TrackedOrder(order_id="BUY-1")
    executor.update_grid_levels()
    assert executor.get_open_orders_to_create() == []


def test_late_fill_after_adaptive_cancel_is_recorded_once_without_new_order():
    executor, _levels = _adaptive_executor()
    _prepare_buy_two(executor)
    _controller_for(executor, "BLOCK", "MTF_BLOCK")
    order = TrackedOrder(order_id="BUY-2")
    order.order = SimpleNamespace(is_filled=False, is_pending_cancel_confirmation=False)
    executor.grid_levels[0].active_open_order = order
    executor._adaptive_buy_order_numbers["BUY-2"] = 2
    executor._strategy.cancel = Mock()
    executor._order_belongs_to_this_executor = Mock(return_value=True)
    executor.update_tracked_orders_with_order_id = Mock()
    executor.update_grid_levels()

    executor._review_adaptive_open_buys()
    executor.process_order_filled_event(None, executor.connectors["bitget"], SimpleNamespace(
        timestamp=1234567890,
        order_id="BUY-2",
        trading_pair="SOL-USDT",
        trade_type=executor.config.side,
        price=100,
        amount=0.1,
        exchange_trade_id="late-buy-2",
    ))
    assert "BUY-2" in executor._executed_open_order_ids
    assert executor.get_open_orders_to_create() == []
    assert executor._strategy.cancel.call_count == 1


def test_gate_decision_is_persisted_as_telemetry_and_compact_custom_state():
    executor, _levels = _adaptive_executor()
    _prepare_buy_two(executor)
    _controller_for(executor)
    writer = Mock()
    executor._decision_telemetry = writer

    selected = executor.get_open_orders_to_create()
    assert len(selected) == 1
    event = next(
        call.args[0]
        for call in writer.emit.call_args_list
        if call.args[0].event_type == "ADAPTIVE_BUY_GATE"
    )
    assert event.details_json
    details = __import__("json").loads(event.details_json)
    assert details["buy_number"] == 2
    assert details["decision"] == "ALLOW"

    persisted = executor.get_custom_info()
    assert persisted["adaptive_buy_gate_states"]["2"]["decision"] == "ALLOW"
    assert persisted["adaptive_buy_gate_states"]["2"]["level_id"] == selected[0].id


def test_custom_info_persists_adaptive_state_into_config_for_restart():
    executor, _levels = _adaptive_executor()
    executor._executed_open_order_ids = {"BUY-1"}
    executor._retired_open_order_ids = {"BUY-OLD"}
    executor._open_order_submission_sequence = {"BUY-1": 1}
    executor._adaptive_buy_gate_states = {
        "2": {"decision": "DEFER", "reason_code": "TEMPORARY", "level_id": "L1"}
    }
    executor._adaptive_buy_order_numbers = {"BUY-1": 1}
    executor._adaptive_buy_fill_timestamps = {"BUY-1": 1234567890.0}
    executor._adaptive_buy_cancel_requested_ids = {"BUY-2"}

    snapshot = executor.get_custom_info()
    config_info = executor.config.custom_info
    assert config_info["adaptive_buy_gate_states"] == snapshot["adaptive_buy_gate_states"]
    assert config_info["executed_open_order_ids"] == ["BUY-1"]
    assert config_info["adaptive_buy_order_numbers"] == {"BUY-1": 1}
    assert config_info["adaptive_buy_fill_timestamps"] == {"BUY-1": 1234567890.0}
    assert config_info["adaptive_buy_cancel_requested_ids"] == ["BUY-2"]
