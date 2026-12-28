"""Opt-in only. No live exchange, account or order access."""
from decimal import Decimal as D
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import AsyncMock, Mock

from pydantic import ValidationError

from multi_coin_grid_pro.controllers.multi_coin_grid_config import MultiCoinGridConfig
from multi_coin_grid_pro.controllers.multi_coin_grid_controller import MultiCoinGridController
from multi_coin_grid_pro.logic.cap_aware_reservation import calculate_grid_plan, spot_minimum_quote
from multi_coin_grid_pro.spot_okx.config_schema import SpotGridOKXConfig
from multi_coin_grid_pro.spot_okx.controller import SpotGridOKXController

MARKETS = (("kraken", "EUR"), ("kraken", "USD"), ("okx", "USDC"))


def config(name, quote, **overrides):
    schema = SpotGridOKXConfig if name == "okx" else MultiCoinGridConfig
    return schema(connector_name=name, quote_asset=quote, min_order_amount_quote=D("10"), **overrides)


def controller(cfg):
    cls = SpotGridOKXController if cfg.connector_name == "okx" else MultiCoinGridController
    ctrl = object.__new__(cls)
    ctrl.config = cfg
    return ctrl


def rules(**updates):
    return SimpleNamespace(**{
        "min_order_size": D("0.001"), "min_base_amount_increment": D("0.0001"),
        "min_notional_size": D("0"), "min_order_value": D("0"),
        "min_price_increment": D("0.01"), **updates,
    })


class SpotCap2MarketTest(TestCase):
    def test_existing_defaults_keep_full_reservation(self):
        for name, quote in MARKETS:
            ctrl = controller(config(name, quote))
            self.assertIsNone(ctrl._executor_open_order_cap(1))
            self.assertFalse(ctrl._cap_aware_reservation_enabled())
            legacy = SimpleNamespace(total_amount_quote=D("120"), custom_info={})
            self.assertEqual(ctrl._reservation_for_executor_config(legacy)[1], D("120"))

    def test_invalid_profiles_do_not_silently_change_market(self):
        for name, quote, profile in (
            ("kraken", "EUR", "kraken:USD"), ("okx", "USD", "okx:USDC"),
            ("bitget", "USDT", "bitget:USDT"), ("okx_perpetual", "USDC", "okx:USDC"),
            ("kraken", "USD", True), ("kraken", "USD", "kraken:USDT"),
        ):
            with self.assertRaises(ValidationError):
                config(name, quote, spot_cap2_market=profile)
        with self.assertRaises(ValidationError):
            config("okx", "USDC", spot_cap2_market="okx:USDC", balance_currency="USD")
        cfg = config("kraken", "EUR", spot_cap2_market="kraken:EUR")
        with self.assertRaises(ValueError):
            controller(cfg.model_copy(update={"quote_asset": "USD"}))._executor_open_order_cap(1)

    def test_base_rounds_up_and_larger_quote_floor_wins(self):
        rule = rules(min_order_size=D("0.21001"), min_base_amount_increment=D("0.01"))
        self.assertEqual(spot_minimum_quote(rule, D("105")), D("23.10"))
        rule.min_order_value = D("30")
        self.assertEqual(spot_minimum_quote(rule, D("105")), D("30"))
        rule.min_notional_size = D("31")
        self.assertEqual(spot_minimum_quote(rule, D("105")), D("31"))

    def test_unverifiable_rules_fail(self):
        for key in ("min_order_size", "min_notional_size", "min_order_value", "min_base_amount_increment"):
            for value in (D("-1"), D("NaN"), D("Infinity")):
                with self.assertRaises(ValueError):
                    spot_minimum_quote(rules(**{key: value}), D("105"))
        with self.assertRaises(ValueError):
            spot_minimum_quote(rules(min_order_size=D("0")), D("105"))
        with self.assertRaises(AttributeError):
            spot_minimum_quote(SimpleNamespace(), D("105"))

    def test_kraken_formatter_preserves_costmin_for_cap2(self):
        import asyncio

        from hummingbot.connector.exchange.kraken.kraken_exchange import KrakenExchange

        exchange = SimpleNamespace(
            trading_pair_associated_to_exchange_symbol=AsyncMock(return_value="DOT-EUR"),
            logger=Mock(return_value=Mock()),
        )
        info = {
            "XXDOTZEUR": {
                "altname": "DOTEUR",
                "ordermin": "0.1",
                "costmin": "31.5",
                "pair_decimals": 5,
                "lot_decimals": 8,
            }
        }
        loop = asyncio.new_event_loop()
        try:
            exchange_info = loop.run_until_complete(
                KrakenExchange._format_trading_rules(exchange, info)
            )
        finally:
            loop.close()
            asyncio.set_event_loop(asyncio.new_event_loop())
        self.assertEqual(len(exchange_info), 1)
        self.assertEqual(exchange_info[0].min_order_size, D("0.1"))
        self.assertEqual(exchange_info[0].min_notional_size, D("31.5"))
        ctrl = controller(
            config(
                "kraken",
                "EUR",
                spot_cap2_market="kraken:EUR",
            )
        )
        with self.assertRaises(ValueError):
            ctrl._grid_rule_minimum(
                rules(min_notional_size=D("0")),
                D("100"),
                D("104"),
            )

    def test_two_levels_reserved_and_legacy_restore_is_conservative(self):
        for name, quote in MARKETS:
            cfg = config(name, quote, spot_cap2_market=f"{name}:{quote}", balance_currency=quote)
            ctrl = controller(cfg)
            self.assertTrue(ctrl._cap_aware_reservation_enabled())
            self.assertEqual(ctrl._effective_buy_cap_for_reservation(1), 2)
            rule = rules(
                min_notional_size=D("10") if name == "kraken" else D("0")
            )
            pair = f"DOT-{quote}"
            ctrl.connector = SimpleNamespace(trading_rules={pair: rule})
            ctrl.trend_calculator = SimpleNamespace(get_trend=lambda _: SimpleNamespace(current_price=D("100")))
            ctrl.market_data_provider = SimpleNamespace(time=lambda: 1)
            self.assertEqual(ctrl._minimum_cap_aware_reservation(pair), (D("31.50"), D("21")))
            plan = calculate_grid_plan(
                total_amount_quote=D("120"), min_order_amount_quote=D("10"),
                min_notional_size=ctrl._grid_rule_minimum(rule, D("100"), D("104")),
                min_base_amount_increment=rule.min_base_amount_increment,
                min_price_increment=rule.min_price_increment, start_price=D("96"), end_price=D("104"),
                min_spread_between_orders=D("0.005"), price=D("100"),
                planned_levels=6, buy_cap=ctrl._executor_open_order_cap(1),
            )
            self.assertEqual((plan.level_count, plan.financial_reservation), (6, D("40")))
            data = dict(
                cap_aware_reservation_enabled=True, financial_reservation=str(plan.financial_reservation),
                minimum_grid_budget=str(plan.minimum_grid_budget), planned_grid_levels=plan.level_count,
                quote_per_level=str(plan.quote_amount_per_level), effective_buy_cap=2, executable_buy_levels=2,
                buy_level_commitments={f"L{i}": str(v) for i, v in enumerate(plan.level_quote_amounts)},
            )
            ex = SimpleNamespace(connector_name=name, trading_pair=pair, max_executed_open_orders=2,
                                 total_amount_quote=D("120"), custom_info=data)
            self.assertEqual(ctrl._reservation_for_executor_config(ex)[1], D("40"))
            for update in ({"financial_reservation": "20"}, {"buy_level_commitments": {}},
                           {"effective_buy_cap": 3}, {"quote_per_level": "NaN"}):
                ex.custom_info = {**data, **update}
                with self.assertRaises(ValueError):
                    ctrl._reservation_for_executor_config(ex)
            ex.custom_info = data
            ex.max_executed_open_orders = None
            with self.assertRaises(ValueError):
                ctrl._reservation_for_executor_config(ex)
            ex.custom_info = {}
            self.assertEqual(ctrl._reservation_for_executor_config(ex)[1], D("120"))

    def test_base_minimum_cannot_bypass_startup_safety(self):
        for name, quote in MARKETS:
            ctrl = controller(config(name, quote, spot_cap2_market=f"{name}:{quote}"))
            ctrl.active_coins = {}
            ctrl.budget_allocator = SimpleNamespace(total_reserved=D("0"))
            ctrl._log_startup_inventory_classification = Mock()
            amounts = {quote: D("100"), "DOT": D("0.03")}
            ctrl.connector = SimpleNamespace(
                trading_rules={f"DOT-{quote}": rules()}, get_all_balances=lambda: amounts,
                get_balance=amounts.get, get_available_balance=amounts.get,
            )
            self.assertTrue(ctrl.config.startup_reconcile_enabled)
            self.assertTrue(any("DOT" in message for message in ctrl._find_untracked_exposure()))
            amounts["DOT"] = D("0")
            self.assertEqual(ctrl._find_untracked_exposure(), [])

    def test_actual_grid_action_with_base_only_rule(self):
        from hummingbot.connector.trading_rule import TradingRule
        from multi_coin_grid_pro.tests.unit.test_capital_adaptive_risk import ready

        for name, quote in MARKETS:
            with self.subTest(market=quote):
                cfg = config(name, quote, spot_cap2_market=f"{name}:{quote}", id="cap2_test")
                ctrl = ready(lambda: cfg, quote, D("425"))
                pair = f"DOT-{quote}"
                ctrl.monitored_coins = [pair]
                ctrl._dynamic_num_grids = 7
                ctrl._calculate_volatility_based_grid_count = Mock(return_value=7)
                ctrl._entry_pool_allows = Mock(return_value=True)
                ctrl._check_position_limits = Mock(return_value=True)
                ctrl._approve_grid_book = Mock(return_value=True)
                ctrl._calculate_atr = Mock(return_value=D("1"))
                ctrl._get_regime_timeouts = Mock(return_value=(1800, 3600))
                ctrl.market_data_provider.get_candles_df = Mock(return_value=SimpleNamespace(empty=True))
                ctrl.trend_calculator.get_trend = Mock(return_value=SimpleNamespace(
                    current_price=D("100"), volatility=0.02, candles=[], consensus_trend_pct=0.0,
                    trend_pct=0.0, trend_score=0.0,
                ))
                ctrl.connector.trading_rules = {pair: TradingRule(
                    trading_pair=pair, min_order_size=D("0.001"), min_price_increment=D("0.01"),
                    min_base_amount_increment=D("0.0001"),
                    min_notional_size=D("10") if name == "kraken" else D("0"),
                )}
                action = ctrl._create_grid_action(pair, D("127.5"))
                self.assertIsNotNone(action)
                ex = action.executor_config
                self.assertEqual(ex.max_executed_open_orders, 2)
                self.assertEqual(ctrl._reservation_for_grid_action(action)[1], 2 * D(ex.custom_info["quote_per_level"]))
                ctrl.connector.trading_rules.clear()
                self.assertIsNone(ctrl._create_grid_action(pair, D("127.5")))
                self.assertEqual(ctrl.connector.order_actions, [])
