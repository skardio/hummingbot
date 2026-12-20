import asyncio
import threading
import time
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, List, Optional, Set, Tuple

import pandas as pd

from hummingbot.client.performance import PerformanceMetrics
from hummingbot.client.settings import MAXIMUM_TRADE_FILLS_DISPLAY_OUTPUT, AllConnectorSettings
from hummingbot.client.ui.interface_utils import format_df_for_printout
from hummingbot.core.utils.async_utils import safe_ensure_future
from hummingbot.model.trade_fill import TradeFill

s_float_0 = float(0)
s_decimal_0 = Decimal("0")


if TYPE_CHECKING:
    from hummingbot.client.hummingbot_application import HummingbotApplication  # noqa: F401


def get_timestamp(days_ago: float = 0.) -> float:
    return time.time() - (60. * 60. * 24. * days_ago)


class HistoryCommand:
    def history(self,  # type: HummingbotApplication
                days: float = 0,
                verbose: bool = False,
                precision: Optional[int] = None
                ):
        if threading.current_thread() != threading.main_thread():
            self.ev_loop.call_soon_threadsafe(self.history, days, verbose, precision)
            return

        if self.strategy_file_name is None:
            self.notify("\n  Please first import a strategy config file of which to show historical performance.")
            return
        start_time = get_timestamp(days) if days > 0 else self.init_time
        with self.trading_core.trade_fill_db.get_new_session() as session:
            trades: List[TradeFill] = self._get_trades_from_session(
                int(start_time * 1e3),
                session=session,
                config_file_path=self.strategy_file_name)
            if not trades:
                self.notify("\n  No past trades to report.")
                return
            if verbose:
                self.list_trades(start_time)
            safe_ensure_future(self.history_report(start_time, trades, precision))

    def get_history_trades_json(self,  # type: HummingbotApplication
                                days: float = 0):
        if self.strategy_file_name is None:
            return
        start_time = get_timestamp(days) if days > 0 else self.init_time
        with self.trading_core.trade_fill_db.get_new_session() as session:
            trades: List[TradeFill] = self._get_trades_from_session(
                int(start_time * 1e3),
                session=session,
                config_file_path=self.strategy_file_name)
            return list([TradeFill.to_bounty_api_json(t) for t in trades])

    async def history_report(self,  # type: HummingbotApplication
                             start_time: float,
                             trades: List[TradeFill],
                             precision: Optional[int] = None,
                             display_report: bool = True) -> Optional[Decimal]:
        market_info: Set[Tuple[str, str]] = set((t.market, t.symbol) for t in trades)
        if display_report:
            self.report_header(start_time)
        return_pcts = []
        valuation_statuses = []
        for market, symbol in market_info:
            cur_trades = [t for t in trades if t.market == market and t.symbol == symbol]
            network_timeout = float(self.client_config_map.commands_timeout.other_commands_timeout)
            try:
                cur_balances = await asyncio.wait_for(self.trading_core.get_current_balances(market), network_timeout)
            except asyncio.TimeoutError:
                self.notify(
                    "\nA network error prevented the balances retrieval to complete. See logs for more details."
                )
                raise
            connector = self.trading_core.connector_manager.connectors.get(market)
            perf = await PerformanceMetrics.create(
                symbol,
                cur_trades,
                cur_balances,
                connector=connector,
                require_connector_spot=True,
            )
            if display_report:
                self.report_performance_by_market(market, symbol, perf, precision)
            return_pcts.append(perf.return_pct)
            valuation_statuses.append(perf.valuation_status)
        if any(value is None for value in return_pcts):
            avg_return = None
        else:
            avg_return = sum(return_pcts) / len(return_pcts) if return_pcts else s_decimal_0
        if display_report and len(return_pcts) > 1:
            if avg_return is None:
                status = next(
                    (value for value in valuation_statuses if value != "AVAILABLE"),
                    "PRICE_UNAVAILABLE",
                )
                self.notify(f"\nAveraged Return = N/A ({status})")
            else:
                self.notify(f"\nAveraged Return = {avg_return:.2%}")
        return avg_return

    def report_header(self,  # type: HummingbotApplication
                      start_time: float):
        lines = []
        current_time = get_timestamp()
        lines.extend(
            [f"\nStart Time: {datetime.fromtimestamp(start_time).strftime('%Y-%m-%d %H:%M:%S')}"] +
            [f"Current Time: {datetime.fromtimestamp(current_time).strftime('%Y-%m-%d %H:%M:%S')}"] +
            [f"Duration: {pd.Timedelta(seconds=int(current_time - start_time))}"]
        )
        self.notify("\n".join(lines))

    def report_performance_by_market(self,  # type: HummingbotApplication
                                     market: str,
                                     trading_pair: str,
                                     perf: PerformanceMetrics,
                                     precision: int):
        def display_decimal(value: Decimal):
            rounded = PerformanceMetrics.smart_round(value, precision)
            return "0" if rounded == 0 else rounded

        lines = []
        base, quote = trading_pair.split("-")
        lines.extend(
            [f"\n{market} / {trading_pair}"]
        )

        trades_columns = ["", "buy", "sell", "total"]
        trades_data = [
            [f"{'Number of trades':<27}", perf.num_buys, perf.num_sells, perf.num_trades],
            [f"{f'Total trade volume ({base})':<27}",
             PerformanceMetrics.smart_round(perf.b_vol_base, precision),
             PerformanceMetrics.smart_round(perf.s_vol_base, precision),
             PerformanceMetrics.smart_round(perf.tot_vol_base, precision)],
            [f"{f'Total trade volume ({quote})':<27}",
             PerformanceMetrics.smart_round(perf.b_vol_quote, precision),
             PerformanceMetrics.smart_round(perf.s_vol_quote, precision),
             PerformanceMetrics.smart_round(perf.tot_vol_quote, precision)],
            [f"{'Avg price':<27}",
             PerformanceMetrics.smart_round(perf.avg_b_price, precision),
             PerformanceMetrics.smart_round(perf.avg_s_price, precision),
             PerformanceMetrics.smart_round(perf.avg_tot_price, precision)],
        ]
        trades_df: pd.DataFrame = pd.DataFrame(data=trades_data, columns=trades_columns)
        lines.extend(["", "  Trades:"] + ["    " + line for line in trades_df.to_string(index=False).split("\n")])

        assets_columns = ["", "start", "current", "change"]
        is_derivative = market in AllConnectorSettings.get_derivative_names()
        spot_balances_available = perf.balance_reconstruction_available or is_derivative
        spot_balance_status = (
            perf.valuation_status
            if perf.valuation_status != "AVAILABLE"
            else perf.fee_data_status
        )
        base_start = display_decimal(perf.start_base_bal)
        base_change = display_decimal(
            perf.net_base_mutation if not is_derivative else perf.tot_vol_base
        )
        quote_start = display_decimal(perf.start_quote_bal)
        quote_change = display_decimal(
            perf.net_quote_mutation if not is_derivative else perf.tot_vol_quote
        )
        if not spot_balances_available:
            base_start = f"N/A ({spot_balance_status})"
            base_change = f"N/A ({spot_balance_status})"
            quote_start = f"N/A ({spot_balance_status})"
            quote_change = f"N/A ({spot_balance_status})"
        assets_data = [
            [f"{base:<17}", "-", "-", "-"] if is_derivative else
            [f"{base:<17}",
             base_start,
             display_decimal(perf.cur_base_bal),
             base_change],
            [f"{quote:<17}",
             quote_start,
             display_decimal(perf.cur_quote_bal),
             quote_change],
            [f"{trading_pair + ' price':<17}",
             PerformanceMetrics.smart_round(perf.start_price),
             PerformanceMetrics.smart_round(perf.cur_price)
             if perf.valuation_available else perf.valuation_status,
             PerformanceMetrics.smart_round(perf.cur_price - perf.start_price)
             if perf.valuation_available else perf.valuation_status],
            [f"{'Base asset %':<17}", "-", "-", "-"] if market in AllConnectorSettings.get_derivative_names() else  # No base asset for derivatives because they are margined
            [f"{'Base asset %':<17}",
             f"{perf.start_base_ratio_pct:.2%}" if perf.valuation_available else perf.valuation_status,
             f"{perf.cur_base_ratio_pct:.2%}" if perf.valuation_available else perf.valuation_status,
             f"{perf.cur_base_ratio_pct - perf.start_base_ratio_pct:.2%}"
             if perf.valuation_available else perf.valuation_status],
        ]
        assets_df: pd.DataFrame = pd.DataFrame(data=assets_data, columns=assets_columns)
        lines.extend(["", "  Assets:"] + ["    " + line for line in assets_df.to_string(index=False).split("\n")])

        perf_data = [
            ["Hold portfolio value    ",
             f"{PerformanceMetrics.smart_round(perf.hold_value, precision)} {quote}"
             if perf.valuation_available else f"N/A ({perf.valuation_status})"],
            ["Current portfolio value ",
             f"{PerformanceMetrics.smart_round(perf.cur_value, precision)} {quote}"
             if perf.valuation_available else f"N/A ({perf.valuation_status})"],
            ["Trade P&L               ",
             f"{PerformanceMetrics.smart_round(perf.trade_pnl, precision)} {quote}"
             if perf.valuation_available else f"N/A ({perf.valuation_status})"]
        ]
        perf_data.extend(
            ["Fees paid               ", f"{PerformanceMetrics.smart_round(fee_amount, precision)} {fee_token}"]
            for fee_token, fee_amount in perf.fees.items()
        )
        perf_data.extend(
            [["Total P&L               ",
              f"{PerformanceMetrics.smart_round(perf.total_pnl, precision)} {quote}"
              if perf.valuation_available else f"N/A ({perf.valuation_status})"],
             ["Return %                ",
              f"{perf.return_pct:.2%}" if perf.valuation_available else perf.valuation_status]]
        )
        perf_df: pd.DataFrame = pd.DataFrame(data=perf_data)
        lines.extend(["", "  Performance:"] +
                     ["    " + line for line in perf_df.to_string(index=False, header=False).split("\n")])

        self.notify("\n".join(lines))

    def list_trades(self,  # type: HummingbotApplication
                    start_time: float):
        if threading.current_thread() != threading.main_thread():
            self.ev_loop.call_soon_threadsafe(self.list_trades, start_time)
            return

        lines = []

        with self.trading_core.trade_fill_db.get_new_session() as session:
            queried_trades: List[TradeFill] = self._get_trades_from_session(
                int(start_time * 1e3),
                session=session,
                number_of_rows=MAXIMUM_TRADE_FILLS_DISPLAY_OUTPUT + 1,
                config_file_path=self.strategy_file_name)
            df: pd.DataFrame = TradeFill.to_pandas(queried_trades)

        if len(df) > 0:
            # Check if number of trades exceed maximum number of trades to display
            if len(df) > MAXIMUM_TRADE_FILLS_DISPLAY_OUTPUT:
                df = df[:MAXIMUM_TRADE_FILLS_DISPLAY_OUTPUT]
                self.notify(
                    f"\n  Showing last {MAXIMUM_TRADE_FILLS_DISPLAY_OUTPUT} trades in the current session.")
            df_lines = format_df_for_printout(df, self.client_config_map.tables_format).split("\n")
            lines.extend(["", "  Recent trades:"] +
                         ["    " + line for line in df_lines])
        else:
            lines.extend(["\n  No past trades in this session."])
        self.notify("\n".join(lines))
