"""Regression tests for the offline spread, volume and bucket report."""
import json
import sqlite3

import pytest

from multi_coin_grid_pro.tools import analyze_spread_volume_profitability as analysis


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "example.sqlite"
    with sqlite3.connect(path) as db:
        db.execute("""CREATE TABLE Executors (
            id TEXT, timestamp REAL, close_timestamp REAL, close_type INTEGER,
            status INTEGER, controller_id TEXT, config TEXT, custom_info TEXT,
            net_pnl_quote REAL, cum_fees_quote REAL, filled_amount_quote REAL)""")
        db.execute("CREATE TABLE TradeFill (order_id TEXT)")
    return path


def insert(path, i, spread, volume=1_000_000, bucket="L2", pnl=1, pair="AAA-USDT"):
    custom = {
        "entry_risk_bucket": bucket, "entry_bucket_volume_24h_quote": volume,
        "entry_bucket_spread_pct": spread, "entry_bucket_limit_quote": 45,
        "entry_financial_reservation": 40, "entry_effective_buy_cap": 2,
        "realized_pnl_quote": pnl, "realized_fees_quote": 0.02,
        "filled_orders": [{"trade_type": "BUY", "client_order_id": f"buy-{i}",
                           "executed_amount_quote": "20"}],
    }
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO Executors VALUES (?,?,?,?,?,?,?,?,?,?,?)", (
            str(i), i, i + 1, 5, 4, "example", json.dumps({"trading_pair": pair}),
            json.dumps(custom), pnl, 0.02, 20,
        ))


def test_balanced_matches_matrix_in_both_time_splits(database):
    for i, volume in enumerate([750000, 1000000, 999999, 1100000, 800000, 1000000]):
        insert(database, i, "0.08", volume)
    rows, _ = analysis.load_observations(database)
    specs = analysis.scenario_validate(rows)
    balanced = specs["balanced_v1m_s0.08"]
    assert balanced["all"] == analysis.scenarios(rows)["combined"]["v1000000_s0.08"]
    assert [balanced[k]["n"] for k in ("all", "development", "validation")] == [3, 2, 1]
    assert specs["current_v750k_s0.20"]["all"]["n"] == 6


def test_bucket_exclusions_only_within_bucket(database):
    insert(database, 1, "0.08")
    insert(database, 2, "0.080001", pnl=-2)
    insert(database, 3, 0.12, bucket="ILLIQUID", pnl=-100)
    insert(database, 4, 0.05, bucket="ILLIQUID", pnl=100)
    rows, _ = analysis.load_observations(database)
    metric = analysis.bucket_spread_metrics(rows)["L2_s<=0.08%"]
    assert metric["n"] == 1
    assert metric["retained_pct"] == 0.5
    assert metric["avoided_loss"] == 2
    assert metric["missed_profit"] == 0


@pytest.mark.parametrize("value", ["", "NaN", "sNaN", "Infinity", "-Infinity", -0.01, "bad", False])
def test_bad_spread_excluded_and_counted(database, value):
    insert(database, 1, value)
    rows, inventory = analysis.load_observations(database)
    assert rows == []
    assert inventory["reconciliation"]["excluded_invalid_spread"] == 1


@pytest.mark.parametrize("pair", ["AAA-USDT", "AAA-EUR", "AAA-USD", "AAA-USDC"])
def test_recent_denominator_and_valid_zero(database, pair):
    insert(database, 1, "0.12", pnl=-10, pair=pair)
    insert(database, 2, None, pair=pair)
    insert(database, 3, 0, pair=pair)
    insert(database, 4, "0.08", bucket="ILLIQUID", pair=pair)
    before = database.read_bytes()
    result = analysis.run(database, database.parent, 2)
    assert database.read_bytes() == before
    assert result["all_metrics"]["n"] == 3
    assert result["recent_by_bucket"]["L2"]["retained_pct"] == 0.5
    assert result["recent_bucket_spread"]["L2_s<=0.08%"]["retained_pct"] == 1
    assert result["recent_bucket_spread"]["L2_s<=0.08%"]["avoided_loss"] == 0
    assert result["inventory"]["reconciliation"]["excluded_missing_or_open"] == 1
