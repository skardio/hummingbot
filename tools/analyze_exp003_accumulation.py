#!/usr/bin/env python3
"""Read-only EXP-003 accumulation-speed analysis for spot executor fills."""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from statistics import median
from typing import Any, Mapping, Sequence

from tools.evidence.bootstrap import block_bootstrap_mean
from tools.evidence.classify import extract_facts
from tools.evidence.db import (
    SCALE_AMOUNT,
    SCALE_PRICE,
    RawExecutor,
    execute_read,
    load_closed_executors,
    read_only_connection,
)
from tools.evidence.fingerprint import fingerprint_config
from tools.evidence.policy import DEFAULT_POLICY_PATH, load_policy
from tools.evidence.reconcile import leg_identity_residual

DEFAULT_HORIZONS = (5, 15, 30, 60, 120, 300)
STOP_LOSS_TYPES = {2}


@dataclass(frozen=True)
class BuyOrderObservation:
    order_id: str
    first_fill_timestamp: float
    last_fill_timestamp: float
    fill_event_count: int
    order_amount_base: Decimal
    executed_amount_base: Decimal
    executed_quote: Decimal
    first_fill_price: Decimal
    average_price: Decimal
    partial: bool
    multi_fill: bool
    exposure_quote_at_first_fill: Decimal = Decimal()


@dataclass(frozen=True)
class AccumulationExecutor:
    executor_id: str
    close_timestamp: int
    trading_pair: str
    entry_regime: str
    fingerprint: str
    close_type: int | None
    net_pnl_quote: Decimal
    fees_quote: Decimal
    unique_buy_order_count: int
    buy_fill_event_count: int
    partial_order_count: int
    multi_fill_order_count: int
    missing_buy_order_count: int
    total_buy_exposure_quote: Decimal
    orders: tuple[BuyOrderObservation, ...]

    @property
    def is_stop_loss(self) -> bool:
        return self.close_type in STOP_LOSS_TYPES

    @property
    def day_key(self) -> str:
        return datetime.fromtimestamp(self.close_timestamp, timezone.utc).strftime("%Y-%m-%d")


def _decimal(value: Any) -> Decimal:
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value or 0))


def _file_identity(path: str) -> dict[str, Any]:
    result: dict[str, Any] = {"path": path}
    digest = hashlib.sha256()
    file_path = Path(path)
    if not file_path.exists():
        result["sha256"] = None
        result["bytes"] = None
        return result
    with file_path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    result["sha256"] = digest.hexdigest()
    result["bytes"] = file_path.stat().st_size
    return result


def _source_identity(database: str) -> dict[str, Any]:
    db = _file_identity(database)
    wal = _file_identity(f"{database}-wal")
    payload = json.dumps([db, wal], sort_keys=True, separators=(",", ":"))
    return {
        "database": db,
        "wal": wal,
        "combined_sha256": hashlib.sha256(payload.encode()).hexdigest(),
    }


def _buy_order_ids(executor: RawExecutor) -> set[str]:
    order_ids: set[str] = set()
    for key in ("filled_orders", "held_position_orders"):
        for payload in executor.custom_info.get(key) or []:
            if not isinstance(payload, Mapping):
                continue
            if str(payload.get("trade_type", "")).upper() != "BUY":
                continue
            order_id = payload.get("client_order_id")
            if order_id:
                order_ids.add(str(order_id))
    return order_ids


def load_accumulation_records(
    database: str,
    executors: Sequence[RawExecutor],
    fingerprints: Mapping[str, str],
) -> list[AccumulationExecutor]:
    """Load exact per-executor BUY fills through owned client order IDs."""
    records: list[AccumulationExecutor] = []
    with read_only_connection(database) as connection:
        for executor in executors:
            order_ids = sorted(_buy_order_ids(executor))
            if not order_ids:
                continue
            placeholders = ",".join("?" for _ in order_ids)
            rows = execute_read(
                connection,
                "SELECT f.order_id, f.timestamp, f.amount, f.price, "
                "o.amount AS order_amount, o.creation_timestamp, o.last_status "
                "FROM TradeFill f LEFT JOIN \"Order\" o ON o.id=f.order_id "
                f"WHERE f.trade_type='BUY' AND f.order_id IN ({placeholders}) "
                "ORDER BY f.timestamp, f.order_id",
                order_ids,
            )
            grouped: dict[str, list[Any]] = defaultdict(list)
            for row in rows:
                grouped[str(row["order_id"])].append(row)

            observations: list[BuyOrderObservation] = []
            fill_timeline: list[tuple[float, str, Decimal]] = []
            for order_id in sorted(grouped):
                fills = grouped[order_id]
                amount = sum((_decimal(row["amount"]) / SCALE_AMOUNT for row in fills), Decimal())
                quote = sum(
                    (
                        _decimal(row["amount"]) / SCALE_AMOUNT
                        * _decimal(row["price"]) / SCALE_PRICE
                        for row in fills
                    ),
                    Decimal(),
                )
                order_amount = _decimal(fills[0]["order_amount"]) / SCALE_AMOUNT
                average_price = quote / amount if amount else Decimal()
                first_fill = min(
                    fills,
                    key=lambda row: (int(row["timestamp"]), str(row["order_id"])),
                )
                first_fill_price = _decimal(first_fill["price"]) / SCALE_PRICE
                partial = amount < order_amount
                for fill in fills:
                    fill_quote = (
                        _decimal(fill["amount"]) / SCALE_AMOUNT
                        * _decimal(fill["price"]) / SCALE_PRICE
                    )
                    fill_timeline.append((int(fill["timestamp"]) / 1000, order_id, fill_quote))
                observations.append(
                    BuyOrderObservation(
                        order_id=order_id,
                        first_fill_timestamp=min(int(row["timestamp"]) / 1000 for row in fills),
                        last_fill_timestamp=max(int(row["timestamp"]) / 1000 for row in fills),
                        fill_event_count=len(fills),
                        order_amount_base=order_amount,
                        executed_amount_base=amount,
                        executed_quote=quote,
                        first_fill_price=first_fill_price,
                        average_price=average_price,
                        partial=partial,
                        multi_fill=len(fills) > 1,
                    )
                )
            observations.sort(key=lambda item: (item.first_fill_timestamp, item.order_id))
            fill_timeline.sort(key=lambda item: (item[0], item[1]))
            exposure = Decimal()
            exposure_by_order: dict[str, Decimal] = {}
            timeline_index = 0
            for order in observations:
                while (
                    timeline_index < len(fill_timeline)
                    and fill_timeline[timeline_index][0] <= order.first_fill_timestamp
                ):
                    exposure += fill_timeline[timeline_index][2]
                    timeline_index += 1
                exposure_by_order[order.order_id] = exposure
            observations = tuple(
                BuyOrderObservation(
                    **{
                        **asdict(observation),
                        "exposure_quote_at_first_fill": exposure_by_order[observation.order_id],
                    }
                )
                for observation in observations
            )
            records.append(
                AccumulationExecutor(
                    executor_id=executor.executor_id,
                    close_timestamp=executor.close_timestamp or 0,
                    trading_pair=executor.trading_pair,
                    entry_regime=str(executor.custom_info.get("entry_regime") or "UNKNOWN"),
                    fingerprint=fingerprints[executor.executor_id],
                    close_type=executor.close_type,
                    net_pnl_quote=executor.net_pnl_quote,
                    fees_quote=executor.cum_fees_quote,
                    unique_buy_order_count=len(observations),
                    buy_fill_event_count=sum(order.fill_event_count for order in observations),
                    partial_order_count=sum(order.partial for order in observations),
                    multi_fill_order_count=sum(order.multi_fill for order in observations),
                    missing_buy_order_count=len(order_ids) - len(grouped),
                    total_buy_exposure_quote=sum(
                        (order.executed_quote for order in observations), Decimal()
                    ),
                    orders=observations,
                )
            )
    return records


def _metrics(records: Sequence[AccumulationExecutor]) -> dict[str, Any]:
    pnls = [record.net_pnl_quote for record in records]
    winners = [value for value in pnls if value > 0]
    losers = [-value for value in pnls if value < 0]
    loss_total = sum(losers, Decimal())
    return {
        "n": len(records),
        "win_rate": float(Decimal(len(winners)) / Decimal(len(records))) if records else None,
        "net_pnl": str(sum(pnls, Decimal())),
        "fees": str(sum((record.fees_quote for record in records), Decimal())),
        "gross_pnl": str(sum((record.net_pnl_quote + record.fees_quote for record in records), Decimal())),
        "expectancy": str(sum(pnls, Decimal()) / Decimal(len(records))) if records else None,
        "profit_factor": str(sum(winners, Decimal()) / loss_total) if loss_total else None,
        "avg_win": str(sum(winners, Decimal()) / Decimal(len(winners))) if winners else None,
        "avg_loss": str(-sum(losers, Decimal()) / Decimal(len(losers))) if losers else None,
        "median_pnl": str(median(pnls)) if pnls else None,
        "stop_loss_rate": (
            sum(record.is_stop_loss for record in records) / len(records) if records else None
        ),
        "unique_buy_orders": sum(record.unique_buy_order_count for record in records),
        "buy_fill_events": sum(record.buy_fill_event_count for record in records),
        "partial_orders": sum(record.partial_order_count for record in records),
        "multi_fill_orders": sum(record.multi_fill_order_count for record in records),
        "missing_buy_orders": sum(record.missing_buy_order_count for record in records),
    }


def _interval_observations(record: AccumulationExecutor) -> list[dict[str, Any]]:
    observations: list[dict[str, Any]] = []
    for index, order in enumerate(record.orders):
        previous = record.orders[index - 1] if index else None
        observations.append(
            {
                "order_number": index + 1,
                "interval_sec": (
                    order.first_fill_timestamp - previous.first_fill_timestamp
                    if previous is not None else None
                ),
                "price_change_pct": (
                    (order.first_fill_price / previous.first_fill_price - Decimal(1)) * Decimal(100)
                    if previous is not None and previous.first_fill_price else None
                ),
                "cumulative_exposure_quote": order.exposure_quote_at_first_fill,
                "cumulative_exposure_fraction": (
                    order.exposure_quote_at_first_fill / record.total_buy_exposure_quote
                    if record.total_buy_exposure_quote else None
                ),
            }
        )
    return observations


def _bucket_reports(
    records: Sequence[AccumulationExecutor],
    horizons: Sequence[int],
) -> dict[str, Any]:
    by_executor = {record.executor_id: _interval_observations(record) for record in records}
    exposure_fractions = [
        observation["cumulative_exposure_fraction"]
        for observations in by_executor.values()
        for observation in observations
        if observation["order_number"] >= 2 and observation["cumulative_exposure_fraction"] is not None
    ]
    high_exposure_cut = median(exposure_fractions) if exposure_fractions else Decimal("1")
    result: dict[str, Any] = {"high_exposure_cut": str(high_exposure_cut), "horizons": {}}

    for horizon in horizons:
        buckets: dict[str, list[AccumulationExecutor]] = defaultdict(list)
        for record in records:
            observations = [item for item in by_executor[record.executor_id] if item["interval_sec"] is not None]
            if not observations:
                continue
            for order_no in (2, 3):
                candidates = [item for item in observations if item["order_number"] == order_no]
                if not candidates:
                    continue
                point = candidates[0]
                fast = point["interval_sec"] <= horizon
                buckets[f"order_{order_no}_{'fast' if fast else 'slow'}"].append(record)
                if fast:
                    move = "down" if point["price_change_pct"] < 0 else "flat_up"
                    exposure = (
                        "high_exposure"
                        if point["cumulative_exposure_fraction"] >= high_exposure_cut
                        else "low_exposure"
                    )
                    buckets[f"order_{order_no}_fast_{move}_{exposure}"].append(record)
        result["horizons"][str(horizon)] = {
            name: _metrics(items) for name, items in sorted(buckets.items())
        }
    return result


def _speed_bucket_members(
    records: Sequence[AccumulationExecutor],
    horizon: int,
) -> dict[str, list[AccumulationExecutor]]:
    buckets: dict[str, list[AccumulationExecutor]] = defaultdict(list)
    for record in records:
        observations = _interval_observations(record)
        for order_no in (2, 3):
            point = next(
                (item for item in observations if item["order_number"] == order_no),
                None,
            )
            if point is None or point["interval_sec"] is None:
                continue
            fast = point["interval_sec"] <= horizon
            buckets[f"order_{order_no}_{'fast' if fast else 'slow'}"].append(record)
    return buckets


def _bootstrap_metrics(
    records: Sequence[AccumulationExecutor],
    n_resamples: int,
    confidence: float,
    seed: int,
) -> dict[str, Any]:
    def group(key):
        values: dict[str, list[Decimal]] = defaultdict(list)
        for record in records:
            values[key(record)].append(record.net_pnl_quote)
        return values

    results = {}
    for name, values in (
        ("day", group(lambda record: record.day_key)),
        ("pair", group(lambda record: record.trading_pair)),
    ):
        result = block_bootstrap_mean(
            values,
            n_resamples=n_resamples,
            confidence_level=confidence,
            seed=seed + (1 if name == "pair" else 0),
            method=f"block_bootstrap_{name}",
        )
        results[name] = asdict(result)
    return results


def _accounting_quality(
    executors: Sequence[RawExecutor],
    records: Sequence[AccumulationExecutor],
    residual_rel: Decimal,
    residual_abs: Decimal,
) -> dict[str, Any]:
    record_ids = {record.executor_id for record in records}
    selected = [executor for executor in executors if executor.executor_id in record_ids]
    net_pnl = sum((executor.net_pnl_quote for executor in selected), Decimal())
    fees = sum((executor.cum_fees_quote for executor in selected), Decimal())
    buy_base_fees_quote = sum(
        (
            extract_facts(executor.custom_info).buy_base_fees_quote
            for executor in selected
        ),
        Decimal(),
    )
    buy_quote = sum(
        (_decimal(executor.custom_info.get("realized_buy_size_quote")) for executor in selected),
        Decimal(),
    )
    sell_quote = sum(
        (_decimal(executor.custom_info.get("realized_sell_size_quote")) for executor in selected),
        Decimal(),
    )
    residual = leg_identity_residual(
        net_pnl, buy_quote, sell_quote, fees, buy_base_fees_quote
    )
    limit = max(residual_rel * abs(net_pnl), residual_abs)
    return {
        "net_pnl": str(net_pnl),
        "buy_quote": str(buy_quote),
        "sell_quote": str(sell_quote),
        "fees": str(fees),
        "buy_base_fees_quote": str(buy_base_fees_quote),
        "leg_identity_residual": str(residual),
        "leg_identity_limit": str(limit),
        "leg_identity_passed": abs(residual) <= limit,
    }


def build_report(
    database: str,
    *,
    controller_id: str,
    period_start: int | None,
    period_end: int | None,
    latest_executors: int | None,
    fingerprint: str | None,
    min_unique_buys: int,
    horizons: Sequence[int],
    n_resamples: int,
    confidence: float,
    seed: int,
) -> dict[str, Any]:
    policy = load_policy(DEFAULT_POLICY_PATH)
    executors = load_closed_executors(
        database,
        controller_id=controller_id,
        period_start=period_start,
        period_end=period_end,
    )
    fingerprints = {
        executor.executor_id: fingerprint_config(executor.config, policy).short
        for executor in executors
    }
    if fingerprint:
        executors = [executor for executor in executors if fingerprints[executor.executor_id] == fingerprint]
    if latest_executors:
        executors = executors[-latest_executors:]

    records = load_accumulation_records(database, executors, fingerprints)
    records = [record for record in records if record.unique_buy_order_count >= min_unique_buys]
    groups: dict[str, list[AccumulationExecutor]] = defaultdict(list)
    for record in records:
        groups[record.fingerprint].append(record)

    report_groups = {}
    for key, values in sorted(groups.items(), key=lambda item: (-len(item[1]), item[0])):
        report_groups[key] = {
            "metrics": _metrics(values),
            "buckets": _bucket_reports(values, horizons),
            "bootstrap": _bootstrap_metrics(values, n_resamples, confidence, seed),
            "bucket_bootstrap": {
                str(horizon): {
                    name: _bootstrap_metrics(bucket, n_resamples, confidence, seed)
                    for name, bucket in _speed_bucket_members(values, horizon).items()
                }
                for horizon in horizons
            },
            "close_types": {
                str(close_type): sum(record.close_type == close_type for record in values)
                for close_type in sorted({record.close_type for record in values}, key=lambda x: x or 0)
            },
        }

    return {
        "schema": "exp003-accumulation-v1",
        "database": database,
        "source_identity": _source_identity(database),
        "controller_id": controller_id,
        "period_start": period_start,
        "period_end": period_end,
        "latest_executors": latest_executors,
        "fingerprint_filter": fingerprint,
        "min_unique_buys": min_unique_buys,
        "horizons_sec": list(horizons),
        "selected_closed_executors": len(executors),
        "records": len(records),
        "ownership": {
            "unique_referenced_order_ids": sum(record.unique_buy_order_count for record in records),
            "owned_tradefill_rows": sum(record.buy_fill_event_count for record in records),
        },
        "accounting_quality": _accounting_quality(
            executors,
            records,
            policy.decimal("data_integrity.reconciliation_residual_rel"),
            policy.decimal("data_integrity.reconciliation_residual_abs"),
        ),
        "overall": {
            "metrics": _metrics(records),
            "buckets": _bucket_reports(records, horizons),
            "bootstrap": _bootstrap_metrics(records, n_resamples, confidence, seed),
            "bucket_bootstrap": {
                str(horizon): {
                    name: _bootstrap_metrics(bucket, n_resamples, confidence, seed)
                    for name, bucket in _speed_bucket_members(records, horizon).items()
                }
                for horizon in horizons
            },
        },
        "groups": report_groups,
        "executors": [
            {
                **asdict(record),
                "orders": [asdict(order) for order in record.orders],
            }
            for record in sorted(records, key=lambda item: item.close_timestamp)
        ],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", default="data/spot_grid_bitget.sqlite")
    parser.add_argument("--controller-id", default="spot_grid_bitget")
    parser.add_argument("--period-start", type=int)
    parser.add_argument("--period-end", type=int)
    parser.add_argument("--latest-executors", type=int)
    parser.add_argument("--fingerprint")
    parser.add_argument("--min-unique-buys", type=int, default=2)
    parser.add_argument("--horizons", default=",".join(str(v) for v in DEFAULT_HORIZONS))
    parser.add_argument("--bootstrap-resamples", type=int, default=5000)
    parser.add_argument("--confidence", type=float, default=0.95)
    parser.add_argument("--seed", type=int, default=20261201)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    report = build_report(
        args.database,
        controller_id=args.controller_id,
        period_start=args.period_start,
        period_end=args.period_end,
        latest_executors=args.latest_executors,
        fingerprint=args.fingerprint,
        min_unique_buys=args.min_unique_buys,
        horizons=tuple(int(item) for item in args.horizons.split(",")),
        n_resamples=args.bootstrap_resamples,
        confidence=args.confidence,
        seed=args.seed,
    )
    if args.json:
        print(json.dumps(report, indent=2, default=str, sort_keys=True))
    else:
        print(json.dumps({
            key: value for key, value in report.items() if key != "executors"
        }, indent=2, default=str, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
