import logging
import time
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

from hummingbot.connector.utils import combine_to_hb_trading_pair, split_hb_trading_pair
from hummingbot.core.data_type.common import PositionAction, PriceType, TradeType
from hummingbot.core.data_type.trade_fee import DeductedFromReturnsTradeFee, TokenAmount
from hummingbot.core.rate_oracle.rate_oracle import RateOracle
from hummingbot.logger import HummingbotLogger
from hummingbot.model.trade_fill import TradeFill

s_decimal_0 = Decimal("0")
s_decimal_nan = Decimal("NaN")
SPOT_PRICE_MAX_AGE_SECONDS = 30.0
PRICE_UNAVAILABLE = "PRICE_UNAVAILABLE"


@dataclass
class PerformanceMetrics:
    _logger = None

    num_buys: int = 0
    num_sells: int = 0
    num_trades: int = 0

    b_vol_base: Decimal = s_decimal_0
    s_vol_base: Decimal = s_decimal_0
    tot_vol_base: Decimal = s_decimal_0

    b_vol_quote: Decimal = s_decimal_0
    s_vol_quote: Decimal = s_decimal_0
    tot_vol_quote: Decimal = s_decimal_0
    net_base_mutation: Decimal = s_decimal_0
    net_quote_mutation: Decimal = s_decimal_0
    base_fee_amount: Decimal = s_decimal_0
    buy_base_fee_amount: Decimal = s_decimal_0
    sell_base_fee_amount: Decimal = s_decimal_0
    quote_fee_amount: Decimal = s_decimal_0
    buy_quote_fee_amount: Decimal = s_decimal_0
    sell_quote_fee_amount: Decimal = s_decimal_0
    net_base_received: Decimal = s_decimal_0
    external_fee_in_quote: Decimal = s_decimal_0

    avg_b_price: Decimal = s_decimal_0
    avg_s_price: Decimal = s_decimal_0
    avg_tot_price: Decimal = s_decimal_0

    start_base_bal: Decimal = s_decimal_0
    start_quote_bal: Decimal = s_decimal_0
    cur_base_bal: Decimal = s_decimal_0
    cur_quote_bal: Decimal = s_decimal_0
    start_price: Decimal = s_decimal_0
    cur_price: Optional[Decimal] = None
    start_base_ratio_pct: Decimal = s_decimal_0
    cur_base_ratio_pct: Decimal = s_decimal_0

    hold_value: Optional[Decimal] = None
    cur_value: Optional[Decimal] = None
    trade_pnl: Optional[Decimal] = None

    fee_in_quote: Decimal = s_decimal_0
    total_pnl: Optional[Decimal] = None
    return_pct: Optional[Decimal] = None
    valuation_available: bool = True
    valuation_status: str = "AVAILABLE"
    fee_valuation_available: bool = True
    fee_data_available: bool = True
    fee_data_status: str = "AVAILABLE"
    balance_reconstruction_available: bool = True

    def __init__(self):
        # fees is a dictionary of token and total fee amount paid in that token.
        self.fees: Dict[str, Decimal] = defaultdict(lambda: s_decimal_0)
        self.valuation_available = True
        self.valuation_status = "AVAILABLE"
        self.fee_valuation_available = True
        self.fee_data_available = True
        self.fee_data_status = "AVAILABLE"
        self.balance_reconstruction_available = True

    @classmethod
    def logger(cls) -> HummingbotLogger:
        if cls._logger is None:
            cls._logger = logging.getLogger(__name__)
        return cls._logger

    @classmethod
    async def create(cls,
                     trading_pair: str,
                     trades: List[Any],
                     current_balances: Dict[str, Decimal],
                     connector: Optional[Any] = None,
                     require_connector_spot: bool = False) -> 'PerformanceMetrics':
        performance = PerformanceMetrics()
        await performance._initialize_metrics(
            trading_pair,
            trades,
            current_balances,
            connector,
            require_connector_spot,
        )
        return performance

    @staticmethod
    def position_order(open: list, close: list) -> Tuple[Any, Any]:
        """
        Pair open position order with close position orders
        :param open: a list of orders that may have an open position order
        :param close: a list of orders that may have an close position order
        :return: A tuple containing a pair of an open order with a close position order
        """
        result = None

        try:
            first_with_open_position = next((order for order in open if order.position == "OPEN"))
            first_with_close_position = next((order for order in close if order.position == "CLOSE"))
            open.remove(first_with_open_position)
            close.remove(first_with_close_position)
            result = (first_with_open_position, first_with_close_position)
        except StopIteration:
            pass

        return result

    @staticmethod
    def aggregate_orders(orders: list) -> list:
        grouped_orders = {}
        for order in orders:
            group = grouped_orders.get(order.order_id, [])
            group.append(order)
            grouped_orders[order.order_id] = group

        aggregated_orders = []
        for group in grouped_orders.values():
            aggregated_prices = 0
            aggregated_amounts = 0
            for order in group:
                aggregated_prices += order.price
                aggregated_amounts += order.amount
            aggregated = group[0]
            aggregated.price = aggregated_prices / len(group)
            aggregated.amount = aggregated_amounts
            aggregated_orders.append(aggregated)

        return aggregated_orders

    @staticmethod
    def aggregate_position_order(buys: list, sells: list) -> Tuple[list, list]:
        """
        Aggregate the amount field for orders with multiple fills
        :param buys: a list of buy orders
        :param sells: a list of sell orders
        :return: 2 lists containing aggregated amounts for buy and sell orders.
        """
        aggregated_buys = PerformanceMetrics.aggregate_orders(buys)
        aggregated_sells = PerformanceMetrics.aggregate_orders(sells)

        return aggregated_buys, aggregated_sells

    @staticmethod
    def derivative_pnl(long: list, short: list) -> List[Decimal]:
        # It is assumed that the amount and leverage for both open and close orders are the same.
        """
        Calculates PnL for a close position
        :param long: a list containing pairs of open and closed long position orders
        :param short: a list containing pairs of open and closed short position orders
        :return: A list containing PnL for each closed positions
        """
        pnls = []
        for lg in long:
            pnls.append((lg[1].price - lg[0].price) * lg[1].amount)
        for st in short:
            pnls.append((st[0].price - st[1].price) * st[1].amount)
        return pnls

    @staticmethod
    def smart_round(value: Decimal, precision: Optional[int] = None) -> Decimal:
        if value is None or value.is_nan():
            return value
        if precision is not None:
            precision = 1 / (10 ** precision)
            return Decimal(str(value)).quantize(Decimal(str(precision)))
        step = Decimal("1")
        if Decimal("10000") > abs(value) > Decimal("100"):
            step = Decimal("0.1")
        elif Decimal("100") > abs(value) > Decimal("1"):
            step = Decimal("0.01")
        elif Decimal("1") > abs(value) > Decimal("0.01"):
            step = Decimal("0.0001")
        elif Decimal("0.01") > abs(value) > Decimal("0.0001"):
            step = Decimal("0.00001")
        elif Decimal("0.0001") > abs(value) > s_decimal_0:
            step = Decimal("0.00000001")
        return (value // step) * step

    @staticmethod
    def divide(value, divisor):
        value = Decimal(str(value))
        divisor = Decimal(str(divisor))
        if divisor == s_decimal_0:
            return s_decimal_0
        return value / divisor

    def _is_trade_fill(self, trade):
        return isinstance(trade, TradeFill)

    def _are_derivatives(self, trades: List[Any]) -> bool:
        return (
            trades
            and self._is_trade_fill(trades[0])
            and PositionAction.NIL.value not in [t.position for t in trades]
        )

    def _preprocess_trades_and_group_by_type(self, trades: List[Any]) -> Tuple[List[Any], List[Any]]:
        buys = []
        sells = []
        for trade in trades:
            if trade.trade_type.upper() == TradeType.BUY.name.upper():
                buys.append(trade)
                self.b_vol_base += Decimal(str(trade.amount))
                self.b_vol_quote += Decimal(str(trade.amount)) * Decimal(str(trade.price)) * Decimal("-1")
                self.net_base_mutation += Decimal(str(trade.amount))
                self.net_quote_mutation -= Decimal(str(trade.amount)) * Decimal(str(trade.price))
            elif trade.trade_type.upper() == TradeType.SELL.name.upper():
                sells.append(trade)
                self.s_vol_base += Decimal(str(trade.amount)) * Decimal("-1")
                self.s_vol_quote += Decimal(str(trade.amount)) * Decimal(str(trade.price))
                self.net_base_mutation -= Decimal(str(trade.amount))
                self.net_quote_mutation += Decimal(str(trade.amount)) * Decimal(str(trade.price))

        self.tot_vol_base = self.b_vol_base + self.s_vol_base
        self.tot_vol_quote = self.b_vol_quote + self.s_vol_quote

        self.avg_b_price = self.divide(self.b_vol_quote, self.b_vol_base)
        self.avg_s_price = self.divide(self.s_vol_quote, self.s_vol_base)
        self.avg_tot_price = self.divide(abs(self.b_vol_quote) + abs(self.s_vol_quote),
                                         abs(self.b_vol_base) + abs(self.s_vol_base))
        self.avg_b_price = abs(self.avg_b_price)
        self.avg_s_price = abs(self.avg_s_price)

        return buys, sells

    def _process_deducted_fees_impact_in_quote_vol(self, trade):
        fee_percent = None
        fee_type = ""
        impact = s_decimal_0
        if self._is_trade_fill(trade):
            if trade.trade_fee.get("percent") is not None:
                fee_percent = Decimal(trade.trade_fee.get("percent"))
                fee_type = trade.trade_fee.get("fee_type")
        else:  # assume this is Trade object
            if trade.trade_fee.percent is not None:
                fee_percent = Decimal(trade.trade_fee.percent)
                fee_type = trade.trade_fee.type_descriptor_for_json()
        if (fee_percent is not None) and (fee_type == DeductedFromReturnsTradeFee.type_descriptor_for_json()):
            impact = Decimal(str(trade.amount)) * Decimal(str(trade.price)) * fee_percent * Decimal("-1")
        return impact

    async def _calculate_fees(
        self,
        quote: str,
        trades: List[Any],
        base: Optional[str] = None,
        connector_spot_price: Optional[Decimal] = None,
        require_connector_base_rate: bool = False,
    ):
        for trade in trades:
            fee_type = ""
            fee_percent = None
            percent_token = None
            flat_fees = []
            if self._is_trade_fill(trade):
                if not isinstance(trade.trade_fee, dict):
                    self.fee_data_available = False
                    continue
                required_keys = {"percent", "percent_token", "flat_fees", "fee_type"}
                if not required_keys.issubset(trade.trade_fee):
                    self.fee_data_available = False
                    continue
                try:
                    fee_type = trade.trade_fee["fee_type"]
                    fee_percent = Decimal(str(trade.trade_fee["percent"]))
                    percent_token = trade.trade_fee["percent_token"]
                    flat_fees = [
                        TokenAmount(
                            token=flat_fee["token"],
                            amount=Decimal(str(flat_fee["amount"])),
                        )
                        for flat_fee in trade.trade_fee["flat_fees"]
                    ]
                except (ArithmeticError, KeyError, TypeError, ValueError):
                    self.fee_data_available = False
                    continue
            else:  # assume this is Trade object
                try:
                    fee_percent = Decimal(str(trade.trade_fee.percent))
                    percent_token = trade.trade_fee.percent_token
                    fee_type = trade.trade_fee.type_descriptor_for_json()
                    flat_fees = trade.trade_fee.flat_fees
                except (ArithmeticError, AttributeError, TypeError, ValueError):
                    self.fee_data_available = False
                    continue

            if fee_percent is not None and (
                not fee_percent.is_finite() or fee_percent < 0
            ):
                self.fee_data_available = False
                continue

            trade_amount = Decimal(str(trade.amount))
            trade_price = Decimal(str(trade.price))
            quote_notional = trade_amount * trade_price
            percentage_fee_quote = quote_notional * fee_percent
            fee_items = [(flat_fee, None) for flat_fee in flat_fees]
            if fee_percent > 0:
                if percent_token:
                    fee_token = percent_token
                elif (
                    trade.trade_type.upper() == TradeType.BUY.name
                    and fee_type == DeductedFromReturnsTradeFee.type_descriptor_for_json()
                ):
                    fee_token = base
                else:
                    fee_token = quote

                fee_amount = await self._fee_amount_from_quote_value(
                    fee_token,
                    percentage_fee_quote,
                    base,
                    quote,
                    trade_price,
                )
                if fee_amount is None:
                    continue
                fee_items.append((
                    TokenAmount(token=fee_token, amount=fee_amount),
                    percentage_fee_quote,
                ))

            for flat_fee, quote_value_override in fee_items:
                if (
                    not flat_fee.amount.is_finite()
                    or flat_fee.amount < 0
                    or not flat_fee.token
                ):
                    self.fee_data_available = False
                    continue
                self.fees[flat_fee.token] += flat_fee.amount
                await self._apply_fee_to_mutations(
                    flat_fee,
                    base,
                    quote,
                    trade.trade_type,
                    trade_price,
                    connector_spot_price,
                    require_connector_base_rate,
                    quote_value_override,
                )

        if not self.fee_data_available:
            self.fee_data_status = "FEE_DATA_UNAVAILABLE"
        self.fee_valuation_available = (
            self.fee_valuation_available and self.fee_data_available
        )

    async def _fee_amount_from_quote_value(
        self,
        fee_token: str,
        quote_value: Decimal,
        base: Optional[str],
        quote: str,
        trade_price: Decimal,
    ) -> Optional[Decimal]:
        if quote_value == 0:
            return Decimal("0")
        if fee_token == quote:
            return quote_value
        if fee_token == base:
            return quote_value / trade_price if trade_price > 0 else None

        rate_pair = combine_to_hb_trading_pair(fee_token, quote)
        rate = await RateOracle.get_instance().stored_or_live_rate(rate_pair)
        if rate is None or rate <= 0:
            self.fee_valuation_available = False
            self.logger().warning(
                f"Could not value fee token {fee_token} in {quote}; PNL value is unavailable."
            )
            return None
        return quote_value / rate

    async def _apply_fee_to_mutations(
        self,
        fee: TokenAmount,
        base: Optional[str],
        quote: str,
        trade_type: str,
        trade_price: Decimal,
        connector_spot_price: Optional[Decimal],
        require_connector_base_rate: bool,
        quote_value_override: Optional[Decimal] = None,
    ) -> None:
        if fee.amount == 0:
            return
        if fee.token == base:
            self.net_base_mutation -= fee.amount
            self.base_fee_amount += fee.amount
            if trade_type.upper() == TradeType.BUY.name:
                self.buy_base_fee_amount += fee.amount
            elif trade_type.upper() == TradeType.SELL.name:
                self.sell_base_fee_amount += fee.amount
            price = connector_spot_price if require_connector_base_rate else trade_price
            if price is None or price <= 0:
                self.fee_valuation_available = False
                return
            self.fee_in_quote += fee.amount * price
        elif fee.token == quote:
            self.net_quote_mutation -= fee.amount
            self.quote_fee_amount += fee.amount
            if trade_type.upper() == TradeType.BUY.name:
                self.buy_quote_fee_amount += fee.amount
            elif trade_type.upper() == TradeType.SELL.name:
                self.sell_quote_fee_amount += fee.amount
            self.fee_in_quote += fee.amount
        else:
            if quote_value_override is not None:
                fee_quote = quote_value_override
            else:
                rate_pair = combine_to_hb_trading_pair(fee.token, quote)
                rate = await RateOracle.get_instance().stored_or_live_rate(rate_pair)
                if rate is None or rate <= 0:
                    self.fee_valuation_available = False
                    self.logger().warning(
                        f"Could not value fee token {fee.token} in {quote}; "
                        "PNL value is unavailable."
                    )
                    return
                fee_quote = fee.amount * rate
            self.external_fee_in_quote += fee_quote
            self.fee_in_quote += fee_quote

    def _calculate_trade_pnl(self, buys: list, sells: list):
        self.trade_pnl = self.cur_value - self.hold_value

        # Handle trade_pnl differently for derivatives
        if self._are_derivatives(buys) or self._are_derivatives(sells):
            buys_copy, sells_copy = self.aggregate_position_order(buys.copy(), sells.copy())
            long = []
            short = []

            while True:
                lng = self.position_order(buys_copy, sells_copy)
                if lng is not None:
                    long.append(lng)

                sht = self.position_order(sells_copy, buys_copy)
                if sht is not None:
                    short.append(sht)
                if lng is None and sht is None:
                    break

            self.trade_pnl = Decimal(str(sum(self.derivative_pnl(long, short))))

    @staticmethod
    def _finite_positive_decimal(value: Any) -> Optional[Decimal]:
        try:
            decimal_value = Decimal(str(value))
        except (ArithmeticError, TypeError, ValueError):
            return None
        return decimal_value if decimal_value.is_finite() and decimal_value > 0 else None

    @classmethod
    def _connector_price_is_fresh(
        cls,
        connector: Any,
        trading_pair: str,
        max_age_seconds: float = SPOT_PRICE_MAX_AGE_SECONDS,
    ) -> bool:
        try:
            tracker = getattr(connector, "order_book_tracker", None)
            if tracker is not None and hasattr(tracker, "is_order_book_valid"):
                if not tracker.is_order_book_valid(trading_pair):
                    return False

            try:
                order_book = connector.get_order_book(trading_pair)
            except Exception:
                return False
            if order_book is None:
                return False
            connector_name = str(getattr(connector, "name", "")).lower()
            update_id = max(
                int(getattr(order_book, "snapshot_uid", 0) or 0),
                int(getattr(order_book, "last_diff_uid", 0) or 0),
            )
            if "bitget" in connector_name:
                last_order_book_update = update_id / 1000.0
            elif "okx" in connector_name:
                last_order_book_update = float(update_id)
            elif connector_name == "kraken":
                source = getattr(tracker, "data_source", None)
                if (
                    getattr(source, "book_update_id_is_epoch_seconds", False) is not True
                    or not hasattr(tracker, "is_order_book_valid")
                    or tracker.order_books.get(trading_pair) is not order_book
                ):
                    return False
                last_order_book_update = float(update_id)
            else:
                return False

            age = time.time() - last_order_book_update
        except (AttributeError, ArithmeticError, TypeError, ValueError):
            return False

        return -5 <= age <= max_age_seconds

    @classmethod
    def get_connector_spot_price(
        cls,
        connector: Any,
        trading_pair: str,
    ) -> Tuple[Optional[Decimal], str]:
        if not cls._connector_price_is_fresh(connector, trading_pair):
            return None, PRICE_UNAVAILABLE
        try:
            price = cls._finite_positive_decimal(
                connector.get_price_by_type(trading_pair, PriceType.MidPrice)
            )
        except Exception:
            return None, PRICE_UNAVAILABLE
        return (price, "AVAILABLE") if price is not None else (None, PRICE_UNAVAILABLE)

    async def _initialize_metrics(self,
                                  trading_pair: str,
                                  trades: List[Any],
                                  current_balances: Dict[str, Decimal],
                                  connector: Optional[Any] = None,
                                  require_connector_spot: bool = False):
        """
        Calculates PnL, fees, Return % and etc...
        :param trading_pair: the trading market to get performance metrics
        :param trades: the list of TradeFill or Trade object
        :param current_balances: current user account balance
        """

        base, quote = split_hb_trading_pair(trading_pair)
        buys, sells = self._preprocess_trades_and_group_by_type(trades)

        self.num_buys = len(buys)
        self.num_sells = len(sells)
        self.num_trades = self.num_buys + self.num_sells

        self.cur_base_bal = current_balances.get(base, s_decimal_0)
        self.cur_quote_bal = current_balances.get(quote, s_decimal_0)
        self.start_price = Decimal(str(trades[0].price))
        derivatives = self._are_derivatives(trades)
        require_connector_base_rate = not derivatives and (
            connector is not None or require_connector_spot
        )
        if require_connector_base_rate:
            self.cur_price, self.valuation_status = self.get_connector_spot_price(
                connector, trading_pair
            )
            self.valuation_available = self.cur_price is not None
        else:
            self.cur_price = await RateOracle.get_instance().stored_or_live_rate(trading_pair)
            if self.cur_price is None:
                self.cur_price = Decimal(str(trades[-1].price))
            self.valuation_available = self.cur_price is not None
            self.valuation_status = "AVAILABLE" if self.valuation_available else PRICE_UNAVAILABLE

        await self._calculate_fees(
            quote,
            trades,
            base=base,
            connector_spot_price=self.cur_price if require_connector_base_rate else None,
            require_connector_base_rate=require_connector_base_rate,
        )

        if derivatives:
            self.start_base_bal = self.cur_base_bal - self.tot_vol_base
            self.start_quote_bal = self.cur_quote_bal - self.tot_vol_quote
        else:
            self.net_base_received = self.b_vol_base - self.buy_base_fee_amount
            self.start_base_bal = self.cur_base_bal - self.net_base_mutation
            self.start_quote_bal = self.cur_quote_bal - self.net_quote_mutation
            self.balance_reconstruction_available = self.fee_data_available

        if (
            not self.valuation_available
            or not self.fee_valuation_available
            or not self.fee_data_available
        ):
            self.valuation_available = False
            self.valuation_status = (
                PRICE_UNAVAILABLE
                if self.fee_data_available
                else self.fee_data_status
            )
            self.cur_price = None
            self.hold_value = None
            self.cur_value = None
            self.trade_pnl = None
            self.total_pnl = None
            self.return_pct = None
            return

        self.start_base_ratio_pct = self.divide(self.start_base_bal * self.start_price,
                                                (self.start_base_bal * self.start_price) + self.start_quote_bal)
        self.cur_base_ratio_pct = self.divide(self.cur_base_bal * self.cur_price,
                                              (self.cur_base_bal * self.cur_price) + self.cur_quote_bal)

        self.hold_value = (self.start_base_bal * self.cur_price) + self.start_quote_bal
        self.cur_value = (self.cur_base_bal * self.cur_price) + self.cur_quote_bal
        self._calculate_trade_pnl(buys, sells)

        self.total_pnl = (
            self.trade_pnl - self.fee_in_quote
            if derivatives
            else self.trade_pnl - self.external_fee_in_quote
        )
        self.return_pct = self.divide(self.total_pnl, self.hold_value)
