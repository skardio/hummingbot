from decimal import Decimal
from test.isolated_asyncio_wrapper_test_case import IsolatedAsyncioWrapperTestCase
from test.logger_mixin_for_test import LoggerMixinForTest
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

from hummingbot.connector.exchange_py_base import ExchangePyBase
from hummingbot.connector.trading_rule import TradingRule
from hummingbot.core.data_type.common import OrderType, PositionAction, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState, TradeUpdate
from hummingbot.core.data_type.order_candidate import OrderCandidate
from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee, TokenAmount
from hummingbot.core.event.events import (
    BuyOrderCompletedEvent,
    BuyOrderCreatedEvent,
    MarketOrderFailureEvent,
    OrderCancelledEvent,
    OrderFilledEvent,
)
from hummingbot.strategy.script_strategy_base import ScriptStrategyBase
from hummingbot.strategy_v2.executors.grid_executor.data_types import GridExecutorConfig, GridLevelStates
from hummingbot.strategy_v2.executors.grid_executor.grid_executor import GridExecutor
from hummingbot.strategy_v2.executors.position_executor.data_types import TrailingStop, TripleBarrierConfig
from hummingbot.strategy_v2.models.base import RunnableStatus
from hummingbot.strategy_v2.models.executors import CloseType, TrackedOrder


class TestGridExecutor(IsolatedAsyncioWrapperTestCase, LoggerMixinForTest):
    def setUp(self) -> None:
        super().setUp()
        self.strategy = self.create_mock_strategy()
        self.update_interval = 0.5

    @staticmethod
    def create_mock_strategy():
        market = MagicMock()
        market_info = MagicMock()
        market_info.market = market

        strategy = MagicMock(spec=ScriptStrategyBase)
        type(strategy).market_info = PropertyMock(return_value=market_info)
        type(strategy).trading_pair = PropertyMock(return_value="ETH-USDT")
        n_orders = 20
        strategy.buy.side_effect = [f"OID-BUY-{i}" for i in range(1, n_orders + 1)]
        strategy.sell.side_effect = [f"OID-SELL-{i}" for i in range(1, n_orders + 1)]
        type(strategy).current_timestamp = PropertyMock(return_value=1234567890)
        strategy.cancel.return_value = None
        connector = MagicMock(spec=ExchangePyBase)
        type(connector).trading_rules = PropertyMock(return_value={"ETH-USDT": TradingRule(trading_pair="ETH-USDT",
                                                                                           min_order_value=Decimal("5"),
                                                                                           min_price_increment=Decimal(
                                                                                               "0.1"))})
        strategy.connectors = {
            "binance": connector,
            "binance_perpetual": connector,
        }
        return strategy

    def get_grid_executor_from_config(self, config: GridExecutorConfig):
        executor = GridExecutor(self.strategy, config, self.update_interval)
        self.set_loggers(loggers=[executor.logger()])
        return executor

    @patch.object(GridExecutor, "get_price", MagicMock(return_value=Decimal("110")))
    async def test_control_task_grid_open_orders(self):
        config = GridExecutorConfig(
            id="test",
            timestamp=123,
            side=TradeType.BUY,
            connector_name="binance",
            trading_pair="ETH-USDT",
            start_price=Decimal("100"),
            end_price=Decimal("120"),
            total_amount_quote=Decimal("100"),
            min_spread_between_orders=Decimal("0.01"),
            min_order_amount_quote=Decimal("9"),
            order_frequency=1.0,
            max_open_orders=5,
            max_orders_per_batch=2,
            limit_price=Decimal("90"),
            triple_barrier_config=TripleBarrierConfig(
                take_profit=Decimal("0.001"),
                stop_loss=Decimal("0.05"),
                trailing_stop=TrailingStop(
                    activation_price=Decimal("0.05"),
                    trailing_delta=Decimal("0.005")
                )
            )
        )
        executor = self.get_grid_executor_from_config(config)
        executor._status = RunnableStatus.RUNNING
        await executor.control_task()
        # Verify grid levels were created and first orders placed
        self.assertEqual(len(executor.grid_levels), 10)  # Based on config parameters
        executor.update_grid_levels()
        self.assertEqual(len(executor.levels_by_state[GridLevelStates.OPEN_ORDER_PLACED]), 2)
        # Verify order properties
        first_level = executor.levels_by_state[GridLevelStates.OPEN_ORDER_PLACED][0]
        self.assertEqual(first_level.active_open_order.order_id, "OID-BUY-1")
        self.assertAlmostEqual(first_level.amount_quote, Decimal("10"))

    @patch.object(GridExecutor, "get_price", MagicMock(return_value=Decimal("110")))
    async def test_control_task_grid_open_orders_perps(self):
        config = GridExecutorConfig(
            id="test",
            timestamp=123,
            side=TradeType.BUY,
            connector_name="binance_perpetual",
            trading_pair="ETH-USDT",
            start_price=Decimal("100"),
            end_price=Decimal("120"),
            total_amount_quote=Decimal("100"),
            min_spread_between_orders=Decimal("0.01"),
            min_order_amount_quote=Decimal("9"),
            order_frequency=1.0,
            max_open_orders=5,
            max_orders_per_batch=2,
            limit_price=Decimal("90"),
            triple_barrier_config=TripleBarrierConfig(
                take_profit=Decimal("0.001"),
                stop_loss=Decimal("0.05"),
                trailing_stop=TrailingStop(
                    activation_price=Decimal("0.05"),
                    trailing_delta=Decimal("0.005")
                )
            )
        )
        executor = self.get_grid_executor_from_config(config)
        executor._status = RunnableStatus.RUNNING
        await executor.control_task()
        # Verify grid levels were created and first orders placed
        self.assertEqual(len(executor.grid_levels), 10)

    @patch.object(GridExecutor, "get_price", MagicMock(return_value=Decimal("100")))
    async def test_control_task_grid_close_orders(self):
        config = GridExecutorConfig(
            id="test",
            timestamp=123,
            side=TradeType.SELL,
            connector_name="binance",
            trading_pair="ETH-USDT",
            start_price=Decimal("80"),
            end_price=Decimal("100"),
            total_amount_quote=Decimal("100"),
            min_spread_between_orders=Decimal("0.01"),
            min_order_amount_quote=Decimal("9"),
            order_frequency=1.0,
            max_open_orders=5,
            max_orders_per_batch=2,
            limit_price=Decimal("110"),
            triple_barrier_config=TripleBarrierConfig(
                take_profit=Decimal("0.001"),
                stop_loss=Decimal("0.05"),
                trailing_stop=TrailingStop(
                    activation_price=Decimal("0.05"),
                    trailing_delta=Decimal("0.005")
                )
            )
        )
        executor = self.get_grid_executor_from_config(config)
        executor._status = RunnableStatus.RUNNING
        executor.grid_levels[0].active_open_order = TrackedOrder("OID-SELL-1")
        order = InFlightOrder(
            client_order_id="OID-SELL-1",
            exchange_order_id="EOID4",
            trading_pair=config.trading_pair,
            order_type=OrderType.LIMIT,
            trade_type=TradeType.SELL,
            amount=Decimal("10"),
            price=Decimal("100"),
            creation_timestamp=1640001112.223,
            initial_state=OrderState.FILLED
        )
        order.executed_amount_base = Decimal("10")
        order.executed_amount_quote = Decimal("1000")
        executor.grid_levels[0].active_open_order.order = order
        await executor.control_task()
        # Verify grid levels were created and first orders placed
        self.assertEqual(len(executor.grid_levels), 10)  # Based on config parameters
        executor.update_grid_levels()
        self.assertEqual(len(executor.levels_by_state[GridLevelStates.CLOSE_ORDER_PLACED]), 1)

    @patch.object(GridExecutor, "get_price", MagicMock(return_value=Decimal("100")))
    async def test_control_task_grid_close_orders_perps(self):
        config = GridExecutorConfig(
            id="test",
            timestamp=123,
            side=TradeType.BUY,
            connector_name="binance_perpetual",
            trading_pair="ETH-USDT",
            start_price=Decimal("100"),
            end_price=Decimal("120"),
            total_amount_quote=Decimal("100"),
            min_spread_between_orders=Decimal("0.01"),
            min_order_amount_quote=Decimal("9"),
            order_frequency=1.0,
            max_open_orders=5,
            max_orders_per_batch=2,
            limit_price=Decimal("90"),
            triple_barrier_config=TripleBarrierConfig(
                take_profit=Decimal("0.001"),
                stop_loss=Decimal("0.05"),
                trailing_stop=TrailingStop(
                    activation_price=Decimal("0.05"),
                    trailing_delta=Decimal("0.005")
                )
            )
        )
        executor = self.get_grid_executor_from_config(config)
        executor._status = RunnableStatus.RUNNING
        executor.grid_levels[0].active_open_order = TrackedOrder("OID-BUY-1")
        order = InFlightOrder(
            client_order_id="OID-BUY-1",
            exchange_order_id="EOID4",
            trading_pair=config.trading_pair,
            order_type=OrderType.LIMIT,
            trade_type=TradeType.BUY,
            amount=Decimal("10"),
            price=Decimal("100"),
            creation_timestamp=1640001112.223,
            initial_state=OrderState.FILLED
        )
        order.executed_amount_base = Decimal("10")
        order.executed_amount_quote = Decimal("1000")
        executor.grid_levels[0].active_open_order.order = order
        await executor.control_task()
        # Verify grid levels were created and first orders placed
        self.assertEqual(len(executor.grid_levels), 10)

    @patch.object(GridExecutor, "get_price")
    async def test_grid_activation_bounds_open_orders(self, get_price_mock):
        get_price_mock.return_value = Decimal("100")
        config = GridExecutorConfig(
            id="test",
            timestamp=123,
            side=TradeType.BUY,
            connector_name="binance",
            trading_pair="ETH-USDT",
            start_price=Decimal("100"),
            end_price=Decimal("120"),
            total_amount_quote=Decimal("100"),
            min_spread_between_orders=Decimal("0.01"),
            min_order_amount_quote=Decimal("9"),
            activation_bounds=Decimal("0.05"),
            limit_price=Decimal("90"),
            triple_barrier_config=TripleBarrierConfig(
                take_profit=Decimal("0.001"),
                stop_loss=Decimal("0.05"),
                trailing_stop=TrailingStop(
                    activation_price=Decimal("0.05"),
                    trailing_delta=Decimal("0.005")
                )
            )
        )
        executor = self.get_grid_executor_from_config(config)
        executor._status = RunnableStatus.RUNNING
        # Test when price is outside activation bounds
        get_price_mock.return_value = Decimal("100")
        await executor.control_task()
        executor.update_grid_levels()
        self.assertEqual(len(executor.levels_by_state[GridLevelStates.OPEN_ORDER_PLACED]), 10)
        for level in executor.grid_levels:
            level.reset_level()
        # Test when price is within activation bounds
        get_price_mock.return_value = Decimal("120")
        await executor.control_task()
        executor.update_grid_levels()
        self.assertTrue(len(executor.levels_by_state[GridLevelStates.OPEN_ORDER_PLACED]) < 5)

    @patch.object(GridExecutor, "get_price")
    async def test_grid_activation_bounds_close_orders(self, get_price_mock):
        get_price_mock.return_value = Decimal("100")
        config = GridExecutorConfig(
            id="test",
            timestamp=123,
            side=TradeType.SELL,
            connector_name="binance",
            trading_pair="ETH-USDT",
            start_price=Decimal("80"),
            end_price=Decimal("100"),
            total_amount_quote=Decimal("100"),
            min_spread_between_orders=Decimal("0.01"),
            min_order_amount_quote=Decimal("8"),
            activation_bounds=Decimal("0.05"),
            limit_price=Decimal("110"),
            triple_barrier_config=TripleBarrierConfig(
                take_profit=Decimal("0.001"),
                stop_loss=Decimal("0.05"),
                trailing_stop=TrailingStop(
                    activation_price=Decimal("0.05"),
                    trailing_delta=Decimal("0.005")
                )
            )
        )
        executor = self.get_grid_executor_from_config(config)
        executor._status = RunnableStatus.RUNNING
        executor.grid_levels[0].active_open_order = TrackedOrder("OID-SELL-1")
        order = InFlightOrder(
            client_order_id="OID-SELL-1",
            exchange_order_id="EOID4",
            trading_pair=config.trading_pair,
            order_type=OrderType.LIMIT,
            trade_type=TradeType.SELL,
            amount=Decimal("10"),
            price=Decimal("100"),
            creation_timestamp=1640001112.223,
            initial_state=OrderState.FILLED
        )
        order.executed_amount_base = Decimal("10")
        order.executed_amount_quote = Decimal("1000")
        executor.grid_levels[0].active_open_order.order = order
        # Test when price is outside activation bounds
        get_price_mock.return_value = Decimal("100")
        await executor.control_task()
        executor.update_grid_levels()
        self.assertEqual(len(executor.levels_by_state[GridLevelStates.CLOSE_ORDER_PLACED]), 0)
        # Test when price is within activation bounds
        executor.grid_levels[9].active_open_order = TrackedOrder("OID-SELL-10")
        order = InFlightOrder(
            client_order_id="OID-SELL-10",
            exchange_order_id="EOID4",
            trading_pair=config.trading_pair,
            order_type=OrderType.LIMIT,
            trade_type=TradeType.SELL,
            amount=Decimal("10"),
            price=Decimal("100"),
            creation_timestamp=1640001112.223,
            initial_state=OrderState.FILLED
        )
        order.executed_amount_base = Decimal("10")
        order.executed_amount_quote = Decimal("1000")
        executor.grid_levels[9].active_open_order.order = order
        get_price_mock.return_value = Decimal("100")
        await executor.control_task()
        executor.update_grid_levels()
        self.assertEqual(len(executor.levels_by_state[GridLevelStates.CLOSE_ORDER_PLACED]), 1)

    @patch.object(GridExecutor, "get_price")
    async def test_grid_take_profit_condition(self, get_price_mock):
        get_price_mock.return_value = Decimal("100")
        config = GridExecutorConfig(
            id="test",
            timestamp=123,
            side=TradeType.BUY,
            connector_name="binance",
            trading_pair="ETH-USDT",
            start_price=Decimal("100"),
            end_price=Decimal("120"),
            total_amount_quote=Decimal("100"),
            min_spread_between_orders=Decimal("0.01"),
            min_order_amount_quote=Decimal("10"),
            limit_price=Decimal("90"),
            triple_barrier_config=TripleBarrierConfig(
                take_profit=Decimal("0.001"),
                stop_loss=Decimal("0.05"),
                trailing_stop=TrailingStop(
                    activation_price=Decimal("0.05"),
                    trailing_delta=Decimal("0.005")
                )
            )
        )
        executor = self.get_grid_executor_from_config(config)
        executor._status = RunnableStatus.RUNNING
        # Test when price is below end price
        executor.update_metrics()
        self.assertFalse(executor.take_profit_condition())
        # Test when price moves above end price
        get_price_mock.return_value = Decimal("125")
        executor.update_metrics()
        self.assertTrue(executor.take_profit_condition())

    @patch.object(GridExecutor, "get_price")
    def test_grid_metrics_update(self, get_price_mock):
        get_price_mock.return_value = Decimal("125")
        config = GridExecutorConfig(
            id="test",
            timestamp=123,
            side=TradeType.BUY,
            connector_name="binance",
            trading_pair="ETH-USDT",
            start_price=Decimal("100"),
            end_price=Decimal("120"),
            total_amount_quote=Decimal("100"),
            min_spread_between_orders=Decimal("0.01"),
            min_order_amount_quote=Decimal("10"),
            limit_price=Decimal("90"),
            triple_barrier_config=TripleBarrierConfig(
                take_profit=Decimal("0.001"),
                stop_loss=Decimal("0.05"),
                trailing_stop=TrailingStop(
                    activation_price=Decimal("0.05"),
                    trailing_delta=Decimal("0.005")
                )
            )
        )
        executor = self.get_grid_executor_from_config(config)
        # Create three filled orders with different trade types and amounts
        buy_order_1 = InFlightOrder(
            client_order_id="buy_1",
            trading_pair="ETH-USDT",
            order_type=OrderType.LIMIT,
            trade_type=TradeType.BUY,
            amount=Decimal("1.0"),
            price=Decimal("100"),
            creation_timestamp=1640001112.0,
            initial_state=OrderState.FILLED,
        )
        buy_order_1.executed_amount_base = Decimal("1.0")
        buy_order_1.executed_amount_quote = Decimal("100.0")
        buy_order_2 = InFlightOrder(
            client_order_id="buy_2",
            trading_pair="ETH-USDT",
            order_type=OrderType.LIMIT,
            trade_type=TradeType.BUY,
            amount=Decimal("2.0"),
            price=Decimal("105"),
            creation_timestamp=1640001112.0,
            initial_state=OrderState.FILLED,
        )
        buy_order_2.executed_amount_base = Decimal("2.0")
        buy_order_2.executed_amount_quote = Decimal("210.0")
        sell_order = InFlightOrder(
            client_order_id="sell_1",
            trading_pair="ETH-USDT",
            order_type=OrderType.LIMIT,
            trade_type=TradeType.SELL,
            amount=Decimal("1.5"),
            price=Decimal("110"),
            creation_timestamp=1640001112.0,
            initial_state=OrderState.FILLED,
        )
        sell_order.executed_amount_base = Decimal("1.5")
        sell_order.executed_amount_quote = Decimal("165.0")
        # Add the orders to filled_orders
        executor._filled_orders = [
            buy_order_1.to_json(),
            buy_order_2.to_json(),
            sell_order.to_json(),
        ]
        executor.update_realized_pnl_metrics()
        # Verify metrics
        self.assertEqual(executor.realized_buy_size_quote, Decimal("310"))  # 100 + 210
        self.assertEqual(executor.realized_sell_size_quote, Decimal("165"))  # 165
        self.assertEqual(executor.realized_imbalance_quote, Decimal("145"))  # 310 - 165
        self.assertEqual(executor.realized_pnl_quote, Decimal("-145"))  # 165 - 310
        self.assertAlmostEqual(round(executor.realized_pnl_pct, 4), round(Decimal("-0.4677419355"), 4))  # -145 / 310

    @patch.object(GridExecutor, "get_price")
    def test_generate_grid_levels_logs_base_amount_using_market_price(self, get_price_mock):
        get_price_mock.return_value = Decimal("110")
        config = GridExecutorConfig(
            id="test",
            timestamp=123,
            side=TradeType.BUY,
            connector_name="binance",
            trading_pair="ETH-USDT",
            start_price=Decimal("100"),
            end_price=Decimal("120"),
            total_amount_quote=Decimal("100"),
            min_spread_between_orders=Decimal("0.01"),
            min_order_amount_quote=Decimal("10"),
            order_frequency=1.0,
            max_open_orders=5,
            max_orders_per_batch=2,
            limit_price=Decimal("90"),
            triple_barrier_config=TripleBarrierConfig(
                take_profit=Decimal("0.001"),
                stop_loss=Decimal("0.05"),
                trailing_stop=TrailingStop(
                    activation_price=Decimal("0.05"),
                    trailing_delta=Decimal("0.005")
                )
            )
        )
        executor = self.get_grid_executor_from_config(config)
        executor.mid_price = Decimal("110")
        logger_mock = MagicMock()
        with patch.object(executor, "logger", return_value=logger_mock):
            grid_levels = executor._generate_grid_levels()

        quote_amount = grid_levels[0].amount_quote
        expected_base = quote_amount / Decimal("110")
        log_messages = [call.args[0] for call in logger_mock.info.call_args_list if isinstance(call.args[0], str)]
        self.assertTrue(log_messages, "Expected at least one info log message")
        self.assertIn(f"(base amount: {expected_base:.8f}", log_messages[-1])

    @patch.object(GridExecutor, "get_price", MagicMock(return_value=Decimal("100")))
    async def test_close_order_waits_for_locked_balance_release(self):
        config = GridExecutorConfig(
            id="test",
            timestamp=123,
            side=TradeType.BUY,
            connector_name="binance",
            trading_pair="ETH-USDT",
            start_price=Decimal("100"),
            end_price=Decimal("120"),
            total_amount_quote=Decimal("100"),
            min_spread_between_orders=Decimal("0.01"),
            min_order_amount_quote=Decimal("10"),
            limit_price=Decimal("90"),
            triple_barrier_config=TripleBarrierConfig(
                take_profit=Decimal("0.001"),
                stop_loss=Decimal("0.05"),
            )
        )
        executor = self.get_grid_executor_from_config(config)
        executor._status = RunnableStatus.SHUTTING_DOWN
        executor.close_type = CloseType.EARLY_STOP
        executor.levels_by_state = {state: [] for state in GridLevelStates}
        executor.position_size_base = Decimal("10")
        executor.mid_price = Decimal("100")
        executor.current_close_quote = Decimal("100")
        executor.trading_rules.min_order_size = Decimal("1")

        connector = self.strategy.connectors["binance"]
        connector.get_available_balance = MagicMock(
            side_effect=[
                Decimal("0"),
                Decimal("0"),
                Decimal("0"),
                Decimal("10"),
                Decimal("10"),
            ]
        )
        connector.get_balance = MagicMock(return_value=Decimal("10"))

        with patch.object(GridExecutor, "update_metrics", MagicMock()), \
                patch.object(GridExecutor, "_sleep", new=AsyncMock()) as sleep_mock, \
                patch.object(GridExecutor, "_refresh_connector_balances", new=AsyncMock()) as refresh_mock, \
                patch.object(GridExecutor, "place_order", return_value="CLOSE-OID") as place_order_mock:
            await executor.control_close_order()

        self.assertTrue(refresh_mock.awaited)
        sleep_mock.assert_awaited()
        place_order_mock.assert_called_once()
        self.assertEqual(place_order_mock.call_args.kwargs["amount"], Decimal("10"))

    @patch.object(GridExecutor, "get_price", MagicMock(return_value=Decimal("100")))
    async def test_close_order_caps_amount_by_available_balance(self):
        config = GridExecutorConfig(
            id="test",
            timestamp=123,
            side=TradeType.BUY,
            connector_name="binance",
            trading_pair="ETH-USDT",
            start_price=Decimal("90"),
            end_price=Decimal("110"),
            total_amount_quote=Decimal("100"),
            min_spread_between_orders=Decimal("0.01"),
            min_order_amount_quote=Decimal("10"),
            limit_price=Decimal("80"),
            triple_barrier_config=TripleBarrierConfig(
                take_profit=Decimal("0.001"),
                stop_loss=Decimal("0.05"),
            ),
        )
        executor = self.get_grid_executor_from_config(config)
        executor._status = RunnableStatus.SHUTTING_DOWN
        executor.close_type = CloseType.EARLY_STOP
        executor.levels_by_state = {state: [] for state in GridLevelStates}
        executor.position_size_base = Decimal("10")
        executor.mid_price = Decimal("100")
        executor.current_close_quote = Decimal("100")
        executor.trading_rules.min_order_size = Decimal("1")

        connector = self.strategy.connectors["binance"]
        connector.get_available_balance = MagicMock(return_value=Decimal("6"))
        connector.get_balance = MagicMock(return_value=Decimal("12"))

        with patch.object(GridExecutor, "update_metrics", MagicMock()), \
                patch.object(GridExecutor, "_sleep", new=AsyncMock()) as sleep_mock, \
                patch.object(GridExecutor, "_refresh_connector_balances", new=AsyncMock()) as refresh_mock, \
                patch.object(GridExecutor, "place_order", return_value="CLOSE-OID") as place_order_mock:
            await executor.control_close_order()

        refresh_mock.assert_awaited()
        sleep_mock.assert_not_awaited()
        place_order_mock.assert_called_once()
        self.assertEqual(place_order_mock.call_args.kwargs["amount"], Decimal("6"))

    @patch.object(GridExecutor, "_sleep")
    @patch.object(GridExecutor, "get_price")
    async def test_control_shutdown_process(self, get_price_mock, _):
        get_price_mock.return_value = Decimal("100")
        config = GridExecutorConfig(
            id="test",
            timestamp=123,
            side=TradeType.BUY,
            connector_name="binance",
            trading_pair="ETH-USDT",
            start_price=Decimal("100"),
            end_price=Decimal("120"),
            total_amount_quote=Decimal("100"),
            min_spread_between_orders=Decimal("0.01"),
            min_order_amount_quote=Decimal("10"),
            limit_price=Decimal("90"),
            triple_barrier_config=TripleBarrierConfig(
                take_profit=Decimal("0.001"),
                stop_loss=Decimal("0.05"),
                trailing_stop=TrailingStop(
                    activation_price=Decimal("0.05"),
                    trailing_delta=Decimal("0.005")
                )
            )
        )
        executor = self.get_grid_executor_from_config(config)
        executor._status = RunnableStatus.SHUTTING_DOWN
        # Add some active orders
        executor.grid_levels[0].active_open_order = TrackedOrder("OID-BUY-1")
        executor.grid_levels[0].active_open_order.order = InFlightOrder(
            client_order_id="OID-BUY-1",
            exchange_order_id="EOID4",
            trading_pair=config.trading_pair,
            order_type=OrderType.LIMIT,
            trade_type=TradeType.BUY,
            amount=Decimal("0.1"),
            price=Decimal("100"),
            creation_timestamp=1640001112.223,
            initial_state=OrderState.OPEN
        )
        await executor.control_task()
        self.strategy.cancel.assert_called_with(
            connector_name="binance",
            trading_pair="ETH-USDT",
            order_id="OID-BUY-1"
        )
        executor.grid_levels[0].active_open_order = TrackedOrder("OID-BUY-1")
        executor.grid_levels[0].active_open_order.order = InFlightOrder(
            client_order_id="OID-BUY-1",
            exchange_order_id="EOID4",
            trading_pair=config.trading_pair,
            order_type=OrderType.LIMIT,
            trade_type=TradeType.BUY,
            amount=Decimal("0.1"),
            price=Decimal("100"),
            creation_timestamp=1640001112.223,
            initial_state=OrderState.FILLED
        )
        await executor.control_task()
        self.assertEqual(len(executor.levels_by_state[GridLevelStates.OPEN_ORDER_FILLED]), 1)
        self.assertIsInstance(executor._close_order, TrackedOrder)
        executor._close_order.order = InFlightOrder(
            client_order_id="OID-SELL-1",
            exchange_order_id="EOID5",
            trading_pair=config.trading_pair,
            order_type=OrderType.LIMIT,
            trade_type=TradeType.SELL,
            amount=Decimal("0.1"),
            price=Decimal("101"),
            creation_timestamp=1640001112.223,
            initial_state=OrderState.FILLED
        )
        executor._close_order.order.executed_amount_base = Decimal("0.1")
        await executor.control_task()
        self.assertEqual(executor.status, RunnableStatus.TERMINATED)

    @patch.object(GridExecutor, "get_in_flight_order")
    @patch.object(GridExecutor, "get_price", return_value=Decimal("100"))
    def test_process_order_created_event(self, _, get_in_flight_order_mock):
        config = GridExecutorConfig(
            id="test",
            timestamp=123,
            side=TradeType.BUY,
            connector_name="binance",
            trading_pair="ETH-USDT",
            start_price=Decimal("100"),
            end_price=Decimal("120"),
            total_amount_quote=Decimal("100"),
            min_spread_between_orders=Decimal("0.01"),
            min_order_amount_quote=Decimal("10"),
            limit_price=Decimal("90"),
            triple_barrier_config=TripleBarrierConfig(
                take_profit=Decimal("0.001"),
                stop_loss=Decimal("0.05"),
                trailing_stop=TrailingStop(
                    activation_price=Decimal("0.05"),
                    trailing_delta=Decimal("0.005")
                )
            )
        )
        executor = self.get_grid_executor_from_config(config)
        executor.grid_levels[0].active_open_order = TrackedOrder("OID-BUY-1")
        event = BuyOrderCreatedEvent(
            timestamp=1234567890,
            order_id="OID-BUY-1",
            trading_pair="ETH-USDT",
            amount=Decimal("0.1"),
            type=OrderType.LIMIT,
            price=Decimal("100"),
            creation_timestamp=1640001112.223,
            exchange_order_id="EOID4"
        )
        get_in_flight_order_mock.return_value = InFlightOrder(
            client_order_id="OID-BUY-1",
            exchange_order_id="EOID4",
            trading_pair="ETH-USDT",
            order_type=OrderType.LIMIT,
            trade_type=TradeType.BUY,
            amount=Decimal("0.1"),
            price=Decimal("100"),
            creation_timestamp=1640001112.223,
            initial_state=OrderState.OPEN
        )
        executor.process_order_created_event(None, None, event)
        self.assertEqual(executor.grid_levels[0].active_open_order.order_id, "OID-BUY-1")

    @patch.object(GridExecutor, "get_in_flight_order")
    @patch.object(GridExecutor, "get_price", return_value=Decimal("100"))
    def test_process_order_filled_event(self, _, get_in_flight_order_mock):
        config = GridExecutorConfig(
            id="test",
            timestamp=123,
            side=TradeType.BUY,
            connector_name="binance",
            trading_pair="ETH-USDT",
            start_price=Decimal("100"),
            end_price=Decimal("120"),
            total_amount_quote=Decimal("100"),
            min_spread_between_orders=Decimal("0.01"),
            min_order_amount_quote=Decimal("10"),
            limit_price=Decimal("90"),
            triple_barrier_config=TripleBarrierConfig(
                take_profit=Decimal("0.001"),
                stop_loss=Decimal("0.05"),
                trailing_stop=TrailingStop(
                    activation_price=Decimal("0.05"),
                    trailing_delta=Decimal("0.005")
                )
            )
        )
        executor = self.get_grid_executor_from_config(config)
        executor.grid_levels[0].active_open_order = TrackedOrder("OID-BUY-1")
        executor.grid_levels[0].active_open_order.order = InFlightOrder(
            client_order_id="OID-BUY-1",
            exchange_order_id="EOID4",
            trading_pair="ETH-USDT",
            order_type=OrderType.LIMIT,
            trade_type=TradeType.BUY,
            amount=Decimal("0.1"),
            price=Decimal("100"),
            creation_timestamp=1640001112.223,
        )
        in_flight_updated = InFlightOrder(
            client_order_id="OID-BUY-1",
            exchange_order_id="EOID4",
            trading_pair="ETH-USDT",
            order_type=OrderType.LIMIT,
            trade_type=TradeType.BUY,
            amount=Decimal("0.1"),
            price=Decimal("100"),
            creation_timestamp=1640001112.223,
            initial_state=OrderState.PARTIALLY_FILLED
        )
        in_flight_updated.executed_amount_base = Decimal("0.1")
        get_in_flight_order_mock.return_value = in_flight_updated
        event = OrderFilledEvent(
            timestamp=1234567890,
            order_id="OID-BUY-1",
            trading_pair="ETH-USDT",
            trade_type=TradeType.BUY,
            order_type=OrderType.LIMIT,
            price=Decimal("100"),
            amount=Decimal("0.1"),
            trade_fee=AddedToCostTradeFee(flat_fees=[TokenAmount(token="USDT", amount=Decimal("0.1"))]),
            exchange_trade_id="123",
            leverage=1,
            position=PositionAction.NIL.value,
        )
        executor.process_order_filled_event(None, None, event)
        self.assertEqual(executor.grid_levels[0].active_open_order.executed_amount_base, Decimal("0.1"))

    @patch.object(GridExecutor, "get_in_flight_order")
    @patch.object(GridExecutor, "get_price", return_value=Decimal("100"))
    def test_process_order_completed_event(self, _, get_in_flight_order_mock):
        config = GridExecutorConfig(
            id="test",
            timestamp=123,
            side=TradeType.BUY,
            connector_name="binance",
            trading_pair="ETH-USDT",
            start_price=Decimal("100"),
            end_price=Decimal("120"),
            total_amount_quote=Decimal("100"),
            min_spread_between_orders=Decimal("0.01"),
            min_order_amount_quote=Decimal("10"),
            limit_price=Decimal("90"),
            triple_barrier_config=TripleBarrierConfig(
                take_profit=Decimal("0.001"),
                stop_loss=Decimal("0.05"),
                trailing_stop=TrailingStop(
                    activation_price=Decimal("0.05"),
                    trailing_delta=Decimal("0.005")
                )
            )
        )
        executor = self.get_grid_executor_from_config(config)
        executor.grid_levels[0].active_open_order = TrackedOrder("OID-BUY-1")
        get_in_flight_order_mock.return_value = InFlightOrder(
            client_order_id="OID-BUY-1",
            exchange_order_id="EOID4",
            trading_pair="ETH-USDT",
            order_type=OrderType.LIMIT,
            trade_type=TradeType.BUY,
            amount=Decimal("0.1"),
            price=Decimal("100"),
            creation_timestamp=1640001112.223,
            initial_state=OrderState.FILLED
        )
        event = BuyOrderCompletedEvent(
            timestamp=1234567890,
            order_id="OID-BUY-1",
            base_asset="ETH",
            quote_asset="USDT",
            base_asset_amount=Decimal("0.1"),
            quote_asset_amount=Decimal("10"),
            order_type=OrderType.LIMIT,
            exchange_order_id="EOID4"
        )
        executor.process_order_completed_event(None, None, event)
        executor.update_grid_levels()
        self.assertEqual(len(executor.levels_by_state[GridLevelStates.OPEN_ORDER_FILLED]), 1)

    @patch.object(GridExecutor, "get_price", return_value=Decimal("100"))
    def test_process_order_canceled_event(self, _):
        config = GridExecutorConfig(
            id="test",
            timestamp=123,
            side=TradeType.BUY,
            connector_name="binance",
            trading_pair="ETH-USDT",
            start_price=Decimal("100"),
            end_price=Decimal("120"),
            total_amount_quote=Decimal("100"),
            min_spread_between_orders=Decimal("0.01"),
            min_order_amount_quote=Decimal("10"),
            limit_price=Decimal("90"),
            triple_barrier_config=TripleBarrierConfig(
                take_profit=Decimal("0.001"),
                stop_loss=Decimal("0.05"),
                trailing_stop=TrailingStop(
                    activation_price=Decimal("0.05"),
                    trailing_delta=Decimal("0.005")
                )
            )
        )
        executor = self.get_grid_executor_from_config(config)
        executor.grid_levels[0].active_open_order = TrackedOrder("OID-BUY-1")
        event = OrderCancelledEvent(
            timestamp=1234567890,
            order_id="OID-BUY-1",
            exchange_order_id="EOID4"
        )
        executor.process_order_canceled_event(None, None, event)
        executor.update_grid_levels()
        self.assertEqual(len(executor.levels_by_state[GridLevelStates.OPEN_ORDER_PLACED]), 0)
        executor.grid_levels[0].active_open_order = TrackedOrder("OID-BUY-1")
        executor.grid_levels[0].active_open_order.order = InFlightOrder(
            client_order_id="OID-BUY-1",
            exchange_order_id="EOID4",
            trading_pair="ETH-USDT",
            order_type=OrderType.LIMIT,
            trade_type=TradeType.BUY,
            amount=Decimal("0.1"),
            price=Decimal("100"),
            creation_timestamp=1640001112.223,
            initial_state=OrderState.FILLED
        )
        executor.grid_levels[0].active_close_order = TrackedOrder("OID-SELL-1")
        event = OrderCancelledEvent(
            timestamp=1234567890,
            order_id="OID-SELL-1",
            exchange_order_id="EOID4"
        )
        executor.process_order_canceled_event(None, None, event)
        executor.update_grid_levels()
        self.assertEqual(len(executor.levels_by_state[GridLevelStates.CLOSE_ORDER_PLACED]), 0)

    @patch.object(GridExecutor, "get_price", return_value=Decimal("100"))
    def test_process_order_failed_event(self, _):
        config = GridExecutorConfig(
            id="test",
            timestamp=123,
            side=TradeType.BUY,
            connector_name="binance",
            trading_pair="ETH-USDT",
            start_price=Decimal("100"),
            end_price=Decimal("120"),
            total_amount_quote=Decimal("100"),
            min_spread_between_orders=Decimal("0.01"),
            min_order_amount_quote=Decimal("10"),
            limit_price=Decimal("90"),
            triple_barrier_config=TripleBarrierConfig(
                take_profit=Decimal("0.001"),
                stop_loss=Decimal("0.05"),
                trailing_stop=TrailingStop(
                    activation_price=Decimal("0.05"),
                    trailing_delta=Decimal("0.005")
                )
            )
        )
        executor = self.get_grid_executor_from_config(config)
        executor.grid_levels[0].active_open_order = TrackedOrder("OID-BUY-1")
        event = MarketOrderFailureEvent(
            timestamp=1234567890,
            order_id="OID-BUY-1",
            order_type=OrderType.LIMIT
        )
        executor.process_order_failed_event(None, None, event)
        executor.update_grid_levels()
        self.assertEqual(len(executor.levels_by_state[GridLevelStates.OPEN_ORDER_PLACED]), 0)
        executor.grid_levels[0].active_open_order = TrackedOrder("OID-BUY-1")
        executor.grid_levels[0].active_open_order.order = InFlightOrder(
            client_order_id="OID-BUY-1",
            exchange_order_id="EOID4",
            trading_pair="ETH-USDT",
            order_type=OrderType.LIMIT,
            trade_type=TradeType.BUY,
            amount=Decimal("0.1"),
            price=Decimal("100"),
            creation_timestamp=1640001112.223,
            initial_state=OrderState.FILLED
        )
        executor.grid_levels[0].active_close_order = TrackedOrder("OID-SELL-1")
        event = MarketOrderFailureEvent(
            timestamp=1234567890,
            order_id="OID-SELL-1",
            order_type=OrderType.LIMIT
        )
        executor.process_order_failed_event(None, None, event)
        executor.update_grid_levels()
        self.assertEqual(len(executor.levels_by_state[GridLevelStates.CLOSE_ORDER_PLACED]), 0)

    @patch.object(GridExecutor, "get_price", return_value=Decimal("100"))
    def test_process_order_failed_event_detects_okx_compliance_restriction(self, _):
        self.strategy.connectors["okx"] = self.strategy.connectors["binance"]
        config = GridExecutorConfig(
            id="test",
            timestamp=123,
            side=TradeType.BUY,
            connector_name="okx",
            trading_pair="HYPE-USD",
            start_price=Decimal("100"),
            end_price=Decimal("120"),
            total_amount_quote=Decimal("100"),
            min_spread_between_orders=Decimal("0.01"),
            min_order_amount_quote=Decimal("10"),
            limit_price=Decimal("90"),
            triple_barrier_config=TripleBarrierConfig(
                take_profit=Decimal("0.001"),
                stop_loss=Decimal("0.05"),
                trailing_stop=TrailingStop(
                    activation_price=Decimal("0.05"),
                    trailing_delta=Decimal("0.005")
                )
            )
        )
        executor = self.get_grid_executor_from_config(config)

        event = MarketOrderFailureEvent(
            timestamp=1234567890,
            order_id="OID-BUY-1",
            order_type=OrderType.LIMIT
        )

        with patch(
            "builtins.str",
            return_value=(
                "OSError: Error submitting order OID-BUY-1: "
                "sCode=51155 sMsg=You can't trade this pair or borrow this crypto "
                "due to local compliance restrictions."
            ),
        ):
            executor.process_order_failed_event(None, None, event)

        self.assertTrue(executor._nl_restricted)
        self.assertEqual(executor._nl_restricted_coin, "HYPE-USD")
        self.assertEqual(executor._status, RunnableStatus.TERMINATED)

    @patch.object(GridExecutor, 'adjust_order_candidates')
    @patch.object(GridExecutor, "get_price")
    async def test_validate_sufficient_balance_spot(self, mock_price, mock_adjust_order_candidates):
        mock_price.return_value = Decimal("100")
        config = GridExecutorConfig(
            id="test",
            timestamp=123,
            side=TradeType.BUY,
            connector_name="binance",
            trading_pair="ETH-USDT",
            start_price=Decimal("100"),
            end_price=Decimal("120"),
            total_amount_quote=Decimal("100"),
            min_spread_between_orders=Decimal("0.01"),
            min_order_amount_quote=Decimal("10"),
            limit_price=Decimal("90"),
            triple_barrier_config=TripleBarrierConfig(
                take_profit=Decimal("0.001"),
                stop_loss=Decimal("0.05"),
                trailing_stop=TrailingStop(
                    activation_price=Decimal("0.05"),
                    trailing_delta=Decimal("0.005")
                )
            )
        )
        executor = self.get_grid_executor_from_config(config)
        # Test with sufficient balance
        mock_adjust_order_candidates.side_effect = [
            [OrderCandidate(
                trading_pair="ETH-USDT",
                is_maker=True,
                order_type=OrderType.LIMIT,
                order_side=TradeType.BUY,
                amount=Decimal("1"),
                price=Decimal("100")
            )],
            [OrderCandidate(
                trading_pair="ETH-USDT",
                is_maker=True,
                order_type=OrderType.LIMIT,
                order_side=TradeType.BUY,
                amount=Decimal("0"),
                price=Decimal("100")
            )]]
        await executor.validate_sufficient_balance()
        self.assertEqual(executor.close_type, None)
        # Test with insufficient balance
        await executor.validate_sufficient_balance()
        self.assertEqual(executor.close_type, CloseType.INSUFFICIENT_BALANCE)

    @patch.object(GridExecutor, 'adjust_order_candidates')
    @patch.object(GridExecutor, "get_price")
    async def test_validate_sufficient_balance_perpetual(self, mock_price, mock_adjust_order_candidates):
        mock_price.return_value = Decimal("100")
        config = GridExecutorConfig(
            id="test",
            timestamp=123,
            side=TradeType.SELL,
            connector_name="binance_perpetual",
            trading_pair="ETH-USDT",
            start_price=Decimal("100"),
            end_price=Decimal("120"),
            total_amount_quote=Decimal("100"),
            min_spread_between_orders=Decimal("0.01"),
            min_order_amount_quote=Decimal("85"),
            order_frequency=1.0,
            max_open_orders=5,
            max_orders_per_batch=2,
            limit_price=Decimal("90"),
            triple_barrier_config=TripleBarrierConfig(
                take_profit=Decimal("0.001"),
                stop_loss=Decimal("0.05"),
                time_limit=100,
                trailing_stop=TrailingStop(
                    activation_price=Decimal("0.05"),
                    trailing_delta=Decimal("0.005")
                )
            )
        )
        executor = self.get_grid_executor_from_config(config)
        # Test with sufficient balance
        mock_adjust_order_candidates.side_effect = [
            [OrderCandidate(
                trading_pair="ETH-USDT",
                is_maker=True,
                order_type=OrderType.LIMIT,
                order_side=TradeType.SELL,
                amount=Decimal("100"),
                price=Decimal("100")
            )],
            [OrderCandidate(
                trading_pair="ETH-USDT",
                is_maker=True,
                order_type=OrderType.LIMIT,
                order_side=TradeType.SELL,
                amount=Decimal("0"),
                price=Decimal("100")
            )]]
        await executor.validate_sufficient_balance()
        self.assertEqual(executor.close_type, None)
        # Test with insufficient balance
        await executor.validate_sufficient_balance()
        self.assertEqual(executor.close_type, CloseType.INSUFFICIENT_BALANCE)

    @patch.object(GridExecutor, "get_price")
    async def test_on_start_with_position_expired(self, mock_price):
        mock_price.return_value = Decimal("100")
        config = GridExecutorConfig(
            id="test",
            timestamp=123,
            side=TradeType.BUY,
            connector_name="binance",
            trading_pair="ETH-USDT",
            start_price=Decimal("100"),
            end_price=Decimal("120"),
            total_amount_quote=Decimal("100"),
            min_spread_between_orders=Decimal("0.01"),
            min_order_amount_quote=Decimal("10"),
            order_frequency=1.0,
            max_open_orders=5,
            max_orders_per_batch=2,
            limit_price=Decimal("90"),
            triple_barrier_config=TripleBarrierConfig(
                take_profit=Decimal("0.001"),
                stop_loss=Decimal("0.05"),
                time_limit=1,
                trailing_stop=TrailingStop(
                    activation_price=Decimal("0.05"),
                    trailing_delta=Decimal("0.005")
                )
            )
        )
        executor = self.get_grid_executor_from_config(config)
        executor._status = RunnableStatus.RUNNING
        await executor.on_start()
        self.assertEqual(executor._status, RunnableStatus.SHUTTING_DOWN)
        self.assertEqual(executor.close_type, CloseType.TIME_LIMIT)

    @patch.object(GridExecutor, "get_price")
    async def test_on_start_with_position_below_limit_price(self, mock_price):
        mock_price.return_value = Decimal("80")
        config = GridExecutorConfig(
            id="test",
            timestamp=123,
            side=TradeType.BUY,
            connector_name="binance",
            trading_pair="ETH-USDT",
            start_price=Decimal("100"),
            end_price=Decimal("120"),
            total_amount_quote=Decimal("100"),
            min_spread_between_orders=Decimal("0.01"),
            min_order_amount_quote=Decimal("10"),
            order_frequency=1.0,
            max_open_orders=5,
            max_orders_per_batch=2,
            limit_price=Decimal("90"),
            triple_barrier_config=TripleBarrierConfig(
                take_profit=Decimal("0.001"),
                stop_loss=Decimal("0.05"),
                time_limit=1,
                trailing_stop=TrailingStop(
                    activation_price=Decimal("0.05"),
                    trailing_delta=Decimal("0.005")
                )
            )
        )
        executor = self.get_grid_executor_from_config(config)
        executor._status = RunnableStatus.RUNNING
        await executor.on_start()
        self.assertEqual(executor._status, RunnableStatus.SHUTTING_DOWN)
        self.assertEqual(executor.close_type, CloseType.STOP_LOSS)

    @patch.object(GridExecutor, "get_price")
    async def test_on_start_with_position_above_end_price(self, mock_price):
        """Test that executor shuts down when price > end_price and there IS a position"""
        mock_price.return_value = Decimal("125")
        config = GridExecutorConfig(
            id="test",
            timestamp=1234567890,
            side=TradeType.BUY,
            connector_name="binance",
            trading_pair="ETH-USDT",
            start_price=Decimal("100"),
            end_price=Decimal("120"),
            total_amount_quote=Decimal("100"),
            min_spread_between_orders=Decimal("0.01"),
            min_order_amount_quote=Decimal("10"),
            order_frequency=1.0,
            max_open_orders=5,
            max_orders_per_batch=2,
            limit_price=Decimal("90"),
            triple_barrier_config=TripleBarrierConfig(
                take_profit=Decimal("0.001"),
                stop_loss=Decimal("0.05"),
                time_limit=100,
                trailing_stop=TrailingStop(
                    activation_price=Decimal("0.05"),
                    trailing_delta=Decimal("0.005")
                )
            )
        )
        executor = self.get_grid_executor_from_config(config)
        executor._status = RunnableStatus.RUNNING
        executor.mid_price = Decimal("125")
        # Simulate that there IS a position (filled orders exist)
        # Create a filled buy order to simulate a position
        buy_order = InFlightOrder(
            client_order_id="test_buy_1",
            trading_pair="ETH-USDT",
            order_type=OrderType.LIMIT,
            trade_type=TradeType.BUY,
            amount=Decimal("0.1"),
            price=Decimal("110"),
            creation_timestamp=1640001112.0,
            initial_state=OrderState.FILLED,
        )
        buy_order.executed_amount_base = Decimal("0.1")
        buy_order.executed_amount_quote = Decimal("11.0")
        executor._filled_orders = [buy_order.to_json()]
        executor.position_amount = Decimal("0.1")  # Has position
        await executor.on_start()
        # Should shutdown because there IS a position and price > end_price
        self.assertEqual(executor._status, RunnableStatus.SHUTTING_DOWN)
        self.assertEqual(executor.close_type, CloseType.TAKE_PROFIT)

    @patch.object(GridExecutor, "get_price")
    async def test_on_start_buy_order_take_profit_price_above_end_shuts_down(self, mock_price):
        """BUY grid should shut down when TAKE_PROFIT triggers even if no position yet"""
        mock_price.return_value = Decimal("125")
        config = GridExecutorConfig(
            id="test",
            timestamp=1234567890,  # Recent timestamp (not expired)
            side=TradeType.BUY,
            connector_name="binance",
            trading_pair="ETH-USDT",
            start_price=Decimal("100"),
            end_price=Decimal("120"),
            total_amount_quote=Decimal("100"),
            min_spread_between_orders=Decimal("0.01"),
            min_order_amount_quote=Decimal("10"),
            order_frequency=1.0,
            max_open_orders=5,
            max_orders_per_batch=2,
            limit_price=Decimal("90"),
            triple_barrier_config=TripleBarrierConfig(
                take_profit=Decimal("0.001"),
                stop_loss=Decimal("0.05"),
                time_limit=100,  # Long time limit
                trailing_stop=TrailingStop(
                    activation_price=Decimal("0.05"),
                    trailing_delta=Decimal("0.005")
                )
            )
        )
        executor = self.get_grid_executor_from_config(config)
        executor._status = RunnableStatus.RUNNING
        executor.mid_price = Decimal("125")  # Above end_price
        # No position yet (no filled orders)
        await executor.on_start()
        # Should shut down to respect triple-barrier condition even without a position
        self.assertEqual(executor.close_type, CloseType.TAKE_PROFIT)
        self.assertEqual(executor._status, RunnableStatus.SHUTTING_DOWN)

    @patch.object(GridExecutor, "get_price")
    async def test_on_start_sell_order_take_profit_price_below_end_shuts_down(self, mock_price):
        """SELL grid should shut down when TAKE_PROFIT triggers even if no position yet

        For SELL grids: start_price > end_price (sell high, buy back low)
        Take profit triggers when price < end_price (reaches buy-back target)
        """
        mock_price.return_value = Decimal("75")
        config = GridExecutorConfig(
            id="test",
            timestamp=1234567890,  # Recent timestamp (not expired)
            side=TradeType.SELL,
            connector_name="binance",
            trading_pair="ETH-USDT",
            start_price=Decimal("100"),  # High price (where selling begins)
            end_price=Decimal("80"),     # Low price (buy-back target) - for SELL grid, end_price < start_price
            total_amount_quote=Decimal("100"),
            min_spread_between_orders=Decimal("0.01"),
            min_order_amount_quote=Decimal("10"),
            order_frequency=1.0,
            max_open_orders=5,
            max_orders_per_batch=2,
            limit_price=Decimal("130"),
            triple_barrier_config=TripleBarrierConfig(
                take_profit=Decimal("0.001"),
                stop_loss=Decimal("0.05"),
                time_limit=100,  # Long time limit
                trailing_stop=TrailingStop(
                    activation_price=Decimal("0.05"),
                    trailing_delta=Decimal("0.005")
                )
            )
        )
        executor = self.get_grid_executor_from_config(config)
        executor._status = RunnableStatus.RUNNING
        executor.mid_price = Decimal("75")  # Below end_price (for SELL grid) - triggers take profit
        # No position yet (no filled orders)
        await executor.on_start()
        # Should shut down to respect triple-barrier condition even without a position
        self.assertEqual(executor.close_type, CloseType.TAKE_PROFIT)
        self.assertEqual(executor._status, RunnableStatus.SHUTTING_DOWN)

    @patch.object(GridExecutor, "get_price")
    async def test_on_start_stop_loss_shuts_down(self, mock_price):
        """Test that STOP_LOSS close type shuts down executor"""
        mock_price.return_value = Decimal("80")
        config = GridExecutorConfig(
            id="test",
            timestamp=1234567890,  # Recent timestamp (not expired)
            side=TradeType.BUY,
            connector_name="binance",
            trading_pair="ETH-USDT",
            start_price=Decimal("100"),
            end_price=Decimal("120"),
            total_amount_quote=Decimal("100"),
            min_spread_between_orders=Decimal("0.01"),
            min_order_amount_quote=Decimal("10"),
            order_frequency=1.0,
            max_open_orders=5,
            max_orders_per_batch=2,
            limit_price=Decimal("90"),
            triple_barrier_config=TripleBarrierConfig(
                take_profit=Decimal("0.001"),
                stop_loss=Decimal("0.05"),
                time_limit=100,  # Long time limit
                trailing_stop=TrailingStop(
                    activation_price=Decimal("0.05"),
                    trailing_delta=Decimal("0.005")
                )
            )
        )
        executor = self.get_grid_executor_from_config(config)
        executor._status = RunnableStatus.RUNNING
        executor.mid_price = Decimal("80")
        # Simulate position with negative PnL (stop loss condition)
        executor.position_pnl_pct = Decimal("-0.06")  # Below stop loss threshold
        await executor.on_start()
        # Should shutdown because stop loss is triggered
        self.assertEqual(executor._status, RunnableStatus.SHUTTING_DOWN)
        self.assertEqual(executor.close_type, CloseType.STOP_LOSS)

    @patch.object(GridExecutor, "get_price")
    async def test_early_stop(self, mock_price):
        mock_price.return_value = Decimal("100")
        config = GridExecutorConfig(
            id="test",
            timestamp=1234567890,
            side=TradeType.BUY,
            connector_name="binance",
            trading_pair="ETH-USDT",
            start_price=Decimal("100"),
            end_price=Decimal("120"),
            total_amount_quote=Decimal("100"),
            min_spread_between_orders=Decimal("0.01"),
            min_order_amount_quote=Decimal("10"),
            order_frequency=1.0,
            max_open_orders=5,
            max_orders_per_batch=2,
            limit_price=Decimal("90"),
            triple_barrier_config=TripleBarrierConfig(
                take_profit=Decimal("0.001"),
                stop_loss=Decimal("0.05"),
                time_limit=100,
                trailing_stop=TrailingStop(
                    activation_price=Decimal("0.05"),
                    trailing_delta=Decimal("0.005")
                )
            )
        )
        executor = self.get_grid_executor_from_config(config)
        executor._status = RunnableStatus.RUNNING
        executor.early_stop()
        self.assertEqual(executor._status, RunnableStatus.SHUTTING_DOWN)
        self.assertEqual(executor.close_type, CloseType.EARLY_STOP)

    @patch.object(GridExecutor, "get_price")
    async def test_get_custom_info(self, mock_price):
        mock_price.return_value = Decimal("100")
        config = GridExecutorConfig(
            id="test",
            timestamp=1234567890,
            side=TradeType.BUY,
            connector_name="binance",
            trading_pair="ETH-USDT",
            start_price=Decimal("100"),
            end_price=Decimal("120"),
            total_amount_quote=Decimal("100"),
            min_spread_between_orders=Decimal("0.01"),
            min_order_amount_quote=Decimal("10"),
            order_frequency=1.0,
            max_open_orders=5,
            max_orders_per_batch=2,
            limit_price=Decimal("90"),
            triple_barrier_config=TripleBarrierConfig(
                take_profit=Decimal("0.001"),
                stop_loss=Decimal("0.05"),
                time_limit=100,
                trailing_stop=TrailingStop(
                    activation_price=Decimal("0.05"),
                    trailing_delta=Decimal("0.005")
                )
            )
        )
        executor = self.get_grid_executor_from_config(config)
        executor_info = executor.executor_info
        custom_info = executor_info.custom_info
        self.assertEqual(custom_info["levels_by_state"],
                         {key.name: value for key, value in executor.levels_by_state.items()})
        self.assertEqual(custom_info["filled_orders"], executor._filled_orders)
        self.assertEqual(custom_info["failed_orders"], executor._failed_orders)
        self.assertEqual(custom_info["canceled_orders"], executor._canceled_orders)
        self.assertEqual(custom_info["realized_buy_size_quote"], executor.realized_buy_size_quote)
        self.assertEqual(custom_info["realized_sell_size_quote"], executor.realized_sell_size_quote)
        self.assertEqual(custom_info["realized_imbalance_quote"], executor.realized_imbalance_quote)
        self.assertEqual(custom_info["realized_fees_quote"], executor.realized_fees_quote)
        self.assertEqual(custom_info["realized_pnl_quote"], executor.realized_pnl_quote)
        self.assertEqual(custom_info["realized_pnl_pct"], executor.realized_pnl_pct)
        self.assertEqual(custom_info["position_size_quote"], executor.position_size_quote)
        self.assertEqual(custom_info["position_fees_quote"], executor.position_fees_quote)
        self.assertEqual(custom_info["position_pnl_quote"], executor.position_pnl_quote)
        self.assertEqual(custom_info["open_liquidity_placed"], executor.open_liquidity_placed)
        self.assertEqual(custom_info["close_liquidity_placed"], executor.close_liquidity_placed)

    @patch.object(GridExecutor, "get_price", MagicMock(return_value=Decimal("100")))
    async def test_get_custom_info_preserves_entry_fields(self):
        config = GridExecutorConfig(
            id="test",
            timestamp=1234567890,
            side=TradeType.BUY,
            connector_name="binance",
            trading_pair="ETH-USDT",
            start_price=Decimal("100"),
            end_price=Decimal("120"),
            total_amount_quote=Decimal("100"),
            min_spread_between_orders=Decimal("0.01"),
            min_order_amount_quote=Decimal("10"),
            order_frequency=1.0,
            max_open_orders=5,
            max_orders_per_batch=2,
            limit_price=Decimal("90"),
            triple_barrier_config=TripleBarrierConfig(
                take_profit=Decimal("0.001"),
                stop_loss=Decimal("0.05"),
                time_limit=100,
                trailing_stop=TrailingStop(
                    activation_price=Decimal("0.05"),
                    trailing_delta=Decimal("0.005")
                )
            ),
            custom_info={
                "no_fill_timeout_sec": 1800,
                "atr_pct": 0.35,
                "entry_trend_pct": 9.34,
                "entry_trend_score": 4.12,
                "entry_grid_score": {"composite": 0.67, "range_eff": 0.16},
            }
        )
        executor = self.get_grid_executor_from_config(config)
        executor.mid_price = Decimal("100")
        custom_info = executor.get_custom_info()
        # entry_* fields must be preserved
        self.assertEqual(custom_info["entry_trend_pct"], 9.34)
        self.assertEqual(custom_info["entry_trend_score"], 4.12)
        self.assertEqual(custom_info["entry_grid_score"], {"composite": 0.67, "range_eff": 0.16})
        # non-entry config fields must NOT leak into output
        self.assertNotIn("no_fill_timeout_sec", custom_info)
        self.assertNotIn("atr_pct", custom_info)
        # runtime fields must still be present
        self.assertIn("realized_buy_size_quote", custom_info)
        self.assertIn("side", custom_info)
        self.assertEqual(custom_info["position_mid_price"], Decimal("100"))
        self.assertEqual(
            custom_info["net_pnl_pct_denominator_quote"],
            executor._net_pnl_pct_denominator_quote(),
        )

    @patch.object(GridExecutor, "get_price", MagicMock(return_value=Decimal("100")))
    async def test_custom_info_uses_position_hold_pnl_denominator_semantics(self):
        executor = self.get_grid_executor_from_config(GridExecutorConfig(
            id="position-hold-denominator",
            timestamp=123,
            side=TradeType.BUY,
            connector_name="binance",
            trading_pair="ETH-USDT",
            start_price=Decimal("90"),
            end_price=Decimal("110"),
            total_amount_quote=Decimal("100"),
            min_spread_between_orders=Decimal("0.01"),
            min_order_amount_quote=Decimal("10"),
            max_open_orders=4,
            limit_price=Decimal("80"),
            triple_barrier_config=TripleBarrierConfig(
                take_profit=Decimal("0.01"),
                stop_loss=Decimal("0.05"),
            ),
        ))
        executor.realized_buy_size_quote = Decimal("40")
        executor.position_size_quote = Decimal("20")
        executor.close_type = CloseType.POSITION_HOLD
        executor.mid_price = Decimal("100")

        self.assertEqual(
            executor.get_custom_info()["net_pnl_pct_denominator_quote"],
            Decimal("40"),
        )
        executor.close_type = CloseType.TAKE_PROFIT
        self.assertEqual(
            executor.get_custom_info()["net_pnl_pct_denominator_quote"],
            Decimal("60"),
        )

    @patch.object(GridExecutor, "get_price", MagicMock(return_value=Decimal("100")))
    async def test_get_custom_info_serializes_active_buy_fill_measurements(self):
        config = GridExecutorConfig(
            id="active-buy-info",
            timestamp=123,
            side=TradeType.BUY,
            connector_name="binance",
            trading_pair="ETH-USDT",
            start_price=Decimal("90"),
            end_price=Decimal("110"),
            total_amount_quote=Decimal("100"),
            min_spread_between_orders=Decimal("0.01"),
            min_order_amount_quote=Decimal("9"),
            max_open_orders=4,
            limit_price=Decimal("80"),
            triple_barrier_config=TripleBarrierConfig(
                take_profit=Decimal("0.01"),
                stop_loss=Decimal("0.05"),
            ),
        )
        executor = self.get_grid_executor_from_config(config)
        executor.grid_levels[0].active_open_order = TrackedOrder("OID-ACTIVE-BUY")
        order = InFlightOrder(
            client_order_id="OID-ACTIVE-BUY",
            exchange_order_id="EX-ACTIVE-BUY",
            trading_pair="ETH-USDT",
            order_type=OrderType.LIMIT,
            trade_type=TradeType.BUY,
            amount=Decimal("1"),
            price=Decimal("100"),
            creation_timestamp=123,
            initial_state=OrderState.OPEN,
        )
        for trade_id, timestamp, amount in (
            ("T-1", 124.1, Decimal("0.4")),
            ("T-2", 126.2, Decimal("0.6")),
        ):
            order.update_with_trade_update(TradeUpdate(
                trade_id=trade_id,
                client_order_id=order.client_order_id,
                exchange_order_id=order.exchange_order_id,
                trading_pair=order.trading_pair,
                fill_price=order.price,
                fill_base_amount=amount,
                fill_quote_amount=amount * order.price,
                fee=AddedToCostTradeFee(),
                fill_timestamp=timestamp,
            ))
        executor.grid_levels[0].active_open_order.order = order

        custom_info = executor.get_custom_info()

        active = custom_info["active_buy_orders"]
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0]["client_order_id"], "OID-ACTIVE-BUY")
        self.assertEqual(Decimal(active[0]["executed_amount_base"]), Decimal("1"))
        self.assertEqual(Decimal(active[0]["executed_amount_quote"]), Decimal("100"))
        self.assertEqual(active[0]["first_fill_timestamp"], 124100)
        self.assertEqual(active[0]["last_fill_timestamp"], 126200)
        self.assertTrue(active[0]["completely_filled"])
        self.assertFalse(active[0]["partially_filled"])
        self.assertTrue(active[0]["fill_measurement_available"])

        # Archived orders are not duplicated in active_buy_orders.
        executor._filled_orders.append(order.to_json())
        self.assertEqual(executor.get_custom_info()["active_buy_orders"], [])

    def test_creating_grid_with_unsupported_stop_loss_order(self, ):
        config = GridExecutorConfig(
            id="test",
            timestamp=1234567890,
            side=TradeType.BUY,
            connector_name="binance",
            trading_pair="ETH-USDT",
            start_price=Decimal("100"),
            end_price=Decimal("120"),
            total_amount_quote=Decimal("100"),
            min_spread_between_orders=Decimal("0.01"),
            min_order_amount_quote=Decimal("10"),
            order_frequency=1.0,
            max_open_orders=5,
            max_orders_per_batch=2,
            limit_price=Decimal("90"),
            triple_barrier_config=TripleBarrierConfig(
                take_profit=Decimal("0.001"),
                stop_loss=Decimal("0.05"),
                stop_loss_order_type=OrderType.LIMIT,
                time_limit=100,
                trailing_stop=TrailingStop(
                    activation_price=Decimal("0.05"),
                    trailing_delta=Decimal("0.005")
                )
            )
        )
        with self.assertRaises(ValueError):
            self.get_grid_executor_from_config(config)

    @patch.object(GridExecutor, "get_price")
    async def test_evaluate_max_retries(self, mock_price):
        mock_price.return_value = Decimal("100")
        config = GridExecutorConfig(
            id="test",
            timestamp=1234567890,
            side=TradeType.BUY,
            connector_name="binance",
            trading_pair="ETH-USDT",
            start_price=Decimal("100"),
            end_price=Decimal("120"),
            total_amount_quote=Decimal("100"),
            min_spread_between_orders=Decimal("0.01"),
            min_order_amount_quote=Decimal("10"),
            order_frequency=1.0,
            max_open_orders=5,
            max_orders_per_batch=2,
            limit_price=Decimal("90"),
            triple_barrier_config=TripleBarrierConfig(
                take_profit=Decimal("0.001"),
                stop_loss=Decimal("0.05"),
                time_limit=100,
                trailing_stop=TrailingStop(
                    activation_price=Decimal("0.05"),
                    trailing_delta=Decimal("0.005")
                )
            )
        )
        executor = self.get_grid_executor_from_config(config)
        executor._current_retries = 11
        await executor.control_task()
        self.assertEqual(executor._status, RunnableStatus.TERMINATED)

    @patch.object(GridExecutor, "get_price", return_value=Decimal("100"))
    async def test_open_sell_wait_cycles_do_not_count_as_order_failures(self, _):
        config = GridExecutorConfig(
            id="wait-cycles",
            timestamp=123,
            side=TradeType.BUY,
            connector_name="binance",
            trading_pair="ETH-USDT",
            start_price=Decimal("100"),
            end_price=Decimal("120"),
            total_amount_quote=Decimal("100"),
            min_spread_between_orders=Decimal("0.01"),
            min_order_amount_quote=Decimal("10"),
            limit_price=Decimal("90"),
            triple_barrier_config=TripleBarrierConfig(
                take_profit=Decimal("0.001"),
                stop_loss=Decimal("0.05"),
            ),
        )
        executor = self.get_grid_executor_from_config(config)
        close_order = InFlightOrder(
            client_order_id="close-1",
            trading_pair="ETH-USDT",
            order_type=OrderType.LIMIT,
            trade_type=TradeType.SELL,
            amount=Decimal("0.1"),
            price=Decimal("100"),
            creation_timestamp=1234567890,
            initial_state=OrderState.OPEN,
        )
        executor._close_order = TrackedOrder("close-1")
        executor._close_order.order = close_order
        executor._status = RunnableStatus.SHUTTING_DOWN
        executor.close_type = CloseType.EARLY_STOP
        executor.position_size_base = Decimal("0.1")
        executor.position_size_quote = Decimal("10")
        executor.open_liquidity_placed = Decimal("0")
        executor.close_liquidity_placed = Decimal("0")
        executor.update_metrics = MagicMock()
        executor._sleep = AsyncMock()

        for _ in range(12):
            await executor.control_task()

        self.assertEqual(executor._current_retries, 0)
        self.assertEqual(executor.close_type, CloseType.EARLY_STOP)
        self.assertEqual(executor.status, RunnableStatus.SHUTTING_DOWN)
        self.strategy.sell.assert_not_called()
        self.assertIs(executor._close_order.order, close_order)

    @patch.object(GridExecutor, "get_price", return_value=Decimal("100"))
    async def test_stale_open_sell_uses_existing_cancel_and_replace_path(self, _):
        config = GridExecutorConfig(
            id="stale-close",
            timestamp=123,
            side=TradeType.BUY,
            connector_name="binance",
            trading_pair="ETH-USDT",
            start_price=Decimal("100"),
            end_price=Decimal("120"),
            total_amount_quote=Decimal("100"),
            min_spread_between_orders=Decimal("0.01"),
            min_order_amount_quote=Decimal("10"),
            limit_price=Decimal("90"),
            triple_barrier_config=TripleBarrierConfig(
                take_profit=Decimal("0.001"),
                stop_loss=Decimal("0.05"),
            ),
            custom_info={"stale_close_timeout_sec": 300},
        )
        executor = self.get_grid_executor_from_config(config)
        close_order = InFlightOrder(
            client_order_id="close-stale",
            trading_pair="ETH-USDT",
            order_type=OrderType.LIMIT,
            trade_type=TradeType.SELL,
            amount=Decimal("0.1"),
            price=Decimal("100"),
            creation_timestamp=1234567589,
            initial_state=OrderState.OPEN,
        )
        executor._close_order = TrackedOrder("close-stale")
        executor._close_order.order = close_order
        executor._status = RunnableStatus.SHUTTING_DOWN
        executor.close_type = CloseType.EARLY_STOP
        executor.position_size_base = Decimal("0.1")
        executor.position_size_quote = Decimal("10")
        executor.open_liquidity_placed = Decimal("0")
        executor.close_liquidity_placed = Decimal("0")
        executor.update_metrics = MagicMock()
        executor._sleep = AsyncMock()

        await executor.control_task()

        self.strategy.cancel.assert_called_once_with(
            connector_name="binance",
            trading_pair="ETH-USDT",
            order_id="close-stale",
        )
        self.assertEqual(executor._current_retries, 0)
        self.assertEqual(executor.close_type, CloseType.EARLY_STOP)
        self.assertEqual(executor.status, RunnableStatus.SHUTTING_DOWN)
        self.strategy.sell.assert_not_called()

    @patch.object(GridExecutor, "get_price", return_value=Decimal("100"))
    def test_owned_order_failure_counts_and_remains_bounded(self, _):
        config = GridExecutorConfig(
            id="failed-close",
            timestamp=123,
            side=TradeType.BUY,
            connector_name="binance",
            trading_pair="ETH-USDT",
            start_price=Decimal("100"),
            end_price=Decimal("120"),
            total_amount_quote=Decimal("100"),
            min_spread_between_orders=Decimal("0.01"),
            min_order_amount_quote=Decimal("10"),
            limit_price=Decimal("90"),
            triple_barrier_config=TripleBarrierConfig(
                take_profit=Decimal("0.001"),
                stop_loss=Decimal("0.05"),
            ),
        )
        executor = self.get_grid_executor_from_config(config)
        executor.grid_levels[0].active_open_order = TrackedOrder("OID-BUY-FAILED")
        executor._current_retries = executor._max_retries

        executor.process_order_failed_event(
            None,
            None,
            MarketOrderFailureEvent(
                timestamp=1234567890,
                order_id="OID-BUY-FAILED",
                order_type=OrderType.LIMIT,
            ),
        )
        executor.update_position_metrics = MagicMock()
        executor.evaluate_max_retries()

        self.assertEqual(executor._current_retries, executor._max_retries + 1)
        self.assertEqual(executor.close_type, CloseType.FAILED)
        self.assertEqual(executor.status, RunnableStatus.TERMINATED)

    @patch.object(GridExecutor, "_sleep")
    @patch.object(GridExecutor, "get_price")
    async def test_control_shutdown_process_position_hold(self, mock_price, _):
        mock_price.return_value = Decimal("100")
        config = GridExecutorConfig(
            id="test",
            timestamp=123,
            side=TradeType.BUY,
            connector_name="binance",
            trading_pair="ETH-USDT",
            start_price=Decimal("100"),
            end_price=Decimal("120"),
            total_amount_quote=Decimal("100"),
            min_spread_between_orders=Decimal("0.01"),
            min_order_amount_quote=Decimal("10"),
            limit_price=Decimal("90"),
            triple_barrier_config=TripleBarrierConfig(
                take_profit=Decimal("0.001"),
                stop_loss=Decimal("0.05")
            )
        )
        executor = self.get_grid_executor_from_config(config)
        executor.open_liquidity_placed = Decimal("0")
        executor.close_liquidity_placed = Decimal("0")
        executor._status = RunnableStatus.SHUTTING_DOWN
        executor.close_type = CloseType.POSITION_HOLD
        # Add some active orders
        executor.grid_levels[0].active_open_order = TrackedOrder("OID-BUY-1")
        executor.grid_levels[0].active_open_order.order = InFlightOrder(
            client_order_id="OID-BUY-1",
            exchange_order_id="EOID4",
            trading_pair=config.trading_pair,
            order_type=OrderType.LIMIT,
            trade_type=TradeType.BUY,
            amount=Decimal("0.1"),
            price=Decimal("100"),
            creation_timestamp=1640001112.223,
            initial_state=OrderState.FILLED
        )
        await executor.control_task()
        self.assertEqual(executor._status, RunnableStatus.TERMINATED)
        self.assertEqual(executor.close_type, CloseType.POSITION_HOLD)

    @patch.object(GridExecutor, "get_price", return_value=Decimal("110"))
    def test_buy_cap_reserves_submitted_orders_and_prevents_fifth(self, _):
        config = GridExecutorConfig(
            id="cap-test", timestamp=123, side=TradeType.BUY, connector_name="binance",
            trading_pair="ETH-USDT", start_price=Decimal("100"), end_price=Decimal("120"),
            total_amount_quote=Decimal("100"), min_spread_between_orders=Decimal("0.01"),
            min_order_amount_quote=Decimal("9"), max_open_orders=10, max_orders_per_batch=2,
            max_executed_open_orders=4, limit_price=Decimal("90"),
            triple_barrier_config=TripleBarrierConfig(take_profit=Decimal("0.01"), stop_loss=Decimal("0.05")),
        )
        executor = self.get_grid_executor_from_config(config)
        executor.mid_price = Decimal("110")
        executor.update_grid_levels()
        first_batch = executor.get_open_orders_to_create()
        self.assertEqual(len(first_batch), 2)
        for index, level in enumerate(first_batch):
            level.active_open_order = TrackedOrder(f"OID-{index}")
        executor.update_grid_levels()
        second_batch = executor.get_open_orders_to_create()
        self.assertEqual(len(second_batch), 2)
        for index, level in enumerate(second_batch, start=2):
            level.active_open_order = TrackedOrder(f"OID-{index}")
        executor.update_grid_levels()
        self.assertEqual(executor.get_open_orders_to_create(), [])
        self.assertEqual(executor._buy_cap_counts(), (0, 4, 4))

    def _make_collision_executor(self, connector_name="binance"):
        connector = self.strategy.connectors["binance"]
        self.strategy.connectors[connector_name] = connector
        config = GridExecutorConfig(
            id=f"collision-{connector_name}",
            timestamp=123,
            side=TradeType.BUY,
            connector_name=connector_name,
            trading_pair="ETH-USDT",
            start_price=Decimal("100"),
            end_price=Decimal("120"),
            total_amount_quote=Decimal("20"),
            min_spread_between_orders=Decimal("0.01"),
            min_order_amount_quote=Decimal("9"),
            max_open_orders=3,
            max_orders_per_batch=2,
            max_executed_open_orders=4,
            limit_price=Decimal("90"),
            triple_barrier_config=TripleBarrierConfig(
                take_profit=Decimal("0.01"),
                stop_loss=Decimal("0.05"),
            ),
        )
        with patch.object(GridExecutor, "get_price", return_value=Decimal("100")):
            executor = self.get_grid_executor_from_config(config)
        executor._status = RunnableStatus.RUNNING
        executor.mid_price = Decimal("100")
        executor.current_open_quote = Decimal("100")
        executor.grid_levels[0].price = Decimal("100")
        executor.grid_levels[1].price = Decimal("120")
        executor.update_grid_levels()
        return executor, connector

    @patch.object(GridExecutor, "_fee_aware_close_allowed")
    async def test_clamped_batch_defers_duplicate_execution_price_without_double_budget(
        self, fee_guard
    ):
        executor, connector = self._make_collision_executor()
        connector.quantize_order_price.side_effect = lambda pair, price: Decimal(price).quantize(Decimal("0.1"))
        levels = executor.grid_levels[:2]
        place = MagicMock(side_effect=["OID-COLLISION-1"])
        executor._validated_place_order = place

        with patch.object(executor, "update_grid_levels"), \
                patch.object(executor, "_maybe_refresh_close_quote", new=AsyncMock(return_value=True)), \
                patch.object(executor, "update_metrics"), \
                patch.object(executor, "_maybe_sample_post_fill_risk"), \
                patch.object(executor, "_check_timeout_triggers", return_value=False), \
                patch.object(executor, "control_triple_barrier", return_value=False), \
                patch.object(executor, "get_open_orders_to_create", return_value=levels), \
                patch.object(executor, "get_close_orders_to_create", return_value=[]), \
                patch.object(executor, "get_open_order_ids_to_cancel", return_value=[]), \
                patch.object(executor, "_get_buy_cap_order_ids_to_cancel", return_value=[]), \
                patch.object(executor, "get_close_order_ids_to_cancel", return_value=[]), \
                patch.object(executor, "_check_zombie_close_orders"):
            await executor.control_task()

        place.assert_called_once()
        self.assertEqual(levels[0].active_open_order.order_id, "OID-COLLISION-1")
        self.assertIsNone(levels[1].active_open_order)
        self.assertEqual(
            executor._pending_open_order_prices["OID-COLLISION-1"],
            (levels[0].id, Decimal("99.9")),
        )
        fee_guard.assert_not_called()

    async def test_quantization_only_collision_defers_second_level_for_all_connectors(self):
        for connector_name in ("bitget", "kraken", "okx"):
            with self.subTest(connector=connector_name):
                executor, connector = self._make_collision_executor(connector_name)
                executor.grid_levels[0].price = Decimal("99.91")
                executor.grid_levels[1].price = Decimal("99.92")
                connector.quantize_order_price.side_effect = lambda pair, price: Decimal("99.9")
                place = MagicMock(side_effect=["OID-QUANTIZED"])
                executor._validated_place_order = place

                executor.adjust_and_place_open_order(executor.grid_levels[0])
                executor.adjust_and_place_open_order(executor.grid_levels[1])

                place.assert_called_once()
                self.assertIsNotNone(executor.grid_levels[0].active_open_order)
                self.assertIsNone(executor.grid_levels[1].active_open_order)

    async def test_active_partial_or_pending_cancel_order_reserves_price_until_terminal_event(self):
        for state in (OrderState.PARTIALLY_FILLED, OrderState.PENDING_CANCEL):
            with self.subTest(state=state):
                executor, connector = self._make_collision_executor()
                connector.quantize_order_price.side_effect = lambda pair, price: Decimal("99.9")
                tracked = TrackedOrder("OID-EXISTING")
                tracked.order = InFlightOrder(
                    client_order_id="OID-EXISTING",
                    exchange_order_id="EOID-EXISTING",
                    trading_pair=executor.config.trading_pair,
                    order_type=OrderType.LIMIT,
                    trade_type=TradeType.BUY,
                    amount=Decimal("1"),
                    price=Decimal("99.9"),
                    creation_timestamp=executor._strategy.current_timestamp,
                    initial_state=state,
                )
                if state == OrderState.PARTIALLY_FILLED:
                    tracked.order.executed_amount_base = Decimal("0.2")
                executor.grid_levels[0].active_open_order = tracked
                place = MagicMock(return_value="OID-AFTER-CANCEL")
                executor._validated_place_order = place

                executor.adjust_and_place_open_order(executor.grid_levels[1])
                place.assert_not_called()

                tracked.order.current_state = OrderState.CANCELED
                executor.process_order_canceled_event(
                    None, None, OrderCancelledEvent(executor._strategy.current_timestamp, "OID-EXISTING")
                )
                executor.adjust_and_place_open_order(executor.grid_levels[1])
                place.assert_called_once()
                self.assertEqual(
                    executor.grid_levels[1].active_open_order.order_id,
                    "OID-AFTER-CANCEL",
                )

    async def test_unique_open_prices_keep_normal_placement_and_closing_blocks_new_buys(self):
        executor, connector = self._make_collision_executor()
        connector.quantize_order_price.side_effect = lambda pair, price: price
        executor.mid_price = Decimal("130")
        executor.current_open_quote = Decimal("130")
        place = MagicMock(side_effect=["OID-UNIQUE-1", "OID-UNIQUE-2"])
        executor._validated_place_order = place

        executor.adjust_and_place_open_order(executor.grid_levels[0])
        executor.adjust_and_place_open_order(executor.grid_levels[1])
        self.assertEqual(place.call_count, 2)

        executor._status = RunnableStatus.CLOSING
        executor._unwind_phase = "GRACEFUL"
        executor._close_order_id = "OID-CLOSE"
        open_selector = MagicMock(return_value=executor.grid_levels)
        with patch.object(executor, "update_grid_levels"), \
                patch.object(executor, "_maybe_refresh_close_quote", new=AsyncMock(return_value=True)), \
                patch.object(executor, "update_metrics"), \
                patch.object(executor, "_maybe_sample_post_fill_risk"), \
                patch.object(executor, "_check_unwind_phase_transition", new=AsyncMock()), \
                patch.object(executor, "_check_bounded_close_escalation", return_value=False), \
                patch.object(executor, "get_open_orders_to_create", open_selector):
            await executor.control_task()

        open_selector.assert_not_called()
        self.assertEqual(place.call_count, 2)

    @patch.object(GridExecutor, "get_in_flight_order")
    @patch.object(GridExecutor, "get_price", return_value=Decimal("110"))
    def test_partial_fills_count_distinct_order_once(self, _, get_in_flight_order_mock):
        config = GridExecutorConfig(
            id="partial-test", timestamp=123, side=TradeType.BUY, connector_name="binance",
            trading_pair="ETH-USDT", start_price=Decimal("100"), end_price=Decimal("120"),
            total_amount_quote=Decimal("100"), min_spread_between_orders=Decimal("0.01"),
            min_order_amount_quote=Decimal("9"), max_executed_open_orders=4, limit_price=Decimal("90"),
            triple_barrier_config=TripleBarrierConfig(take_profit=Decimal("0.01"), stop_loss=Decimal("0.05")),
        )
        executor = self.get_grid_executor_from_config(config)
        executor.grid_levels[0].active_open_order = TrackedOrder("OID-PARTIAL")
        order = InFlightOrder(
            client_order_id="OID-PARTIAL", exchange_order_id="EX-1", trading_pair="ETH-USDT",
            order_type=OrderType.LIMIT, trade_type=TradeType.BUY, amount=Decimal("1"),
            price=Decimal("100"), creation_timestamp=123,
            initial_state=OrderState.PARTIALLY_FILLED,
        )
        order.executed_amount_base = Decimal("0.2")
        get_in_flight_order_mock.return_value = order
        event = OrderFilledEvent(
            timestamp=124, order_id="OID-PARTIAL", trading_pair="ETH-USDT",
            trade_type=TradeType.BUY, order_type=OrderType.LIMIT, price=Decimal("100"),
            amount=Decimal("0.1"), trade_fee=AddedToCostTradeFee(), exchange_trade_id="trade-1",
        )
        executor.process_order_filled_event(None, None, event)
        executor.process_order_filled_event(None, None, event)
        self.assertEqual(executor._executed_open_order_ids, {"OID-PARTIAL"})
        self.assertEqual(executor._buy_cap_counts()[0], 1)

    @patch.object(GridExecutor, "get_price", return_value=Decimal("110"))
    def test_buy_cap_cancels_only_unexecuted_reservations_after_cap(self, _):
        config = GridExecutorConfig(
            id="cancel-test", timestamp=123, side=TradeType.BUY, connector_name="binance",
            trading_pair="ETH-USDT", start_price=Decimal("100"), end_price=Decimal("120"),
            total_amount_quote=Decimal("100"), min_spread_between_orders=Decimal("0.01"),
            min_order_amount_quote=Decimal("9"), max_executed_open_orders=1, limit_price=Decimal("90"),
            triple_barrier_config=TripleBarrierConfig(take_profit=Decimal("0.01"), stop_loss=Decimal("0.05")),
        )
        executor = self.get_grid_executor_from_config(config)
        executor.grid_levels[0].active_open_order = TrackedOrder("OID-EXECUTED")
        executor.grid_levels[1].active_open_order = TrackedOrder("OID-PENDING")
        executor._executed_open_order_ids.add("OID-EXECUTED")
        self.assertEqual(executor._get_buy_cap_order_ids_to_cancel(), ["OID-PENDING"])

    @patch.object(GridExecutor, "get_price", return_value=Decimal("110"))
    def test_default_grid_executor_has_no_buy_cap(self, _):
        config = GridExecutorConfig(
            id="legacy-test", timestamp=123, side=TradeType.BUY, connector_name="binance",
            trading_pair="ETH-USDT", start_price=Decimal("100"), end_price=Decimal("120"),
            total_amount_quote=Decimal("100"), min_spread_between_orders=Decimal("0.01"),
            min_order_amount_quote=Decimal("9"), limit_price=Decimal("90"),
            triple_barrier_config=TripleBarrierConfig(take_profit=Decimal("0.01"), stop_loss=Decimal("0.05")),
        )
        executor = self.get_grid_executor_from_config(config)
        self.assertIsNone(executor.config.max_executed_open_orders)
