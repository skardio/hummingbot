#!/usr/bin/env python3
"""Read-only Bitget spread/volume/risk-bucket profitability cohort analysis.

The primary cohort is closed executors with entry-time bucket telemetry.  No
current market values are used to backfill missing historical entries.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import math
import random
import sqlite3
import statistics
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Mapping, Sequence

ROOT = Path(__file__).resolve().parents[2]
_EVIDENCE_DB_PATH = ROOT / "tools" / "evidence" / "db.py"
_EVIDENCE_SPEC = importlib.util.spec_from_file_location("_arbi_evidence_db", _EVIDENCE_DB_PATH)
if _EVIDENCE_SPEC is None or _EVIDENCE_SPEC.loader is None:
    raise ImportError(f"cannot load Evidence Engine reader from {_EVIDENCE_DB_PATH}")
_EVIDENCE_DB = importlib.util.module_from_spec(_EVIDENCE_SPEC)
sys.modules[_EVIDENCE_SPEC.name] = _EVIDENCE_DB
_EVIDENCE_SPEC.loader.exec_module(_EVIDENCE_DB)
read_only_connection = _EVIDENCE_DB.read_only_connection

ZERO = Decimal("0")
CLOSE_NAMES = {
    1: "TIME_LIMIT",
    2: "STOP_LOSS",
    3: "TAKE_PROFIT",
    4: "EXPIRED",
    5: "EARLY_STOP",
    6: "TRAILING_STOP",
    7: "INSUFFICIENT_BALANCE",
    8: "FAILED",
    9: "COMPLETED",
    10: "POSITION_HOLD",
    11: "NO_FILL_TIMEOUT",
    12: "NO_PROGRESS_TIMEOUT",
    13: "HARD_CAP_TIME_LIMIT",
    14: "RISK_KILL_SWITCH",
    15: "MANUAL",
    16: "SWITCH",
}
SPREAD_THRESHOLDS = (0.05, 0.08, 0.10, 0.12, 0.15, 0.20)
VOLUME_THRESHOLDS = (500_000, 750_000, 1_000_000, 1_500_000, 2_000_000, 3_000_000,
                     5_000_000, 10_000_000)


@dataclass(frozen=True)
class Observation:
    executor_id: str
    pair: str
    created: float
    closed: float
    close_type: str
    bucket: str
    volume: Decimal
    spread_pct: Decimal
    bucket_limit: Decimal
    reservation: Decimal
    effective_buy_cap: int
    net_pnl: Decimal
    fees: Decimal
    gross_pnl: Decimal
    actual_buy_quote: Decimal
    unique_buy_orders: int
    unique_fill_ids: int
    config_version: str
    regime: str
    early_stop_reason: str
    config_signature: str

    @property
    def day(self) -> str:
        return datetime.fromtimestamp(self.closed, timezone.utc).date().isoformat()


def dec(value: Any, default: Decimal = ZERO) -> Decimal:
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return default
    return parsed if parsed.is_finite() else default


def parse_json(raw: Any) -> dict[str, Any]:
    if isinstance(raw, Mapping):
        return dict(raw)
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def unique_buy_orders(custom_info: Mapping[str, Any]) -> tuple[Decimal, int, int]:
    amount = ZERO
    seen: set[str] = set()
    fill_ids: set[str] = set()
    for order in custom_info.get("filled_orders") or []:
        if not isinstance(order, Mapping) or str(order.get("trade_type", "")).upper() != "BUY":
            continue
        order_id = str(order.get("client_order_id") or "")
        executed = dec(order.get("executed_amount_quote"))
        if not order_id or order_id in seen or executed <= 0:
            continue
        seen.add(order_id)
        amount += executed
        for fill in (order.get("order_fills") or {}).values():
            fill_id = fill.get("trade_id") if isinstance(fill, Mapping) else None
            if fill_id:
                fill_ids.add(str(fill_id))
    return amount, len(seen), len(fill_ids)


def config_signature(config: Mapping[str, Any]) -> str:
    custom = config.get("custom_info") or {}
    tb = config.get("triple_barrier_config") or {}
    stable = {
        "buy_cap_version": custom.get("buy_cap_config_version"),
        "cap_aware": custom.get("cap_aware_reservation_enabled"),
        "configured_cap": custom.get("configured_buy_cap"),
        "max_executed": config.get("max_executed_open_orders"),
        "planned_levels": custom.get("planned_grid_levels"),
        "post_fill_sampling": custom.get("post_fill_sampling_start_fill"),
        "stop_loss": str(dec(tb.get("stop_loss"))),
        "take_profit": str(dec(tb.get("take_profit"))),
    }
    return json.dumps(stable, sort_keys=True, separators=(",", ":"))


def load_observations(database: Path) -> tuple[list[Observation], dict[str, Any]]:
    required = (
        "entry_risk_bucket", "entry_bucket_volume_24h_quote", "entry_bucket_spread_pct",
        "entry_bucket_limit_quote", "entry_financial_reservation", "entry_effective_buy_cap",
    )
    observations: list[Observation] = []
    inventory: dict[str, Any] = {}
    with read_only_connection(database) as conn:
        rows = conn.execute(
            "SELECT id, timestamp, close_timestamp, close_type, status, controller_id, "
            "config, custom_info, net_pnl_quote, cum_fees_quote, filled_amount_quote "
            "FROM Executors ORDER BY timestamp"
        ).fetchall()
        inventory["executors_total"] = len(rows)
        inventory["period_start"] = min((float(r["timestamp"]) for r in rows), default=None)
        inventory["period_end"] = max((float(r["timestamp"]) for r in rows), default=None)
        inventory["closed"] = sum(r["close_timestamp"] is not None for r in rows)
        inventory["filled_positive"] = sum(dec(r["filled_amount_quote"]) > 0 for r in rows)
        coverage = Counter()
        telemetry_rows = []
        for row in rows:
            custom = parse_json(row["custom_info"])
            if any(custom.get(key) is not None for key in required):
                telemetry_rows.append(row)
            for key in required:
                if custom.get(key) is not None:
                    coverage[key] += 1
        inventory["telemetry_rows"] = len(telemetry_rows)
        inventory["coverage"] = dict(coverage)
        inventory["telemetry_period_start"] = min((float(r["timestamp"]) for r in telemetry_rows), default=None)
        inventory["telemetry_period_end"] = max((float(r["timestamp"]) for r in telemetry_rows), default=None)

        reconciliation = Counter()
        for row in telemetry_rows:
            custom = parse_json(row["custom_info"])
            config = parse_json(row["config"])
            missing = [key for key in required if custom.get(key) is None]
            if missing or row["close_timestamp"] is None:
                reconciliation["excluded_missing_or_open"] += 1
                continue
            spread = dec(custom["entry_bucket_spread_pct"], default=Decimal("NaN"))
            if not spread.is_finite() or spread < ZERO:
                reconciliation["excluded_invalid_spread"] += 1
                continue
            actual_buy_quote, buy_orders, fill_ids = unique_buy_orders(custom)
            if buy_orders == 0 or actual_buy_quote <= 0:
                reconciliation["excluded_zero_buy"] += 1
                continue
            net = dec(row["net_pnl_quote"])
            fees = dec(row["cum_fees_quote"])
            stored_net = dec(custom.get("realized_pnl_quote"))
            stored_fees = dec(custom.get("realized_fees_quote"))
            if abs(net - stored_net) <= Decimal("0.0000001"):
                reconciliation["net_pnl_matches_custom"] += 1
            else:
                reconciliation["net_pnl_mismatch"] += 1
            if abs(fees - stored_fees) <= Decimal("0.0000001"):
                reconciliation["fees_match_custom"] += 1
            else:
                reconciliation["fees_mismatch"] += 1
            plan = config.get("custom_info") or {}
            observations.append(Observation(
                executor_id=str(row["id"]),
                pair=str(config.get("trading_pair") or "UNKNOWN"),
                created=float(row["timestamp"]),
                closed=float(row["close_timestamp"]),
                close_type=CLOSE_NAMES.get(int(row["close_type"] or 0), str(row["close_type"])),
                bucket=str(custom["entry_risk_bucket"]),
                volume=dec(custom["entry_bucket_volume_24h_quote"]),
                spread_pct=spread,
                bucket_limit=dec(custom["entry_bucket_limit_quote"]),
                reservation=dec(custom["entry_financial_reservation"]),
                effective_buy_cap=int(custom["entry_effective_buy_cap"]),
                net_pnl=net,
                fees=fees,
                gross_pnl=net + fees,
                actual_buy_quote=actual_buy_quote,
                unique_buy_orders=buy_orders,
                unique_fill_ids=fill_ids,
                config_version=str(plan.get("buy_cap_config_version") or custom.get("buy_cap_config_version") or "UNKNOWN"),
                regime=str(custom.get("entry_regime") or "UNKNOWN"),
                early_stop_reason=str(custom.get("early_stop_reason") or ""),
                config_signature=config_signature(config),
            ))
        inventory["reconciliation"] = dict(reconciliation)
    observations.sort(key=lambda item: (item.closed, item.executor_id))
    return observations, inventory


def pct(value: Decimal, total: int) -> float:
    return float(value) if total == 0 else float(value / Decimal(total) * 100)


def metric_bundle(records: Sequence[Observation], baseline: Sequence[Observation]) -> dict[str, Any]:
    pnls = [record.net_pnl for record in records]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]
    net = sum(pnls, ZERO)
    gross = sum((record.gross_pnl for record in records), ZERO)
    fees = sum((record.fees for record in records), ZERO)
    bought = sum((record.actual_buy_quote for record in records), ZERO)
    excluded = [record for record in baseline if record.executor_id not in {r.executor_id for r in records}]
    missed_profit = sum((r.net_pnl for r in excluded if r.net_pnl > 0), ZERO)
    avoided_loss = -sum((r.net_pnl for r in excluded if r.net_pnl < 0), ZERO)
    return {
        "n": len(records),
        "pairs": len({record.pair for record in records}),
        "wins": len(wins),
        "losses": len(losses),
        "zeros": len(records) - len(wins) - len(losses),
        "winrate": (len(wins) / len(records)) if records else None,
        "gross_pnl": gross,
        "fees": fees,
        "net_pnl": net,
        "ev": (net / len(records)) if records else None,
        "median": Decimal(str(statistics.median(pnls))) if pnls else None,
        "avg_win": (sum(wins, ZERO) / len(wins)) if wins else None,
        "avg_loss": (sum(losses, ZERO) / len(losses)) if losses else None,
        "profit_factor": (sum(wins, ZERO) / -sum(losses, ZERO)) if losses else (None if not wins else math.inf),
        "stop_loss_rate": sum(r.close_type == "STOP_LOSS" for r in records) / len(records) if records else None,
        "retained_pct": len(records) / len(baseline) if baseline else None,
        "missed_profit": missed_profit,
        "avoided_loss": avoided_loss,
        "actual_buy_quote": bought,
        "net_per_100_bought": net / bought * 100 if bought > 0 else None,
        "one_buy": sum(r.unique_buy_orders == 1 for r in records),
        "two_buy": sum(r.unique_buy_orders == 2 for r in records),
    }


def group_metrics(records: Sequence[Observation], baseline: Sequence[Observation], key) -> dict[str, dict[str, Any]]:
    groups: dict[Any, list[Observation]] = defaultdict(list)
    for record in records:
        groups[key(record)].append(record)
    return {str(name): metric_bundle(group, baseline) for name, group in sorted(groups.items(), key=lambda x: str(x[0]))}


def scenarios(records: Sequence[Observation]) -> dict[str, Any]:
    spread_cumulative = {}
    for limit in SPREAD_THRESHOLDS:
        selected = [r for r in records if r.spread_pct <= Decimal(str(limit))]
        spread_cumulative[f"spread<={limit:.2f}%"] = metric_bundle(selected, records)
    spread_intervals = {}
    bounds = (0.0,) + SPREAD_THRESHOLDS + (1.0,)
    labels = ("[0,0.05)", "[0.05,0.08)", "[0.08,0.10)", "[0.10,0.12)",
              "[0.12,0.15)", "[0.15,0.20)", "[0.20,1.00]")
    for low, high, label in zip(bounds, bounds[1:], labels):
        selected = [r for r in records if Decimal(str(low)) <= r.spread_pct < Decimal(str(high))]
        if label == labels[-1]:
            selected = [r for r in records if r.spread_pct >= Decimal(str(low)) and r.spread_pct <= Decimal(str(high))]
        spread_intervals[label] = metric_bundle(selected, records)

    volume = {}
    for threshold in VOLUME_THRESHOLDS:
        selected = [r for r in records if r.volume >= Decimal(threshold)]
        volume[f"volume>={threshold}"] = metric_bundle(selected, records)

    combined = {}
    for vol in VOLUME_THRESHOLDS:
        for spread in SPREAD_THRESHOLDS:
            selected = [r for r in records if r.volume >= Decimal(vol) and r.spread_pct <= Decimal(str(spread))]
            combined[f"v{vol}_s{spread:.2f}"] = metric_bundle(selected, records)
    return {"spread_cumulative": spread_cumulative, "spread_intervals": spread_intervals,
            "volume": volume, "combined": combined}


def bucket_spread_metrics(records: Sequence[Observation]) -> dict[str, dict[str, Any]]:
    by_bucket: dict[str, list[Observation]] = defaultdict(list)
    for record in records:
        by_bucket[record.bucket].append(record)
    return {
        f"{bucket}_s<={spread:.2f}%": metric_bundle(
            [r for r in members if r.spread_pct <= Decimal(str(spread))],
            members,
        )
        for bucket, members in sorted(by_bucket.items())
        for spread in SPREAD_THRESHOLDS
    }


def leave_one_coin_out(records: Sequence[Observation]) -> dict[str, dict[str, Any]]:
    return {
        pair: metric_bundle([r for r in records if r.pair != pair], records)
        for pair in sorted({r.pair for r in records})
    }


def scenario_validate(records: Sequence[Observation]) -> dict[str, Any]:
    split = max(1, int(len(records) * 2 / 3))
    development, validation = records[:split], records[split:]
    specs = {
        "conservative_v2m_s0.10": (2_000_000, Decimal("0.10")),
        "balanced_v1m_s0.08": (1_000_000, Decimal("0.08")),
        "aggressive_v750k_s0.10": (750_000, Decimal("0.10")),
        "current_v750k_s0.20": (750_000, Decimal("0.20")),
    }
    output: dict[str, Any] = {}
    for name, (volume, spread) in specs.items():
        output[name] = {
            "all": metric_bundle(
                [r for r in records if r.volume >= volume and r.spread_pct <= spread], records
            ),
            "development": metric_bundle(
                [r for r in development if r.volume >= volume and r.spread_pct <= spread], development
            ),
            "validation": metric_bundle(
                [r for r in validation if r.volume >= volume and r.spread_pct <= spread], validation
            ),
        }
    return output


def day_bootstrap_ci(records: Sequence[Observation], iterations: int = 2000, seed: int = 20261231):
    days = sorted({r.day for r in records})
    if len(days) < 3:
        return None
    by_day = defaultdict(list)
    for record in records:
        by_day[record.day].append(record)
    rng = random.Random(seed)
    estimates = []
    for _ in range(iterations):
        sampled = []
        for _day in rng.choices(days, k=len(days)):
            sampled.extend(by_day[_day])
        if sampled:
            estimates.append(float(sum((r.net_pnl for r in sampled), ZERO) / len(sampled)))
    estimates.sort()
    return {
        "days": len(days),
        "iterations": iterations,
        "ci_low": estimates[int(0.025 * len(estimates))],
        "ci_high": estimates[int(0.975 * len(estimates)) - 1],
        "warning": "few day-blocks; CI is exploratory, not proof",
    }


def external_coverage(database: Path, records: Sequence[Observation]) -> dict[str, Any]:
    ids = [r.executor_id for r in records]
    if not ids:
        return {}
    placeholders = ",".join("?" for _ in ids)
    result: dict[str, Any] = {}
    sources = {
        "regime": (database.parent / "regime_telemetry.db", "RegimeExecutor"),
        "risk_snapshot": (database.parent / "fill_risk_snapshots.db", "FillRiskSnapshot"),
        "post_fill_snapshot": (database.parent / "fill_risk_snapshots.db", "PostFillRiskSnapshot"),
        "decision_telemetry": (database.parent / "trading_decision_telemetry_spot_grid_bitget.db", "DecisionTelemetryEvent"),
        "realised_pnl_ledger": (database.parent / "realised_pnl_ledger.db", "realised_pnl_processed"),
    }
    for name, (path, table) in sources.items():
        if not path.exists():
            result[name] = {"available": False}
            continue
        with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as conn:
            conn.execute("PRAGMA query_only=ON")
            try:
                count = conn.execute(
                    f"SELECT COUNT(DISTINCT executor_id) FROM {table} WHERE executor_id IN ({placeholders})",
                    ids,
                ).fetchone()[0]
                result[name] = {"available": True, "covered_executors": int(count), "coverage_pct": int(count) / len(ids)}
            except sqlite3.DatabaseError as exc:
                result[name] = {"available": True, "error": str(exc)}
    return result


def tradefill_coverage(database: Path, records: Sequence[Observation]) -> dict[str, Any]:
    order_ids = set()
    fill_ids = 0
    with read_only_connection(database) as conn:
        for row in conn.execute("SELECT id, custom_info FROM Executors WHERE id IN (%s)" % ",".join("?" for _ in records),
                                [r.executor_id for r in records]):
            custom = parse_json(row["custom_info"])
            for key in ("filled_orders", "held_position_orders"):
                for entry in custom.get(key) or []:
                    if isinstance(entry, Mapping) and entry.get("client_order_id"):
                        order_ids.add(str(entry["client_order_id"]))
                        fill_ids += len(entry.get("order_fills") or {})
        if not order_ids:
            return {"order_ids": 0, "matched_fills": 0}
        placeholders = ",".join("?" for _ in order_ids)
        matched = conn.execute(f"SELECT COUNT(*) FROM TradeFill WHERE order_id IN ({placeholders})", sorted(order_ids)).fetchone()[0]
    return {"order_ids": len(order_ids), "persisted_fill_ids": fill_ids, "matched_tradefill_rows": matched,
            "tradefill_coverage_pct": matched / fill_ids if fill_ids else None}


def decision_log_coverage(root: Path, records: Sequence[Observation]) -> dict[str, Any]:
    ids = {r.executor_id for r in records}
    types = Counter()
    for path in sorted((root / "data" / "decision_logs").glob("decisions_*.jsonl")):
        try:
            with path.open(encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    try:
                        payload = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    strategy = payload.get("strategy") or {}
                    if strategy.get("executor_id") in ids or payload.get("executor_id") in ids:
                        types[str(payload.get("decision_type"))] += 1
        except OSError:
            continue
    return {"matching_events": sum(types.values()), "types": dict(types)}


def json_default(value):
    if isinstance(value, Decimal):
        return format(value, "f")
    if value == math.inf:
        return "inf"
    raise TypeError(f"not JSON serializable: {type(value).__name__}")


def print_metric(name: str, metric: Mapping[str, Any], *, show_retained: bool = True) -> None:
    if not metric["n"]:
        print(f"{name:28} n=0")
        return
    retained = f" retain={metric['retained_pct'] * 100:5.1f}%" if show_retained and metric["retained_pct"] is not None else ""
    pf = metric["profit_factor"]
    pf_text = "inf" if pf == math.inf else (f"{pf:.2f}" if pf is not None else "n/a")
    print(
        f"{name:28} n={metric['n']:2} pairs={metric['pairs']:2} W/L={metric['wins']}/{metric['losses']} "
        f"WR={metric['winrate'] * 100:5.1f}% net={float(metric['net_pnl']):+7.3f} EV={float(metric['ev']):+6.3f} "
        f"med={float(metric['median']):+6.3f} PF={pf_text:>5} bought={float(metric['actual_buy_quote']):7.2f} "
        f"net/100={float(metric['net_per_100_bought']):+6.3f}{retained} "
        f"missWin={float(metric['missed_profit']):+.3f} avoidLoss={float(metric['avoided_loss']):.3f}"
    )


def run(database: Path, root: Path, recent_n: int) -> dict[str, Any]:
    observations, inventory = load_observations(database)
    recent = observations[-recent_n:] if recent_n and len(observations) >= recent_n else observations
    split = max(1, int(len(observations) * 2 / 3))
    development, validation = observations[:split], observations[split:]
    result = {
        "database": str(database),
        "inventory": inventory,
        "cohort": [observation.__dict__ for observation in observations],
        "all_metrics": metric_bundle(observations, observations),
        "recent_n": len(recent),
        "recent_metrics": metric_bundle(recent, observations),
        "scenarios_all": scenarios(observations),
        "scenarios_recent": scenarios(recent),
        "by_bucket": group_metrics(observations, observations, lambda r: r.bucket),
        "recent_by_bucket": group_metrics(recent, recent, lambda r: r.bucket),
        "bucket_spread": bucket_spread_metrics(observations),
        "recent_bucket_spread": bucket_spread_metrics(recent),
        "by_buy_count": group_metrics(observations, observations, lambda r: f"BUY_{r.unique_buy_orders}"),
        "recent_by_buy_count": group_metrics(recent, recent, lambda r: f"BUY_{r.unique_buy_orders}"),
        "by_close_type": group_metrics(observations, observations, lambda r: r.close_type),
        "by_regime": group_metrics(observations, observations, lambda r: r.regime),
        "by_day": group_metrics(observations, observations, lambda r: r.day),
        "by_pair": group_metrics(observations, observations, lambda r: r.pair),
        "recent_by_pair": group_metrics(recent, recent, lambda r: r.pair),
        "by_config_version": group_metrics(observations, observations, lambda r: r.config_version),
        "by_config_signature": group_metrics(observations, observations, lambda r: r.config_signature),
        "proposal_validation": scenario_validate(observations),
        "recent_proposal_validation": scenario_validate(recent),
        "leave_one_coin_out": leave_one_coin_out(observations),
        "recent_leave_one_coin_out": leave_one_coin_out(recent),
        "chronological_split": {
            "development": metric_bundle(development, observations),
            "validation": metric_bundle(validation, observations),
            "development_n": len(development),
            "validation_n": len(validation),
        },
        "bootstrap_ci_all": day_bootstrap_ci(observations),
        "bootstrap_ci_recent": day_bootstrap_ci(recent),
        "external_coverage": external_coverage(database, observations),
        "tradefill_coverage": tradefill_coverage(database, observations),
        "decision_log_coverage": decision_log_coverage(root, observations),
    }
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, default=Path("data/spot_grid_bitget.sqlite"))
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--recent-n", type=int, default=21)
    parser.add_argument("--json-out", type=Path)
    args = parser.parse_args()

    report = run(args.database, args.root, args.recent_n)
    observations = report["inventory"]
    print("SPREAD / VOLUME / BUCKET PROFITABILITY — READ ONLY")
    print(f"database={args.database} total={observations['executors_total']} closed={observations['closed']} "
          f"telemetry={observations['telemetry_rows']} usable={report['all_metrics']['n']}")
    print("period", observations["period_start"], observations["period_end"])
    print("telemetry period", observations["telemetry_period_start"], observations["telemetry_period_end"])
    print("coverage", observations["coverage"])
    print("reconciliation", observations["reconciliation"])
    print("external coverage", report["external_coverage"])
    print("tradefill coverage", report["tradefill_coverage"])
    print("decision log coverage", report["decision_log_coverage"])
    print("\nBASELINES")
    print_metric("ALL usable entry telemetry", report["all_metrics"], show_retained=False)
    print_metric(f"RECENT {report['recent_n']}", report["recent_metrics"])
    print("\nSPREAD CUMULATIVE — ALL / RECENT")
    for key, metric in report["scenarios_all"]["spread_cumulative"].items():
        print_metric(f"ALL {key}", metric)
    for key, metric in report["scenarios_recent"]["spread_cumulative"].items():
        print_metric(f"REC {key}", metric)
    print("\nVOLUME CUMULATIVE — ALL / RECENT")
    for key, metric in report["scenarios_all"]["volume"].items():
        print_metric(f"ALL {key}", metric)
    for key, metric in report["scenarios_recent"]["volume"].items():
        print_metric(f"REC {key}", metric)
    print("\nBUCKET / BUY COUNT / EXIT / REGIME")
    for label, section in (("bucket", "by_bucket"), ("buy", "by_buy_count"),
                           ("exit", "by_close_type"), ("regime", "by_regime")):
        for key, metric in report[section].items():
            print_metric(f"{label}={key}", metric)
    print("\nCHRONOLOGY / CONFIG VERSIONS")
    for key in ("development", "validation"):
        print_metric(key, report["chronological_split"][key])
    for key, metric in report["by_config_version"].items():
        print_metric(f"version={key}", metric)
    print("config signatures", {k[:80]: v["n"] for k, v in report["by_config_signature"].items()})
    print("day EV", {day: values["ev"] for day, values in report["by_day"].items()})
    print("bootstrap all", report["bootstrap_ci_all"])
    print("bootstrap recent", report["bootstrap_ci_recent"])

    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(report, indent=2, sort_keys=True, default=json_default) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
