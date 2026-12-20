import asyncio
import time
import unittest
from decimal import Decimal
from types import SimpleNamespace
from typing import Awaitable
from unittest.mock import AsyncMock, MagicMock, patch

from hummingbot.client.command.history_command import HistoryCommand
from hummingbot.client.performance import PerformanceMetrics
from hummingbot.core.data_type.common import OrderType, PositionAction, TradeType
from hummingbot.core.data_type.trade import Trade
from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee, DeductedFromReturnsTradeFee, TokenAmount
from hummingbot.core.rate_oracle.rate_oracle import RateOracle
from hummingbot.model.order import Order  # noqa — Order needs to be defined for TradeFill
from hummingbot.model.order_status import OrderStatus  # noqa — Order needs to be defined for TradeFill
from hummingbot.model.trade_fill import TradeFill

trading_pair = "HBOT-USDT"
base, quote = trading_pair.split("-")


class PerformanceMetricsUnitTest(unittest.TestCase):

    def tearDown(self) -> None:
        RateOracle._shared_instance = None
        super().tearDown()

    def mock_trade(self, id, amount, price, position="OPEN", type="BUY", fee=None):
        trade = MagicMock()
        trade.order_id = id
        trade.position = position
        trade.trade_type = type
        trade.amount = amount
        trade.price = price
        if fee:
            trade.trade_fee = fee.to_json()

        return trade

    def async_run_with_timeout(self, coroutine: Awaitable, timeout: int = 1):
        ret = asyncio.get_event_loop().run_until_complete(asyncio.wait_for(coroutine, timeout))
        return ret

    @staticmethod
    def connector(
        trading_pair: str,
        price,
        exchange: str = "bitget",
        age: float = 1.0,
        valid: bool = True,
        failure: Exception = None,
    ):
        now = time.time()
        if exchange == "bitget":
            book = SimpleNamespace(
                snapshot_uid=int((now - age) * 1000),
                last_diff_uid=int((now - age) * 1000),
                last_applied_trade=time.perf_counter() - age,
                last_trade_price_rest_updated=-1000,
            )
            data_source = SimpleNamespace(
                last_ws_update_age=lambda pair: age
            )
        elif exchange == "okx":
            book = SimpleNamespace(
                snapshot_uid=int(now - age),
                last_diff_uid=int(now - age),
                last_applied_trade=-1000,
                last_trade_price_rest_updated=-1000,
            )
            data_source = SimpleNamespace()
        else:
            book = SimpleNamespace(
                snapshot_uid=100,
                last_diff_uid=101,
                last_applied_trade=time.perf_counter() - age,
                last_trade_price_rest_updated=-1000,
            )
            data_source = SimpleNamespace()
        tracker = SimpleNamespace(
            is_order_book_valid=lambda pair: valid,
            data_source=data_source,
        )
        connector = SimpleNamespace(
            name=exchange,
            trading_pairs=[trading_pair],
            order_book_tracker=tracker,
        )
        connector.get_order_book = MagicMock(
            side_effect=failure if failure else None,
            return_value=book,
        )
        connector.get_price_by_type = MagicMock(return_value=price)
        return connector

    @staticmethod
    def edge_buy_fill():
        return TradeFill(
            config_file_path="spot_grid_bitget",
            strategy="spot_grid_bitget",
            market="bitget",
            symbol="EDGE-USDT",
            base_asset="EDGE",
            quote_asset="USDT",
            timestamp=int(time.time() * 1000),
            order_id="buy-edge",
            trade_type="BUY",
            order_type="LIMIT",
            price=Decimal("0.2088"),
            amount=Decimal("50.75"),
            trade_fee=AddedToCostTradeFee(
                flat_fees=[TokenAmount("EDGE", Decimal("0.05075"))]
            ).to_json(),
            exchange_trade_id="buy-edge-exchange",
            position=PositionAction.NIL.value,
        )

    def test_position_order_returns_nothing_when_no_open_and_no_close_orders(self):
        trade_for_open = [self.mock_trade(id=f"order{i}", amount=100, price=10, position="INVALID")
                          for i in range(3)]
        trades_for_close = [self.mock_trade(id=f"order{i}", amount=100, price=10, position="INVALID")
                            for i in range(2)]

        self.assertIsNone(PerformanceMetrics.position_order(trade_for_open, trades_for_close))

        trade_for_open[1].position = "OPEN"

        self.assertIsNone(PerformanceMetrics.position_order(trade_for_open, trades_for_close))

        trade_for_open[1].position = "INVALID"
        trades_for_close[-1].position = "CLOSE"

        self.assertIsNone(PerformanceMetrics.position_order(trade_for_open, trades_for_close))

    def test_position_order_returns_open_and_close_pair(self):
        trades_for_open = [self.mock_trade(id=f"order{i}", amount=100, price=10, position="INVALID")
                           for i in range(3)]
        trades_for_close = [self.mock_trade(id=f"order{i}", amount=100, price=10, position="INVALID")
                            for i in range(2)]

        trades_for_open[1].position = "OPEN"
        trades_for_close[-1].position = "CLOSE"

        selected_open, selected_close = PerformanceMetrics.position_order(trades_for_open.copy(),
                                                                          trades_for_close.copy())
        self.assertEqual(selected_open, trades_for_open[1])
        self.assertEqual(selected_close, trades_for_close[-1])

    def test_aggregated_position_with_no_trades(self):
        aggregated_buys, aggregated_sells = PerformanceMetrics.aggregate_position_order([], [])

        self.assertEqual(len(aggregated_buys), 0)
        self.assertEqual(len(aggregated_sells), 0)

    def test_aggregated_position_for_unrelated_trades(self):
        trades = []

        trades.append(self.mock_trade(id="order1", amount=100, price=10))
        trades.append(self.mock_trade(id="order2", amount=200, price=15))
        trades.append(self.mock_trade(id="order3", amount=300, price=20))

        aggregated_buys, aggregated_sells = PerformanceMetrics.aggregate_position_order(trades, [])

        self.assertEqual(aggregated_buys, trades)
        self.assertEqual(len(aggregated_sells), 0)

        aggregated_buys, aggregated_sells = PerformanceMetrics.aggregate_position_order([], trades)

        self.assertEqual(len(aggregated_buys), 0)
        self.assertEqual(aggregated_sells, trades)

    def test_aggregated_position_with_two_related_trades_from_three(self):
        trades = []

        trades.append(self.mock_trade(id="order1", amount=100, price=10))
        trades.append(self.mock_trade(id="order2", amount=200, price=15))
        trades.append(self.mock_trade(id="order1", amount=300, price=20))

        aggregated_buys, aggregated_sells = PerformanceMetrics.aggregate_position_order(trades, [])

        self.assertEqual(len(aggregated_buys), 2)
        trade = aggregated_buys[0]
        self.assertTrue(trade.order_id == "order1" and trade.amount == 400 and trade.price == 15)
        self.assertEqual(aggregated_buys[1], trades[1])
        self.assertEqual(len(aggregated_sells), 0)

        trades = []

        trades.append(self.mock_trade(id="order1", amount=100, price=10))
        trades.append(self.mock_trade(id="order2", amount=200, price=15))
        trades.append(self.mock_trade(id="order1", amount=300, price=20))

        aggregated_buys, aggregated_sells = PerformanceMetrics.aggregate_position_order([], trades)

        self.assertEqual(len(aggregated_buys), 0)
        self.assertEqual(len(aggregated_sells), 2)
        trade = aggregated_sells[0]
        self.assertTrue(trade.order_id == "order1" and trade.amount == 400 and trade.price == 15)
        self.assertEqual(aggregated_sells[1], trades[1])

    def test_performance_metrics(self):
        rate_oracle = RateOracle()
        rate_oracle._prices["USDT-HBOT"] = Decimal("5")
        RateOracle._shared_instance = rate_oracle

        trade_fee = AddedToCostTradeFee(flat_fees=[TokenAmount(quote, Decimal("0"))])
        trades = [
            TradeFill(
                config_file_path="some-strategy.yml",
                strategy="pure_market_making",
                market="binance",
                symbol=trading_pair,
                base_asset=base,
                quote_asset=quote,
                timestamp=int(time.time()),
                order_id="someId0",
                trade_type="BUY",
                order_type="LIMIT",
                price=100,
                amount=10,
                trade_fee=trade_fee.to_json(),
                exchange_trade_id="someExchangeId0",
                position=PositionAction.NIL.value,
            ),
            TradeFill(
                config_file_path="some-strategy.yml",
                strategy="pure_market_making",
                market="binance",
                symbol=trading_pair,
                base_asset=base,
                quote_asset=quote,
                timestamp=int(time.time()),
                order_id="someId1",
                trade_type="SELL",
                order_type="LIMIT",
                price=120,
                amount=15,
                trade_fee=trade_fee.to_json(),
                exchange_trade_id="someExchangeId1",
                position=PositionAction.NIL.value,
            )
        ]
        cur_bals = {base: 100, quote: 10000}
        metrics = asyncio.get_event_loop().run_until_complete(
            PerformanceMetrics.create(trading_pair, trades, cur_bals))
        self.assertEqual(Decimal("799"), metrics.trade_pnl)
        print(metrics)

    def test_edge_open_pnl_uses_connector_price_for_position_and_base_fee(self):
        rate_oracle = RateOracle()
        rate_oracle._prices["EDGE-USDT"] = Decimal("0.0643")
        RateOracle._shared_instance = rate_oracle
        connector = self.connector("EDGE-USDT", Decimal("0.2059"), exchange="bitget")
        trades = [self.edge_buy_fill()]
        balances = {
            "EDGE": Decimal("50.69925"),
            "USDT": Decimal("989.4034"),
        }

        metrics = self.async_run_with_timeout(
            PerformanceMetrics.create(
                "EDGE-USDT", trades, balances, connector=connector
            )
        )

        self.assertTrue(metrics.valuation_available)
        self.assertEqual(metrics.cur_price, Decimal("0.2059"))
        self.assertEqual(metrics.fee_in_quote, Decimal("0.010449425"))
        self.assertEqual(metrics.total_pnl, Decimal("-0.157624425"))
        self.assertNotEqual(PerformanceMetrics.smart_round(metrics.total_pnl), Decimal("-7.33"))

    def test_same_ticker_uses_actual_connector_price_per_exchange(self):
        rate_oracle = RateOracle()
        rate_oracle._prices["EDGE-USDT"] = Decimal("0.0643")
        RateOracle._shared_instance = rate_oracle
        trades = [self.edge_buy_fill()]
        balances = {"EDGE": Decimal("50.69925"), "USDT": Decimal("989.4034")}
        bitget = self.connector("EDGE-USDT", Decimal("0.2059"), exchange="bitget")
        okx = self.connector("EDGE-USDT", Decimal("1.25"), exchange="okx")

        bitget_metrics = self.async_run_with_timeout(
            PerformanceMetrics.create("EDGE-USDT", trades, balances, connector=bitget)
        )
        okx_metrics = self.async_run_with_timeout(
            PerformanceMetrics.create("EDGE-USDT", trades, balances, connector=okx)
        )

        self.assertEqual(bitget_metrics.cur_price, Decimal("0.2059"))
        self.assertEqual(okx_metrics.cur_price, Decimal("1.25"))

    def test_connector_spot_price_rejects_stale_missing_and_invalid_values(self):
        scenarios = (
            ("stale", self.connector("EDGE-USDT", Decimal("0.2059"), age=31)),
            ("invalid book", self.connector(
                "EDGE-USDT", Decimal("0.2059"), valid=False
            )),
            ("missing book", self.connector(
                "EDGE-USDT", Decimal("0.2059"), failure=ValueError("missing")
            )),
            ("zero", self.connector("EDGE-USDT", Decimal("0"))),
            ("nan", self.connector("EDGE-USDT", Decimal("NaN"))),
        )
        for name, connector in scenarios:
            with self.subTest(name=name):
                metrics = self.async_run_with_timeout(
                    PerformanceMetrics.create(
                        "EDGE-USDT",
                        [self.edge_buy_fill()],
                        {"EDGE": Decimal("50.69925"), "USDT": Decimal("989.4034")},
                        connector=connector,
                    )
                )
                self.assertFalse(metrics.valuation_available)
                self.assertEqual(metrics.valuation_status, "PRICE_UNAVAILABLE")
                self.assertIsNone(metrics.cur_price)
                self.assertIsNone(metrics.trade_pnl)
                self.assertIsNone(metrics.total_pnl)
                self.assertIsNone(metrics.return_pct)

        missing_connector = self.async_run_with_timeout(
            PerformanceMetrics.create(
                "EDGE-USDT",
                [self.edge_buy_fill()],
                {"EDGE": Decimal("50.69925"), "USDT": Decimal("989.4034")},
                connector=None,
                require_connector_spot=True,
            )
        )
        self.assertFalse(missing_connector.valuation_available)
        self.assertEqual(missing_connector.valuation_status, "PRICE_UNAVAILABLE")

    def test_connector_freshness_supports_timestamped_bitget_and_okx_books(self):
        for exchange in ("bitget", "okx"):
            with self.subTest(exchange=exchange):
                connector = self.connector(
                    "EDGE-USDT", Decimal("0.2059"), exchange=exchange
                )
                price, status = PerformanceMetrics.get_connector_spot_price(
                    connector, "EDGE-USDT"
                )
                self.assertEqual(status, "AVAILABLE")
                self.assertEqual(price, Decimal("0.2059"))

    def test_recent_trade_does_not_refresh_stale_bitget_midpoint(self):
        connector = self.connector(
            "EDGE-USDT", Decimal("0.2059"), exchange="bitget", age=120
        )
        order_book = connector.get_order_book("EDGE-USDT")
        order_book.last_applied_trade = time.perf_counter() - 1

        self.assertEqual(
            PerformanceMetrics.get_connector_spot_price(connector, "EDGE-USDT"),
            (None, "PRICE_UNAVAILABLE"),
        )

    def test_recent_rest_last_price_does_not_refresh_stale_bitget_midpoint(self):
        connector = self.connector(
            "EDGE-USDT", Decimal("0.2059"), exchange="bitget", age=240
        )
        order_book = connector.get_order_book("EDGE-USDT")
        order_book.last_trade_price_rest_updated = time.perf_counter() - 1

        self.assertEqual(
            PerformanceMetrics.get_connector_spot_price(connector, "EDGE-USDT"),
            (None, "PRICE_UNAVAILABLE"),
        )

    def test_fresh_bitget_order_book_midpoint_is_available(self):
        connector = self.connector(
            "EDGE-USDT", Decimal("0.2059"), exchange="bitget", age=1
        )

        self.assertEqual(
            PerformanceMetrics.get_connector_spot_price(connector, "EDGE-USDT"),
            (Decimal("0.2059"), "AVAILABLE"),
        )

    def test_kraken_sequence_ids_are_not_treated_as_timestamps(self):
        connector = self.connector(
            "EDGE-USD", Decimal("0.2059"), exchange="kraken", age=1
        )
        order_book = connector.get_order_book("EDGE-USD")
        order_book.snapshot_uid = 123456
        order_book.last_diff_uid = 123999
        order_book.last_applied_trade = time.perf_counter() - 1

        self.assertEqual(
            PerformanceMetrics.get_connector_spot_price(connector, "EDGE-USD"),
            (None, "PRICE_UNAVAILABLE"),
        )

    def test_connector_valuation_preserves_closed_position_and_residual_inventory(self):
        connector = self.connector("EDGE-USDT", Decimal("0.2053"), exchange="bitget")
        sell = TradeFill(
            config_file_path="spot_grid_bitget",
            strategy="spot_grid_bitget",
            market="bitget",
            symbol="EDGE-USDT",
            base_asset="EDGE",
            quote_asset="USDT",
            timestamp=int(time.time() * 1000) + 1000,
            order_id="sell-edge",
            trade_type="SELL",
            order_type="LIMIT",
            price=Decimal("0.2047"),
            amount=Decimal("101.41"),
            trade_fee=DeductedFromReturnsTradeFee(
                flat_fees=[TokenAmount("USDT", Decimal("0.02075863"))]
            ).to_json(),
            exchange_trade_id="sell-edge-exchange",
            position=PositionAction.NIL.value,
        )
        first_buy = self.edge_buy_fill()
        second_buy = self.edge_buy_fill()
        second_buy.order_id = "buy-edge-2"
        second_buy.exchange_trade_id = "buy-edge-2-exchange"
        second_buy.timestamp += 1
        second_buy.amount = Decimal("50.77")
        second_buy.price = Decimal("0.2057")
        second_buy.trade_fee = AddedToCostTradeFee(
            flat_fees=[TokenAmount("EDGE", Decimal("0.05077"))]
        ).to_json()
        trades = [first_buy, second_buy, sell]
        balances = {
            "EDGE": Decimal("0.00848"),
            "USDT": Decimal("99.69787937"),
        }

        metrics = self.async_run_with_timeout(
            PerformanceMetrics.create(
                "EDGE-USDT", trades, balances, connector=connector
            )
        )

        self.assertTrue(metrics.valuation_available)
        self.assertAlmostEqual(
            float(metrics.total_pnl), -0.300379686, places=9
        )

    @staticmethod
    def edge_closed_fills():
        first_buy = PerformanceMetricsUnitTest.edge_buy_fill()
        second_buy = PerformanceMetricsUnitTest.edge_buy_fill()
        second_buy.order_id = "buy-edge-2"
        second_buy.exchange_trade_id = "buy-edge-2-exchange"
        second_buy.timestamp += 1
        second_buy.amount = Decimal("50.77")
        second_buy.price = Decimal("0.2057")
        second_buy.trade_fee = AddedToCostTradeFee(
            flat_fees=[TokenAmount("EDGE", Decimal("0.05077"))]
        ).to_json()
        sell = TradeFill(
            config_file_path="spot_grid_bitget",
            strategy="spot_grid_bitget",
            market="bitget",
            symbol="EDGE-USDT",
            base_asset="EDGE",
            quote_asset="USDT",
            timestamp=int(time.time() * 1000) + 1000,
            order_id="sell-edge",
            trade_type="SELL",
            order_type="LIMIT",
            price=Decimal("0.2047"),
            amount=Decimal("101.41"),
            trade_fee=DeductedFromReturnsTradeFee(
                flat_fees=[TokenAmount("USDT", Decimal("0.02075863"))]
            ).to_json(),
            exchange_trade_id="sell-edge-exchange",
            position=PositionAction.NIL.value,
        )
        return [first_buy, second_buy, sell]

    def test_edge_fixture_reconstructs_net_asset_mutations_and_start_balances(self):
        connector = self.connector("EDGE-USDT", Decimal("0.2047"), exchange="bitget")

        metrics = self.async_run_with_timeout(
            PerformanceMetrics.create(
                "EDGE-USDT",
                self.edge_closed_fills(),
                {
                    "EDGE": Decimal("0.00848"),
                    "USDT": Decimal("99.69787937"),
                },
                connector=connector,
            )
        )

        self.assertEqual(metrics.b_vol_base, Decimal("101.52"))
        self.assertEqual(metrics.base_fee_amount, Decimal("0.10152"))
        self.assertEqual(metrics.buy_base_fee_amount, Decimal("0.10152"))
        self.assertEqual(metrics.sell_base_fee_amount, Decimal("0"))
        self.assertEqual(metrics.quote_fee_amount, Decimal("0.02075863"))
        self.assertEqual(metrics.sell_quote_fee_amount, Decimal("0.02075863"))
        self.assertEqual(metrics.net_base_received, Decimal("101.41848"))
        self.assertEqual(metrics.net_base_mutation, Decimal("0.00848"))
        self.assertEqual(metrics.net_quote_mutation, Decimal("-0.30212063"))
        self.assertEqual(metrics.start_base_bal, Decimal("0"))
        self.assertEqual(metrics.start_quote_bal, Decimal("100"))
        self.assertEqual(metrics.total_pnl, Decimal("-0.300384774"))

        history = SimpleNamespace(notify=MagicMock())
        HistoryCommand.report_performance_by_market(
            history, "bitget", "EDGE-USDT", metrics, precision=8
        )
        rendered = history.notify.call_args.args[0]
        self.assertIn("EDGE                         0  0.00848000  0.00848000", rendered)
        self.assertIn("USDT              100.00000000 99.69787937 -0.30212063", rendered)

    def test_edge_open_position_reconstructs_non_negative_start_balances(self):
        connector = self.connector("EDGE-USDT", Decimal("0.2059"), exchange="bitget")

        metrics = self.async_run_with_timeout(
            PerformanceMetrics.create(
                "EDGE-USDT",
                [self.edge_buy_fill()],
                {
                    "EDGE": Decimal("50.69925"),
                    "USDT": Decimal("989.4034"),
                },
                connector=connector,
            )
        )

        self.assertEqual(metrics.start_base_bal, Decimal("0"))
        self.assertEqual(metrics.start_quote_bal, Decimal("1000"))
        self.assertEqual(metrics.net_base_mutation, Decimal("50.69925"))
        self.assertEqual(metrics.net_quote_mutation, Decimal("-10.5966"))
        self.assertEqual(metrics.total_pnl, Decimal("-0.157624425"))

    def test_partial_fills_accumulate_net_mutations_and_fees_independently(self):
        connector = self.connector("EDGE-USDT", Decimal("0.2059"), exchange="bitget")
        first = self.edge_buy_fill()
        first.amount = Decimal("25")
        first.trade_fee = AddedToCostTradeFee(
            flat_fees=[TokenAmount("EDGE", Decimal("0.025"))]
        ).to_json()
        second = self.edge_buy_fill()
        second.exchange_trade_id = "buy-edge-partial-2"
        second.timestamp += 1
        second.amount = Decimal("25.75")
        second.trade_fee = AddedToCostTradeFee(
            flat_fees=[TokenAmount("EDGE", Decimal("0.02575"))]
        ).to_json()

        metrics = self.async_run_with_timeout(
            PerformanceMetrics.create(
                "EDGE-USDT",
                [first, second],
                {"EDGE": Decimal("50.69925"), "USDT": Decimal("989.4034")},
                connector=connector,
            )
        )

        self.assertEqual(metrics.b_vol_base, Decimal("50.75"))
        self.assertEqual(metrics.base_fee_amount, Decimal("0.05075"))
        self.assertEqual(metrics.net_base_received, Decimal("50.69925"))
        self.assertEqual(metrics.start_base_bal, Decimal("0"))
        self.assertEqual(metrics.start_quote_bal, Decimal("1000"))

    def test_edge_reconstruction_preserves_existing_inventory(self):
        connector = self.connector("EDGE-USDT", Decimal("0.2047"), exchange="bitget")

        metrics = self.async_run_with_timeout(
            PerformanceMetrics.create(
                "EDGE-USDT",
                self.edge_closed_fills(),
                {
                    "EDGE": Decimal("10.00848"),
                    "USDT": Decimal("149.69787937"),
                },
                connector=connector,
            )
        )

        self.assertEqual(metrics.start_base_bal, Decimal("10"))
        self.assertEqual(metrics.start_quote_bal, Decimal("150"))
        self.assertEqual(metrics.total_pnl, Decimal("-0.300384774"))

    def test_percentage_and_flat_base_quote_fees_are_applied_once(self):
        connector = self.connector("AAA-USDT", Decimal("2"), exchange="bitget")
        trade = TradeFill(
            config_file_path="test",
            strategy="test",
            market="bitget",
            symbol="AAA-USDT",
            base_asset="AAA",
            quote_asset="USDT",
            timestamp=int(time.time() * 1000),
            order_id="percent-fee-buy",
            trade_type="BUY",
            order_type="LIMIT",
            price=Decimal("2"),
            amount=Decimal("10"),
            trade_fee=AddedToCostTradeFee(
                percent=Decimal("0.01"),
                flat_fees=[TokenAmount("AAA", Decimal("0.1"))],
            ).to_json(),
            exchange_trade_id="percent-fee-buy-exchange",
            position=PositionAction.NIL.value,
        )

        metrics = self.async_run_with_timeout(
            PerformanceMetrics.create(
                "AAA-USDT",
                [trade],
                {"AAA": Decimal("9.9"), "USDT": Decimal("979.8")},
                connector=connector,
            )
        )

        self.assertEqual(metrics.net_base_mutation, Decimal("9.9"))
        self.assertEqual(metrics.net_quote_mutation, Decimal("-20.2"))
        self.assertEqual(metrics.base_fee_amount, Decimal("0.1"))
        self.assertEqual(metrics.quote_fee_amount, Decimal("0.2"))
        self.assertEqual(metrics.start_base_bal, Decimal("0"))
        self.assertEqual(metrics.start_quote_bal, Decimal("1000"))
        self.assertEqual(metrics.total_pnl, Decimal("-0.4"))

    def test_third_token_fee_does_not_mutate_spot_assets_and_is_subtracted_once(self):
        rate_oracle = RateOracle()
        rate_oracle._prices["BNB-USDT"] = Decimal("2")
        RateOracle._shared_instance = rate_oracle
        connector = self.connector("AAA-USDT", Decimal("2"), exchange="bitget")
        trade = TradeFill(
            config_file_path="test",
            strategy="test",
            market="bitget",
            symbol="AAA-USDT",
            base_asset="AAA",
            quote_asset="USDT",
            timestamp=int(time.time() * 1000),
            order_id="third-token-fee",
            trade_type="BUY",
            order_type="LIMIT",
            price=Decimal("2"),
            amount=Decimal("10"),
            trade_fee=AddedToCostTradeFee(
                flat_fees=[TokenAmount("BNB", Decimal("1"))],
            ).to_json(),
            exchange_trade_id="third-token-fee-exchange",
            position=PositionAction.NIL.value,
        )

        metrics = self.async_run_with_timeout(
            PerformanceMetrics.create(
                "AAA-USDT",
                [trade],
                {"AAA": Decimal("10"), "USDT": Decimal("980")},
                connector=connector,
            )
        )

        self.assertEqual(metrics.net_base_mutation, Decimal("10"))
        self.assertEqual(metrics.net_quote_mutation, Decimal("-20"))
        self.assertEqual(metrics.external_fee_in_quote, Decimal("2"))
        self.assertEqual(metrics.total_pnl, Decimal("-2"))

    def test_deducted_buy_base_and_sell_fees_are_reconstructed_by_side(self):
        connector = self.connector("AAA-USDT", Decimal("2.1"), exchange="bitget")
        buy = TradeFill(
            config_file_path="test",
            strategy="test",
            market="bitget",
            symbol="AAA-USDT",
            base_asset="AAA",
            quote_asset="USDT",
            timestamp=int(time.time() * 1000),
            order_id="deducted-buy",
            trade_type="BUY",
            order_type="LIMIT",
            price=Decimal("2"),
            amount=Decimal("10"),
            trade_fee=DeductedFromReturnsTradeFee(
                percent=Decimal("0.01"),
            ).to_json(),
            exchange_trade_id="deducted-buy-exchange",
            position=PositionAction.NIL.value,
        )
        sell = TradeFill(
            config_file_path="test",
            strategy="test",
            market="bitget",
            symbol="AAA-USDT",
            base_asset="AAA",
            quote_asset="USDT",
            timestamp=int(time.time() * 1000) + 1,
            order_id="deducted-sell",
            trade_type="SELL",
            order_type="LIMIT",
            price=Decimal("2.1"),
            amount=Decimal("5"),
            trade_fee=DeductedFromReturnsTradeFee(
                percent=Decimal("0.01"),
                flat_fees=[TokenAmount("AAA", Decimal("0.02"))],
            ).to_json(),
            exchange_trade_id="deducted-sell-exchange",
            position=PositionAction.NIL.value,
        )

        metrics = self.async_run_with_timeout(
            PerformanceMetrics.create(
                "AAA-USDT",
                [buy, sell],
                {"AAA": Decimal("4.88"), "USDT": Decimal("990.395")},
                connector=connector,
            )
        )

        self.assertEqual(metrics.buy_base_fee_amount, Decimal("0.1"))
        self.assertEqual(metrics.sell_base_fee_amount, Decimal("0.02"))
        self.assertEqual(metrics.sell_quote_fee_amount, Decimal("0.105"))
        self.assertEqual(metrics.net_base_received, Decimal("9.9"))
        self.assertEqual(metrics.net_base_mutation, Decimal("4.88"))
        self.assertEqual(metrics.net_quote_mutation, Decimal("-9.605"))
        self.assertEqual(metrics.start_base_bal, Decimal("0"))
        self.assertEqual(metrics.start_quote_bal, Decimal("1000"))
        self.assertEqual(metrics.total_pnl, Decimal("0.643"))

    def test_missing_fee_data_is_explicitly_unavailable(self):
        connector = self.connector("EDGE-USDT", Decimal("0.2059"), exchange="bitget")
        trade = self.edge_buy_fill()
        del trade.trade_fee["flat_fees"]

        metrics = self.async_run_with_timeout(
            PerformanceMetrics.create(
                "EDGE-USDT",
                [trade],
                {"EDGE": Decimal("50.69925"), "USDT": Decimal("989.4034")},
                connector=connector,
            )
        )

        self.assertFalse(metrics.valuation_available)
        self.assertFalse(metrics.fee_data_available)
        self.assertEqual(metrics.valuation_status, "FEE_DATA_UNAVAILABLE")
        self.assertIsNone(metrics.total_pnl)

        history = SimpleNamespace(notify=MagicMock())
        HistoryCommand.report_performance_by_market(
            history, "bitget", "EDGE-USDT", metrics, precision=8
        )
        rendered = history.notify.call_args.args[0]
        self.assertIn("N/A (FEE_DATA_UNAVAILABLE)", rendered)
        self.assertIn("50.69925000", rendered)
        self.assertIn("989.40340000", rendered)
        self.assertNotIn("-0.05075", rendered)
        self.assertNotIn("-0.05075000", rendered)

    def test_history_rendering_marks_price_unavailable(self):
        metrics = PerformanceMetrics()
        metrics.valuation_available = False
        metrics.valuation_status = "PRICE_UNAVAILABLE"
        metrics.start_price = Decimal("0.2088")
        metrics.cur_price = None
        metrics.hold_value = None
        metrics.cur_value = None
        metrics.trade_pnl = None
        metrics.total_pnl = None
        metrics.return_pct = None
        history = SimpleNamespace(notify=MagicMock())

        HistoryCommand.report_performance_by_market(
            history, "bitget", "EDGE-USDT", metrics, precision=4
        )

        rendered = history.notify.call_args.args[0]
        self.assertIn("PRICE_UNAVAILABLE", rendered)
        self.assertNotIn("-7.33", rendered)

    @patch(
        "hummingbot.client.command.history_command.PerformanceMetrics.create",
        new_callable=AsyncMock,
    )
    def test_aggregated_history_propagates_fee_data_unavailable(
        self, create_metrics_mock
    ):
        trades = [
            self.edge_buy_fill(),
            self.edge_buy_fill(),
        ]
        trades[1].symbol = "TRUST-USDT"
        trades[1].base_asset = "TRUST"
        history = SimpleNamespace(
            client_config_map=SimpleNamespace(
                commands_timeout=SimpleNamespace(
                    other_commands_timeout=1
                )
            ),
            trading_core=SimpleNamespace(
                get_current_balances=AsyncMock(return_value={}),
                connector_manager=SimpleNamespace(connectors={}),
                strategy=MagicMock(),
            ),
            notify=MagicMock(),
            report_header=MagicMock(),
            report_performance_by_market=MagicMock(),
        )
        create_metrics_mock.side_effect = [
            MagicMock(return_pct=None, valuation_status="FEE_DATA_UNAVAILABLE"),
            MagicMock(return_pct=Decimal("0.01"), valuation_status="AVAILABLE"),
        ]

        result = self.async_run_with_timeout(
            HistoryCommand.history_report(
                history,
                start_time=0,
                trades=trades,
                precision=8,
                display_report=True,
            )
        )

        self.assertIsNone(result)
        self.assertIn(
            "Averaged Return = N/A (FEE_DATA_UNAVAILABLE)",
            history.notify.call_args.args[0],
        )

    @patch('hummingbot.client.performance.PerformanceMetrics._is_trade_fill')
    def test_performance_metrics_for_derivatives(self, is_trade_fill_mock):
        rate_oracle = RateOracle()
        rate_oracle._prices["USDT-HBOT"] = Decimal("5")
        RateOracle._shared_instance = rate_oracle

        is_trade_fill_mock.return_value = True
        trades = []
        trades.append(self.mock_trade(id="order1",
                                      amount=Decimal("100"),
                                      price=Decimal("10"),
                                      position="OPEN",
                                      type="BUY",
                                      fee=AddedToCostTradeFee(flat_fees=[TokenAmount(quote, Decimal("0"))])))
        trades.append(self.mock_trade(id="order2",
                                      amount=Decimal("100"),
                                      price=Decimal("15"),
                                      position="CLOSE",
                                      type="SELL",
                                      fee=AddedToCostTradeFee(flat_fees=[TokenAmount(quote, Decimal("0"))])))
        trades.append(self.mock_trade(id="order3",
                                      amount=Decimal("100"),
                                      price=Decimal("20"),
                                      position="OPEN",
                                      type="SELL",
                                      fee=AddedToCostTradeFee(Decimal("0.1"),
                                                              flat_fees=[TokenAmount("USD", Decimal("0"))])))
        trades.append(self.mock_trade(id="order4",
                                      amount=Decimal("100"),
                                      price=Decimal("15"),
                                      position="CLOSE",
                                      type="BUY",
                                      fee=AddedToCostTradeFee(Decimal("0.1"),
                                                              flat_fees=[TokenAmount("USD", Decimal("0"))])))

        cur_bals = {base: 100, quote: 10000}
        metrics = asyncio.get_event_loop().run_until_complete(
            PerformanceMetrics.create(trading_pair, trades, cur_bals))
        self.assertEqual(metrics.num_buys, 2)
        self.assertEqual(metrics.num_sells, 2)
        self.assertEqual(metrics.num_trades, 4)
        self.assertEqual(metrics.b_vol_base, Decimal("200"))
        self.assertEqual(metrics.s_vol_base, Decimal("-200"))
        self.assertEqual(metrics.tot_vol_base, Decimal("0"))
        self.assertEqual(metrics.b_vol_quote, Decimal("-2500"))
        self.assertEqual(metrics.s_vol_quote, Decimal("3500"))
        self.assertEqual(metrics.tot_vol_quote, Decimal("1000"))
        self.assertEqual(metrics.avg_b_price, Decimal("12.5"))
        self.assertEqual(metrics.avg_s_price, Decimal("17.5"))
        self.assertEqual(metrics.avg_tot_price, Decimal("15"))
        self.assertEqual(metrics.start_base_bal, Decimal("100"))
        self.assertEqual(metrics.start_quote_bal, Decimal("9000"))
        self.assertEqual(metrics.cur_base_bal, 100)
        self.assertEqual(metrics.cur_quote_bal, 10000),
        self.assertEqual(metrics.start_price, Decimal("10")),
        self.assertEqual(metrics.cur_price, Decimal("0.2"))
        self.assertEqual(metrics.trade_pnl, Decimal("1000"))
        self.assertEqual(metrics.total_pnl, Decimal("650"))

    def test_smart_round(self):
        value = PerformanceMetrics.smart_round(None)
        self.assertIsNone(value)
        value = PerformanceMetrics.smart_round(Decimal("NaN"))
        self.assertTrue(value.is_nan())

        value = PerformanceMetrics.smart_round(Decimal("10000.123456789"))
        self.assertEqual(value, Decimal("10000"))
        value = PerformanceMetrics.smart_round(Decimal("100.123456789"))
        self.assertEqual(value, Decimal("100.1"))
        value = PerformanceMetrics.smart_round(Decimal("1.123456789"))
        self.assertEqual(value, Decimal("1.12"))
        value = PerformanceMetrics.smart_round(Decimal("0.123456789"))
        self.assertEqual(value, Decimal("0.1234"))
        value = PerformanceMetrics.smart_round(Decimal("0.000456789"))
        self.assertEqual(value, Decimal("0.00045"))
        value = PerformanceMetrics.smart_round(Decimal("0.000056789"))
        self.assertEqual(value, Decimal("0.00005678"))
        value = PerformanceMetrics.smart_round(Decimal("0"))
        self.assertEqual(value, Decimal("0"))

        value = PerformanceMetrics.smart_round(Decimal("0.123456"), 2)
        self.assertEqual(value, Decimal("0.12"))

    def test_calculate_fees_in_quote_for_one_trade_with_fees_different_tokens(self):
        rate_oracle = RateOracle()
        rate_oracle._prices["DAI-COINALPHA"] = Decimal("2")
        rate_oracle._prices["USDT-DAI"] = Decimal("0.9")
        RateOracle._shared_instance = rate_oracle

        performance_metric = PerformanceMetrics()
        flat_fees = [
            TokenAmount(token="USDT", amount=Decimal("10")),
            TokenAmount(token="DAI", amount=Decimal("5")),
        ]
        trade = Trade(
            trading_pair="HBOT-COINALPHA",
            side=TradeType.BUY,
            price=Decimal("1000"),
            amount=Decimal("1"),
            order_type=OrderType.LIMIT,
            market="binance",
            timestamp=1640001112.223,
            trade_fee=AddedToCostTradeFee(percent=Decimal("0.1"),
                                          percent_token="COINALPHA",
                                          flat_fees=flat_fees)
        )

        self.async_run_with_timeout(performance_metric._calculate_fees(
            quote="COINALPHA",
            trades=[trade]))

        expected_fee_amount = trade.amount * trade.price * trade.trade_fee.percent
        expected_fee_amount += flat_fees[0].amount * Decimal("0.9") * Decimal("2")
        expected_fee_amount += flat_fees[1].amount * Decimal("2")
        self.assertEqual(expected_fee_amount, performance_metric.fee_in_quote)

    def test_calculate_fees_in_quote_for_one_trade_fill_with_fees_different_tokens(self):
        rate_oracle = RateOracle()
        rate_oracle._prices["DAI-COINALPHA"] = Decimal("2")
        rate_oracle._prices["USDT-DAI"] = Decimal("0.9")
        RateOracle._shared_instance = rate_oracle

        performance_metric = PerformanceMetrics()
        flat_fees = [
            TokenAmount(token="USDT", amount=Decimal("10")),
            TokenAmount(token="DAI", amount=Decimal("5")),
        ]
        trade = TradeFill(
            config_file_path="some-strategy.yml",
            strategy="pure_market_making",
            market="binance",
            symbol="HBOT-COINALPHA",
            base_asset="HBOT",
            quote_asset="COINALPHA",
            timestamp=int(time.time()),
            order_id="someId0",
            trade_type="BUY",
            order_type="LIMIT",
            price=1000,
            amount=1,
            trade_fee=AddedToCostTradeFee(percent=Decimal("0.1"),
                                          percent_token="COINALPHA",
                                          flat_fees=flat_fees).to_json(),
            exchange_trade_id="someExchangeId0",
            position=PositionAction.NIL.value,
        )

        self.async_run_with_timeout(performance_metric._calculate_fees(
            quote="COINALPHA",
            trades=[trade]))

        expected_fee_amount = Decimal(str(trade.amount)) * Decimal(str(trade.price)) * Decimal("0.1")
        expected_fee_amount += flat_fees[0].amount * Decimal("0.9") * Decimal("2")
        expected_fee_amount += flat_fees[1].amount * Decimal("2")
        self.assertEqual(expected_fee_amount, performance_metric.fee_in_quote)

    def test__process_deducted_fees_impact_in_quote_vol(self):
        dummy_trade = Trade(trading_pair="HBOT-COINALPHA",
                            side=TradeType.BUY,
                            price=1000,
                            amount=1,
                            order_type=OrderType.LIMIT,
                            market="binance",
                            timestamp=1640001112.223,
                            trade_fee=DeductedFromReturnsTradeFee(percent=Decimal("0.1"),
                                                                  percent_token="COINALPHA"))

        performance_metric = PerformanceMetrics()
        returned_impact = performance_metric._process_deducted_fees_impact_in_quote_vol(dummy_trade)
        self.assertEqual(returned_impact, Decimal("-100.0"))
