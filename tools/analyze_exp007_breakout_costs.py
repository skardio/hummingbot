#!/usr/bin/env python3
"""Reproduce the fixed 20-day breakout cost-sensitivity study."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

import numpy as np
import pandas as pd

from hummingbot.data_feed.candles_feed.candles_factory import CandlesFactory
from hummingbot.data_feed.candles_feed.data_types import CandlesConfig, HistoricalCandlesConfig

DATA_START = "2019-01-01"
TEST_START = "2024-01-01"
TEST_END = "2026-12-03"
TRAIN_START = "2020-01-01"
TRAIN_END = "2023-12-31"
TRADING_PAIRS = ("BTC-USDT", "ETH-USDT")
FEE_RATES = (0.0005, 0.0010, 0.0020)
SLIPPAGE_RATES = (0.0, 0.00025, 0.0005, 0.0010)
PERIODS_PER_YEAR = 365


@dataclass(frozen=True)
class PairResult:
    returns: pd.Series
    equity: pd.Series
    cycle_returns: tuple[float, ...]
    cost_drag: float
    turnover: float


async def fetch_pair(pair: str) -> pd.DataFrame:
    feed = CandlesFactory.get_candle(
        CandlesConfig(connector="binance", trading_pair=pair, interval="1d", max_records=4000)
    )
    config = HistoricalCandlesConfig(
        connector_name="binance",
        trading_pair=pair,
        interval="1d",
        start_time=int(pd.Timestamp(DATA_START, tz="UTC").timestamp()),
        end_time=int(pd.Timestamp(TEST_END, tz="UTC").timestamp()),
    )
    frame = await feed.get_historical_candles(config)
    frame["timestamp"] = pd.to_datetime(frame["timestamp"], unit="s", utc=True)
    return frame.set_index("timestamp").sort_index()


def breakout_target(close: pd.Series) -> pd.Series:
    return close > close.shift(1).rolling(20).max()


def evaluate_pair(close: pd.Series, fee_rate: float, slippage_rate: float) -> PairResult:
    test_close = close.loc[TEST_START:TEST_END]
    target = breakout_target(close).reindex(test_close.index).shift(1)
    target = target.fillna(False).astype(float)
    market_returns = test_close.pct_change().fillna(0.0)
    turnover = target.diff().abs()
    turnover.iloc[0] = abs(target.iloc[0])
    costs = turnover * (fee_rate + slippage_rate)
    net_returns = target * market_returns - costs
    equity = (1.0 + net_returns).cumprod()

    cycle_returns: list[float] = []
    cycle_start: int | None = None
    for index, exposure in enumerate(target.to_numpy()):
        if exposure and cycle_start is None:
            cycle_start = index
        elif not exposure and cycle_start is not None:
            cycle_returns.append(float((1.0 + net_returns.iloc[cycle_start:index + 1]).prod() - 1.0))
            cycle_start = None
    if cycle_start is not None:
        cycle_returns.append(float((1.0 + net_returns.iloc[cycle_start:]).prod() - 1.0))

    return PairResult(
        returns=net_returns,
        equity=equity,
        cycle_returns=tuple(cycle_returns),
        cost_drag=float(costs.sum()),
        turnover=float(turnover.sum()),
    )


def portfolio_metrics(pair_results: dict[str, PairResult]) -> dict[str, float | int | None]:
    btc = pair_results[TRADING_PAIRS[0]]
    eth = pair_results[TRADING_PAIRS[1]]
    common = btc.equity.index.intersection(eth.equity.index)
    returns = 0.5 * btc.returns.reindex(common) + 0.5 * eth.returns.reindex(common)
    equity = (1.0 + returns).cumprod()
    cycle_returns = [
        cycle_return * 0.5
        for result in pair_results.values()
        for cycle_return in result.cycle_returns
    ]
    gains = sum(value for value in cycle_returns if value > 0.0)
    losses = -sum(value for value in cycle_returns if value < 0.0)
    years = (common[-1] - common[0]).days / 365.25
    volatility = returns.std(ddof=1)
    return {
        "net_return": float(equity.iloc[-1] - 1.0),
        "cagr": float(equity.iloc[-1] ** (1.0 / years) - 1.0),
        "sharpe": float(returns.mean() / volatility * np.sqrt(PERIODS_PER_YEAR)),
        "profit_factor": float(gains / losses) if losses else None,
        "max_drawdown": float((equity / equity.cummax() - 1.0).min()),
        "cost_drag": float((btc.cost_drag + eth.cost_drag) * 0.5),
        "trades": sum(len(result.cycle_returns) for result in pair_results.values()),
    }


def scenario(closes: dict[str, pd.Series], fee_rate: float, slippage_rate: float) -> dict:
    pair_results = {
        pair: evaluate_pair(close, fee_rate, slippage_rate)
        for pair, close in closes.items()
    }
    return {
        "fee_rate": fee_rate,
        "slippage_rate": slippage_rate,
        **portfolio_metrics(pair_results),
    }


def break_even_cost(closes: dict[str, pd.Series]) -> float:
    low = 0.0
    high = 0.01
    while scenario(closes, high, 0.0)["net_return"] > 0.0:
        high *= 2.0
    for _ in range(60):
        midpoint = (low + high) / 2.0
        if scenario(closes, midpoint, 0.0)["net_return"] > 0.0:
            low = midpoint
        else:
            high = midpoint
    return (low + high) / 2.0


def source_quality(frame: pd.DataFrame) -> dict:
    index = frame.index
    csv_bytes = frame[["open", "high", "low", "close", "volume"]].to_csv().encode()
    steps = index.to_series().diff().dropna().dt.total_seconds()
    return {
        "rows": len(frame),
        "start": str(index.min()),
        "end": str(index.max()),
        "sha256": hashlib.sha256(csv_bytes).hexdigest(),
        "missing_daily_rows": int((len(index) - 1) - (steps == 86400).sum()),
        "duplicate_timestamps": int(index.duplicated().sum()),
    }


def percent(value: float) -> str:
    return f"{value:.2%}"


def number(value: float | int | None) -> str:
    return "n.v.t." if value is None else f"{value:.3f}"


def render_report(frames: dict[str, pd.DataFrame], scenarios: Iterable[dict], break_even: float) -> str:
    rows = list(scenarios)
    lines = [
        "# EXP-007 — 20-daagse breakout kostengevoeligheid",
        "",
        f"- Data: Binance spot daily candles, 2019-01-01 t/m {TEST_END}.",
        "- Vaste selectie: `close(t) > max(close(t-20...t-1))`, uitvoering vanaf close-to-close dag t+1.",
        f"- Train: {TRAIN_START} t/m {TRAIN_END}; onafhankelijke test: {TEST_START} t/m {TEST_END}.",
        "- Portfolio: 50/50 BTC-USDT en ETH-USDT; geen parameterherselectie.",
        "- Kosten per wissel: gekozen fee + slippage, ieder aan beide orderzijden.",
        "",
        "## Resultaten",
        "",
        "| Fee/zijde | Slippage/zijde | Netto | CAGR | Sharpe | PF | Max DD | Kostendrag | Trades |",
        "|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for row in rows:
        lines.append(
            f"| {percent(row['fee_rate'])} | {percent(row['slippage_rate'])} | "
            f"{percent(row['net_return'])} | {percent(row['cagr'])} | {number(row['sharpe'])} | "
            f"{number(row['profit_factor'])} | {percent(row['max_drawdown'])} | "
            f"{percent(row['cost_drag'])} | {row['trades']} |"
        )
    lines.extend([
        "",
        "## Break-even",
        "",
        f"- Break-even totale uitvoeringskosten: **{break_even:.4%} per zijde**.",
        f"- Dat is {break_even * 10000:.1f} basispunten fee + slippage samen per orderzijde.",
        "- Berekend door monotone bisection op netto testretour, met alle andere aannames vast.",
        "",
        "## Datakwaliteit en beperkingen",
        "",
    ])
    for pair, frame in frames.items():
        quality = source_quality(frame)
        lines.append(
            f"- {pair}: {quality['rows']} candles, {quality['missing_daily_rows']} ontbrekende "
            f"dagstappen, {quality['duplicate_timestamps']} duplicaten, SHA-256 "
            f"`{quality['sha256']}`."
        )
    lines.extend([
        "",
        "- Daily close-to-close is een uitvoeringsproxy; geen orderboek, queue, intraday timing of marktimpact.",
        "- Resultaten zijn out-of-sample binnen de gekozen historische testperiode, geen garantie voor toekomstig gedrag.",
        "",
    ])
    return "\n".join(lines)


async def async_main(markdown_out: Path) -> None:
    frames = {pair: await fetch_pair(pair) for pair in TRADING_PAIRS}
    closes = {
        pair: frame["close"].astype(float)
        for pair, frame in frames.items()
    }
    rows = [
        scenario(closes, fee_rate, slippage_rate)
        for fee_rate in FEE_RATES
        for slippage_rate in SLIPPAGE_RATES
    ]
    break_even = break_even_cost(closes)
    report = render_report(frames, rows, break_even)
    markdown_out.parent.mkdir(parents=True, exist_ok=True)
    markdown_out.write_text(report, encoding="utf-8")
    print(report)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--markdown-out",
        type=Path,
        default=Path("docs/research/EXP007_BREAKOUT_COST_SENSITIVITY.md"),
    )
    args = parser.parse_args()
    asyncio.run(async_main(args.markdown_out))


if __name__ == "__main__":
    main()
