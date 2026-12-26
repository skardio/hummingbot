"""Regression tests: final-size exposure guard, risk equity, restart reconciliation, stale exposure."""
from datetime import datetime
from decimal import Decimal
from types import MethodType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest

from hummingbot.strategy_v2.models.base import RunnableStatus
from multi_coin_grid_pro.controllers.multi_coin_grid_config import MultiCoinGridConfig
from multi_coin_grid_pro.controllers.multi_coin_grid_controller import MultiCoinGridController
from multi_coin_grid_pro.core.risk_buckets import MarketMetrics
from multi_coin_grid_pro.risk.professional_risk_manager import PortfolioRisk
from multi_coin_grid_pro.utils.trend_calculator import TrendCalculator

CONTROLLER = "multi_coin_grid_pro.controllers.multi_coin_grid_controller"

D = Decimal


class FakeConnector:
    def __init__(self, balances=None, available=None, mids=None, rules=None, in_flight=None):
        self.balances = {k: D(str(v)) for k, v in (balances or {}).items()}
        self.available = {k: D(str(v)) for k, v in (available or {}).items()}
        self.mids = {k: D(str(v)) for k, v in (mids or {}).items()}
        self.trading_rules = rules if rules is not None else {}
        self.in_flight_orders = in_flight or {}

    def get_balance(self, ccy):
        return self.balances.get(ccy, D("0"))

    def get_available_balance(self, ccy):
        return self.available.get(ccy, self.balances.get(ccy, D("0")))

    def get_all_balances(self):
        return dict(self.balances)

    def get_mid_price(self, pair):
        if pair not in self.mids:
            raise KeyError(pair)
        return self.mids[pair]


def rule(min_size="0.0001", min_notional="5"):
    return SimpleNamespace(min_order_size=D(min_size), min_notional_size=D(min_notional))


def make_controller(reference="1000", per_coin="50.0", total="70.0", use_live=False, **extra):
    config = MultiCoinGridConfig(
        connector_name="kraken",
        quote_asset="USD",
        total_amount_quote=D("50000"),
        max_coins_to_monitor=5,
        min_24h_volume_eur=D("50000"),
        max_exposure_per_coin_pct=D(per_coin),
        max_total_exposure_pct=D(total),
        max_daily_loss_pct=3.0,
        min_order_amount_quote=D("10"),
        risk_reference_balance_quote=D(reference),
        risk_reference_use_live_balance=use_live,
        risk_max_daily_loss_pct=D("3"),
        risk_max_balance_per_trade_pct=D("100"),
        risk_max_total_open_risk_pct=D("100"),
        **extra,
    )
    provider = MagicMock()
    provider.time = Mock(return_value=datetime.now().timestamp())
    with patch('multi_coin_grid_pro.controllers.multi_coin_grid_controller.CoinDiscovery'), \
            patch('multi_coin_grid_pro.controllers.multi_coin_grid_controller.TrendCalculator'):
        ctrl = MultiCoinGridController(
            config=config, market_data_provider=provider, actions_queue=[],
            connectors={"kraken": AsyncMock()}, update_interval=10.0,
        )
    ctrl.trend_calculator = MagicMock()
    ctrl.event_logger = None
    ctrl.active_coin = None
    ctrl.total_exposure = D("0")
    ctrl.current_exposure_per_coin = {}
    ctrl._next_allocation_quote = None
    ctrl.executors_info = []
    ctrl.all_available_pairs = []
    ctrl.connector = FakeConnector(balances={"USD": 1000})
    return ctrl


def make_executor(eid, pair, status=RunnableStatus.RUNNING, size="0", pnl="0", fees="0", break_even="1",
                  close_order_ids=()):
    levels = {"OPEN_ORDER_PLACED": [], "CLOSE_ORDER_PLACED": [
        {"active_open_order": f"o-{c}", "active_close_order": c} for c in close_order_ids]}
    info = {"position_size_quote": D(size), "position_pnl_quote": D(pnl), "position_fees_quote": D(fees),
            "break_even_price": D(break_even), "levels_by_state": levels}
    return SimpleNamespace(
        id=eid, status=status, is_active=status in (RunnableStatus.RUNNING, RunnableStatus.NOT_STARTED),
        is_done=status == RunnableStatus.TERMINATED, custom_info=info,
        config=SimpleNamespace(trading_pair=pair),
    )


class TestFinalSizeGuard:
    def test_quality_multiplier_125_is_checked_on_final_amount(self):
        ctrl = make_controller(reference="1000")  # per-coin limit 500
        spy = MagicMock(wraps=ctrl._check_position_limits)
        ctrl._check_position_limits = spy
        ctrl.trend_calculator.get_trend = MagicMock(return_value=None)
        pre_multiplier = D("450")
        final = pre_multiplier * D("1.25")  # 562.5 > 500
        assert ctrl._create_grid_action("AAA-USD", final) is None
        spy.assert_called_once_with("AAA-USD", requested_allocation=final)
        ctrl.trend_calculator.get_trend.assert_not_called()

    def test_amount_within_limit_after_multiplier_reaches_grid_construction(self):
        ctrl = make_controller(reference="1000")
        ctrl._check_position_limits = MagicMock(wraps=ctrl._check_position_limits)
        ctrl.trend_calculator.get_trend = MagicMock(return_value=None)
        final = D("400") * D("1.25")  # exactly 500
        ctrl._create_grid_action("AAA-USD", final)
        ctrl.trend_calculator.get_trend.assert_called()

    def test_primary_and_secondary_paths_have_no_unguarded_create_call(self):
        import inspect
        source = inspect.getsource(MultiCoinGridController.determine_executor_actions)
        assert source.count("self._create_grid_action(") == 2
        assert "_check_position_limits(" not in source  # guard lives in _create_grid_action only


class TestRiskEquity:
    def test_free_quote_only(self):
        ctrl = make_controller()
        equity, reason = ctrl._calculate_risk_equity()
        assert equity == D("1000"), reason

    def test_open_grid_with_reserved_quote_has_no_inventory(self):
        ctrl = make_controller()
        ctrl.connector = FakeConnector(balances={"USD": 1000}, available={"USD": 600})
        ctrl.executors_info = [make_executor("e1", "AAA-USD")]
        assert ctrl._calculate_risk_equity()[0] == D("1000")

    def test_filled_inventory_is_valued_at_mark(self):
        ctrl = make_controller()
        ctrl.connector = FakeConnector(balances={"USD": 400})
        # 60 base bought at 10, now marked 11 -> pnl +60
        ctrl.executors_info = [make_executor("e1", "AAA-USD", size="600", pnl="60", break_even="10")]
        assert ctrl._calculate_risk_equity()[0] == D("1060")

    def test_multiple_positions_are_summed(self):
        ctrl = make_controller()
        ctrl.connector = FakeConnector(balances={"USD": 300})
        ctrl.executors_info = [
            make_executor("e1", "AAA-USD", size="300", break_even="10"),
            make_executor("e2", "BBB-USD", size="200", pnl="-20", break_even="2"),
        ]
        assert ctrl._calculate_risk_equity()[0] == D("780")

    def test_partial_close_fill_is_not_double_counted(self):
        ctrl = make_controller()
        ctrl.connector = FakeConnector(
            balances={"USD": 400},
            in_flight={"close-1": SimpleNamespace(executed_amount_base=D("10"))})
        ctrl.executors_info = [make_executor(
            "e1", "AAA-USD", size="600", break_even="10", close_order_ids=("close-1",))]
        assert ctrl._calculate_risk_equity()[0] == D("900")  # 400 + 600 - 10 * 10

    def test_unknown_close_order_fails_closed(self):
        ctrl = make_controller()
        ctrl.connector = FakeConnector(balances={"USD": 400})
        ctrl.executors_info = [make_executor(
            "e1", "AAA-USD", size="600", break_even="10", close_order_ids=("missing",))]
        equity, reason = ctrl._calculate_risk_equity()
        assert equity is None and "missing" in reason

    def test_shutting_down_executor_is_excluded_as_safe_lower_bound(self):
        ctrl = make_controller()
        ctrl.connector = FakeConnector(balances={"USD": 400})
        ctrl.executors_info = [make_executor("e1", "AAA-USD", RunnableStatus.SHUTTING_DOWN, size="600")]
        assert ctrl._calculate_risk_equity()[0] == D("400")

    @pytest.mark.parametrize("balance", [0, -1])
    def test_missing_quote_balance_fails_closed(self, balance):
        ctrl = make_controller()
        ctrl.connector = FakeConnector(balances={"USD": balance})
        assert ctrl._calculate_risk_equity()[0] is None

    def test_connector_error_fails_closed(self):
        ctrl = make_controller()
        ctrl.connector = MagicMock()
        ctrl.connector.get_balance.side_effect = RuntimeError("boom")
        assert ctrl._calculate_risk_equity()[0] is None


class TestDailyLossUsesEquity:
    def _allowed(self, ctrl):
        return ctrl._professional_risk_allows("AAA-USD")

    def test_inventory_is_part_of_the_denominator(self):
        ctrl = make_controller()
        ctrl.connector = FakeConnector(balances={"USD": 400})
        ctrl.executors_info = [make_executor("e1", "BBB-USD", size="600", break_even="10")]
        ctrl.risk_manager._daily_realised_pnl_quote = D("-12")
        # quote-only: -12/400 = -3% (blocked); equity based: -12/1000 = -1.2% (allowed)
        assert self._allowed(ctrl) is True

    def test_loss_beyond_three_percent_of_equity_blocks(self):
        ctrl = make_controller()
        ctrl.connector = FakeConnector(balances={"USD": 400})
        ctrl.executors_info = [make_executor("e1", "BBB-USD", size="600", break_even="10")]
        ctrl.risk_manager._daily_realised_pnl_quote = D("-31")
        assert self._allowed(ctrl) is False

    def test_missing_equity_blocks_entries(self):
        ctrl = make_controller()
        ctrl.connector = FakeConnector(balances={"USD": 0})
        assert self._allowed(ctrl) is False
        assert ctrl._build_portfolio_risk() is None

    def test_portfolio_risk_carries_equity_and_fraction(self):
        ctrl = make_controller()
        ctrl.risk_manager._daily_realised_pnl_quote = D("-10")
        risk = ctrl._build_portfolio_risk()
        assert isinstance(risk, PortfolioRisk)
        assert risk.total_equity == D("1000")
        assert risk.daily_pnl_pct == pytest.approx(-0.01)


class TestStartupReconciliation:
    def test_clean_account_passes_and_is_sticky(self):
        ctrl = make_controller()
        assert ctrl._startup_exposure_gate() is True
        ctrl.connector = FakeConnector(balances={"USD": 1000, "AAA": 50}, mids={"AAA-USD": 100},
                                       rules={"AAA-USD": rule()})
        assert ctrl._startup_exposure_gate() is True  # already reconciled for this session

    def test_untracked_open_orders_block(self):
        ctrl = make_controller()
        ctrl.connector = FakeConnector(balances={"USD": 1000}, available={"USD": 700})
        assert ctrl._startup_exposure_gate() is False
        assert "locked" in ctrl._startup_block_reason

    def test_acknowledged_locked_quote_passes(self):
        ctrl = make_controller(startup_reconcile_ack_locked_quote=D("300"))
        ctrl.connector = FakeConnector(balances={"USD": 1000}, available={"USD": 700})
        assert ctrl._startup_exposure_gate() is True

    def test_untracked_inventory_blocks(self):
        ctrl = make_controller()
        ctrl.connector = FakeConnector(balances={"USD": 900, "AAA": 2}, mids={"AAA-USD": 50},
                                       rules={"AAA-USD": rule()})
        assert ctrl._startup_exposure_gate() is False
        assert "AAA" in ctrl._startup_block_reason

    def test_acknowledged_asset_is_ignored(self):
        ctrl = make_controller(startup_reconcile_ack_assets=["aaa"])
        ctrl.connector = FakeConnector(balances={"USD": 900, "AAA": 2}, mids={"AAA-USD": 50},
                                       rules={"AAA-USD": rule()})
        assert ctrl._startup_exposure_gate() is True

    def test_dust_below_min_order_size_is_ignored_without_price(self):
        ctrl = make_controller()
        ctrl.connector = FakeConnector(balances={"USD": 900, "AAA": "0.00001"},
                                       rules={"AAA-USD": rule(min_size="0.001")})
        assert ctrl._startup_exposure_gate() is True

    def test_value_below_min_notional_is_ignored(self):
        ctrl = make_controller()
        ctrl.connector = FakeConnector(balances={"USD": 900, "AAA": 1}, mids={"AAA-USD": 2},
                                       rules={"AAA-USD": rule(min_notional="5")})
        assert ctrl._startup_exposure_gate() is True

    @pytest.mark.parametrize(
        "asset,amount,mid,min_size,min_notional",
        [
            ("BGB", "1", "0.71", "0.0001", "1"),
            ("NEAR", "0.02", "5", "0.001", "1"),
            ("ONDO", "0.001", "0.50", "0.0001", "1"),
        ],
    )
    def test_bitget_dust_balances_do_not_block(self, asset, amount, mid, min_size, min_notional):
        ctrl = make_controller()
        pair = f"{asset}-USD"
        ctrl.connector = FakeConnector(
            balances={"USD": 900, asset: amount},
            mids={pair: mid},
            rules={pair: rule(min_size=min_size, min_notional=min_notional)},
        )
        assert ctrl._startup_exposure_gate() is True

    def test_material_bitget_inventory_still_blocks(self):
        ctrl = make_controller()
        ctrl.connector = FakeConnector(
            balances={"USD": 900, "BGB": 2},
            mids={"BGB-USD": "0.71"},
            rules={"BGB-USD": rule(min_size="0.0001", min_notional="1")},
        )
        assert ctrl._startup_exposure_gate() is False
        assert "BGB" in ctrl._startup_block_reason

    def test_unpriceable_inventory_fails_closed(self):
        ctrl = make_controller()
        ctrl.connector = FakeConnector(balances={"USD": 900, "AAA": 5}, rules={"AAA-USD": rule()})
        assert ctrl._startup_exposure_gate() is False
        assert "AAA" in ctrl._startup_block_reason

    def test_asset_without_quote_pair_fails_closed(self):
        ctrl = make_controller()
        ctrl.connector = FakeConnector(balances={"USD": 900, "XYZ": 5})
        assert ctrl._startup_exposure_gate() is False
        assert "XYZ" in ctrl._startup_block_reason

    def test_missing_min_notional_rule_fails_closed(self):
        ctrl = make_controller()
        incomplete_rule = SimpleNamespace(min_order_size=D("0.001"))
        ctrl.connector = FakeConnector(
            balances={"USD": 900, "AAA": 1},
            mids={"AAA-USD": 2},
            rules={"AAA-USD": incomplete_rule},
        )
        assert ctrl._startup_exposure_gate() is False
        assert "AAA" in ctrl._startup_block_reason

    def test_missing_balances_block(self):
        ctrl = make_controller()
        ctrl.connector = FakeConnector(balances={})
        assert ctrl._startup_exposure_gate() is False

    def test_disabled_flag_skips_check(self):
        ctrl = make_controller(startup_reconcile_enabled=False)
        ctrl.connector = FakeConnector(balances={"USD": 1000}, available={"USD": 100})
        assert ctrl._startup_exposure_gate() is True

    def test_gate_is_rechecked_after_operator_clears_exposure(self):
        ctrl = make_controller()
        ctrl.connector = FakeConnector(balances={"USD": 1000}, available={"USD": 700})
        assert ctrl._startup_exposure_gate() is False
        ctrl._last_startup_check_ts = 0.0
        ctrl.connector = FakeConnector(balances={"USD": 1000})
        assert ctrl._startup_exposure_gate() is True

    def test_decision_loop_places_no_entries_while_blocked(self):
        ctrl = make_controller()
        ctrl._sync_risk_state = MagicMock()
        ctrl._check_professional_exit_signals = MagicMock(return_value=[])
        ctrl.time_based_filter = MagicMock()
        ctrl.connector = FakeConnector(balances={"USD": 1000}, available={"USD": 700})
        assert ctrl.determine_executor_actions() == []
        ctrl.time_based_filter.check_trading_permission.assert_not_called()


def startup_valuation_controller():
    ctrl = MultiCoinGridController.__new__(MultiCoinGridController)
    ctrl.config = SimpleNamespace(
        connector_name="bitget", quote_asset="USDT", max_price_age_ms=35000,
        startup_reconcile_enabled=True, startup_reconcile_ack_assets=[],
        startup_reconcile_ack_locked_quote=D("0"),
        startup_reconcile_locked_tolerance_quote=D("1"),
    )
    ctrl.connector = FakeConnector(
        balances={"USDT": 1000, "BGB": "0.47669034"},
        rules={"BGB-USDT": SimpleNamespace(
            trading_pair="BGB-USDT", min_order_size=D("0.0001"), min_notional_size=D("1"))},
    )
    ctrl.connector.get_mid_price = Mock(side_effect=ValueError("No order book exists"))
    ctrl.trend_calculator = SimpleNamespace(
        connector=ctrl.connector, base_connector=None,
        _last_price_cache={"BGB-USDT": (1.74, 990.0)},
    )
    ctrl.market_data_provider = SimpleNamespace(time=lambda: 1000.0)
    ctrl.active_coins = {}
    ctrl.budget_allocator = SimpleNamespace(total_reserved=D("0"))
    ctrl._startup_reconciled = False
    ctrl._startup_block_reason = ""
    ctrl._last_startup_check_ts = 0.0
    ctrl._log_startup_inventory_classification = Mock()
    return ctrl


class TestStartupTickerValuation:
    @pytest.fixture
    def ctrl(self):
        return startup_valuation_controller()

    def test_bgb_dust_uses_fresh_same_exchange_ticker(self, ctrl):
        assert ctrl._asset_inventory_quote("BGB") == D("0")
        evidence = ctrl._log_startup_inventory_classification.call_args
        assert evidence.args[2] == D("0.8294411916")
        assert evidence.kwargs["reason"] == "below_min_notional_size"
        assert ctrl._startup_exposure_gate() is True

    def test_material_btc_remains_blocked(self, ctrl):
        ctrl.connector.balances = {"USDT": D("1000"), "BTC": D("0.01")}
        ctrl.connector.trading_rules = {"BTC-USDT": SimpleNamespace(
            trading_pair="BTC-USDT", min_order_size=D("0.00001"), min_notional_size=D("5"))}
        ctrl.trend_calculator._last_price_cache = {"BTC-USDT": (70000.0, 990.0)}
        assert ctrl._asset_inventory_quote("BTC") == D("700.000")
        assert ctrl._startup_exposure_gate() is False
        assert "BTC: ~700.00 USDT" in ctrl._startup_block_reason

    @pytest.mark.parametrize("price", [0, -1, float("nan"), float("inf"), "invalid"])
    def test_invalid_ticker_price_fails_closed(self, ctrl, price):
        ctrl.trend_calculator._last_price_cache["BGB-USDT"] = (price, 990.0)
        assert ctrl._startup_exposure_gate() is False

    @pytest.mark.parametrize("timestamp", [964.999, 1000.001, float("nan"), float("inf"), None])
    def test_stale_future_or_invalid_ticker_timestamp_fails_closed(self, ctrl, timestamp):
        ctrl.trend_calculator._last_price_cache["BGB-USDT"] = (1.74, timestamp)
        assert ctrl._startup_exposure_gate() is False

    def test_freshness_boundary_is_in_seconds(self, ctrl):
        ctrl.trend_calculator._last_price_cache["BGB-USDT"] = (1.74, 965.0)
        assert ctrl._startup_exposure_gate() is True

    def test_missing_price_fails_closed(self, ctrl):
        ctrl.trend_calculator._last_price_cache.clear()
        assert ctrl._startup_exposure_gate() is False

    def test_wrong_pair_price_is_not_used(self, ctrl):
        ctrl.trend_calculator._last_price_cache = {"BGB-USD": (1.74, 990.0)}
        assert ctrl._startup_exposure_gate() is False

    def test_other_exchange_cache_is_not_used(self, ctrl):
        ctrl.trend_calculator.connector = FakeConnector()
        assert ctrl._startup_exposure_gate() is False

    def test_other_base_connector_cache_is_not_used(self, ctrl):
        ctrl.trend_calculator.base_connector = FakeConnector()
        assert ctrl._startup_exposure_gate() is False

    @pytest.mark.parametrize("field,value", [
        ("trading_pair", "BTC-USDT"),
        ("min_order_size", D("-1")),
        ("min_order_size", D("NaN")),
        ("min_notional_size", D("0")),
        ("min_notional_size", D("-1")),
        ("min_notional_size", D("NaN")),
        ("min_notional_size", None),
    ])
    def test_invalid_trading_rules_fail_closed(self, ctrl, field, value):
        setattr(ctrl.connector.trading_rules["BGB-USDT"], field, value)
        assert ctrl._startup_exposure_gate() is False

    def test_missing_trading_rules_fail_closed(self, ctrl):
        ctrl.connector.trading_rules.clear()
        assert ctrl._startup_exposure_gate() is False

    def test_invalid_notional_cannot_be_bypassed_by_small_quantity(self, ctrl):
        ctrl.connector.balances["BGB"] = D("0.00001")
        ctrl.connector.trading_rules["BGB-USDT"].min_notional_size = D("0")
        assert ctrl._startup_exposure_gate() is False

    def test_available_orderbook_remains_primary(self, ctrl):
        ctrl.connector.get_mid_price = Mock(return_value=D("3"))
        assert ctrl._asset_inventory_quote("BGB") == D("1.43007102")
        assert ctrl._startup_exposure_gate() is False

    def test_invalid_mid_uses_validated_ticker(self, ctrl):
        ctrl.connector.get_mid_price = Mock(return_value=D("NaN"))
        assert ctrl._startup_exposure_gate() is True


class TestStartupTickerLookupOutsidePool:
    """Wallet assets are valued via a bounded Bitget ticker lookup, independent of monitored_coins."""

    @pytest.fixture
    def ctrl(self):
        ctrl = startup_valuation_controller()
        ctrl.monitored_coins = ["ETH-USDT"]
        calculator = ctrl.trend_calculator
        calculator._last_price_cache = {}
        calculator._cache_prices = MethodType(TrendCalculator._cache_prices, calculator)
        ctrl.connector.get_last_traded_prices = AsyncMock(return_value={"BGB-USDT": 1.74})
        return ctrl

    async def _block_then_lookup(self, ctrl, wall_clock=995.0):
        scheduled = []
        with patch(f"{CONTROLLER}.safe_ensure_future", side_effect=lambda coro: scheduled.append(coro) or coro):
            assert ctrl._startup_exposure_gate() is False
        assert len(scheduled) == 1
        with patch("multi_coin_grid_pro.utils.trend_calculator.time.time", return_value=wall_clock):
            await scheduled[0]
        assert ctrl._startup_price_task is None

    @pytest.mark.asyncio
    async def test_bgb_dust_outside_pool_unblocks_after_lookup(self, ctrl):
        await self._block_then_lookup(ctrl)
        ctrl.connector.get_last_traded_prices.assert_awaited_once_with(["BGB-USDT"])
        assert ctrl._startup_exposure_gate() is True

    @pytest.mark.asyncio
    async def test_material_btc_outside_pool_stays_blocked(self, ctrl):
        ctrl.connector.balances = {"USDT": D("1000"), "BTC": D("0.01")}
        ctrl.connector.trading_rules = {"BTC-USDT": SimpleNamespace(
            trading_pair="BTC-USDT", min_order_size=D("0.00001"), min_notional_size=D("5"))}
        ctrl.connector.get_last_traded_prices = AsyncMock(return_value={"BTC-USDT": 70000.0})
        await self._block_then_lookup(ctrl)
        assert ctrl._startup_exposure_gate() is False
        assert "BTC: ~700.00 USDT" in ctrl._startup_block_reason

    @pytest.mark.asyncio
    @pytest.mark.parametrize("prices", [{}, {"BGB-USDT": 0}, {"BGB-USDT": -1}, {"BGB-USDT": float("nan")},
                                        {"BGB-USDT": float("inf")}, {"BGB-USDT": "invalid"}, {"BGB-USD": 1.74}])
    async def test_missing_or_invalid_ticker_stays_blocked(self, ctrl, prices):
        ctrl.connector.get_last_traded_prices = AsyncMock(return_value=prices)
        await self._block_then_lookup(ctrl)
        assert ctrl._startup_exposure_gate() is False

    @pytest.mark.asyncio
    async def test_stale_ticker_stays_blocked(self, ctrl):
        await self._block_then_lookup(ctrl, wall_clock=964.0)
        ctrl._last_startup_check_ts = 0.0
        assert ctrl._startup_exposure_gate() is False

    @pytest.mark.asyncio
    async def test_lookup_failure_stays_blocked_and_can_retry(self, ctrl):
        ctrl.connector.get_last_traded_prices = AsyncMock(side_effect=IOError("timeout"))
        await self._block_then_lookup(ctrl)
        ctrl._last_startup_check_ts = 0.0
        await self._block_then_lookup(ctrl)
        assert ctrl.connector.get_last_traded_prices.await_count == 2

    def test_invalid_rules_or_other_exchange_never_trigger_lookup(self, ctrl):
        ctrl.connector.trading_rules["BGB-USDT"].trading_pair = "BTC-USDT"
        with patch(f"{CONTROLLER}.safe_ensure_future") as schedule:
            assert ctrl._startup_exposure_gate() is False
            ctrl.connector.trading_rules["BGB-USDT"].trading_pair = "BGB-USDT"
            ctrl.config.connector_name = "kraken"
            ctrl._last_startup_check_ts = 0.0
            assert ctrl._startup_exposure_gate() is False
        schedule.assert_not_called()


class TestLiveReferencePreconditions:
    def test_reference_is_not_resolved_while_exposure_is_unreconciled(self):
        ctrl = make_controller(reference="50000", use_live=True)
        ctrl.connector = FakeConnector(balances={"USD": 1000}, available={"USD": 700})
        assert ctrl._ensure_risk_reference() is False
        assert ctrl.config.risk_reference_balance == D("50000")

    def test_reference_is_not_resolved_with_active_executors(self):
        ctrl = make_controller(reference="50000", use_live=True)
        ctrl.executors_info = [make_executor("e1", "AAA-USD", size="100", break_even="10")]
        assert ctrl._ensure_risk_reference() is False

    def test_reference_uses_total_quote_when_clean(self):
        ctrl = make_controller(reference="50000", use_live=True)
        assert ctrl._ensure_risk_reference() is True
        assert ctrl.config.risk_reference_balance == D("1000")

    def test_acknowledged_locked_quote_is_excluded_from_reference(self):
        ctrl = make_controller(reference="50000", use_live=True, startup_reconcile_ack_locked_quote=D("300"))
        ctrl.connector = FakeConnector(balances={"USD": 1000}, available={"USD": 700})
        assert ctrl._ensure_risk_reference() is True
        assert ctrl.config.risk_reference_balance == D("700")

    def test_bitget_yaml_is_capital_adaptive_without_a_nominal_reference(self):
        from multi_coin_grid_pro.spot_bitget.config_manager import SpotGridBitgetConfigManager
        data = SpotGridBitgetConfigManager().load_config()
        assert "risk_reference_balance_quote" not in data
        assert data.get("risk_reference_use_live_balance") is True


class TestStaleExposureReconciliation:
    def _track(self, ctrl, symbol="AAA-USD", eid="e1", amount="100"):
        ctrl._update_exposure_tracking(symbol, D(amount))
        ctrl.active_coins[symbol] = eid
        ctrl.risk_manager.register_open_trade(symbol=symbol, notional=D(amount), now=1.0)

    def _tick(self, ctrl, t):
        ctrl.market_data_provider.time = Mock(return_value=t)
        ctrl._reconcile_stale_exposure()

    def test_live_executor_keeps_exposure(self):
        ctrl = make_controller()
        self._track(ctrl)
        ctrl.executors_info = [make_executor("e1", "AAA-USD")]
        self._tick(ctrl, 1000.0)
        self._tick(ctrl, 5000.0)
        assert ctrl.total_exposure == D("100") and "AAA-USD" in ctrl.active_coins

    def test_shutting_down_executor_keeps_exposure(self):
        ctrl = make_controller()
        self._track(ctrl)
        ctrl.executors_info = [make_executor("e1", "AAA-USD", RunnableStatus.SHUTTING_DOWN)]
        self._tick(ctrl, 1000.0)
        self._tick(ctrl, 5000.0)
        assert ctrl.total_exposure == D("100")

    def test_absent_executor_within_grace_keeps_exposure(self):
        ctrl = make_controller()
        self._track(ctrl)
        self._tick(ctrl, 1000.0)
        self._tick(ctrl, 1060.0)  # grace is 120 s
        assert ctrl.total_exposure == D("100")

    def test_absent_executor_after_grace_releases_everything_once(self):
        ctrl = make_controller()
        self._track(ctrl)
        self._tick(ctrl, 1000.0)
        self._tick(ctrl, 1121.0)
        assert ctrl.total_exposure == D("0")
        assert ctrl.current_exposure_per_coin == {}
        assert "AAA-USD" not in ctrl.active_coins
        assert ctrl.risk_manager.total_open_notional == D("0")
        self._tick(ctrl, 1300.0)  # idempotent
        assert ctrl.total_exposure == D("0")

    @pytest.mark.parametrize(
        "executor_back,order_back,stale_poll,inventory_back,should_keep",
        [
            (False, False, False, False, False),
            (True, True, False, False, True),
            (False, True, False, False, True),
            (False, False, True, False, True),
            (False, False, False, True, True),
            (True, False, False, False, True),
        ],
    )
    def test_reconciled_cleanup_write_failure_rechecks_current_state(
        self, executor_back, order_back, stale_poll, inventory_back, should_keep
    ):
        class FailOnceExposure(dict):
            def __init__(self, values):
                super().__init__(values)
                self.failed = False

            def __delitem__(self, key):
                if not self.failed and key == "AAA-USD":
                    self.failed = True
                    raise RuntimeError("simulated first delete failure")
                return super().__delitem__(key)

        ctrl = make_controller()
        self._track(ctrl, amount="42.5")
        ctrl.current_exposure_per_coin = FailOnceExposure(
            {"AAA-USD": D("42.5")}
        )
        ctrl.connector = FakeConnector(
            balances={"USD": 900, "AAA": 0},
            available={"USD": 857.5},
        )
        self._tick(ctrl, 1000.0)
        self._tick(ctrl, 1121.0)
        assert ctrl.total_exposure == D("42.5")
        assert ctrl.active_coins["AAA-USD"] == "e1"
        assert getattr(ctrl, "_pending_position_cleanups", {}) == {}

        if executor_back:
            ctrl.executors_info = [make_executor("e1", "AAA-USD")]
        if order_back:
            ctrl.connector.in_flight_orders["buy-e1"] = SimpleNamespace(
                trading_pair="AAA-USD",
                client_order_id="buy-e1",
                is_open=True,
            )
        if inventory_back:
            ctrl.connector.balances["AAA"] = D("5")
            ctrl.connector.mids["AAA-USD"] = D("20")
            ctrl.connector.trading_rules["AAA-USD"] = rule()
        if stale_poll:
            ctrl.connector.ready = True
            ctrl.connector._last_poll_timestamp = 1000.0
            ctrl.connector.current_timestamp = 1400.0
            ctrl.config.balance_max_age_seconds = 120

        ctrl.market_data_provider.time = Mock(return_value=1122.0)
        ctrl._sync_risk_state()
        ctrl._reconcile_stale_exposure()

        if should_keep:
            assert ctrl.total_exposure == D("42.5")
            assert ctrl.current_exposure_per_coin["AAA-USD"] == D("42.5")
            assert ctrl.active_coins["AAA-USD"] == "e1"
        else:
            assert ctrl.total_exposure == D("0")
            assert "AAA-USD" not in ctrl.current_exposure_per_coin
            assert "AAA-USD" not in ctrl.active_coins

    def test_absent_executor_with_open_buy_order_keeps_everything(self):
        ctrl = make_controller()
        self._track(ctrl, amount="42.5")
        ctrl.budget_allocator.reserve(
            "e1", "AAA-USD", D("42.5"), grid_levels=4, timestamp=1.0
        )
        ctrl.bucket_tracker.set_pending(
            "AAA-USD",
            42.5,
            MarketMetrics(volume_24h_usd=1_000_000, spread_pct=0.1),
        )
        ctrl.connector = FakeConnector(
            balances={"USD": 900, "AAA": 0},
            in_flight={
                "open-buy": SimpleNamespace(
                    trading_pair="AAA-USD",
                    client_order_id="open-buy",
                    is_open=True,
                )
            },
        )

        self._tick(ctrl, 1000.0)
        self._tick(ctrl, 1121.0)

        assert ctrl.total_exposure == D("42.5")
        assert ctrl.active_coins["AAA-USD"] == "e1"
        assert ctrl.bucket_tracker.get_coin_total("AAA-USD") == pytest.approx(42.5)
        assert ctrl.budget_allocator.total_reserved == D("42.5")
        assert ctrl.risk_manager.total_open_notional == D("42.5")

    def test_reappearing_executor_resets_the_timer(self):
        ctrl = make_controller()
        self._track(ctrl)
        self._tick(ctrl, 1000.0)
        ctrl.executors_info = [make_executor("e1", "AAA-USD")]
        self._tick(ctrl, 1100.0)
        ctrl.executors_info = []
        self._tick(ctrl, 1200.0)
        self._tick(ctrl, 1250.0)
        assert ctrl.total_exposure == D("100")

    def test_leftover_inventory_keeps_exposure(self):
        ctrl = make_controller()
        ctrl.connector = FakeConnector(balances={"USD": 900, "AAA": 5}, mids={"AAA-USD": 20},
                                       rules={"AAA-USD": rule()})
        self._track(ctrl)
        self._tick(ctrl, 1000.0)
        self._tick(ctrl, 1200.0)
        assert ctrl.total_exposure == D("100") and "AAA-USD" in ctrl.active_coins

    def test_unverifiable_order_ownership_keeps_exposure(self):
        ctrl = make_controller()
        self._track(ctrl)
        ctrl.connector = FakeConnector(balances={"USD": 900, "AAA": 0})
        del ctrl.connector.in_flight_orders
        self._tick(ctrl, 1000.0)
        self._tick(ctrl, 1121.0)
        assert ctrl.total_exposure == D("100") and "AAA-USD" in ctrl.active_coins

    def test_stale_balance_poll_keeps_exposure(self):
        ctrl = make_controller()
        self._track(ctrl)
        ctrl.connector = FakeConnector(balances={"USD": 900, "AAA": 0})
        ctrl.connector.ready = True
        ctrl.connector._last_poll_timestamp = 1000.0
        ctrl.connector.current_timestamp = 1400.0
        ctrl.config.balance_max_age_seconds = 120
        self._tick(ctrl, 1000.0)
        self._tick(ctrl, 1121.0)
        assert ctrl.total_exposure == D("100") and "AAA-USD" in ctrl.active_coins

    def test_unverifiable_inventory_keeps_exposure(self):
        ctrl = make_controller()
        ctrl.connector = FakeConnector(balances={"USD": 900, "AAA": 5}, rules={"AAA-USD": rule()})
        self._track(ctrl)
        self._tick(ctrl, 1000.0)
        self._tick(ctrl, 1200.0)
        assert ctrl.total_exposure == D("100")

    def test_other_symbols_are_untouched(self):
        ctrl = make_controller()
        self._track(ctrl, "AAA-USD", "e1")
        self._track(ctrl, "BBB-USD", "e2", "50")
        ctrl.executors_info = [make_executor("e2", "BBB-USD")]
        self._tick(ctrl, 1000.0)
        self._tick(ctrl, 1200.0)
        assert ctrl.current_exposure_per_coin == {"BBB-USD": D("50")}
        assert ctrl.total_exposure == D("50")
