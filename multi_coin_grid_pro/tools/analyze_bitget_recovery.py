#!/usr/bin/env python3
"""Read-only fee-inclusive recovery report for one Bitget process run."""

from __future__ import annotations

import argparse
import glob
import json
import re
import sqlite3
import statistics
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterable, Optional
from zoneinfo import ZoneInfo

ZERO = Decimal("0")
SELL_FEE_RATE = Decimal("0.001")
REF_IDS = (
    "AqE9rAMJxfsA5ESzp2ZzfoNeeKRsiqNVWKCeXLUEj4eB",
    "XUABG1S4h9p4rizTMmV2FERsZNh4pYHMXJLFv9pNiWS",
    "EiGGDHmLh4pvthHRhdNFgtMGCdLAYfQNjpHVKjWARdXY",
    "ADUP43yNFkiQr5QRHURGw9WThuckRbPmi9y3dMCMbcSy",
)
CREATE_RE = re.compile(
    r"GridExecutorConfig\(id='(?P<id>[^']+)'.*?"
    r"timestamp=(?P<timestamp>\d+\.\d+).*?"
    r"trading_pair='(?P<pair>[^']+)'"
)
PID_RE = re.compile(r" - (?P<pid>\d+) - ")
SAMPLE_START_RE = re.compile(r"'post_fill_sampling_start_fill': (?P<value>\d+)")
SOFT_BASELINE_RE = re.compile(r"'soft_risk_baseline_fills': (?P<value>\d+)")
CLOSE_NAMES = {
    1: "TIME_LIMIT",
    2: "STOP_LOSS",
    3: "TAKE_PROFIT",
    4: "TRAILING_STOP",
    5: "EARLY_STOP",
    6: "TRAILING_STOP",
    8: "FAILED",
    11: "CLOSE_ORDER_FAILED",
    12: "NO_PROGRESS_TIMEOUT",
    13: "HARD_CAP_TIME_LIMIT",
}


@dataclass
class Fill:
    order_id: str
    trade_type: str
    timestamp: float
    amount: Decimal
    price: Decimal
    base_fee: Decimal
    quote_fee: Decimal


@dataclass
class SnapshotPoint:
    timestamp: float
    price: Decimal
    pnl: Decimal


@dataclass
class GridReport:
    executor_id: str
    pair: str
    created: float
    closed: Optional[float]
    close_type: str
    reference: bool
    first_positive: Optional[SnapshotPoint]
    next_buy: Optional[float]
    break_even_after_buy: Optional[SnapshotPoint]
    best: Optional[SnapshotPoint]
    worst: Optional[SnapshotPoint]
    snapshot_count: int
    usable_count: int
    largest_gap: float
    median_gap: float
    buy_cash: Decimal
    sell_gross: Decimal
    sell_fees: Decimal
    sell_fills: list[Fill]
    cash_flow: Decimal
    remaining_base: Decimal
    recorded_residual_base: Decimal
    executor_pnl: Optional[Decimal]
    exit_reason: Optional[str]
    incomplete_reason: Optional[str]
    config_marker: str


def decimal(value: Any) -> Decimal:
    return Decimal(str(value))


def fmt(value: Optional[Decimal], places: int = 8) -> str:
    return "n/a" if value is None else f"{value:.{places}f}"


def utc_iso(timestamp: float, zone: ZoneInfo) -> str:
    return datetime.fromtimestamp(timestamp, zone).isoformat(timespec="seconds")


def duration(start: Optional[float], end: Optional[float]) -> str:
    if start is None or end is None:
        return "n/a"
    seconds = int(end - start)
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        return f"{hours}u{minutes:02d}m{seconds:02d}s"
    if minutes:
        return f"{minutes}m{seconds:02d}s"
    return f"{seconds}s"


def query_rows(conn: sqlite3.Connection, sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
    cursor = conn.execute(sql, tuple(params))
    return cursor.fetchall()


def log_creations(paths: list[str], start_ts: float, cutoff_ts: float) -> dict[str, dict[str, Any]]:
    creations: dict[str, dict[str, Any]] = {}
    for path in paths:
        with open(path, encoding="utf-8", errors="replace") as handle:
            for line in handle:
                match = CREATE_RE.search(line)
                if not match:
                    continue
                sample_match = SAMPLE_START_RE.search(line)
                baseline_match = SOFT_BASELINE_RE.search(line)
                timestamp = float(match.group("timestamp"))
                if start_ts <= timestamp <= cutoff_ts:
                    creations[match.group("id")] = {
                        "id": match.group("id"),
                        "pair": match.group("pair"),
                        "timestamp": timestamp,
                        "config_marker": (
                            f"sample={sample_match.group('value') if sample_match else 'UNKNOWN'};"
                            f"soft_baseline={baseline_match.group('value') if baseline_match else 'UNKNOWN'}"
                        ),
                    }
    return creations


def log_pid(paths: list[str]) -> str:
    for path in paths:
        with open(path, encoding="utf-8", errors="replace") as handle:
            for line in handle:
                match = PID_RE.search(line)
                if match:
                    return match.group("pid")
    return "ONBEKEND"


def load_fills(conn: sqlite3.Connection, order_ids: set[str], pair: str,
               start_ts: float, cutoff_ts: float) -> list[Fill]:
    rows: list[sqlite3.Row]
    if order_ids:
        placeholders = ",".join("?" for _ in order_ids)
        rows = query_rows(
            conn,
            f"""
            SELECT order_id, trade_type, timestamp, amount, price, trade_fee, trade_fee_in_quote
            FROM TradeFill
            WHERE order_id IN ({placeholders})
            ORDER BY timestamp
            """,
            sorted(order_ids),
        )
    else:
        rows = query_rows(
            conn,
            """
            SELECT order_id, trade_type, timestamp, amount, price, trade_fee, trade_fee_in_quote
            FROM TradeFill
            WHERE symbol = ? AND timestamp >= ? AND timestamp <= ?
            ORDER BY timestamp
            """,
            (pair, int(start_ts * 1000), int(cutoff_ts * 1000)),
        )

    base_asset = pair.split("-")[0]
    fills = []
    for row in rows:
        trade_fee = json.loads(row["trade_fee"] or "{}")
        base_fee = sum(
            (decimal(item["amount"]) for item in trade_fee.get("flat_fees", [])
             if item.get("token") == base_asset),
            ZERO,
        )
        quote_fee = decimal(row["trade_fee_in_quote"] or 0) / Decimal("1e8")
        fills.append(Fill(
            order_id=row["order_id"],
            trade_type=row["trade_type"],
            timestamp=float(row["timestamp"]) / 1000,
            amount=decimal(row["amount"]) / Decimal("1e8"),
            price=decimal(row["price"]) / Decimal("1e8"),
            base_fee=base_fee,
            quote_fee=quote_fee,
        ))
    return fills


def executor_order_ids(custom_info: dict[str, Any]) -> set[str]:
    ids = {
        str(item["client_order_id"])
        for item in custom_info.get("filled_orders") or []
        if item.get("client_order_id")
    }
    ids.update(str(value) for value in custom_info.get("canceled_orders") or [])
    ids.update(str(value) for value in custom_info.get("failed_orders") or [])
    ids.update(str(value) for value in custom_info.get("executed_open_order_ids") or [])
    return ids


def complete_buy_times(conn: sqlite3.Connection, fills: list[Fill]) -> list[float]:
    fills_by_order: dict[str, list[Fill]] = defaultdict(list)
    for fill in fills:
        if fill.trade_type == "BUY":
            fills_by_order[fill.order_id].append(fill)
    if not fills_by_order:
        return []
    placeholders = ",".join("?" for _ in fills_by_order)
    rows = query_rows(
        conn,
        f"""SELECT id, amount FROM "Order" WHERE id IN ({placeholders})""",
        sorted(fills_by_order),
    )
    order_amounts = {
        row["id"]: decimal(row["amount"]) / Decimal("1e8")
        for row in rows
    }
    return sorted(
        max(item.timestamp for item in order_fills)
        for order_id, order_fills in fills_by_order.items()
        if (
            order_id in order_amounts
            and sum((item.amount for item in order_fills), ZERO) >= order_amounts[order_id]
        )
    )


def inventory_pnl(fills: list[Fill], at: float, price: Decimal) -> tuple[Decimal, Decimal]:
    buys = sells = ZERO
    bought_base = sold_base = ZERO
    for fill in fills:
        effective_at = (
            int(at) + 1
            if fill.trade_type == "BUY"
            else at
        )
        if fill.timestamp >= effective_at:
            continue
        if fill.trade_type == "BUY":
            buys += fill.amount * fill.price
            bought_base += fill.amount - fill.base_fee
        elif fill.trade_type == "SELL":
            sells += fill.amount * fill.price - fill.quote_fee
            sold_base += fill.amount
    remaining = bought_base - sold_base
    return remaining, sells + remaining * price * (Decimal("1") - SELL_FEE_RATE) - buys


def make_grid_report(
    trade_conn: sqlite3.Connection,
    snapshot_conn: sqlite3.Connection,
    executor: dict[str, Any],
    cutoff_ts: float,
) -> GridReport:
    executor_id = executor["id"]
    pair = executor["pair"]
    custom_info = executor.get("custom_info") or {}
    order_ids = executor_order_ids(custom_info) if executor.get("closed") else set()
    fills = load_fills(trade_conn, order_ids, pair, executor["created"], cutoff_ts)
    sell_fill_seconds = {
        int(fill.timestamp) for fill in fills if fill.trade_type == "SELL"
    }
    completed_buys = complete_buy_times(trade_conn, fills)

    snapshot_rows = query_rows(
        snapshot_conn,
        """
        SELECT timestamp, current_price, position_size_quote, is_final
        FROM PostFillRiskSnapshot
        WHERE executor_id = ? AND timestamp <= ?
        ORDER BY timestamp
        """,
        (executor_id, cutoff_ts),
    )
    points = []
    for row in snapshot_rows:
        timestamp = float(row["timestamp"])
        if (
            row["is_final"]
            or decimal(row["position_size_quote"]) <= ZERO
            or int(timestamp) in sell_fill_seconds
        ):
            continue
        remaining, pnl = inventory_pnl(fills, timestamp, decimal(row["current_price"]))
        if remaining > ZERO:
            points.append(SnapshotPoint(timestamp, decimal(row["current_price"]), pnl))

    first_positive = next((point for point in points if point.pnl > ZERO), None)
    next_buy = next(
        (timestamp for timestamp in completed_buys
         if first_positive is not None and timestamp > first_positive.timestamp),
        None,
    )
    break_even = next(
        (point for point in points
         if next_buy is not None and point.timestamp > next_buy and point.pnl >= ZERO),
        None,
    )
    best = max(points, key=lambda point: point.pnl) if points else None
    worst = min(points, key=lambda point: point.pnl) if points else None
    sorted_times = sorted(float(row["timestamp"]) for row in snapshot_rows)
    gaps = [
        sorted_times[index] - sorted_times[index - 1]
        for index in range(1, len(sorted_times))
    ]

    buy_cash = ZERO
    sell_gross = ZERO
    sell_fees = ZERO
    sell_fills = []
    bought_base = sold_base = ZERO
    for fill in fills:
        if fill.timestamp > cutoff_ts:
            continue
        if fill.trade_type == "BUY":
            buy_cash += fill.amount * fill.price
            bought_base += fill.amount - fill.base_fee
        elif fill.trade_type == "SELL":
            sell_gross += fill.amount * fill.price
            sell_fees += fill.quote_fee
            sold_base += fill.amount
            sell_fills.append(fill)
    remaining_base = bought_base - sold_base
    cash_flow = sell_gross - sell_fees - buy_cash
    recorded_residual = decimal(custom_info.get("residual_dust_base") or 0)

    incomplete = None
    if executor["closed"] is None:
        incomplete = "open at analysis cutoff; exit and final P&L unavailable"
    return GridReport(
        executor_id=executor_id,
        pair=pair,
        created=executor["created"],
        closed=executor.get("closed"),
        close_type=executor.get("close_type") or "OPEN",
        reference=executor_id in REF_IDS,
        first_positive=first_positive,
        next_buy=next_buy,
        break_even_after_buy=break_even,
        best=best,
        worst=worst,
        snapshot_count=len(snapshot_rows),
        usable_count=len(points),
        largest_gap=max(gaps, default=0.0),
        median_gap=statistics.median(gaps) if gaps else 0.0,
        buy_cash=buy_cash,
        sell_gross=sell_gross,
        sell_fees=sell_fees,
        sell_fills=sell_fills,
        cash_flow=cash_flow,
        remaining_base=remaining_base,
        recorded_residual_base=recorded_residual,
        executor_pnl=decimal(executor["net_pnl_quote"]) if executor.get("net_pnl_quote") is not None else None,
        exit_reason=custom_info.get("early_stop_reason"),
        incomplete_reason=incomplete,
        config_marker=executor.get("config_marker", "UNKNOWN"),
    )


def load_executors(conn: sqlite3.Connection, start_ts: float, cutoff_ts: float,
                   log_creations: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    rows = query_rows(
        conn,
        """
        SELECT id, timestamp, close_timestamp, close_type, net_pnl_quote, config, custom_info
        FROM Executors
        WHERE timestamp >= ? AND timestamp <= ?
        ORDER BY timestamp
        """,
        (start_ts, cutoff_ts),
    )
    executors = []
    known_ids = set()
    for row in rows:
        known_ids.add(row["id"])
        config = json.loads(row["config"] or "{}")
        custom_info = json.loads(row["custom_info"] or "{}")
        config_custom = config.get("custom_info", {})
        sample_start = config_custom.get("post_fill_sampling_start_fill", "UNKNOWN")
        soft_baseline = config_custom.get("soft_risk_baseline_fills", "UNKNOWN")
        executors.append({
            "id": row["id"],
            "pair": config.get("trading_pair", "UNKNOWN"),
            "created": float(row["timestamp"]),
            "closed": (
                float(row["close_timestamp"])
                if row["close_timestamp"] and float(row["close_timestamp"]) <= cutoff_ts
                else None
            ),
            "close_type": (
                CLOSE_NAMES.get(row["close_type"], f"TYPE_{row['close_type']}")
                if row["close_timestamp"] and float(row["close_timestamp"]) <= cutoff_ts
                else "OPEN"
            ),
            "net_pnl_quote": (
                row["net_pnl_quote"]
                if row["close_timestamp"] and float(row["close_timestamp"]) <= cutoff_ts
                else None
            ),
            "config": config,
            "custom_info": custom_info,
            "config_marker": f"sample={sample_start};soft_baseline={soft_baseline}",
        })
    for executor_id, creation in log_creations.items():
        if executor_id in known_ids:
            continue
        executors.append({
            "id": executor_id,
            "pair": creation["pair"],
            "created": creation["timestamp"],
            "closed": None,
            "close_type": "OPEN",
            "net_pnl_quote": None,
            "config": {},
            "custom_info": {},
            "config_marker": creation["config_marker"],
        })
    return sorted(executors, key=lambda item: item["created"])


def report_line(report: GridReport, zone: ZoneInfo) -> str:
    recovery = (
        f"{utc_iso(report.break_even_after_buy.timestamp, zone)} "
        f"({duration(report.next_buy, report.break_even_after_buy.timestamp)})"
        if report.break_even_after_buy
        else (
            "NIET WAARGENOMEN (geen bruikbare snapshot ≥0 na BUY; herstel blijft mogelijk in meetgaten)"
            if report.next_buy
            else "n.v.t. (geen later volledig gevulde BUY)"
        )
    )
    positive = (
        f"{utc_iso(report.first_positive.timestamp, zone)} | +{report.first_positive.pnl}"
        if report.first_positive
        else "NIET WAARGENOMEN"
    )
    best = (
        f"{fmt(report.best.pnl)} @ {utc_iso(report.best.timestamp, zone)}"
        if report.best else "n/a"
    )
    worst = (
        f"{fmt(report.worst.pnl)} @ {utc_iso(report.worst.timestamp, zone)}"
        if report.worst else "n/a"
    )
    next_buy = utc_iso(report.next_buy, zone) if report.next_buy else "geen"
    exit = (
        f"{report.close_type}/{report.exit_reason or 'geen reason'} "
        f"@ {utc_iso(report.closed, zone)}"
        if report.closed else "OPEN / incompleet"
    )
    sell_details = (
        "; ".join(
            f"{utc_iso(item.timestamp, zone)} {item.amount}@{item.price}"
            for item in report.sell_fills
        )
        if report.sell_fills else "geen"
    )
    return (
        f"### {'REFERENTIE' if report.reference else 'NIEUW'} {report.pair} `{report.executor_id}`\n"
        f"- Configcohort: {report.config_marker}; runtime-SHA ONBEKEND\n"
        f"- Eerste positieve snapshot: {positive}\n"
        f"- Eerstvolgende complete BUY: {next_buy}\n"
        f"- Eerste break-even daarna: {recovery}\n"
        f"- Beste/slechtste berekende netto-P&L: **{best} / {worst}**\n"
        f"- Dekking: {report.usable_count}/{report.snapshot_count} bruikbaar; "
        f"grootste/mediane meetgat **{report.largest_gap:.1f}s / {report.median_gap:.1f}s**\n"
        f"- Exit: {exit}\n"
        f"- Kasstromen: BUY **{fmt(report.buy_cash)}**, SELL gross **{fmt(report.sell_gross)}**, "
        f"SELL fees **{fmt(report.sell_fees)}**, netto cash **{fmt(report.cash_flow)}** USDT\n"
        f"- Werkelijke SELL-fills: {sell_details}\n"
        f"- Rest: berekend **{fmt(report.remaining_base, 10)} {report.pair.split('-')[0]}**; "
        f"opgeslagen residual_dust **{fmt(report.recorded_residual_base, 10)}**; "
        f"executor-P&L **{fmt(report.executor_pnl)} USDT**\n"
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--trade-db", default="data/spot_grid_bitget.sqlite")
    parser.add_argument("--snapshot-db", default="data/fill_risk_snapshots.db")
    parser.add_argument("--log-prefix", default="logs/logs_spot_grid_bitget_2026-11-27-14-42-54.log")
    parser.add_argument("--run-start", default="2026-11-27T14:42:54+01:00")
    parser.add_argument("--cutoff", default="2026-11-29T13:04:23+01:00")
    args = parser.parse_args()

    zone = ZoneInfo("Europe/Amsterdam")
    start_ts = datetime.fromisoformat(args.run_start).timestamp()
    cutoff_ts = datetime.fromisoformat(args.cutoff).timestamp()
    paths = sorted(glob.glob(f"{args.log_prefix}*"))
    creations = log_creations(paths, start_ts, cutoff_ts)
    pid = log_pid(paths)

    with sqlite3.connect(f"file:{Path(args.trade_db).resolve()}?mode=ro", uri=True) as trade_conn, \
            sqlite3.connect(f"file:{Path(args.snapshot_db).resolve()}?mode=ro", uri=True) as snapshot_conn:
        trade_conn.row_factory = sqlite3.Row
        snapshot_conn.row_factory = sqlite3.Row
        executors = load_executors(trade_conn, start_ts, cutoff_ts, creations)
        reports = [
            make_grid_report(trade_conn, snapshot_conn, executor, cutoff_ts)
            for executor in executors
        ]

    references = {report.executor_id: report for report in reports if report.reference}
    missing = set(REF_IDS) - references.keys()
    if missing:
        raise RuntimeError(f"Missing fixed references: {', '.join(sorted(missing))}")

    print("# Bitget herstelrapport")
    print("")
    print(
        f"- Run: PID **{pid}**, start **{utc_iso(start_ts, zone)}**, "
        f"vaste eindtijd **{utc_iso(cutoff_ts, zone)}**"
    )
    print("- Cohort: runtime-SHA **ONBEKEND**; run-/loggrens en executorconfig bewezen")
    print(
        "- Executorconfig: `bot_instance_id=spot_grid_bitget`, "
        "`post_fill_sampling_start_fill=1`, `soft_risk_baseline_fills=4`"
    )
    print("- Methode: midpoint-liquidatiewaarde met 0,10% toekomstige SELL-fee; geen bid/depth/slippagebewijs")
    print("")
    closed_reports = [report for report in reports if report.closed is not None]
    open_reports = [report for report in reports if report.closed is None]
    print("## Afgesloten grids")
    print("")
    for report in closed_reports:
        print(report_line(report, zone))
    print("## Open grids — incompleet")
    print("")
    for report in open_reports:
        print(report_line(report, zone))
    if not open_reports:
        print("Geen.")
        print("")
    print("## Referentiecontrole")
    expected_pnl = {
        "AqE9rAMJxfsA5ESzp2ZzfoNeeKRsiqNVWKCeXLUEj4eB": Decimal("-0.6898651686"),
        "XUABG1S4h9p4rizTMmV2FERsZNh4pYHMXJLFv9pNiWS": Decimal("-0.6860087325"),
        "EiGGDHmLh4pvthHRhdNFgtMGCdLAYfQNjpHVKjWARdXY": Decimal("0.525102808794872"),
        "ADUP43yNFkiQr5QRHURGw9WThuckRbPmi9y3dMCMbcSy": Decimal("0.288808245"),
    }
    for executor_id, expected in expected_pnl.items():
        actual = references[executor_id].executor_pnl
        status = "MATCH" if actual is not None and abs(actual - expected) <= Decimal("1e-12") else "AFWIJKING"
        print(f"- `{executor_id}`: {status} executor-P&L {fmt(actual)} vs {fmt(expected)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
