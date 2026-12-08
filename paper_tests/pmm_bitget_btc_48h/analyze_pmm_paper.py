#!/usr/bin/env python3
import argparse
import json
import os
import sqlite3
import time
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.request import Request, urlopen

TEST_DIR = Path(__file__).resolve().parent
RUNTIME_ROOT = TEST_DIR / "runtime"
BITGET_API = "https://api.bitget.com/api/v2/spot/market/tickers"
SCALE = Decimal("100000000")


def read_json(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as stream:
        return dict(json.load(stream))


def current_prices() -> dict[str, Decimal]:
    request = Request(BITGET_API, headers={"User-Agent": "hummingbot-paper-test-analysis"})
    with urlopen(request, timeout=20) as response:
        payload = json.load(response)
    if payload.get("code") != "00000":
        raise RuntimeError(f"Bitget API failed: {payload.get('msg', 'unknown error')}")
    prices: dict[str, Decimal] = {}
    for row in payload.get("data", []):
        symbol = row.get("symbol", "")
        if symbol.endswith("USDT") and row.get("bidPr") and row.get("askPr"):
            prices[symbol.replace("USDT", "-USDT")] = (
                Decimal(row["bidPr"]) + Decimal(row["askPr"])
            ) / 2
    return prices


def process_start_ticks(pid: int) -> int:
    try:
        return int(Path(f"/proc/{pid}/stat").read_text(encoding="utf-8").split()[21])
    except (FileNotFoundError, IndexError, PermissionError, ValueError):
        return 0


def is_running(state: dict[str, Any]) -> bool:
    pid = int(state.get("pid", 0))
    return (
        pid > 0
        and process_start_ticks(pid) == int(state.get("process_start_ticks", 0))
        and os.path.exists(f"/proc/{pid}")
    )


def analyze_instance(root: Path, prices: dict[str, Decimal]) -> dict[str, Any]:
    manifest = read_json(root / "run_manifest.json")
    state = read_json(root / "run_state.json") if (root / "run_state.json").exists() else {}
    if "started_at" not in manifest:
        raise RuntimeError(f"{root.name} has not been started.")

    pair = manifest["pair"]
    current_price = prices.get(pair)
    if current_price is None:
        raise RuntimeError(f"No current Bitget midpoint is available for {pair}.")

    start_base = Decimal(str(manifest["paper_base_balance"]))
    start_quote = Decimal(str(manifest["paper_quote_balance"]))
    start_price = Decimal(str(manifest["midpoint"]))
    start_equity = start_quote + start_base * start_price
    base = start_base
    quote = start_quote
    fees = Decimal("0")
    buy_count = sell_count = 0
    buy_volume = sell_volume = Decimal("0")

    database = root / "data" / f"{root.name}.sqlite"
    if not database.exists():
        raise RuntimeError(f"Missing database for {root.name}.")
    connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
    try:
        rows = connection.execute(
            "SELECT timestamp, trade_type, price, amount, trade_fee_in_quote "
            "FROM TradeFill ORDER BY timestamp"
        ).fetchall()
    finally:
        connection.close()

    first_fill = rows[0][0] if rows else None
    last_fill = rows[-1][0] if rows else None
    for _, trade_type, raw_price, raw_amount, raw_fee in rows:
        price = Decimal(raw_price) / SCALE
        amount = Decimal(raw_amount) / SCALE
        fee = Decimal(raw_fee or 0) / SCALE
        notional = price * amount
        fees += fee
        if trade_type == "BUY":
            buy_count += 1
            buy_volume += notional
            base += amount
            quote -= notional
        elif trade_type == "SELL":
            sell_count += 1
            sell_volume += notional
            base -= amount
            quote += notional
        quote -= fee

    current_value = quote + base * current_price
    hold_value = start_quote + start_base * current_price
    absolute_return = current_value - start_equity
    gross_trading_result = absolute_return + fees
    performance_vs_hold = current_value - hold_value
    started_at = Decimal(str(manifest["started_at"]))
    if is_running(state):
        end_timestamp = Decimal(str(time.time()))
    elif state.get("stopped_at"):
        end_timestamp = Decimal(str(state["stopped_at"]))
    elif last_fill:
        end_timestamp = Decimal(last_fill) / Decimal("1000")
    else:
        end_timestamp = started_at
    uptime_hours = float(max(Decimal("0"), end_timestamp - started_at) / Decimal("3600"))
    inventory_pct = (base * current_price / current_value * 100) if current_value else Decimal("0")

    return {
        "instance": root.name,
        "pair": pair,
        "ping_pong": "on" if manifest.get("ping_pong_enabled") else "off",
        "start_value": start_equity,
        "current_value": current_value,
        "absolute_return": absolute_return,
        "hold_value": hold_value,
        "performance_vs_hold": performance_vs_hold,
        "gross_trading_result": gross_trading_result,
        "fees": fees,
        "buy_fills": buy_count,
        "sell_fills": sell_count,
        "buy_volume": buy_volume,
        "sell_volume": sell_volume,
        "base_balance": base,
        "quote_balance": quote,
        "inventory_pct": inventory_pct,
        "uptime_hours": uptime_hours,
        "first_fill": first_fill,
        "last_fill": last_fill,
        "current_price": current_price,
    }


def decimal_text(value: Any) -> str:
    return f"{value:.2f}" if isinstance(value, Decimal) else str(value)


def print_report(rows: list[dict[str, Any]]) -> None:
    headers = (
        "INSTANCE", "PAIR", "PP", "START", "CURRENT", "RETURN", "HOLD", "VS_HOLD",
        "GROSS", "FEES", "B/S", "VOL_BUY", "VOL_SELL", "BASE", "QUOTE", "INV%", "UPTIME_H",
    )
    values = [
        (
            row["instance"],
            row["pair"],
            row["ping_pong"],
            decimal_text(row["start_value"]),
            decimal_text(row["current_value"]),
            decimal_text(row["absolute_return"]),
            decimal_text(row["hold_value"]),
            decimal_text(row["performance_vs_hold"]),
            decimal_text(row["gross_trading_result"]),
            decimal_text(row["fees"]),
            f"{row['buy_fills']}/{row['sell_fills']}",
            decimal_text(row["buy_volume"]),
            decimal_text(row["sell_volume"]),
            f"{row['base_balance']:.8f}",
            decimal_text(row["quote_balance"]),
            decimal_text(row["inventory_pct"]),
            f"{row['uptime_hours']:.2f}",
        )
        for row in rows
    ]
    widths = [
        max(len(headers[index]), max(len(str(value[index])) for value in values))
        for index in range(len(headers))
    ]

    print(" | ".join(f"{headers[index]:<{widths[index]}}" for index in range(len(headers))))
    print("-+-".join("-" * width for width in widths))
    for value in values:
        print(" | ".join(f"{str(value[index]):>{widths[index]}}" for index in range(len(headers))))
    print(
        "\nRETURN = current portfolio - the actual starting portfolio value. "
        "GROSS = RETURN + fees. HOLD uses each instance's actual starting base/quote and current midpoint. "
        "VS_HOLD = CURRENT - HOLD."
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Read-only comparison of PMM paper-test instances.")
    parser.parse_args()

    prices = current_prices()
    rows = []
    if not RUNTIME_ROOT.exists():
        raise SystemExit("No PMM paper runtimes found.")
    for root in sorted(path for path in RUNTIME_ROOT.iterdir() if path.is_dir()):
        manifest_path = root / "run_manifest.json"
        if not manifest_path.exists():
            continue
        manifest = read_json(manifest_path)
        if "started_at" not in manifest:
            continue
        rows.append(analyze_instance(root, prices))
    if not rows:
        raise SystemExit("No started PMM paper instances found.")
    print_report(rows)


if __name__ == "__main__":
    main()
