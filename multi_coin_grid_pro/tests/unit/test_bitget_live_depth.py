"""Offline regression tests for Bitget live spot admission. Never call an exchange."""
import unittest
from decimal import Decimal as D
from types import MethodType, SimpleNamespace as NS
from unittest.mock import Mock, patch

from hummingbot.core.data_type.common import TradeType
from hummingbot.core.data_type.order_book_row import OrderBookRow
from hummingbot.strategy_v2.executors.grid_executor.grid_executor import GridExecutor
from multi_coin_grid_pro.controllers.multi_coin_grid_controller import MultiCoinGridController
from multi_coin_grid_pro.logic.bitget_depth import book_time_ms, capped_quote, check_book
from multi_coin_grid_pro.utils.staleness_guard import StalenessGuard
from multi_coin_grid_pro.utils.trend_calculator import TrendCalculator

PAIR = "TEST-USDT"
NOW = 1800000000
STAMP = NOW * 1000


def bind(obj, cls, names):
    for name in names.split():
        setattr(obj, name, MethodType(getattr(cls, name), obj))
    return obj


class TestBitgetLiveDepth(unittest.TestCase):
    def setUp(self):
        clock = patch("time.time", return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)
        self.bids = [OrderBookRow(99.9, 2, STAMP)]
        self.asks = [OrderBookRow(100.1, 2, STAMP)]
        self.book = NS(snapshot_uid=STAMP, last_diff_uid=0,
                       bid_entries=lambda: iter(self.bids), ask_entries=lambda: iter(self.asks))
        self.rules = NS(min_notional_size=D(1), min_base_amount_increment=D("0.00001"),
                        min_price_increment=D("0.0001"))
        self.exchange = Mock(trading_rules={PAIR: self.rules})
        self.exchange.get_order_book.return_value = self.book
        self.config = NS(connector_name="bitget", quote_asset="USDT", paper_trading=False,
                         total_amount_quote=D(400), min_order_amount_quote=D(10), max_orderbook_age_ms=60000,
                         orderbook_liquidity=dict(enabled=True, mode="live", min_depth_multiplier=5,
                                                  depth_levels=10, depth_pct_range=0.5, regime_aware=True))
        self.controller = bind(NS(config=self.config, market_regime_filter=None, logger=Mock(), staleness_guard=None,
                                  connector=self.exchange, _record_entry_reject=Mock(),
                                  _has_orderbook_subscription=Mock(return_value=True)),
                               MultiCoinGridController, "_live_bitget_spot _bitget_live_depth _sync_bitget_freshness _book_allows_candidate "
                               "_build_orderbook_config _approve_grid_book _check_order_book_depth")
        self.grid = NS(id="fixture", connector_name="bitget", trading_pair=PAIR, total_amount_quote=D("42.56"),
                       min_order_amount_quote=D(10), min_spread_between_orders=D("0.005"), start_price=D(96),
                       end_price=D(104), max_executed_open_orders=2, custom_info={},
                       triple_barrier_config=NS(open_order_type="LIMIT"))
        self.policy = self.controller._build_orderbook_config()

    def test_book_age_is_not_reset_by_reading(self):
        self.book.snapshot_uid -= 60001
        self.book.last_applied_trade = NOW
        guard = StalenessGuard(max_orderbook_age_ms=60000)
        for _ in range(2):
            guard.update_orderbook(PAIR, source_ms=book_time_ms(self.book))
            self.assertGreater(guard.get_orderbook_age_ms(PAIR), 60000)
            self.assertFalse(self.controller._approve_grid_book(self.grid))
        self.book.last_diff_uid = STAMP - 60000
        self.assertTrue(self.controller._approve_grid_book(self.grid))

    def test_partial_or_stale_ticker_cannot_borrow_fresh_book_time(self):
        ctrl = self.controller
        ctrl.monitored_coins = [PAIR]
        ctrl.staleness_guard = StalenessGuard(max_price_age_ms=35000, max_orderbook_age_ms=60000)
        ctrl.trend_calculator = Mock()
        ctrl.trend_calculator.get_trend.return_value = NS(current_price=D("100"))
        for row, expected in ((("100", str(STAMP)), True), (None, False), (("100", STAMP - 35001), False),
                              (("101", STAMP), False), (("100", STAMP + 1), False), (("100", STAMP), True)):
            with self.subTest(row=row):
                self.exchange.spot_ticker_batch.return_value = {"TESTUSDT": row} if row else {}
                ctrl._sync_bitget_freshness()
                self.assertEqual(ctrl.staleness_guard.get_orderbook_age_ms(PAIR), 0)
                self.assertEqual(ctrl._approve_grid_book(self.grid), expected)

    def test_fresh_ticker_cannot_refresh_an_old_or_missing_book(self):
        ctrl = self.controller
        ctrl.monitored_coins = [PAIR]
        ctrl.staleness_guard = StalenessGuard(max_price_age_ms=35000, max_orderbook_age_ms=60000)
        ctrl.trend_calculator = Mock()
        ctrl.trend_calculator.get_trend.return_value = NS(current_price=D("100"))
        self.exchange.spot_ticker_batch.return_value = {"TESTUSDT": ("100", STAMP)}
        self.book.snapshot_uid -= 90000
        ctrl._sync_bitget_freshness()
        self.assertEqual(ctrl.staleness_guard.get_orderbook_age_ms(PAIR), 90000)
        self.exchange.get_order_book.side_effect = KeyError(PAIR)
        ctrl._sync_bitget_freshness()
        self.assertIsNone(ctrl.staleness_guard.get_orderbook_age_ms(PAIR))
        self.assertEqual(ctrl.staleness_guard.get_price_age_ms(PAIR), 0)

    def test_bad_timestamps_rejected(self):
        for stamp in (0, None, NOW, STAMP + 1, float("nan")):
            with self.subTest(stamp=stamp), self.assertRaises(ValueError):
                self.book.snapshot_uid = stamp
                check_book(self.exchange, PAIR, self.policy, 10)

    def test_empty_invalid_crossed_and_out_of_band(self):
        for rows in ([], [(100.1, 2)], [(100.2, 2)], [(99.9, float("nan"))], [(99.9, -1)],
                     [(99.9, 0.1), (99, 100)], [(99.9, 1), (99.91, 1)]):
            self.bids[:] = [OrderBookRow(p, a, STAMP) for p, a in rows]
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                check_book(self.exchange, PAIR, self.policy, 10)

    def test_only_first_ten_levels_count(self):
        self.asks[:] = [OrderBookRow(100.1 + i * 0.01, 0.01, STAMP) for i in range(10)]
        self.asks.append(OrderBookRow(100.3, 100, STAMP))
        self.assertFalse(self.controller._approve_grid_book(self.grid))

    def test_ranking_excludes_thin_ask_in_both_paths(self):
        trends = NS(trends={PAIR: NS(consensus_trend_pct=3., trend_pct=3., price_history=[1],
                                     has_sufficient_data=True)})
        self.asks[:] = [OrderBookRow(100.1, 0.1, STAMP)]
        self.assertEqual(TrendCalculator.get_top_n_coins(trends, 1, 1, orderbook_config=self.policy), [])
        self.assertEqual(trends._debug_info["depth_filtered"], 1)
        self.assertIsNone(TrendCalculator.get_best_coin(trends, 1, orderbook_config=self.policy))
        self.assertEqual(trends._debug_info["depth_filtered"], 1)

    def test_bootstrap_can_rank_but_cannot_create_without_a_book(self):
        self.controller._has_orderbook_subscription.return_value = False
        self.exchange.get_order_book.side_effect = KeyError(PAIR)
        trends = NS(trends={PAIR: NS(consensus_trend_pct=3., has_sufficient_data=True)})
        self.assertEqual(TrendCalculator.get_top_n_coins(trends, 1, 1, orderbook_config=self.policy), [PAIR])
        self.assertFalse(self.controller._approve_grid_book(self.grid))
        self.assertEqual(self.grid.custom_info, {})
        self.controller._record_entry_reject.assert_called_once_with("BITGET_BOOK_REJECTED")

    def test_minimum_preview_then_quantized_cap(self):
        count, quote, _ = GridExecutor.level_sizing(self.grid, self.rules, D(100))
        self.assertEqual((count, quote), (4, D("10.639")))
        self.assertEqual(capped_quote(count, quote, 2), D("21.278"))
        self.assertEqual(capped_quote(count, quote, None), D("42.556"))
        self.bids[:] = [OrderBookRow(99.9, 1, STAMP)]
        self.assertTrue(self.controller._check_order_book_depth(PAIR, 400 / 3))
        self.assertFalse(self.controller._approve_grid_book(self.grid))
        self.bids[:] = [OrderBookRow(99.9, 1.07, STAMP)]
        self.assertTrue(self.controller._approve_grid_book(self.grid))
        self.assertNotIn("live_book_filter", self.grid.custom_info["bitget_live_depth"])

    def test_regime_multiplier_preserved(self):
        self.controller.market_regime_filter = Mock()
        for trend, expected in ((4, 8), (0, 5), (-4, 10)):
            self.controller.market_regime_filter.get_market_regime_state.return_value = NS(
                btc_trend_4h=trend, btc_trend_24h=trend)
            self.assertEqual(self.controller._build_orderbook_config()["min_depth_multiplier"], expected)

    def test_stale_buy_deferred_then_retried_without_cancelling(self):
        self.assertTrue(self.controller._approve_grid_book(self.grid))
        level = NS(amount_quote=D("10.64"), side=TradeType.BUY, reset_open_order=Mock())
        executor = bind(Mock(config=self.grid, connectors={"bitget": self.exchange}, position_size_base=D(0),
                             grid_levels=[level] * 4), GridExecutor,
                        "_buy_book_ready _configured_open_order_cap adjust_and_place_open_order")
        executor._get_open_order_candidate.return_value = NS(price=D("99"), amount=D("0.1064"), order_side=TradeType.BUY)
        executor._colliding_open_buy_order_id.return_value = None
        executor._validated_place_order.return_value = None
        self.book.snapshot_uid -= 60001
        executor.adjust_and_place_open_order(level)
        executor._get_open_order_candidate.assert_not_called()
        executor._validated_place_order.assert_not_called()
        level.reset_open_order.assert_not_called()
        self.assertTrue(executor._buy_book_ready(NS(side=TradeType.SELL)))
        self.book.last_diff_uid = STAMP
        executor.adjust_and_place_open_order(level)
        executor._validated_place_order.assert_called_once()

    def test_executor_checks_actual_grid_and_inventory_on_every_attempt(self):
        self.assertTrue(self.controller._approve_grid_book(self.grid))
        level = NS(amount_quote=D("10.64"), side=TradeType.BUY)
        executor = bind(NS(config=self.grid, connectors={"bitget": self.exchange}, position_size_base=D(0),
                           grid_levels=[level] * 4, logger=Mock()), GridExecutor,
                        "_buy_book_ready _configured_open_order_cap")
        self.bids[:] = [OrderBookRow(99.9, 1.1, STAMP)]
        self.assertTrue(executor._buy_book_ready(level))
        executor.position_size_base = D("0.15")
        self.assertFalse(executor._buy_book_ready(level))
        executor.position_size_base = D(0)
        level.amount_quote = D("15")
        self.assertFalse(executor._buy_book_ready(level))
        self.exchange.get_order_book.side_effect = KeyError(PAIR)
        self.assertFalse(executor._buy_book_ready(level))

    def test_executor_without_live_policy_keeps_original_path(self):
        executor = NS(config=self.grid)
        self.assertTrue(GridExecutor._buy_book_ready(executor, NS(side=TradeType.BUY)))
        self.exchange.get_order_book.assert_not_called()

    def test_other_connectors_paper_and_shadow_are_untouched(self):
        for connector, paper, mode in (("kraken", False, "live"), ("okx", False, "live"),
                                       ("bitget", True, "live"), ("bitget", False, "shadow")):
            self.config.connector_name = connector
            self.config.paper_trading = paper
            self.config.orderbook_liquidity["mode"] = mode
            self.assertNotIn("live_book_filter", self.controller._build_orderbook_config())
            self.assertTrue(self.controller._approve_grid_book(self.grid))
        self.assertEqual(self.grid.custom_info, {})
        self.exchange.get_order_book.assert_not_called()
