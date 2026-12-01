import sqlite3
from decimal import Decimal

from tools.analyze_exp003_accumulation import _interval_observations, _source_identity, load_accumulation_records
from tools.evidence.db import RawExecutor


def _database(tmp_path):
    path = tmp_path / "exp003.sqlite"
    connection = sqlite3.connect(path)
    connection.execute(
        'CREATE TABLE "Order" (id TEXT PRIMARY KEY, amount INTEGER, creation_timestamp INTEGER, '
        'last_status TEXT)'
    )
    connection.execute(
        "CREATE TABLE TradeFill (order_id TEXT, timestamp INTEGER, amount INTEGER, price INTEGER, "
        "trade_type TEXT)"
    )
    connection.executemany(
        'INSERT INTO "Order" VALUES (?,?,?,?)',
        [
            ("BUY-1", 2_000_000_000, 1_000_000, "OrderFilled"),
            ("BUY-2", 2_000_000_000, 1_100_000, "OrderFilled"),
            ("OTHER", 5_000_000_000, 1_200_000, "OrderFilled"),
        ],
    )
    connection.executemany(
        "INSERT INTO TradeFill VALUES (?,?,?,?,?)",
        [
            ("BUY-1", 2_000_000, 400_000_000, 100_000_000, "BUY"),
            ("BUY-1", 2_010_000, 600_000_000, 99_000_000, "BUY"),
            ("BUY-2", 2_020_000, 2_000_000_000, 98_000_000, "BUY"),
            ("OTHER", 2_005_000, 5_000_000_000, 500_000_000, "BUY"),
        ],
    )
    connection.commit()
    connection.close()
    return path


def _executor():
    return RawExecutor(
        executor_id="EXEC-1",
        timestamp=1000.0,
        close_timestamp=3000,
        close_type=3,
        status=4,
        controller_id="spot_grid_bitget",
        net_pnl_quote=Decimal("1.25"),
        cum_fees_quote=Decimal("0.03"),
        filled_amount_quote=Decimal("100"),
        config={"trading_pair": "TEST-USDT", "connector_name": "bitget"},
        custom_info={
            "filled_orders": [
                {"client_order_id": "BUY-1", "trade_type": "BUY"},
                {"client_order_id": "BUY-2", "trade_type": "BUY"},
            ],
            "entry_regime": "BULL",
        },
    )


def test_load_accumulation_groups_partial_fills_by_unique_order_id(tmp_path):
    records = load_accumulation_records(
        str(_database(tmp_path)),
        [_executor()],
        {"EXEC-1": "fingerprint"},
    )

    assert len(records) == 1
    record = records[0]
    assert record.unique_buy_order_count == 2
    assert record.buy_fill_event_count == 3
    assert record.partial_order_count == 1
    assert record.multi_fill_order_count == 1
    assert record.missing_buy_order_count == 0
    assert [order.order_id for order in record.orders] == ["BUY-1", "BUY-2"]
    assert record.orders[0].fill_event_count == 2
    assert record.orders[0].executed_amount_base == Decimal("10")
    assert record.orders[0].executed_quote == Decimal("9.94")
    assert record.total_buy_exposure_quote == Decimal("29.54")


def test_first_fill_interval_uses_unique_order_not_partial_fill_event(tmp_path):
    record = load_accumulation_records(
        str(_database(tmp_path)),
        [_executor()],
        {"EXEC-1": "fingerprint"},
    )[0]

    assert record.orders[0].first_fill_timestamp == 2000.0
    assert record.orders[1].first_fill_timestamp == 2020.0
    assert record.orders[1].first_fill_timestamp - record.orders[0].first_fill_timestamp == 20
    assert record.orders[0].exposure_quote_at_first_fill == Decimal("4")
    assert record.orders[1].exposure_quote_at_first_fill == Decimal("29.54")
    assert record.orders[0].first_fill_price == Decimal("1")
    assert record.orders[1].first_fill_price == Decimal("0.98")
    observations = _interval_observations(record)
    assert observations[1]["interval_sec"] == 20
    assert observations[1]["price_change_pct"] == Decimal("-2.00")
    assert observations[1]["cumulative_exposure_quote"] == Decimal("29.54")


def test_unowned_fill_does_not_enter_executor_metrics(tmp_path):
    record = load_accumulation_records(
        str(_database(tmp_path)),
        [_executor()],
        {"EXEC-1": "fingerprint"},
    )[0]

    assert record.unique_buy_order_count == 2
    assert record.buy_fill_event_count == 3
    assert all(order.order_id != "OTHER" for order in record.orders)


def test_source_identity_records_database_and_wal_hashes(tmp_path):
    path = _database(tmp_path)
    identity = _source_identity(str(path))

    assert len(identity["database"]["sha256"]) == 64
    assert identity["database"]["bytes"] > 0
    assert identity["wal"]["sha256"] is None
    assert len(identity["combined_sha256"]) == 64
