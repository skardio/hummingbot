#!/usr/bin/env python3
import argparse
import json
import os
import sqlite3
import sys
import time
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.request import Request, urlopen

TEST_DIR = Path(__file__).resolve().parent
REPO_ROOT = TEST_DIR.parents[1]
RUNTIME_ROOT = TEST_DIR / "runtime"
GRID_RUNTIME_ROOT = TEST_DIR / "grid_runtime"
BITGET_API = "https://api.bitget.com/api/v2/spot/market/tickers"
SCALE = Decimal("100000000")

sys.path.insert(0, str(REPO_ROOT))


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


def grid_measurement_window() -> tuple[float, float, list[Path]]:
    roots = []
    starts = []
    ends = []
    if not GRID_RUNTIME_ROOT.exists():
        raise RuntimeError("No isolated grid paper runtimes found.")
    now = time.time()
    for root in sorted(path for path in GRID_RUNTIME_ROOT.iterdir() if path.is_dir()):
        manifest_path = root / "run_manifest.json"
        state_path = root / "run_state.json"
        if not manifest_path.exists() or not state_path.exists():
            continue
        manifest = read_json(manifest_path)
        state = read_json(state_path)
        started_at = manifest.get("started_at")
        if started_at is None:
            continue
        roots.append(root)
        starts.append(float(started_at))
        ends.append(float(state.get("stopped_at") or now))
    if len(roots) != 3:
        raise RuntimeError(f"Expected 3 started grid paper instances, found {len(roots)}.")
    start = max(starts)
    end = min(ends)
    if end <= start:
        raise RuntimeError("The three grid instances have no shared UTC measurement window.")
    return start, end, roots


def analyze_grid(root: Path, period_start: float, period_end: float) -> dict[str, Any]:
    from tools.analyze_exp003_accumulation import build_report
    from tools.evidence.pipeline import run_evidence
    from tools.evidence.policy import DEFAULT_POLICY_PATH, load_policy

    manifest = read_json(root / "run_manifest.json")
    database = root / "data" / "spot_grid_bitget.sqlite"
    if not database.exists():
        raise RuntimeError(f"Missing trade database for {root.name}.")
    start = int(period_start)
    end = int(period_end)
    policy = load_policy(DEFAULT_POLICY_PATH)
    evidence = run_evidence(
        database,
        policy,
        controller_id="spot_grid_bitget",
        quote="USDT",
        period_start=start,
        period_end=end,
    )
    accumulation = build_report(
        str(database),
        controller_id="spot_grid_bitget",
        period_start=start,
        period_end=end,
        latest_executors=None,
        fingerprint=None,
        min_unique_buys=1,
        horizons=(5, 15, 30, 60, 120, 300),
        n_resamples=1000,
        confidence=0.95,
        seed=20261215,
    )
    view = evidence.metrics.views["A"]
    buy_counts = {
        count: sum(
            record["unique_buy_order_count"] == count
            for record in accumulation["executors"]
        )
        for count in (2, 3, 4)
    }
    return {
        "instance": root.name,
        "cap": int(manifest["buy_cap"]),
        "config_hash": manifest["config_hash"],
        "git_sha": manifest["git_sha"],
        "closed": view.n,
        "win_rate": view.win_rate,
        "net_pnl": view.net_pnl,
        "fees": view.fees,
        "buy_counts": buy_counts,
        "evidence_gate": evidence.verdict.gate,
        "evidence_reason": evidence.verdict.reason_code,
    }


def print_grid_report(rows: list[dict[str, Any]], start: float, end: float) -> None:
    from datetime import datetime, timezone

    start_utc = datetime.fromtimestamp(start, timezone.utc).isoformat()
    end_utc = datetime.fromtimestamp(end, timezone.utc).isoformat()
    print(f"Shared UTC window: {start_utc} through {end_utc}")
    print("CAP | CLOSED | WINRATE | NET USDT | FEES USDT | BUY2/3/4 | EVIDENCE | CONFIG")
    for row in sorted(rows, key=lambda item: item["cap"], reverse=True):
        win_rate = row["win_rate"]
        win_text = "-" if win_rate is None else f"{win_rate:.1%}"
        counts = row["buy_counts"]
        print(
            f"{row['cap']:>3} | {row['closed']:>6} | {win_text:>7} | "
            f"{row['net_pnl']:>8.4f} | {row['fees']:>9.4f} | "
            f"{counts[2]}/{counts[3]}/{counts[4]:>3} | "
            f"{row['evidence_gate']}/{row['evidence_reason']} | "
            f"{row['config_hash'][:12]} @{row['git_sha'][:8]}"
        )
    print(
        "\nAll rows use the same overlapping UTC window, the existing Evidence Engine, "
        "and EXP-003 unique BUY client-order IDs."
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Read-only comparison of paper-test instances.")
    parser.add_argument(
        "--grid",
        action="store_true",
        help="Analyze isolated Bitget grid cap 4/3/2 instances instead of PMM instances.",
    )
    args = parser.parse_args()
    if args.grid:
        start, end, roots = grid_measurement_window()
        rows = [analyze_grid(root, start, end) for root in roots]
        print_grid_report(rows, start, end)
        return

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
