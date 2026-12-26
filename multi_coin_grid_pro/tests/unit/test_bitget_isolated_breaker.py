"""Offline regression tests. No exchange client is started."""
import asyncio
import unittest
from decimal import Decimal
from types import MethodType, SimpleNamespace
from unittest.mock import AsyncMock, Mock

from hummingbot.connector.exchange.bitget.bitget_exchange import BitgetExchange
from hummingbot.strategy_v2.models.executor_actions import StopExecutorAction
from hummingbot.strategy_v2.models.executors import EarlyStopReason
from multi_coin_grid_pro.core.reason_codes import ReasonCode, Stage
from multi_coin_grid_pro.core.risk_buckets import BucketExposureTracker, MarketMetrics
from multi_coin_grid_pro.observability.console_reporter import ConsoleReporter
from multi_coin_grid_pro.spot_bitget.controller import BitgetAPIOrderBookDataSource, SpotGridBitgetController
from multi_coin_grid_pro.spot_bitget.volatility import isolation_check, ticker_sample
from multi_coin_grid_pro.utils.budget_allocator import BudgetAllocator

PAIR = "MTX-USDT"
REFS = {"BTC-USDT", "ETH-USDT", "SOL-USDT", "BNB-USDT", "AVAX-USDT", "LINK-USDT"}
POOL = [PAIR, "OTHER-USDT"]


def batch(price, now):
    rows = {p.replace("-", ""): ("100", str(now * 1000)) for p in REFS.union(POOL)}
    rows["MTXUSDT"] = (str(price), str(now * 1000))
    return rows


class TestEvidence(unittest.TestCase):
    def test_bad_evidence(self):
        for bad in (("100", 964999), ("100", 1000001), ("100", 997999), (0, 1000000),
                    ("nan", 1000000), ("inf", 1000000), ("100", None), None):
            with self.subTest(bad=bad):
                rows = batch(100, 1000)
                rows["ETHUSDT"] = bad
                self.assertIsNone(ticker_sample(rows, PAIR, 100, 1000, 35000, POOL, REFS))
        self.assertIsNone(ticker_sample(batch(99, 1000), PAIR, 100, 1000, 35000, POOL, REFS))

    def test_reversal_and_frozen_time(self):
        def row(now, btc, value):
            data = batch(value, now)
            data["BTCUSDT"] = (btc, now * 1000)
            return {"market": ticker_sample(data, PAIR, value, now, 35000, POOL, REFS)}

        first, last = row(1000, 100, 100), row(1033, 100, 106)
        for history in ([first, row(1015, 101, 100), last], [first, row(1000, 100, 106)],
                        [last, first], [first, row(1061, 100, 106)], [first, {}, last]):
            self.assertFalse(isolation_check(history, PAIR, REFS, 60, 5)[0])
        self.assertTrue(isolation_check([first, first, last], PAIR, REFS, 60, 5)[0])
        self.assertFalse(isolation_check([first, last], "BTC-USDT", REFS, 60, 5)[0])
        self.assertFalse(isolation_check([first, last], PAIR, {"BTC-USDT"}, 60, 5)[0])


class TestBitgetController(unittest.TestCase):
    def setUp(self):
        c = self.c = SpotGridBitgetController.__new__(SpotGridBitgetController)
        c.config = SimpleNamespace(
            isolated_breaker_enabled=True, connector_name="bitget", paper_trading=False,
            quote_asset="USDT", close_cooldowns={"stop_loss_sec": 21600}, max_price_age_ms=35000,
            risk_limits=SimpleNamespace(max_daily_loss_pct=3),
            use_multi_timeframe=True, emergency_exit_cooldown_sec=1800,
            trend_min_change_pct=0.0015,
            id="test", controller_name="test",
            market_regime={"btc_symbol": "BTC-USDT", "altcoin_breadth_sample_pairs": list(REFS - {"BTC-USDT"})},
        )
        c.config.get_effective_blacklist = Mock(return_value=set())
        self.now = 1000
        c.market_data_provider = SimpleNamespace(time=lambda: self.now)
        c.trend_calculator = Mock()
        c.connector = Mock()
        c.logger = Mock()
        c.monitored_coins = POOL.copy()
        c.entry_prices, c.price_history_for_volatility, c._pair_blocks = {}, {}, {}
        c.active_coins, c.current_exposure_per_coin = {}, {}
        c.circuit_breaker_threshold_pct, c.circuit_breaker_window_seconds = 5.0, 60
        c.circuit_breaker_active = c.api_error_paused = c._graceful_stop_requested = False
        c.active_coin, c.active_executor_id = PAIR, "x"
        c.executors_info = [SimpleNamespace(id="x", is_active=True)]
        c.risk_manager = SimpleNamespace(
            daily_loss_pct=0,
            switch_cooldown_remaining=lambda now: 0,
            note_exit=Mock(),
        )
        c.time_based_filter = None
        c.last_insufficient_balance_time = {}
        c.insufficient_balance_cooldown_seconds = 1800
        c.should_exit_position = Mock(return_value=None)
        c._add_to_blacklist = Mock()
        c.event_logger = Mock()
        for method in ("_sync_risk_state", "_reconcile_stale_exposure", "_run_adaptive_buy_shadow",
                       "_startup_exposure_gate", "_ensure_risk_reference", "_is_executor_actually_active"):
            setattr(c, method, Mock(return_value=True))
        c._check_professional_exit_signals = Mock(return_value=[])
        c._create_stop_action = Mock(return_value=StopExecutorAction(
            controller_id="test",
            executor_id="x",
            early_stop_reason=EarlyStopReason.EMERGENCY_EXIT,
        ))

    def feed(self, price, now, rows=None):
        self.now = now
        self.c.trend_calculator.get_trend.return_value = SimpleNamespace(current_price=price)
        self.c.connector.spot_ticker_batch.return_value = batch(price, now) if rows is None else rows

    def seed_missing_executor_with_open_buy(self, elapsed, pool=True):
        c = self.c
        self.now = 1000 + elapsed
        c.monitored_coins = POOL.copy() if pool else []
        c.active_coins = {PAIR: "x"}
        c.active_coin, c.active_executor_id = PAIR, "x"
        c.executors_info = []
        c._executor_creation_times = {"x": 1000}
        c.current_exposure_per_coin = {PAIR: Decimal("42.50")}
        c.total_exposure = Decimal("42.50")
        c.coin_error_count = {}
        c.auto_blacklisted_coins = set()
        c.max_errors_per_coin = 5
        c.price_history_for_volatility = {PAIR: []}
        c.global_risk_manager = Mock()
        c.budget_allocator = BudgetAllocator()
        c.budget_allocator.reserve("x", PAIR, Decimal("42.50"), 4, 1000)
        c.bucket_tracker = BucketExposureTracker(425.0)
        c.bucket_tracker.set_pending(
            PAIR,
            42.5,
            MarketMetrics(volume_24h_usd=3_000_000, spread_pct=0.1),
        )
        c.risk_manager = SimpleNamespace(
            daily_loss_pct=0,
            switch_cooldown_remaining=lambda now: 0,
            release_allocation=Mock(),
            note_exit=Mock(),
        )
        c.connector.ready = True
        c.connector.current_timestamp = self.now
        c.connector._last_poll_timestamp = self.now
        c.connector.get_balance = Mock(return_value=Decimal("0"))
        c.connector.get_available_balance = Mock(return_value=Decimal("382.5"))
        c.connector.in_flight_orders = {
            "buy-x": SimpleNamespace(
                trading_pair=PAIR,
                client_order_id="buy-x",
                is_open=True,
            )
        }
        c.config.balance_max_age_seconds = 120
        c.config.exposure_reconcile_grace_seconds = 120
        c._exposure_absent_since = {}
        c._reconcile_stale_exposure = MethodType(
            SpotGridBitgetController._reconcile_stale_exposure, c
        )
        c._is_executor_actually_active = MethodType(
            SpotGridBitgetController._is_executor_actually_active, c
        )
        c.api_error_paused = True
        c.api_error_paused_at = 1000
        c.consecutive_api_errors = 1
        c.should_exit_position = Mock(return_value=None)
        c.trend_calculator.trends = {}
        c._pair_exit_pending = Mock(return_value=False)
        c._pair_blocks = {}
        return c

    def assert_missing_executor_state_preserved(self, c):
        self.assertEqual(c.active_coins[PAIR], "x")
        self.assertEqual(c.active_coin, PAIR)
        self.assertEqual(c.active_executor_id, "x")
        self.assertEqual(c.total_exposure, Decimal("42.50"))
        self.assertEqual(c.current_exposure_per_coin[PAIR], Decimal("42.50"))
        self.assertEqual(c.budget_allocator.total_reserved, Decimal("42.50"))
        self.assertAlmostEqual(c.bucket_tracker.get_coin_total(PAIR), 42.5)
        c.risk_manager.release_allocation.assert_not_called()
        self.assertEqual(c.coin_error_count, {})
        self.assertNotIn(PAIR, c.auto_blacklisted_coins)

    def test_full_cycle_missing_executor_preserves_open_buy_state(self):
        for elapsed in (31, 121):
            for pool in (False, True):
                for breaker in (False, True):
                    with self.subTest(elapsed=elapsed, pool=pool, breaker=breaker):
                        c = self.seed_missing_executor_with_open_buy(elapsed, pool)
                        c.circuit_breaker_active = breaker
                        c._create_stop_action = Mock(return_value=None)
                        c.determine_executor_actions()
                        self.assert_missing_executor_state_preserved(c)

    def test_stop_action_missing_snapshot_preserves_state(self):
        c = self.seed_missing_executor_with_open_buy(121, True)
        c.circuit_breaker_active = True
        c._is_executor_actually_active = Mock(return_value=True)
        c._create_stop_action = MethodType(
            SpotGridBitgetController._create_stop_action, c
        )

        self.assertEqual(c.determine_executor_actions(), [])
        self.assert_missing_executor_state_preserved(c)

    def test_full_normal_selection_cycle_treats_missing_executor_as_active(self):
        c = self.seed_missing_executor_with_open_buy(121, True)
        c.circuit_breaker_active = False
        c.api_error_paused = False
        c._last_detected_regime = "CHOP"
        c._last_regime_score = None
        c._monitor_stop_loss_and_volatility = Mock()
        c.market_regime_filter = None
        c._get_current_max_slots = Mock(return_value=1)
        c.grid_suitability_scorer = None
        c.trend_calculator.get_top_n_coins.return_value = []
        c.trend_calculator.trends = {}
        c._create_stop_action = Mock(return_value=None)
        c._create_grid_action = Mock(return_value=None)

        c.determine_executor_actions()

        self.assert_missing_executor_state_preserved(c)
        self.assertEqual(c._create_grid_action.call_count, 0)

    def prime(self, price=100):
        self.feed(price, 1000)
        self.c._monitor_stop_loss_and_volatility()

    def test_drop_stop_then_only_one_coin_blocked(self):
        c = self.c
        self.prime(0.1173)
        self.feed(0.1102, 1033)
        actions = c.determine_executor_actions()
        self.assertEqual([a.executor_id for a in actions], ["x"])
        c._create_stop_action.assert_called_once_with(emergency=True, stop_reason="circuit_breaker")
        self.assertFalse(c.circuit_breaker_active)
        self.assertIn("EXIT_PENDING", c._breaker_status())
        self.assertIsNone(c._create_grid_action("OTHER-USDT"))
        self.now += 10
        c.executors_info = []
        self.assertEqual(c.determine_executor_actions(), [])
        c._clear_position_tracking_after_confirmed_close("OTHER-USDT", "y")
        self.assertTrue(c._pair_exit_pending())
        c._clear_position_tracking_after_confirmed_close(PAIR, "x")
        self.assertFalse(c._pair_exit_pending())
        self.assertEqual(c._blocked_pairs(), {PAIR})
        self.assertIsNone(c._create_grid_action(PAIR))
        self.assertIn("PAIR MTX-USDT", c._breaker_status())
        self.now = 1033 + 21599
        self.assertEqual(c._blocked_pairs(), {PAIR})
        self.now += 1
        self.assertEqual(c._breaker_status(), "clear")

    def test_unrelated_pair_can_pass_route_after_closure(self):
        c = self.c
        source = Mock(spec=BitgetAPIOrderBookDataSource)
        source.order_book_route.return_value = "v2"
        c.connector.order_book_tracker._data_source = source
        self.prime()
        self.feed(106, 1033)
        c.determine_executor_actions()
        c.executors_info[0].status = SimpleNamespace(name="SHUTTING_DOWN")
        self.assertEqual(c.determine_executor_actions(), [])
        c._create_stop_action.assert_called_once()
        self.assertFalse(c._entry_market_supported("OTHER-USDT"))
        c._clear_position_tracking_after_confirmed_close(PAIR, "x")
        self.assertTrue(c._entry_market_supported("OTHER-USDT"))
        self.assertFalse(c._entry_market_supported(PAIR))
        self.now += 21600
        self.assertTrue(c._entry_market_supported(PAIR))

    def test_global_on_trigger_tick_and_manual_latch(self):
        c = self.c
        self.prime()
        self.feed(106, 1033, {})
        self.assertEqual(len(c.determine_executor_actions()), 1)
        self.assertTrue(c.circuit_breaker_active)
        c.executors_info = []
        c._clear_position_tracking_after_confirmed_close(PAIR, "x")
        self.now += 86400
        self.assertEqual(c.determine_executor_actions(), [])
        self.assertTrue(c.circuit_breaker_active)
        self.assertIsNone(c._create_grid_action("OTHER-USDT"))

    def test_rise_at_threshold_and_no_double_stop(self):
        self.prime()
        self.feed(105, 1030)
        stop = StopExecutorAction(
            controller_id="test",
            executor_id="x",
            early_stop_reason=EarlyStopReason.PROFIT_LOCK,
        )
        self.c._check_professional_exit_signals.return_value = [stop]
        actions = self.c.determine_executor_actions()
        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0].early_stop_reason, EarlyStopReason.EMERGENCY_EXIT)
        self.c._create_stop_action.assert_called_once_with(
            emergency=True, stop_reason="circuit_breaker"
        )
        self.assertEqual(self.c._blocked_pairs(), {PAIR})

    def test_global_preserved(self):
        for case in ("btc", "other", "missing", "paper", "off", "error", "repeated", "no_cooldown"):
            with self.subTest(case=case):
                self.setUp()
                self.prime()
                c = self.c
                rows = batch(94, 1033)
                if case == "btc":
                    rows["BTCUSDT"] = ("99", 1033000)
                elif case == "other":
                    rows["OTHERUSDT"] = ("105", 1033000)
                elif case == "missing":
                    rows.pop("LINKUSDT")
                elif case == "paper":
                    c.config.paper_trading = True
                elif case == "off":
                    c.config.isolated_breaker_enabled = False
                elif case == "error":
                    c.connector.spot_ticker_batch.side_effect = ValueError()
                elif case == "no_cooldown":
                    c.config.close_cooldowns = {}
                else:
                    c._last_pair_break_at = 1000
                self.feed(94, 1033, rows)
                c._monitor_stop_loss_and_volatility()
                self.now += 86400
                self.assertTrue(c.circuit_breaker_active)
                self.assertIn("GLOBAL", c._breaker_status())
                self.assertEqual(c._blocked_pairs(), set())

    def test_removed_coin_is_excluded_before_ranking_and_after_reintroduction(self):
        c = self.c
        c.monitored_coins = ["OTHER-USDT"]
        c.trend_calculator.trends = {PAIR: Mock(), "OTHER-USDT": Mock()}

        self.assertEqual(c._entry_pool_exclusions(), {PAIR})
        self.assertFalse(c._entry_pool_allows(PAIR))
        self.assertTrue(c._entry_pool_allows("OTHER-USDT"))

        c.monitored_coins.append(PAIR)
        self.assertTrue(c._entry_pool_allows(PAIR))

    def test_stale_cache_cannot_return_through_fallback(self):
        c = self.c
        c.monitored_coins = ["OTHER-USDT"]
        c.trend_calculator._debug_info = {
            "top_10": [("BEST-USDT", 3.0), (PAIR, 2.0), ("OTHER-USDT", 1.0)]
        }
        c.active_coins = {}
        c._risk_budget_admits_slot = Mock(return_value=True)
        c._check_smart_entry_filter = Mock(return_value=True)
        c._check_multi_timeframe_buy = Mock(return_value=True)
        c._check_multi_timeframe_buy_conditions = Mock(return_value=True)

        selected = c._select_entry_fallback(set(), True, [])

        self.assertEqual(selected, "OTHER-USDT")
        c._check_smart_entry_filter.assert_called_once_with("OTHER-USDT")

    def test_empty_pool_blocks_entry_but_preserves_active_exit_handling(self):
        c = self.c
        stop = SimpleNamespace(executor_id="x")
        c.monitored_coins = []
        c.trend_calculator.trends = {PAIR: Mock()}
        c._check_professional_exit_signals = Mock(return_value=[stop])
        c._monitor_stop_loss_and_volatility = Mock()

        actions = c.determine_executor_actions()

        self.assertEqual(actions, [stop])
        c._monitor_stop_loss_and_volatility.assert_called_once()
        self.assertFalse(c._new_entry_pool_available())
        self.assertIsNone(c._create_grid_action(PAIR))

    def test_empty_pool_reaches_legacy_emergency_exit_without_duplicate_stop(self):
        c = self.c
        emergency_stop = StopExecutorAction(
            controller_id="test",
            executor_id="x",
            early_stop_reason=EarlyStopReason.EMERGENCY_EXIT,
        )
        c.monitored_coins = []
        c.trend_calculator.trends = {PAIR: Mock()}
        c._check_professional_exit_signals = Mock(return_value=[])
        c.should_exit_position = Mock(return_value="emergency_exit")
        c._create_stop_action = Mock(return_value=emergency_stop)

        actions = c.determine_executor_actions()

        self.assertEqual(actions, [emergency_stop])
        c.should_exit_position.assert_called_once_with(PAIR)
        c._create_stop_action.assert_called_once_with(
            emergency=True, stop_reason="emergency_exit"
        )
        c._add_to_blacklist.assert_called_once()
        c.risk_manager.note_exit.assert_called_once()

        c._check_professional_exit_signals.return_value = [emergency_stop]
        c._create_stop_action.reset_mock()
        c.risk_manager.note_exit.reset_mock()
        c._add_to_blacklist.reset_mock()

        actions = c.determine_executor_actions()

        self.assertEqual(actions, [emergency_stop])
        c._create_stop_action.assert_not_called()
        c.risk_manager.note_exit.assert_not_called()
        c._add_to_blacklist.assert_not_called()

    def _prepare_stop_combination(self, source: str, empty_pool: bool):
        c = self.c
        profit_stop = StopExecutorAction(
            controller_id="test",
            executor_id="x",
            early_stop_reason=EarlyStopReason.PROFIT_LOCK,
            stop_event={
                "correlation_id": "profit-x",
                "symbol": PAIR,
                "stage": Stage.EXECUTION,
                "reason_code": ReasonCode.PROFIT_LOCK,
                "reason_msg": "profit lock",
                "metadata": {},
            },
        )
        emergency_stop = StopExecutorAction(
            controller_id="test",
            executor_id="x",
            early_stop_reason=EarlyStopReason.EMERGENCY_EXIT,
        )
        c._check_professional_exit_signals = Mock(return_value=[profit_stop])
        c._create_stop_action = Mock(return_value=emergency_stop)
        c._monitor_stop_loss_and_volatility = Mock()
        c.should_exit_position = Mock(return_value=None)
        c.market_regime_filter = None
        c._last_detected_regime = "BULL"
        c.trend_calculator.trends = {}
        c.auto_blacklisted_coins = set()
        c.session_blacklist = {}
        c.monitored_coins = [] if empty_pool else POOL.copy()

        if source == "blacklist":
            c.config.get_effective_blacklist.return_value = {PAIR}
        elif source == "circuit_breaker":
            c.circuit_breaker_active = True
        elif source == "pair_breaker":
            c._pending_pair_exit = (PAIR, "x")
        elif source == "legacy_exit":
            pass
        elif source == "api_error_pause":
            c.api_error_paused = True
            c.api_error_paused_at = self.now
            c.consecutive_api_errors = 10
        else:
            raise AssertionError(source)
        return c

    def test_exit_sources_coalesce_to_one_highest_priority_stop(self):
        for empty_pool in (False, True):
            for source in ("blacklist", "circuit_breaker", "pair_breaker", "api_error_pause"):
                with self.subTest(source=source, empty_pool=empty_pool):
                    self.setUp()
                    c = self._prepare_stop_combination(source, empty_pool)

                    actions = c.determine_executor_actions()
                    stops = [a for a in actions if isinstance(a, StopExecutorAction)]

                    self.assertEqual(len(stops), 1)
                    self.assertEqual(stops[0].executor_id, "x")
                    self.assertEqual(
                        stops[0].early_stop_reason,
                        EarlyStopReason.EMERGENCY_EXIT,
                    )
                    if source == "pair_breaker":
                        c._create_stop_action.assert_called_once_with(
                            emergency=True, stop_reason="circuit_breaker"
                        )
                    actions.finalize()
                    self.assertNotIn(
                        ReasonCode.PROFIT_LOCK,
                        [call.kwargs["reason_code"] for call in c.event_logger.emit_gate_denied.call_args_list],
                    )

    def test_winning_profit_lock_event_is_emitted_once(self):
        c = self._prepare_stop_combination("legacy_exit", False)
        actions = c.determine_executor_actions()
        stops = [a for a in actions if isinstance(a, StopExecutorAction)]

        self.assertEqual(len(stops), 1)
        self.assertEqual(stops[0].early_stop_reason, EarlyStopReason.PROFIT_LOCK)
        actions.finalize()
        c.event_logger.emit_gate_denied.assert_called_once()
        actions.finalize()
        c.event_logger.emit_gate_denied.assert_called_once()

    def test_legacy_emergency_coalesces_after_profit_lock_in_filled_pool(self):
        c = self._prepare_stop_combination("legacy_exit", False)
        c.should_exit_position = Mock(return_value="emergency_exit")
        c._get_current_max_slots = Mock(return_value=3)
        c._purge_expired_blacklist = Mock()
        c.risk_manager.coins_in_exit_cooldown = Mock(return_value={})
        c.trend_calculator.get_top_n_coins = Mock(return_value=[])
        c.trend_calculator._debug_info = {
            "sufficient": 0,
            "total": 0,
            "best": None,
            "top_10": [],
            "all_count": 0,
            "min_trend": 0.0015,
        }
        c._build_orderbook_config = Mock(return_value={})
        c._build_atr_selection_config = Mock(return_value=None)
        c._get_trade_direction_for_discovery = Mock(return_value="long")
        c.grid_suitability_scorer = None
        c._last_detected_regime = "BULL"
        c._log_momentum_candidates_detect_only = Mock()
        c._prefetch_orderbooks_shadow = Mock()
        c.pick_first_inactive = Mock(return_value=None)
        c._log_entry_decision = Mock()
        c._update_idle_mode_after_no_edge = Mock()
        c._last_smart_entry_trace = None

        actions = c.determine_executor_actions()
        stops = [a for a in actions if isinstance(a, StopExecutorAction)]

        c.should_exit_position.assert_called_once_with(PAIR)
        self.assertEqual(len(stops), 1)
        c._create_stop_action.assert_called_once()
        self.assertEqual(stops[0].early_stop_reason, EarlyStopReason.EMERGENCY_EXIT)
        c.risk_manager.note_exit.assert_called_once()
        c._add_to_blacklist.assert_called_once()

    def test_stop_coalescing_keeps_different_executors_independent(self):
        c = self._prepare_stop_combination("circuit_breaker", False)
        other_stop = StopExecutorAction(
            controller_id="test",
            executor_id="y",
            early_stop_reason=EarlyStopReason.PROFIT_LOCK,
        )
        profit_stop = StopExecutorAction(
            controller_id="test",
            executor_id="x",
            early_stop_reason=EarlyStopReason.PROFIT_LOCK,
        )
        c._check_professional_exit_signals.return_value = [profit_stop, other_stop]

        actions = c.determine_executor_actions()
        stops = [a for a in actions if isinstance(a, StopExecutorAction)]

        self.assertEqual({a.executor_id for a in stops}, {"x", "y"})
        self.assertEqual(len(stops), 2)
        self.assertEqual(
            next(a for a in stops if a.executor_id == "x").early_stop_reason,
            EarlyStopReason.EMERGENCY_EXIT,
        )

    def test_other_connectors_keep_original_empty_pool_early_return(self):
        c = self.c
        c.config.connector_name = "kraken"
        c.monitored_coins = []
        c.should_exit_position = Mock(return_value="emergency_exit")

        self.assertEqual(c.determine_executor_actions(), [])
        c.should_exit_position.assert_not_called()

    def test_no_trigger_below_threshold_or_outside_window(self):
        self.prime()
        self.feed(104.99, 1030)
        self.c._monitor_stop_loss_and_volatility()
        self.feed(112, 1090)
        self.c._monitor_stop_loss_and_volatility()
        self.assertEqual(self.c._breaker_status(), "clear")

    def test_hourly_report_shows_breaker_without_fake_intents(self):
        reporter = ConsoleReporter.__new__(ConsoleReporter)
        reporter.aggregator = Mock()
        reporter.aggregator.get_summary_stats.return_value = dict(
            total_intents=0, total_denied=0, denial_rate=0, top_rejection_reasons=[])
        reporter.aggregator.get_schedule_pauses.return_value = []
        reporter.aggregator.get_missed_opportunities.return_value = []
        reporter._log, reporter._report_momentum_guards = Mock(), Mock()
        reporter.report_summary(hours=1, breaker_status="EXIT_PENDING MTX-USDT")
        reporter._log.assert_any_call("Current breaker: EXIT_PENDING MTX-USDT")
        reporter._log.assert_any_call("Total intents evaluated: 0")


class TestBatch(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def tearDownClass(cls):
        asyncio.set_event_loop(asyncio.new_event_loop())
        super().tearDownClass()

    async def test_unrequested_references_no_extra_request(self):
        data = [{"symbol": k, "lastPr": p, "ts": t} for k, (p, t) in batch(100, 1000).items()]
        exchange = SimpleNamespace(
            _last_traded_prices_lock=asyncio.Lock(), _last_traded_prices_cache={},
            _last_traded_prices_cache_ttl=3, exchange_symbol_associated_to_pair=AsyncMock(return_value="MTXUSDT"),
            _request_all_tickers=AsyncMock(return_value={"data": data}),
        )
        prices = await BitgetExchange.get_last_traded_prices(exchange, [PAIR])
        self.assertEqual(prices, {PAIR: 100.0})
        self.assertEqual(BitgetExchange.spot_ticker_batch(exchange), batch(100, 1000))
        exchange._request_all_tickers.assert_awaited_once()
