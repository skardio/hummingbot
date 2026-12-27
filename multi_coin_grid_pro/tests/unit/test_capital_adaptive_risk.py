"""Capital-adaptive risk (Bitget/Kraken at 160/300/1000/5000): live reference, limits, sizing, flows, buckets, restart."""
import inspect
from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest

from hummingbot.strategy_v2.models.base import RunnableStatus
from multi_coin_grid_pro.config.config_manager import ConfigManager
from multi_coin_grid_pro.controllers.multi_coin_grid_config import MultiCoinGridConfig
from multi_coin_grid_pro.controllers.multi_coin_grid_controller import MultiCoinGridController
from multi_coin_grid_pro.core.risk_buckets import CoinBucket, MarketMetrics
from multi_coin_grid_pro.spot_bitget.config_manager import SpotGridBitgetConfigManager
from multi_coin_grid_pro.spot_bitget.config_schema import SpotGridBitgetConfig

D = Decimal


class FakeConnector:
    """Read-only exchange double; any order action is recorded and must never happen."""

    def __init__(self, balances, available=None, mids=None, rules=None):
        self.balances = {k: D(str(v)) for k, v in balances.items()}
        self.available = {k: D(str(v)) for k, v in (available or {}).items()}
        self.mids = {k: D(str(v)) for k, v in (mids or {}).items()}
        self.trading_rules = rules or {}
        self.in_flight_orders = {}
        self.order_actions = []
        self.fail = False
        self.ready = True
        self.current_timestamp = 1000.0
        self._last_poll_timestamp = 1000.0

    def get_balance(self, ccy):
        if self.fail:
            raise RuntimeError("balance endpoint down")
        return self.balances.get(ccy, D("0"))

    def get_available_balance(self, ccy):
        return self.available.get(ccy, self.balances.get(ccy, D("0")))

    def get_all_balances(self):
        return dict(self.balances)

    def get_mid_price(self, pair):
        return self.mids[pair]

    def _record(self, name):
        def action(*args, **kwargs):
            self.order_actions.append(name)
        return action

    def __getattr__(self, name):
        if name in ("buy", "sell", "cancel", "cancel_all", "place_order", "execute_cancel"):
            return self._record(name)
        raise AttributeError(name)


def bitget_config():
    data = SpotGridBitgetConfigManager().load_config()
    return SpotGridBitgetConfig(**{**data, "telegram": {}})


def kraken_config():
    data = ConfigManager().load_config("spot_grid_kraken_usd")
    return MultiCoinGridConfig(**{**data, "telegram": {}})


def build(cfg, connector):
    provider = MagicMock()
    provider.time = Mock(return_value=datetime.now().timestamp())
    with patch('multi_coin_grid_pro.controllers.multi_coin_grid_controller.CoinDiscovery'), \
            patch('multi_coin_grid_pro.controllers.multi_coin_grid_controller.TrendCalculator'):
        ctrl = MultiCoinGridController(
            config=cfg, market_data_provider=provider, actions_queue=[],
            connectors={cfg.connector_name: AsyncMock()}, update_interval=10.0)
    ctrl.trend_calculator = MagicMock()
    ctrl.event_logger = None
    ctrl.active_coin = None
    ctrl.total_exposure = D("0")
    ctrl.current_exposure_per_coin = {}
    ctrl._next_allocation_quote = None
    ctrl.executors_info = []
    ctrl.connector = connector
    return ctrl


BOTS = [(bitget_config, "USDT"), (kraken_config, "USD")]
CAPITALS = [160, 300, 1000, 5000]


def ready(make_cfg, quote, equity, **cfg_overrides):
    cfg = make_cfg()
    for key, value in cfg_overrides.items():
        cfg.__dict__[key] = value
    ctrl = build(cfg, FakeConnector({quote: equity}))
    assert ctrl._ensure_risk_reference() is True
    return ctrl


class TestConfiguredYaml:
    @pytest.mark.parametrize("make_cfg,quote", BOTS)
    def test_no_nominal_capital_is_required(self, make_cfg, quote):
        cfg = make_cfg()
        assert cfg.risk_reference_use_live_balance is True
        assert cfg.risk_capital_cap_quote is None
        assert "risk_reference_balance_quote" not in cfg.model_fields_set

    def test_existing_percentages_and_strategy_parameters_are_unchanged(self):
        b, k = bitget_config(), kraken_config()
        assert (b.max_exposure_per_coin_pct, b.max_total_exposure_pct) == (D("0.5"), D("0.7"))
        assert (k.max_exposure_per_coin_pct, k.max_total_exposure_pct) == (D("0.55"), D("0.95"))
        assert (b.min_order_amount_quote, k.min_order_amount_quote) == (D("10"), D("15"))
        assert (b.max_simultaneous_coins, k.max_simultaneous_coins) == (3, 3)
        assert b.risk_bucket_limits == {"L1": 15.0, "L2": 40.0, "MEME": 20.0, "ILLIQUID": 10.0, "BLOCKED": 0.0}
        assert k.risk_bucket_limits == {"L1": 10.0, "L2": 60.0, "MEME": 30.0, "ILLIQUID": 60.0, "BLOCKED": 0.0}


@pytest.mark.parametrize("make_cfg,quote", BOTS)
@pytest.mark.parametrize("equity", CAPITALS)
class TestReferenceFollowsEquity:
    def test_reference_and_every_component_follow_the_real_balance(self, make_cfg, quote, equity):
        ctrl = ready(make_cfg, quote, equity)
        ref = D(equity)
        assert ctrl.config.risk_reference_balance == ref
        assert ctrl.config.total_amount_quote == ref
        assert ctrl.risk_manager._reference_balance_quote == ref
        assert ctrl.pnl_tracker_v2.starting_balance == ref
        assert ctrl.bucket_tracker._portfolio == float(ref)

    def test_exposure_limits_scale_with_equity(self, make_cfg, quote, equity):
        ctrl = ready(make_cfg, quote, equity)
        per_coin = D(equity) * ctrl.config.max_exposure_per_coin_pct
        assert ctrl._check_position_limits("AAA-X", requested_allocation=per_coin) is True
        assert ctrl._check_position_limits("AAA-X", requested_allocation=per_coin + D("0.01")) is False

    def test_balance_growth_raises_and_loss_lowers_the_reference(self, make_cfg, quote, equity):
        ctrl = ready(make_cfg, quote, equity)
        ctrl.connector.balances[quote] = D(equity) * D("1.5")
        assert ctrl._ensure_risk_reference() is True
        assert ctrl.config.risk_reference_balance == D(equity) * D("1.5")
        ctrl.connector.balances[quote] = D(equity) * D("0.8")
        assert ctrl._ensure_risk_reference() is True
        assert ctrl.config.risk_reference_balance == D(equity) * D("0.8")
        assert ctrl.risk_manager._reference_balance_quote == D(equity) * D("0.8")

    def test_tiny_changes_do_not_churn_the_reference(self, make_cfg, quote, equity):
        ctrl = ready(make_cfg, quote, equity)
        ctrl.connector.balances[quote] = D(equity) * D("1.005")
        assert ctrl._ensure_risk_reference() is True
        assert ctrl.config.risk_reference_balance == D(equity)

    def test_operator_cap_limits_the_capital(self, make_cfg, quote, equity):
        ctrl = ready(make_cfg, quote, equity, risk_capital_cap_quote=D("250"))
        ctrl._risk_capital_cap = D("250")
        assert ctrl._ensure_risk_reference() is True
        assert ctrl.config.risk_reference_balance == min(D("250"), D(equity))


@pytest.mark.parametrize("make_cfg,quote", BOTS)
class TestMissingOrStaleBalance:
    @pytest.mark.parametrize("failure", ["zero", "error"])
    def test_unreadable_balance_blocks_entries(self, make_cfg, quote, failure):
        connector = FakeConnector({quote: 0 if failure == "zero" else 300})
        connector.fail = failure == "error"
        ctrl = build(make_cfg(), connector)
        assert ctrl._ensure_risk_reference() is False
        ctrl._sync_risk_state = MagicMock()
        ctrl._check_professional_exit_signals = MagicMock(return_value=[])
        ctrl.time_based_filter = MagicMock()
        assert ctrl.determine_executor_actions() == []
        ctrl.time_based_filter.check_trading_permission.assert_not_called()

    def test_stale_balance_blocks_and_never_loosens_an_existing_reference(self, make_cfg, quote):
        ctrl = ready(make_cfg, quote, 300)
        ctrl.connector.current_timestamp = 1000.0 + 301
        assert ctrl._ensure_risk_reference() is False
        assert ctrl.config.risk_reference_balance == D("300")
        assert ctrl._calculate_risk_equity()[0] is None
        assert ctrl._get_quote_balances_for_allocation()[0] == D("0")

    def test_unreadable_available_balance_sizes_nothing_instead_of_using_the_nominal_amount(self, make_cfg, quote):
        ctrl = ready(make_cfg, quote, 300)
        ctrl.connector.fail = True
        ctrl.connector.get_available_balance = MagicMock(side_effect=RuntimeError("down"))
        raw, effective, _ = ctrl._get_quote_balances_for_allocation()
        assert raw == D("0") and effective == D("0")

    def test_not_ready_connector_blocks(self, make_cfg, quote):
        ctrl = build(make_cfg(), FakeConnector({quote: 300}))
        ctrl.connector.ready = False
        assert ctrl._ensure_risk_reference() is False


@pytest.mark.parametrize("make_cfg,quote", BOTS)
class TestDepositsAndWithdrawals:
    def _prepared(self, make_cfg, quote):
        ctrl = ready(make_cfg, quote, 300)
        ctrl.drawdown_tracker.daily_start_balance = D("300")
        ctrl.drawdown_tracker.weekly_start_balance = D("300")
        ctrl.drawdown_tracker.monthly_start_balance = D("300")
        return ctrl

    def test_deposit_while_flat_shifts_baselines_not_pnl(self, make_cfg, quote):
        ctrl = self._prepared(make_cfg, quote)
        ctrl.connector.balances[quote] = D("1300")
        assert ctrl._ensure_risk_reference() is True
        assert ctrl.drawdown_tracker.daily_start_balance == D("1300")
        assert ctrl.drawdown_tracker.monthly_start_balance == D("1300")
        assert ctrl.config.risk_reference_balance == D("1300")

    def test_withdrawal_while_flat_shifts_baselines_not_loss(self, make_cfg, quote):
        ctrl = self._prepared(make_cfg, quote)
        ctrl.connector.balances[quote] = D("200")
        assert ctrl._ensure_risk_reference() is True
        assert ctrl.drawdown_tracker.daily_start_balance == D("200")
        assert ctrl.config.risk_reference_balance == D("200")

    def test_realised_profit_is_not_a_capital_flow(self, make_cfg, quote):
        ctrl = self._prepared(make_cfg, quote)
        ctrl._realised_since_flat = D("12")
        ctrl.connector.balances[quote] = D("312")
        assert ctrl._ensure_risk_reference() is True
        assert ctrl.drawdown_tracker.daily_start_balance == D("300")

    def test_no_flow_is_inferred_while_an_executor_is_active(self, make_cfg, quote):
        ctrl = self._prepared(make_cfg, quote)
        ctrl.executors_info = [SimpleNamespace(status=RunnableStatus.RUNNING, custom_info={},
                                               config=SimpleNamespace(trading_pair=f"AAA-{quote}"))]
        ctrl.connector.balances[quote] = D("1300")
        ctrl._ensure_risk_reference()
        assert ctrl.drawdown_tracker.daily_start_balance == D("300")


@pytest.mark.parametrize("make_cfg,quote", BOTS)
@pytest.mark.parametrize("equity", CAPITALS)
class TestSlotSizingScalesWithCapital:
    @staticmethod
    def _slot(ctrl, equity):
        """Mirror of the primary sizing path: dynamic allocation, then the parallel slot cap."""
        cfg = ctrl.config
        allocation = ctrl.dynamic_slot_manager.calculate_optimal_allocation(
            available_balance=D(equity), min_order_amount=D(str(cfg.min_order_amount_quote)),
            preferred_grids=cfg.num_grids, max_coins=ctrl.max_simultaneous_coins)
        parallel = min(ctrl.max_simultaneous_coins, max(1, allocation.num_coins))
        slot = allocation.capital_per_coin
        return min(slot, D(equity) * D("0.9") / D(parallel)) if parallel > 1 else slot

    def test_slot_is_viable_and_levels_respect_the_minimum_order(self, make_cfg, quote, equity):
        ctrl = ready(make_cfg, quote, equity)
        slot = self._slot(ctrl, equity)
        minimum = D(str(ctrl.config.min_order_amount_quote)) * D("3")
        if D(equity) < 300 and make_cfg is kraken_config:
            return  # 3 x 15 = 45 minimum; checked in the small-capital test below
        assert slot >= minimum

    def test_l2_slot_fits_the_risk_budget_and_scales(self, make_cfg, quote, equity):
        ctrl = ready(make_cfg, quote, equity)
        slot = self._slot(ctrl, equity)
        fits, limited = ctrl._slot_fits_risk_budget(f"DOT-{quote}", slot)
        assert fits is True and 0 < limited <= slot
        assert limited <= D(equity) * ctrl.config.max_exposure_per_coin_pct
        l2_cap = D(str(ctrl.config.risk_bucket_limits["L2"])) / D("100") * D(equity)
        assert limited == min(slot, l2_cap, D(equity) * ctrl.config.max_exposure_per_coin_pct,
                              D(equity) * ctrl.config.max_total_exposure_pct)

    def test_second_slot_is_clamped_by_the_remaining_bucket_or_total_headroom(self, make_cfg, quote, equity):
        ctrl = ready(make_cfg, quote, equity)
        slot = self._slot(ctrl, equity)
        ctrl._update_exposure_tracking(f"DOT-{quote}", slot)
        ctrl.bucket_tracker.set_pending(f"DOT-{quote}", float(slot))
        limited, binding = ctrl._limit_slot_to_risk_budget(f"AVAX-{quote}", slot)
        headroom = {
            "risk_bucket": D(str(ctrl.bucket_tracker.remaining_capacity(f"AVAX-{quote}"))),
            "max_total_exposure": D(equity) * ctrl.config.max_total_exposure_pct - slot,
            "max_exposure_per_coin": D(equity) * ctrl.config.max_exposure_per_coin_pct,
        }
        assert limited == min(slot, max(min(headroom.values()), D("0")))
        if limited < slot:
            assert headroom[binding] == min(headroom.values())
        # the definitive size never breaks the final guard
        if limited > 0:
            assert ctrl._check_position_limits(f"AVAX-{quote}", requested_allocation=limited) is True

    def test_unlisted_coin_without_evidence_gets_the_illiquid_cap(self, make_cfg, quote, equity):
        ctrl = ready(make_cfg, quote, equity)
        ctrl.pair_volumes = {f"FOO-{quote}": 10_000_000}
        ctrl.pair_spreads = {f"FOO-{quote}": 0.001}  # fraction: 0.1%
        cap = D(str(ctrl.config.risk_bucket_limits["ILLIQUID"])) / D("100") * D(equity)
        limited, binding = ctrl._limit_slot_to_risk_budget(f"FOO-{quote}", D(equity))
        assert limited <= cap
        assert binding in ("risk_bucket", "max_exposure_per_coin", "max_total_exposure")

    def test_unlisted_coin_with_strong_evidence_gets_the_meme_cap(self, make_cfg, quote, equity):
        ctrl = ready(make_cfg, quote, equity)
        ctrl.pair_volumes = {f"FOO-{quote}": 60_000_000}
        ctrl.pair_spreads = {f"FOO-{quote}": 0.001}
        meme_cap = ctrl.config.risk_bucket_limits["MEME"] / 100.0 * equity
        remaining = ctrl.bucket_tracker.remaining_capacity(f"FOO-{quote}", MarketMetrics(60_000_000, 0.1))
        assert remaining == pytest.approx(meme_cap)

    def test_unknown_liquidity_is_blocked_not_treated_as_safe(self, make_cfg, quote, equity):
        ctrl = ready(make_cfg, quote, equity)
        ctrl.pair_volumes, ctrl.pair_spreads = {}, {}
        fits, limited = ctrl._slot_fits_risk_budget(f"NEW-{quote}", D(equity) / 4)
        assert fits is False and limited == D("0")


@pytest.mark.parametrize("make_cfg,quote", BOTS)
class TestMinimumOrdersAndSmallCapital:
    def test_slot_below_three_levels_of_the_minimum_order_is_skipped(self, make_cfg, quote):
        ctrl = ready(make_cfg, quote, 300)
        minimum = D(str(ctrl.config.min_order_amount_quote)) * D("3")
        fits, _ = ctrl._slot_fits_risk_budget(f"DOT-{quote}", minimum - D("0.01"))
        assert fits is False
        fits, _ = ctrl._slot_fits_risk_budget(f"DOT-{quote}", minimum)
        assert fits is True

    def test_too_little_capital_means_no_trade(self, make_cfg, quote):
        ctrl = ready(make_cfg, quote, 30)
        allocation = ctrl.dynamic_slot_manager.calculate_optimal_allocation(
            available_balance=D("30"), min_order_amount=D(str(ctrl.config.min_order_amount_quote)),
            preferred_grids=ctrl.config.num_grids, max_coins=3)
        fits, _ = ctrl._slot_fits_risk_budget(f"DOT-{quote}", D("30") * D("0.9") / D("3"))
        assert (not allocation.is_feasible) or fits is False

    def test_existing_inventory_and_open_exposure_reduce_the_headroom(self, make_cfg, quote):
        ctrl = ready(make_cfg, quote, 1000)
        total_limit = D("1000") * ctrl.config.max_total_exposure_pct
        ctrl._update_exposure_tracking(f"AAA-{quote}", total_limit - D("40"))
        limited, binding = ctrl._limit_slot_to_risk_budget(f"BBB-{quote}", D("300"))
        assert limited <= D("40")


class TestRiskBucketsFollowTheCapital:
    def test_bucket_caps_scale_with_the_reference(self):
        for equity in CAPITALS:
            ctrl = ready(bitget_config, "USDT", equity)
            l2 = ctrl.bucket_tracker.remaining_capacity("DOT-USDT")
            assert l2 == pytest.approx(equity * 0.4)
            assert ctrl.bucket_tracker.remaining_capacity("FOO-USDT") == 0.0  # no metrics: blocked

    def test_bucket_total_and_reference_use_the_same_capital_base(self):
        ctrl = ready(kraken_config, "USD", 1000)
        ctrl.bucket_tracker.set_filled("DOT-USD", 300.0)
        assert ctrl.bucket_tracker.get_bucket_pct(CoinBucket.L2) == pytest.approx(30.0)
        ctrl.connector.balances["USD"] = D("2000")
        ctrl._ensure_risk_reference()
        assert ctrl.bucket_tracker.get_bucket_pct(CoinBucket.L2) == pytest.approx(15.0)


@pytest.mark.parametrize("make_cfg,quote,live", [(bitget_config, "USDT", 164), (kraken_config, "USD", 280)])
class TestOpenOrdersBeforeRestart:
    def _gate(self, make_cfg, connector):
        ctrl = build(make_cfg(), connector)
        return ctrl, ctrl._startup_exposure_gate()

    def test_clean_account_passes(self, make_cfg, quote, live):
        assert self._gate(make_cfg, FakeConnector({quote: live}))[1] is True

    @pytest.mark.parametrize("locked", ["0.5"])
    def test_rounding_noise_is_ignored(self, make_cfg, quote, live, locked):
        connector = FakeConnector({quote: live}, available={quote: D(live) - D(locked)})
        assert self._gate(make_cfg, connector)[1] is True

    @pytest.mark.parametrize("locked", ["3", "10", "20", "60"])
    def test_open_buy_orders_are_detected_even_when_small(self, make_cfg, quote, live, locked):
        connector = FakeConnector({quote: live}, available={quote: D(live) - D(locked)})
        ctrl, passed = self._gate(make_cfg, connector)
        assert passed is False
        assert "locked in open orders" in ctrl._startup_block_reason

    def test_open_sell_order_is_seen_as_untracked_inventory(self, make_cfg, quote, live):
        connector = FakeConnector({quote: 100, "AAA": 5}, mids={f"AAA-{quote}": 10},
                                  rules={f"AAA-{quote}": SimpleNamespace(min_order_size=D("0.01"),
                                                                         min_notional=D("5"))})
        ctrl, passed = self._gate(make_cfg, connector)
        assert passed is False and "AAA" in ctrl._startup_block_reason

    def test_nothing_is_cancelled_or_sold_and_entries_stay_blocked(self, make_cfg, quote, live):
        connector = FakeConnector({quote: live}, available={quote: D(live) - 30})
        ctrl = build(make_cfg(), connector)
        ctrl._sync_risk_state = MagicMock()
        ctrl._check_professional_exit_signals = MagicMock(return_value=[])
        assert ctrl.determine_executor_actions() == []
        assert connector.order_actions == []
        assert ctrl._ensure_risk_reference() is False  # live reference waits for a clean account
        assert ctrl._live_risk_reference_resolved is False


class TestSelectionOnlyPicksFundableCoins:
    """Selection uses the same risk headroom as executor creation (Bitget 7 Nov: ILLIQUID 10% x 164 < 30)."""

    EQUITY = "164.05"

    def _ctrl(self, equity=EQUITY):
        ctrl = ready(bitget_config, "USDT", D(equity))
        ctrl.monitored_coins = ["JCT-USDT", "AIN-USDT", "DOT-USDT", "Q-USDT", "NEAR-USDT"]
        ctrl.pair_volumes = {"JCT-USDT": 3_556_104, "AIN-USDT": 1_335_408, "DOT-USDT": 40_000_000}
        ctrl.pair_spreads = {"JCT-USDT": 0.00142, "AIN-USDT": 0.00137, "DOT-USDT": 0.0002}
        ctrl._check_smart_entry_filter = Mock(return_value=True)
        return ctrl

    def test_illiquid_coin_below_minimum_is_rejected_but_l2_is_admitted(self):
        ctrl = self._ctrl()
        profile = ctrl.bucket_tracker._classifier.classify("JCT-USDT", MarketMetrics(3_556_104, 0.142))
        assert profile.bucket.value == "ILLIQUID"
        assert ctrl._risk_budget_admits_slot("JCT-USDT") is False
        assert ctrl._risk_budget_admits_slot("DOT-USDT") is True

    def test_illiquid_coin_is_fundable_once_capital_supports_a_minimum_grid(self):
        ctrl = self._ctrl(equity="1000")
        assert ctrl._risk_budget_admits_slot("JCT-USDT") is True

    def test_unfundable_coin_does_not_reach_smart_entry(self):
        ctrl = self._ctrl()
        assert ctrl._entry_candidate_allowed("JCT-USDT") is False
        ctrl._check_smart_entry_filter.assert_not_called()
        assert ctrl._entry_candidate_allowed("DOT-USDT") is True
        ctrl._check_smart_entry_filter.assert_called_once_with("DOT-USDT")

    def test_smart_entry_rejection_is_still_respected_for_fundable_coins(self):
        ctrl = self._ctrl()
        ctrl._check_smart_entry_filter.return_value = False
        assert ctrl._entry_candidate_allowed("DOT-USDT") is False

    def test_multiple_candidates_select_the_first_fundable_one(self):
        ctrl = self._ctrl()
        ranked = ["JCT-USDT", "AIN-USDT", "DOT-USDT"]
        assert next(c for c in ranked if ctrl._entry_candidate_allowed(c)) == "DOT-USDT"

    def test_no_fundable_candidates_selects_nothing(self):
        ctrl = self._ctrl()
        assert not any(ctrl._entry_candidate_allowed(c) for c in ("JCT-USDT", "AIN-USDT"))

    def test_active_exposure_consumes_the_bucket_headroom(self):
        ctrl = self._ctrl(equity="1000")
        assert ctrl._risk_budget_admits_slot("AIN-USDT") is True
        ctrl.bucket_tracker.set_pending("JCT-USDT", 80.0, MarketMetrics(3_556_104, 0.142))  # ILLIQUID cap 100 -> 20 left < 30
        assert ctrl._risk_budget_admits_slot("AIN-USDT") is False
        assert ctrl._risk_budget_admits_slot("DOT-USDT") is True

    def test_missing_liquidity_metrics_fail_closed(self):
        ctrl = self._ctrl()
        assert ctrl._risk_budget_admits_slot("NEW-USDT") is False

    def test_precheck_agrees_with_the_final_executor_check(self):
        ctrl = self._ctrl()
        minimum = D(str(ctrl.config.min_order_amount_quote)) * D("3")
        for symbol in ("JCT-USDT", "AIN-USDT", "DOT-USDT"):
            for size in (minimum, D("60"), D("187.02")):
                fits, _ = ctrl._slot_fits_risk_budget(symbol, size)
                assert fits is ctrl._risk_budget_admits_slot(symbol)

    def test_capital_skip_releases_monitoring_so_no_timeout_blacklist(self):
        ctrl = self._ctrl()
        ctrl.monitoring_coin, ctrl.monitoring_start_time = "JCT-USDT", 1000.0
        ctrl._release_capital_skipped_monitoring("DOT-USDT")
        assert ctrl.monitoring_coin == "JCT-USDT"
        ctrl._release_capital_skipped_monitoring("JCT-USDT")
        assert (ctrl.monitoring_coin, ctrl.monitoring_start_time) == (None, 0)

    def test_every_selection_route_uses_the_fundability_gate(self):
        import inspect
        source = inspect.getsource(MultiCoinGridController.determine_executor_actions)
        assert "self._check_smart_entry_filter(" not in source
        assert source.count("self._entry_candidate_allowed(") == 2  # primary pick + multi-slot path
        # SmartEntry, MTF-protection and MTF-downtrend fallbacks share the full entry validation
        assert source.count("self._select_entry_fallback(") == 3
        assert "_fb_coin" not in source
        assert source.count("self._calculate_entry_notional(") == 2
        assert source.count("self._finalize_entry_notional(") == 4


class TestEntryFallbackUsesFullValidation:
    """Bitget 13 Nov: NEAR selected via MTF fallback after Q-USDT Downtrend Gate, without SmartEntry/ATR/risk_budget."""

    TOP_10 = [("Q-USDT", 6.97), ("NEAR-USDT", 5.86), ("DOT-USDT", 4.29)]

    def _ctrl(self):
        ctrl = TestSelectionOnlyPicksFundableCoins()._ctrl()
        ctrl.pair_volumes["NEAR-USDT"] = 40_000_000
        ctrl.pair_spreads["NEAR-USDT"] = 0.0002
        ctrl.trend_calculator._debug_info = {"top_10": list(self.TOP_10)}
        ctrl._check_multi_timeframe_buy = Mock(return_value=True)
        ctrl._check_multi_timeframe_buy_conditions = Mock(return_value=True)  # Downtrend Gate passes
        return ctrl

    def test_mtf_passing_candidate_rejected_by_smart_entry_is_skipped(self):
        ctrl = self._ctrl()
        ctrl._check_smart_entry_filter.side_effect = lambda s: s != "NEAR-USDT"  # e.g. ATR_BELOW_FEE_EDGE
        rejections = []
        assert ctrl._select_entry_fallback(set(), True, rejections) == "DOT-USDT"
        assert {"symbol": "NEAR-USDT", "filter": "smart_entry"} in rejections
        ctrl._check_multi_timeframe_buy_conditions.assert_called_once_with("DOT-USDT")

    def test_mtf_passing_candidate_rejected_by_risk_budget_is_skipped(self):
        ctrl = self._ctrl()
        ctrl.trend_calculator._debug_info = {"top_10": [("Q-USDT", 6.97), ("JCT-USDT", 5.0)]}
        rejections = []
        assert ctrl._select_entry_fallback(set(), True, rejections) is None
        assert rejections == [{"symbol": "JCT-USDT", "filter": "risk_budget"}]
        ctrl._check_smart_entry_filter.assert_not_called()

    def test_candidate_passing_all_checks_is_selected(self):
        ctrl = self._ctrl()
        rejections = []
        assert ctrl._select_entry_fallback(set(), True, rejections) == "NEAR-USDT"
        assert rejections == []
        ctrl._check_smart_entry_filter.assert_called_once_with("NEAR-USDT")
        ctrl._check_multi_timeframe_buy.assert_called_once_with("NEAR-USDT")
        ctrl._check_multi_timeframe_buy_conditions.assert_called_once_with("NEAR-USDT")

    def test_downtrend_gate_still_rejects_after_entry_checks(self):
        ctrl = self._ctrl()
        ctrl._check_multi_timeframe_buy_conditions.side_effect = lambda s: s != "NEAR-USDT"
        rejections = []
        assert ctrl._select_entry_fallback(set(), True, rejections) == "DOT-USDT"
        assert {"symbol": "NEAR-USDT", "filter": "multi_timeframe"} in rejections

    def test_determine_executor_actions_downtrend_fallback_skips_smart_entry_reject(self):
        ctrl = self._ctrl()
        for symbol in ("Q-USDT", "DOT-USDT"):
            ctrl.pair_volumes[symbol] = 40_000_000
            ctrl.pair_spreads[symbol] = 0.0002
        ctrl._sync_risk_state = MagicMock()
        ctrl._check_professional_exit_signals = MagicMock(return_value=[])
        ctrl.time_based_filter = None  # schedule window uses the wall clock; not under test here
        ctrl.monitored_coins = [c for c, _ in self.TOP_10]
        ctrl.trend_calculator.get_top_n_coins.return_value = ["Q-USDT"]
        ctrl.trend_calculator.get_trend.return_value = SimpleNamespace(
            trend_60m=0.35, trend_240m=-1.25, trend_1440m=10.95, long_trend_warmup=False)
        ctrl._check_smart_entry_filter.side_effect = lambda s: s != "NEAR-USDT"
        ctrl._check_multi_timeframe_buy_conditions.side_effect = lambda s: s != "Q-USDT"  # Downtrend Gate
        ctrl._log_selection_trace = Mock(side_effect=RuntimeError("stop after selection"))

        ctrl.determine_executor_actions()

        kwargs = ctrl._log_selection_trace.call_args.kwargs
        assert kwargs["best_coin"] == "DOT-USDT"
        assert kwargs["rejection_reason"] is None
        assert {"symbol": "NEAR-USDT", "filter": "smart_entry"} in kwargs["candidate_rejections"]
        assert [c.args[0] for c in ctrl._check_smart_entry_filter.call_args_list] == [
            "Q-USDT", "NEAR-USDT", "DOT-USDT"]
        assert [c.args[0] for c in ctrl._check_multi_timeframe_buy_conditions.call_args_list] == [
            "Q-USDT", "DOT-USDT"]

    def test_active_and_excluded_coins_are_never_selected(self):
        ctrl = self._ctrl()
        ctrl.active_coins = {"NEAR-USDT": object()}
        assert ctrl._select_entry_fallback({"DOT-USDT"}, True, []) is None
        ctrl._check_smart_entry_filter.assert_not_called()


class TestRiskBudgetObservability:
    """WHY-NO-TRADE counts every risk-budget rejection (Bitget 7 Nov: 226 precheck logs, 0 events)."""

    def _ctrl(self):
        ctrl = TestSelectionOnlyPicksFundableCoins()._ctrl()
        ctrl.event_logger = Mock()
        ctrl._entry_gate_tick = 1
        return ctrl

    def test_every_rejection_is_counted_although_text_log_is_throttled(self):
        ctrl = self._ctrl()
        with patch('multi_coin_grid_pro.controllers.multi_coin_grid_controller.should_log', return_value=False):
            for tick in (1, 2, 3):
                ctrl._entry_gate_tick = tick
                assert ctrl._risk_budget_admits_slot("JCT-USDT") is False
        assert ctrl.event_logger.emit_gate_denied.call_count == 3
        kwargs = ctrl.event_logger.emit_gate_denied.call_args.kwargs
        assert kwargs["stage"].value == "RISK"
        assert kwargs["reason_code"].value == "INSUFFICIENT_RISK_BUDGET"
        assert kwargs["symbol"] == "JCT-USDT"
        assert kwargs["metadata"]["headroom_quote"] < kwargs["metadata"]["minimum_viable_quote"]

    def test_repeated_checks_in_one_tick_count_once(self):
        ctrl = self._ctrl()
        for _ in range(3):  # primary pick, fallback loop, multi-slot path
            ctrl._entry_candidate_allowed("JCT-USDT")
        ctrl._risk_budget_admits_slot("AIN-USDT")
        assert [c.kwargs["symbol"] for c in ctrl.event_logger.emit_gate_denied.call_args_list] == [
            "JCT-USDT", "AIN-USDT"]

    def test_fundable_coin_emits_no_risk_event_and_smart_entry_still_short_circuited(self):
        ctrl = self._ctrl()
        assert ctrl._entry_candidate_allowed("JCT-USDT") is False
        assert ctrl._last_entry_gate_rejection == "risk_budget"
        ctrl._check_smart_entry_filter.assert_not_called()
        ctrl._check_smart_entry_filter.return_value = False
        assert ctrl._entry_candidate_allowed("DOT-USDT") is False
        assert ctrl._last_entry_gate_rejection == "smart_entry"
        assert ctrl.event_logger.emit_gate_denied.call_count == 1
        ctrl._check_smart_entry_filter.return_value = True
        assert ctrl._entry_candidate_allowed("DOT-USDT") is True
        assert ctrl._last_entry_gate_rejection is None

    def test_event_logger_failure_never_changes_the_decision(self):
        ctrl = self._ctrl()
        ctrl.event_logger.emit_gate_denied.side_effect = RuntimeError("disk full")
        assert ctrl._risk_budget_admits_slot("JCT-USDT") is False
        assert ctrl._risk_budget_admits_slot("DOT-USDT") is True

    def test_funnel_reason_names_the_actual_gate(self):
        reason = MultiCoinGridController._entry_rejection_reason
        ctrl = self._ctrl()
        rejections = []
        ctrl._entry_candidate_allowed("JCT-USDT")
        assert ctrl._record_entry_rejection(rejections, "JCT-USDT") == "risk_budget"
        assert "risk budget (INSUFFICIENT_RISK_BUDGET)" in reason(rejections)
        assert "SmartEntry" not in reason(rejections)
        assert reason([{"filter": "smart_entry"}]) == "All top coins rejected by SmartEntry filters"
        mixed = reason(rejections + [{"filter": "smart_entry"}, {"filter": "multi_timeframe"}])
        assert mixed == "All top coins rejected by entry filters (multi_timeframe=1, risk_budget=1, smart_entry=1)"
        assert "all skipped" in reason([])

    def test_schedule_pause_is_emitted_once_per_window(self):
        ctrl = self._ctrl()
        for reason in ("Weekend + low liquidity hour (17:00 UTC)",) * 3 + (None, "Weekend + low liquidity hour (21:00 UTC)"):
            ctrl._note_schedule_pause(reason)
        assert ctrl.event_logger.emit_schedule_pause.call_count == 2
        ctrl.event_logger.emit_gate_denied.assert_not_called()


class TestWhyNoTradeReport:
    def _report(self, tmp_path, emit):
        from multi_coin_grid_pro.core.reason_codes import ReasonCode, Stage
        from multi_coin_grid_pro.observability.console_reporter import ConsoleReporter
        from multi_coin_grid_pro.observability.event_logger import EventLogger

        events_dir = tmp_path / "events"
        event_logger = EventLogger(enabled=True, output_dir=str(events_dir))
        emit(event_logger, ReasonCode, Stage)
        event_logger.close()
        logger = Mock()
        reporter = ConsoleReporter(log_dir=events_dir, logger=logger, bot_name="bitget_obs_test")
        reporter.report_summary(hours=1)
        return [c.args[0] for c in logger.info.call_args_list]

    def test_zero_intents_reports_approved_na_and_pauses_separately(self, tmp_path):
        lines = self._report(tmp_path, lambda el, rc, st: el.emit_schedule_pause(
            reason="Weekend + low liquidity hour (17:00 UTC)", connector="bitget"))
        assert "Total intents evaluated: 0" in lines
        assert "Approved: n/a (no intents evaluated)" in lines
        assert not any("100.0%" in line for line in lines)
        assert any(line.startswith("Schedule pauses (not counted as intents): 1 window(s)") for line in lines)

    def test_risk_budget_rejections_are_counted_as_denied_intents(self, tmp_path):
        def emit(el, rc, st):
            for symbol in ("JCT-USDT", "AIN-USDT"):
                el.emit_gate_denied(correlation_id=f"risk_budget_{symbol}_1", symbol=symbol, stage=st.RISK,
                                    reason_code=rc.INSUFFICIENT_RISK_BUDGET, reason_msg="headroom < minimum",
                                    connector="bitget")
        lines = self._report(tmp_path, emit)
        assert "Total intents evaluated: 2" in lines
        assert "Approved: 0 (0.0%)" in lines
        assert any("INSUFFICIENT_RISK_BUDGET: 2" in line and "[RISK]" in line for line in lines)


class TestEntrySizingConsistency:
    @staticmethod
    def _ctrl(equity=D("400"), regime="CHOP"):
        ctrl = ready(bitget_config, "USDT", equity)
        ctrl._last_detected_regime = regime
        ctrl.time_based_filter = None
        ctrl.liquidity_aware_sizer = None
        ctrl._calculate_volatility_adjusted_position_size = Mock(
            side_effect=lambda symbol, base: base
        )
        ctrl.risk_manager.is_coin_disabled_today = Mock(return_value=False)
        ctrl.risk_manager.is_coin_halved_today = Mock(return_value=False)
        ctrl._score_entry_quality = Mock(return_value=65)
        return ctrl

    @staticmethod
    def _allocation(ctrl, available, regime):
        return ctrl.dynamic_slot_manager.calculate_optimal_allocation(
            available_balance=available,
            min_order_amount=D(str(ctrl.config.min_order_amount_quote)),
            preferred_grids=ctrl.config.num_grids,
            max_coins=ctrl.max_simultaneous_coins,
            current_regime=regime,
        )

    @pytest.mark.parametrize(
        "score,expected_multiplier",
        [(45, D("0.375")), (65, D("0.5")), (85, D("0.625"))],
    )
    def test_half_size_today_is_applied_exactly_once(self, score, expected_multiplier):
        ctrl = self._ctrl()
        allocation = self._allocation(ctrl, D("400"), "CHOP")
        ctrl.risk_manager.is_coin_halved_today.return_value = True
        ctrl._score_entry_quality.return_value = score

        size = ctrl._calculate_entry_notional("DOT-USDT", allocation, D("400"))

        assert size == min(
            allocation.capital_per_coin * Decimal(str(expected_multiplier)),
            D("400") * D("0.90") / D("3"),
        )

    @pytest.mark.parametrize("regime", ["BULL", "CHOP"])
    def test_final_parallel_cap_is_after_all_multipliers(self, regime):
        ctrl = self._ctrl(regime=regime)
        allocation = self._allocation(ctrl, D("400"), regime)
        ctrl._score_entry_quality.return_value = 85

        size = ctrl._calculate_entry_notional("DOT-USDT", allocation, D("400"))

        assert size == D("120")

    def test_bear_light_reduction_remains_independent_from_daily_half(self):
        ctrl = self._ctrl(regime="BEAR")
        allocation = self._allocation(ctrl, D("1000"), "BEAR")
        ctrl.risk_manager.is_coin_halved_today.return_value = True
        ctrl._score_entry_quality.return_value = 65

        size = ctrl._calculate_entry_notional("DOT-USDT", allocation, D("1000"))

        assert size == allocation.capital_per_coin * D("0.5") * D("0.5")

    def test_primary_and_additional_routes_share_sizing_and_final_risk_checks(self):
        source = inspect.getsource(MultiCoinGridController.determine_executor_actions)
        assert source.count("self._calculate_entry_notional(") == 2
        assert source.count("self._finalize_entry_notional(") == 4
        assert "quality_size_multiplier(self._quality_score, halved=" not in source

    def test_final_budget_check_uses_exact_post_multiplier_size(self):
        ctrl = self._ctrl()
        ctrl._professional_risk_allows = Mock(return_value=True)
        ctrl.session_edge_detector.should_avoid_session = Mock(return_value=False)
        ctrl.entry_gateway.can_enter = Mock(
            return_value=SimpleNamespace(allowed=True, reason="ok")
        )
        ctrl.bucket_tracker.can_add = Mock(return_value=(True, "ok"))
        ctrl._slot_fits_risk_budget = Mock(return_value=(True, D("90")))
        ctrl.budget_allocator.check_budget = Mock(
            return_value=SimpleNamespace(is_allowed=True, reason="ok")
        )

        result = ctrl._finalize_entry_notional("DOT-USDT", D("95"), D("400"))

        assert result == D("90")
        assert ctrl.entry_gateway.can_enter.call_args.kwargs["requested_notional"] == D("90")
        ctrl.bucket_tracker.can_add.assert_called_once_with("DOT-USDT", 90.0, metrics=None)
        assert ctrl.budget_allocator.check_budget.call_args.kwargs["required_quote"] == D("90")

    def test_bucket_check_runs_on_clamped_viable_size(self):
        ctrl = self._ctrl()
        ctrl._professional_risk_allows = Mock(return_value=True)
        ctrl.session_edge_detector.should_avoid_session = Mock(return_value=False)
        ctrl.entry_gateway.can_enter = Mock(
            return_value=SimpleNamespace(allowed=True, reason="ok")
        )
        ctrl._slot_fits_risk_budget = Mock(return_value=(True, D("90")))
        ctrl.bucket_tracker.can_add = Mock(
            side_effect=lambda symbol, amount, metrics: (amount <= 90, "ok")
        )
        ctrl.budget_allocator.check_budget = Mock(
            return_value=SimpleNamespace(is_allowed=True, reason="ok")
        )

        assert ctrl._finalize_entry_notional("DOT-USDT", D("95"), D("400")) == D("90")
        ctrl.bucket_tracker.can_add.assert_called_once_with("DOT-USDT", 90.0, metrics=None)

    def test_risk_or_bucket_failure_blocks_entry(self):
        ctrl = self._ctrl()
        ctrl._professional_risk_allows = Mock(return_value=True)
        ctrl.session_edge_detector.should_avoid_session = Mock(return_value=False)
        ctrl.entry_gateway.can_enter = Mock(
            return_value=SimpleNamespace(allowed=True, reason="ok")
        )
        ctrl.bucket_tracker.can_add = Mock(side_effect=RuntimeError("metric failure"))

        assert ctrl._finalize_entry_notional("DOT-USDT", D("50"), D("400")) is None

    @pytest.mark.parametrize("volume,spread", [
        (float("nan"), 0.001),
        (float("inf"), 0.001),
        (float("-inf"), 0.001),
        (-1, 0.001),
        (1_000_000, float("nan")),
        (1_000_000, float("inf")),
        (1_000_000, float("-inf")),
        (1_000_000, -0.001),
    ])
    def test_invalid_bucket_metrics_are_not_classified(self, volume, spread):
        ctrl = self._ctrl()
        ctrl.pair_volumes["NEW-USDT"] = volume
        ctrl.pair_spreads["NEW-USDT"] = spread
        assert ctrl._entry_market_metrics("NEW-USDT") is None
        limited, binding = ctrl._limit_slot_to_risk_budget("NEW-USDT", D("50"))
        assert limited == D("0")
        assert binding in {"risk_bucket", "risk_bucket_unavailable"}

    def test_manual_bucket_ignores_invalid_optional_metrics(self):
        ctrl = self._ctrl()
        ctrl.pair_volumes["BTC-USDT"] = float("nan")
        ctrl.pair_spreads["BTC-USDT"] = float("inf")

        limited, binding = ctrl._limit_slot_to_risk_budget("BTC-USDT", D("50"))

        assert limited == D("50")
        assert binding == ""


@pytest.mark.parametrize("equity", [D("425"), D("20000")])
@pytest.mark.parametrize("regime", ["BULL", "CHOP", "BEAR"])
@pytest.mark.parametrize(
    "symbol,expected_at_425,expected_at_20000",
    [
        ("BTC-USDT", D("63.75"), D("3000")),
        ("DOT-USDT", D("127.50"), D("6000")),
        ("DOGE-USDT", D("85"), D("4000")),
        ("NEW-USDT", D("42.50"), D("2000")),
    ],
)
def test_finalized_bucket_sizing_matrix(
    equity, regime, symbol, expected_at_425, expected_at_20000
):
    from hummingbot.connector.trading_rule import TradingRule
    from hummingbot.core.data_type.common import TradeType
    from hummingbot.strategy_v2.executors.grid_executor.data_types import GridExecutorConfig
    from hummingbot.strategy_v2.executors.grid_executor.grid_executor import GridExecutor
    from hummingbot.strategy_v2.executors.position_executor.data_types import TripleBarrierConfig
    from multi_coin_grid_pro.logic.bitget_depth import capped_quote

    ctrl = ready(bitget_config, "USDT", equity)
    ctrl._last_detected_regime = regime
    ctrl.time_based_filter = None
    ctrl.liquidity_aware_sizer = None
    ctrl._calculate_volatility_adjusted_position_size = Mock(
        side_effect=lambda pair, base: base
    )
    ctrl.risk_manager.is_coin_disabled_today = Mock(return_value=False)
    ctrl.risk_manager.is_coin_halved_today = Mock(return_value=False)
    ctrl._score_entry_quality = Mock(return_value=65)
    ctrl._professional_risk_allows = Mock(return_value=True)
    ctrl.session_edge_detector.should_avoid_session = Mock(return_value=False)
    ctrl.entry_gateway.can_enter = Mock(
        return_value=SimpleNamespace(allowed=True, reason="ok")
    )
    ctrl.pair_volumes[symbol] = 1_000_000
    ctrl.pair_spreads[symbol] = 0.001

    allocation = ctrl.dynamic_slot_manager.calculate_optimal_allocation(
        available_balance=equity,
        min_order_amount=D(str(ctrl.config.min_order_amount_quote)),
        preferred_grids=ctrl.config.num_grids,
        max_coins=ctrl.max_simultaneous_coins,
        current_regime=regime,
    )
    preliminary = ctrl._calculate_entry_notional(symbol, allocation, equity)
    final = ctrl._finalize_entry_notional(symbol, preliminary, equity)

    expected = expected_at_425 if equity == D("425") else expected_at_20000
    if regime == "BEAR" and equity == D("20000") and symbol in {"DOT-USDT"}:
        expected = D("4750")
    if regime == "BEAR" and equity == D("425") and symbol == "DOT-USDT":
        expected = D("170")
    assert final == expected

    cfg = GridExecutorConfig(
        id="matrix",
        timestamp=1,
        side=TradeType.BUY,
        connector_name="bitget",
        trading_pair=symbol,
        start_price=D("96"),
        end_price=D("104"),
        limit_price=D("91.2"),
        total_amount_quote=final,
        min_spread_between_orders=D("0.005"),
        min_order_amount_quote=D("10"),
        max_open_orders=allocation.num_grids,
        max_executed_open_orders=2,
        triple_barrier_config=TripleBarrierConfig(
            take_profit=D("0.01"),
            stop_loss=D("0.05"),
        ),
        custom_info={"planned_grid_levels": allocation.num_grids},
    )
    rule = TradingRule(
        trading_pair=symbol,
        min_order_size=D("0.0001"),
        min_notional_size=D("1"),
        min_price_increment=D("0.01"),
        min_base_amount_increment=D("0.0001"),
    )
    levels, per_level, _ = GridExecutor.level_sizing(cfg, rule, D("100"))
    assert levels <= allocation.num_grids
    assert per_level >= D("10.5") - D("0.01")
    assert capped_quote(levels, per_level, 2) <= final


class TestBucketReservationLifecycle:
    @staticmethod
    def _ctrl(equity=D("1000")):
        ctrl = ready(bitget_config, "USDT", equity)
        ctrl.entry_price_store = None
        return ctrl

    @staticmethod
    def _action(symbol="DOT-USDT", notional=D("40")):
        return SimpleNamespace(executor_config=SimpleNamespace(
            id="exec-1",
            total_amount_quote=notional,
            trading_pair=symbol,
            custom_info={"controller_entry_price": "100"},
        ))

    def test_unrestored_active_unknown_blocks_capacity_until_metrics_arrive(self):
        ctrl = self._ctrl()
        ctrl.executors_info = [SimpleNamespace(
            is_active=True,
            config=SimpleNamespace(trading_pair="NEW-USDT", total_amount_quote=D("80")),
        )]
        ctrl.pair_volumes = {}
        ctrl.pair_spreads = {}

        ctrl._restore_bucket_tracker_state()

        assert ctrl._unrestored_bucket_reservations == {"NEW-USDT": D("80")}
        assert ctrl._risk_budget_admits_slot("DOT-USDT") is False

        ctrl.pair_volumes["NEW-USDT"] = 2_000_000
        ctrl.pair_spreads["NEW-USDT"] = 0.001
        ctrl._retry_unrestored_bucket_reservations()
        assert ctrl._unrestored_bucket_reservations == {}
        assert ctrl.bucket_tracker.get_coin_total("NEW-USDT") == pytest.approx(80.0)

    def test_restart_restores_active_budget_exposure_and_risk_state(self):
        ctrl = self._ctrl()
        executor = SimpleNamespace(
            id="exec-existing",
            is_active=True,
            config=SimpleNamespace(
                trading_pair="DOT-USDT",
                total_amount_quote=D("120"),
                max_open_orders=7,
                timestamp=1000.0,
            ),
        )
        ctrl.executors_info = [executor]
        ctrl.pair_volumes["DOT-USDT"] = 50_000_000
        ctrl.pair_spreads["DOT-USDT"] = 0.001
        ctrl.budget_allocator.reserve = Mock(return_value=True)
        ctrl.risk_manager.restore_open_allocation = Mock()

        ctrl._restore_bucket_tracker_state()

        assert ctrl.active_coins["DOT-USDT"] == "exec-existing"
        assert ctrl.current_exposure_per_coin["DOT-USDT"] == D("120")
        assert ctrl.total_exposure == D("120")
        ctrl.budget_allocator.reserve.assert_called_once()
        ctrl.risk_manager.restore_open_allocation.assert_called_once_with(
            symbol="DOT-USDT",
            notional=D("120"),
            opened_at=1000.0,
        )
        assert ctrl.bucket_tracker.get_coin_total("DOT-USDT") == pytest.approx(120.0)

    def test_restart_restore_does_not_reset_daily_or_switch_state(self):
        ctrl = self._ctrl()
        now = datetime.now().timestamp()
        yesterday = now - 86_400
        ctrl.risk_manager._daily_loss_quote = D("12")
        ctrl.risk_manager._daily_realised_pnl_quote = D("-12")
        ctrl.risk_manager._daily_coin_pnl["DOT"] = -6.0
        ctrl.risk_manager._consecutive_losses["DOT-USDT"] = 2
        ctrl.risk_manager._failed_cycles["DOT-USDT"] = 1
        ctrl.risk_manager._last_switch_time = now - 10
        before = (
            ctrl.risk_manager._daily_loss_quote,
            ctrl.risk_manager._daily_realised_pnl_quote,
            dict(ctrl.risk_manager._daily_coin_pnl),
            dict(ctrl.risk_manager._consecutive_losses),
            dict(ctrl.risk_manager._failed_cycles),
            ctrl.risk_manager._last_switch_time,
        )
        ctrl.executors_info = [SimpleNamespace(
            id="exec-existing",
            is_active=True,
            config=SimpleNamespace(
                trading_pair="DOT-USDT",
                total_amount_quote=D("120"),
                max_open_orders=7,
                timestamp=yesterday,
            ),
        )]

        ctrl._restore_bucket_tracker_state()

        after = (
            ctrl.risk_manager._daily_loss_quote,
            ctrl.risk_manager._daily_realised_pnl_quote,
            dict(ctrl.risk_manager._daily_coin_pnl),
            dict(ctrl.risk_manager._consecutive_losses),
            dict(ctrl.risk_manager._failed_cycles),
            ctrl.risk_manager._last_switch_time,
        )
        assert after == before
        restored = ctrl.risk_manager._open_allocations["DOT-USDT"]
        assert restored.notional_quote == D("120")
        assert restored.opened_at == yesterday

    def test_restart_restore_is_idempotent(self):
        ctrl = self._ctrl()
        executor = SimpleNamespace(
            id="exec-existing",
            is_active=True,
            config=SimpleNamespace(
                trading_pair="DOT-USDT",
                total_amount_quote=D("120"),
                max_open_orders=7,
                timestamp=1000.0,
            ),
        )
        ctrl.executors_info = [executor]

        ctrl._restore_bucket_tracker_state()
        ctrl._restore_bucket_tracker_state()

        assert ctrl.risk_manager.total_open_notional == D("120")
        assert ctrl.total_exposure == D("120")
        assert ctrl.bucket_tracker.get_coin_total("DOT-USDT") == pytest.approx(120.0)

    def test_bucket_restore_registration_failure_is_rolled_back(self):
        ctrl = self._ctrl()
        action = self._action()
        ctrl.bucket_tracker.set_pending = Mock(side_effect=RuntimeError("metrics unavailable"))
        ctrl.budget_allocator.reserve = Mock(return_value=True)
        ctrl.budget_allocator.release = Mock(return_value=D("40"))

        assert ctrl._register_grid_reservations("DOT-USDT", action, 1000.0) is False
        ctrl.budget_allocator.reserve.assert_called_once()
        ctrl.budget_allocator.release.assert_called_once_with("exec-1")
        assert "DOT-USDT" not in ctrl.active_coins
        assert ctrl.active_executor_id is None
        assert "DOT-USDT" not in ctrl.entry_prices

    @pytest.mark.parametrize(
        "custom_info",
        [None, {}, {"controller_entry_price": "nan"},
         {"controller_entry_price": "0"}, {"controller_entry_price": "-1"}],
    )
    def test_invalid_action_metadata_fails_before_any_reservation(self, custom_info):
        ctrl = self._ctrl()
        action = self._action()
        action.executor_config.custom_info = custom_info
        ctrl.budget_allocator.reserve = Mock(return_value=True)
        ctrl.bucket_tracker.set_pending = Mock()
        ctrl.risk_manager.register_open_trade = Mock()

        assert ctrl._register_grid_reservations("DOT-USDT", action, 1000.0) is False
        ctrl.budget_allocator.reserve.assert_not_called()
        ctrl.bucket_tracker.set_pending.assert_not_called()
        ctrl.risk_manager.register_open_trade.assert_not_called()

    @pytest.mark.parametrize("notional", [D("0"), D("-1"), D("NaN"), D("Infinity")])
    def test_invalid_action_notional_fails_before_any_reservation(self, notional):
        ctrl = self._ctrl()
        action = self._action(notional=notional)
        ctrl.budget_allocator.reserve = Mock(return_value=True)

        assert ctrl._register_grid_reservations("DOT-USDT", action, 1000.0) is False
        ctrl.budget_allocator.reserve.assert_not_called()

    def test_risk_registration_failure_rolls_back_other_reservations(self):
        ctrl = self._ctrl()
        action = self._action()
        ctrl.pair_volumes["DOT-USDT"] = 50_000_000
        ctrl.pair_spreads["DOT-USDT"] = 0.001
        ctrl.budget_allocator.reserve = Mock(return_value=True)
        ctrl.budget_allocator.release = Mock()
        ctrl.risk_manager.register_open_trade = Mock(side_effect=RuntimeError("risk store"))
        ctrl.bucket_tracker.clear_coin = Mock()

        assert ctrl._register_grid_reservations("DOT-USDT", action, 1000.0) is False
        ctrl.budget_allocator.release.assert_called_once_with("exec-1")
        ctrl.bucket_tracker.clear_coin.assert_called_once_with("DOT-USDT")
        assert ctrl.current_exposure_per_coin.get("DOT-USDT", D("0")) == D("0")

    def test_budget_reservation_failure_has_no_other_side_effects(self):
        ctrl = self._ctrl()
        action = self._action()
        ctrl.budget_allocator.reserve = Mock(return_value=False)
        ctrl.bucket_tracker.set_pending = Mock()
        ctrl.risk_manager.register_open_trade = Mock()

        assert ctrl._register_grid_reservations("DOT-USDT", action, 1000.0) is False
        ctrl.bucket_tracker.set_pending.assert_not_called()
        ctrl.risk_manager.register_open_trade.assert_not_called()
        assert ctrl.total_exposure == D("0")

    def test_exposure_registration_failure_rolls_back_budget_and_bucket(self):
        ctrl = self._ctrl()
        action = self._action()
        ctrl.budget_allocator.reserve = Mock(return_value=True)
        ctrl.budget_allocator.release = Mock()
        ctrl.bucket_tracker.set_pending = Mock()
        ctrl.bucket_tracker.clear_coin = Mock()
        ctrl._update_exposure_tracking = Mock(side_effect=RuntimeError("state error"))
        ctrl.risk_manager.register_open_trade = Mock()

        assert ctrl._register_grid_reservations("DOT-USDT", action, 1000.0) is False
        ctrl.bucket_tracker.clear_coin.assert_called_once_with("DOT-USDT")
        ctrl.budget_allocator.release.assert_called_once_with("exec-1")
        ctrl.risk_manager.register_open_trade.assert_not_called()

    def test_grid_reservation_is_committed_before_action_and_not_duplicated(self):
        ctrl = self._ctrl()
        action = self._action()
        ctrl.pair_volumes["DOT-USDT"] = 50_000_000
        ctrl.pair_spreads["DOT-USDT"] = 0.001
        ctrl.budget_allocator.reserve = Mock(return_value=True)

        assert ctrl._register_grid_reservations("DOT-USDT", action, 1000.0) is True
        assert ctrl.active_coins["DOT-USDT"] == "exec-1"
        assert ctrl.current_exposure_per_coin["DOT-USDT"] == D("40")
        assert ctrl.bucket_tracker.get_coin_total("DOT-USDT") == pytest.approx(40.0)
        ctrl.bucket_tracker.can_add("AVAX-USDT", 360.0)
        assert ctrl.bucket_tracker.get_coin_total("DOT-USDT") == pytest.approx(40.0)

    def test_real_exposure_state_write_failure_rolls_back_everything(self):
        class FailingExposureWrite(dict):
            def __setitem__(self, key, value):
                if key == "DOT-USDT":
                    raise RuntimeError("simulated exposure state write failure")
                return super().__setitem__(key, value)

        ctrl = self._ctrl()
        action = self._action()
        ctrl.pair_volumes["DOT-USDT"] = 50_000_000
        ctrl.pair_spreads["DOT-USDT"] = 0.001
        ctrl.current_exposure_per_coin = FailingExposureWrite(
            {"AVAX-USDT": D("33")}
        )
        ctrl.total_exposure = D("33")
        ctrl.active_coins = {}
        ctrl.budget_allocator.reserve(
            "existing", "AVAX-USDT", D("33"), 7, 999.0
        )
        ctrl.bucket_tracker.set_pending("AVAX-USDT", 33.0)
        ctrl.risk_manager.register_open_trade(
            symbol="AVAX-USDT",
            notional=D("33"),
            now=999.0,
        )

        assert ctrl._register_grid_reservations(
            "DOT-USDT", action, 1000.0, primary=True
        ) is False

        assert ctrl.current_exposure_per_coin == {"AVAX-USDT": D("33")}
        assert ctrl.total_exposure == D("33")
        assert ctrl.active_coins == {}
        assert ctrl.budget_allocator.total_reserved == D("33")
        assert ctrl.bucket_tracker.get_coin_total("DOT-USDT") == pytest.approx(0.0)
        assert ctrl.bucket_tracker.get_coin_total("AVAX-USDT") == pytest.approx(33.0)
        assert ctrl.risk_manager.total_open_notional == D("33")
        assert ctrl.active_executor_id is None

    def test_additional_slot_does_not_replace_legacy_primary_reference(self):
        ctrl = self._ctrl()
        ctrl.active_executor_id = "primary"
        ctrl.budget_allocator.reserve = Mock(return_value=True)
        action = self._action()

        assert ctrl._register_grid_reservations(
            "DOT-USDT", action, 1000.0, primary=False
        ) is True
        assert ctrl.active_executor_id == "primary"

    def test_grid_action_builder_has_no_controller_state_side_effects(self):
        source = inspect.getsource(MultiCoinGridController._create_grid_action)
        assert "self.active_executor_id =" not in source
        assert "self.entry_prices[symbol] =" not in source
        assert "self._executor_creation_timestamps[" not in source

    def test_additional_slot_uses_its_own_allocation_grid_count(self):
        source = inspect.getsource(MultiCoinGridController.determine_executor_actions)
        marker = "self._dynamic_num_grids = allocation.num_grids"
        assert source.count(marker) == 2
        additional_start = source.index("for coin_index, candidate_coin")
        assert marker in source[additional_start:]

    def test_close_releases_unrestored_block_and_capacity(self):
        ctrl = self._ctrl()
        ctrl.active_coins["NEW-USDT"] = "exec-unknown"
        ctrl._unrestored_bucket_reservations = {"NEW-USDT": D("80")}

        ctrl._clear_position_tracking_after_confirmed_close(
            "NEW-USDT", "exec-unknown", reason="confirmed_close"
        )

        assert ctrl._unrestored_bucket_reservations == {}
        assert ctrl._risk_budget_admits_slot("DOT-USDT") is True

    def test_old_close_event_cannot_clear_new_executor_pair_state(self):
        ctrl = self._ctrl()
        ctrl.active_coins["DOT-USDT"] = "new-executor"
        ctrl.active_coin = "DOT-USDT"
        ctrl.active_executor_id = "new-executor"
        ctrl.entry_prices["DOT-USDT"] = D("100")
        ctrl._update_exposure_tracking("DOT-USDT", D("120"))
        ctrl.bucket_tracker.set_pending("DOT-USDT", 120.0)
        ctrl._unrestored_bucket_reservations = {}

        ctrl._clear_position_tracking_after_confirmed_close(
            "DOT-USDT", "old-executor", reason="late_close"
        )

        assert ctrl.active_coins["DOT-USDT"] == "new-executor"
        assert ctrl.entry_prices["DOT-USDT"] == D("100")
        assert ctrl.current_exposure_per_coin["DOT-USDT"] == D("120")
        assert ctrl.bucket_tracker.get_coin_total("DOT-USDT") == pytest.approx(120.0)

    def test_matching_close_cleans_once_and_duplicate_is_noop(self):
        ctrl = self._ctrl()
        ctrl.active_coins["DOT-USDT"] = "executor"
        ctrl.entry_prices["DOT-USDT"] = D("100")
        ctrl._update_exposure_tracking("DOT-USDT", D("120"))
        ctrl.bucket_tracker.set_pending("DOT-USDT", 120.0)
        ctrl.budget_allocator.reserve(
            "executor", "DOT-USDT", D("120"), 7, 1000.0
        )

        ctrl._clear_position_tracking_after_confirmed_close("DOT-USDT", "executor")
        ctrl._clear_position_tracking_after_confirmed_close("DOT-USDT", "executor")

        assert "DOT-USDT" not in ctrl.active_coins
        assert "DOT-USDT" not in ctrl.entry_prices
        assert ctrl.total_exposure == D("0")
        assert ctrl.bucket_tracker.get_coin_total("DOT-USDT") == pytest.approx(0.0)
        assert ctrl.budget_allocator.total_reserved == D("0")
