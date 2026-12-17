#!/usr/bin/env python3
import argparse
import asyncio
import fcntl
import hashlib
import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
from copy import deepcopy
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any
from urllib.request import Request, urlopen

from ruamel.yaml import YAML

TEST_DIR = Path(__file__).resolve().parent
REPO_ROOT = TEST_DIR.parents[1]
RUNTIME_ROOT = TEST_DIR / "runtime"
CONFIG_SOURCE = TEST_DIR / "pmm_bitget_btc_48h.yml"
MANIFEST_SOURCE = TEST_DIR / "test_config.yml"
PAPER_PASSWORD = "pmm-paper-only"
BITGET_API = "https://api.bitget.com/api/v2/spot"
SUPPORTED_PAIRS = ("BTC-USDT", "ETH-USDT", "SOL-USDT", "XRP-USDT", "DOGE-USDT")
PING_PONG_VARIANTS = ("enabled", "disabled")
MAX_PAPER_INSTANCES = 10
ESTIMATED_RSS_MIB = 320
MEMORY_RESERVE_MIB = 1024
GRID_RUNTIME_ROOT = TEST_DIR / "grid_runtime"
GRID_CONFIG_SOURCE = (
    REPO_ROOT / "multi_coin_grid_pro" / "spot_bitget" / "config" / "spot_grid_bitget.yaml"
)
GRID_BUY_CAPS = (4, 3, 2)
GRID_ESTIMATED_RSS_MIB = 900
GRID_MEMORY_RESERVE_MIB = 1024

sys.path.insert(0, str(REPO_ROOT))
sys.path.append(str(REPO_ROOT / "bin"))


def load_yaml(path: Path) -> dict[str, Any]:
    yaml = YAML(typ="safe")
    with path.open(encoding="utf-8") as stream:
        data = yaml.load(stream)
    return dict(data or {})


def write_yaml(path: Path, data: dict[str, Any]) -> None:
    yaml = YAML(typ="safe")
    yaml.default_flow_style = False
    with path.open("w", encoding="utf-8") as stream:
        yaml.dump(data, stream)


def write_json(path: Path, data: dict[str, Any]) -> None:
    temporary_path = path.with_suffix(f"{path.suffix}.tmp")
    with temporary_path.open("w", encoding="utf-8") as stream:
        json.dump(data, stream, indent=2, sort_keys=True)
    temporary_path.replace(path)


def read_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    with path.open(encoding="utf-8") as stream:
        return dict(json.load(stream))


def canonical_hash(payload: dict[str, Any]) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def git_sha() -> str:
    result = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def fetch_json(path: str) -> dict[str, Any]:
    request = Request(f"{BITGET_API}/{path}", headers={"User-Agent": "hummingbot-paper-test"})
    with urlopen(request, timeout=15) as response:
        payload = json.load(response)
    if payload.get("code") != "00000":
        raise RuntimeError(f"Bitget API rejected {path}: {payload.get('msg', 'unknown error')}")
    return payload


def instance_id(pair: str, ping_pong: str) -> str:
    base_asset = pair.split("-", 1)[0].lower()
    return f"pmm_bitget_{base_asset}_pingpong_{ping_pong}_48h"


def runtime_dir(pair: str, ping_pong: str) -> Path:
    return RUNTIME_ROOT / instance_id(pair, ping_pong)


def strategy_file_name(pair: str, ping_pong: str) -> str:
    return f"{instance_id(pair, ping_pong)}.yml"


def grid_instance_id(buy_cap: int) -> str:
    return f"bitget_grid_cap{buy_cap}_paper"


def grid_runtime_dir(buy_cap: int) -> Path:
    return GRID_RUNTIME_ROOT / grid_instance_id(buy_cap)


def grid_config_file(buy_cap: int) -> Path:
    return grid_runtime_dir(buy_cap) / "conf" / "spot_grid_bitget.yaml"


def process_start_ticks(pid: int) -> int:
    try:
        fields = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8").split()
        return int(fields[21])
    except (FileNotFoundError, IndexError, ValueError, PermissionError):
        return 0


def state_process_running(state: dict[str, Any]) -> bool:
    pid = int(state.get("pid", 0))
    start_ticks = int(state.get("process_start_ticks", 0))
    if pid <= 0 or start_ticks <= 0 or process_start_ticks(pid) != start_ticks:
        return False
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, PermissionError):
        return False
    return True


def runtime_state(root: Path) -> dict[str, Any]:
    return read_json(root / "run_state.json")


def running_instances() -> list[tuple[str, dict[str, Any], Path]]:
    running: list[tuple[str, dict[str, Any], Path]] = []
    if not RUNTIME_ROOT.exists():
        return running
    for root in sorted(path for path in RUNTIME_ROOT.iterdir() if path.is_dir()):
        state = runtime_state(root)
        if state_process_running(state):
            running.append((root.name, state, root))
    return running


def available_memory_mib() -> int:
    for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
        if line.startswith("MemAvailable:"):
            return int(line.split()[1]) // 1024
    raise RuntimeError("Unable to read MemAvailable from /proc/meminfo.")


def database_fill_count(root: Path) -> int:
    database = root / "data" / f"{root.name}.sqlite"
    if not database.exists():
        return 0
    connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
    try:
        return int(connection.execute("SELECT COUNT(*) FROM TradeFill").fetchone()[0])
    except sqlite3.OperationalError:
        return 0
    finally:
        connection.close()


def grid_database_fill_count(root: Path) -> int:
    database = root / "data" / "spot_grid_bitget.sqlite"
    if not database.exists():
        return 0
    connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
    try:
        return int(connection.execute("SELECT COUNT(*) FROM TradeFill").fetchone()[0])
    except sqlite3.OperationalError:
        return 0
    finally:
        connection.close()


def check_start_capacity() -> None:
    active = running_instances()
    if len(active) >= MAX_PAPER_INSTANCES:
        raise RuntimeError(
            f"PMM capacity reached: {len(active)}/{MAX_PAPER_INSTANCES} paper instances are running."
        )
    available_mib = available_memory_mib()
    required_mib = ESTIMATED_RSS_MIB + MEMORY_RESERVE_MIB
    if available_mib < required_mib:
        raise RuntimeError(
            f"Insufficient reserve to start another PMM process: {available_mib} MiB available, "
            f"{required_mib} MiB required ({ESTIMATED_RSS_MIB} process + "
            f"{MEMORY_RESERVE_MIB} reserve)."
        )


def prepare_runtime(pair: str, ping_pong: str) -> dict[str, Any]:
    manifest = load_yaml(MANIFEST_SOURCE)
    strategy_source = load_yaml(CONFIG_SOURCE)
    expected_exchange = "bitget_paper_trade"
    root = runtime_dir(pair, ping_pong)
    state = runtime_state(root)

    if state_process_running(state):
        raise RuntimeError(f"{root.name} is already running as PID {state['pid']}.")
    existing_fills = database_fill_count(root)
    if existing_fills:
        raise RuntimeError(
            f"{root.name} already contains {existing_fills} fills; archive that runtime before "
            "preparing or starting it again."
        )
    if manifest.get("exchange") != expected_exchange or strategy_source.get("exchange") != expected_exchange:
        raise RuntimeError("Both source configs must use bitget_paper_trade; refusing to start.")

    symbol_code = pair.replace("-", "")
    symbol_payload = fetch_json(f"public/symbols?symbol={symbol_code}")
    ticker_payload = fetch_json(f"market/tickers?symbol={symbol_code}")
    if len(symbol_payload.get("data", [])) != 1 or len(ticker_payload.get("data", [])) != 1:
        raise RuntimeError(f"Bitget returned incomplete metadata for {pair}.")
    symbol = symbol_payload["data"][0]
    ticker = ticker_payload["data"][0]
    if symbol.get("status") != "online":
        raise RuntimeError(f"Bitget reports {pair} as unavailable.")
    if symbol.get("baseCoin") != pair.split("-")[0] or symbol.get("quoteCoin") != "USDT":
        raise RuntimeError(f"Bitget symbol metadata does not match {pair}.")

    bid = Decimal(ticker["bidPr"])
    ask = Decimal(ticker["askPr"])
    if bid <= 0 or ask <= 0 or ask < bid:
        raise RuntimeError(f"Bitget returned an invalid {pair} bid/ask.")
    midpoint = (bid + ask) / Decimal("2")
    quantity_quantum = Decimal("1").scaleb(-int(symbol["quantityPrecision"]))
    base_value_quote = Decimal(str(manifest["paper_base_value_quote"]))
    target_notional = Decimal(str(manifest["target_order_notional_quote"]))
    paper_base_balance = (base_value_quote / midpoint).quantize(
        Decimal("0.00000001"), rounding=ROUND_HALF_UP
    )
    order_amount = (
        target_notional / midpoint / quantity_quantum
    ).quantize(Decimal("1"), rounding=ROUND_HALF_UP) * quantity_quantum
    min_notional = Decimal(symbol["minTradeUSDT"])
    configured_notional = order_amount * midpoint
    if order_amount < quantity_quantum or configured_notional < min_notional:
        raise RuntimeError(
            f"{pair} PMM order {order_amount} base / {configured_notional} USDT is below "
            f"the exchange minimum {quantity_quantum} base / {min_notional} USDT."
        )

    runtime_conf = root / "conf"
    runtime_strategies = runtime_conf / "strategies"
    for directory in (
        runtime_conf,
        runtime_strategies,
        runtime_conf / "connectors",
        runtime_conf / "scripts",
        runtime_conf / "controllers",
        root / "data",
        root / "logs",
    ):
        directory.mkdir(parents=True, exist_ok=True)

    strategy_name = strategy_file_name(pair, ping_pong)
    strategy = strategy_source.copy()
    strategy["exchange"] = expected_exchange
    strategy["market"] = pair
    strategy["ping_pong_enabled"] = ping_pong == "enabled"
    strategy["order_amount"] = float(order_amount)
    write_yaml(runtime_strategies / strategy_name, strategy)

    base_asset = pair.split("-", 1)[0]
    quote_balance = Decimal(str(manifest["paper_quote_balance"]))
    write_yaml(
        runtime_conf / "conf_client.yml",
        {
            "rate_limits_share_pct": 5.0,
            "paper_trade": {
                "paper_trade_exchanges": ["bitget"],
                "paper_trade_account_balance": {
                    base_asset: float(paper_base_balance),
                    "USDT": float(quote_balance),
                },
            },
            "market_data_collection": {
                "market_data_collection_enabled": True,
                "market_data_collection_interval": 30,
                "market_data_collection_depth": 20,
            },
        },
    )

    maker_fee_rate = Decimal(symbol["makerFeeRate"])
    taker_fee_rate = Decimal(symbol["takerFeeRate"])
    write_yaml(
        runtime_conf / "conf_fee_overrides.yml",
        {
            "template_version": 14,
            "bitget_maker_percent_fee": float(maker_fee_rate * 100),
            "bitget_taker_percent_fee": float(taker_fee_rate * 100),
        },
    )

    summary = {
        "instance_id": root.name,
        "pair": pair,
        "base_asset": base_asset,
        "ping_pong_enabled": ping_pong == "enabled",
        "strategy_file": strategy_name,
        "bid": bid,
        "ask": ask,
        "midpoint": midpoint,
        "order_amount_base": order_amount,
        "configured_order_notional_quote": configured_notional,
        "paper_base_balance": paper_base_balance,
        "paper_quote_balance": quote_balance,
        "paper_total_quote": quote_balance + paper_base_balance * midpoint,
        "maker_fee_rate": maker_fee_rate,
        "taker_fee_rate": taker_fee_rate,
        "minimum_order_size": quantity_quantum,
        "minimum_notional_quote": min_notional,
        "prepared_at": time.time(),
        "runtime_root": str(root),
    }
    serializable_summary = {
        key: str(value) if isinstance(value, Decimal) else value
        for key, value in summary.items()
    }
    write_json(root / "run_manifest.json", serializable_summary)
    return summary


def patch_hummingbot_paths(root: Path) -> None:
    import hummingbot
    from hummingbot.client import settings

    hummingbot.set_prefix_path(str(root))
    hummingbot.set_data_path(str(root / "data"))

    conf_dir = root / "conf"
    settings.CONF_DIR_PATH = conf_dir
    settings.CLIENT_CONFIG_PATH = conf_dir / "conf_client.yml"
    settings.TRADE_FEES_CONFIG_PATH = conf_dir / "conf_fee_overrides.yml"
    settings.STRATEGIES_CONF_DIR_PATH = conf_dir / "strategies"
    settings.CONNECTORS_CONF_DIR_PATH = conf_dir / "connectors"
    settings.SCRIPT_STRATEGY_CONF_DIR_PATH = conf_dir / "scripts"
    settings.CONTROLLERS_CONF_DIR_PATH = conf_dir / "controllers"
    settings.DEFAULT_LOG_FILE_PATH = root / "logs"
    settings.GATEWAY_SSL_CONF_FILE = conf_dir / "ssl.yml"
    settings.GATEAWAY_CA_CERT_PATH = conf_dir / "ca_cert.pem"
    settings.GATEAWAY_CLIENT_CERT_PATH = conf_dir / "client_cert.pem"
    settings.GATEAWAY_CLIENT_KEY_PATH = conf_dir / "client_key.pem"


async def validate_runtime(summary: dict[str, Any]) -> None:
    from hummingbot.client.config.config_crypt import ETHKeyFileSecretManger, store_password_verification
    from hummingbot.client.config.config_helpers import (
        create_yml_files_legacy,
        load_client_config_map_from_file,
        read_system_configs_from_yml,
    )
    from hummingbot.client.config.security import Security
    from hummingbot.client.config.trade_fee_schema_loader import TradeFeeSchemaLoader
    from hummingbot.client.settings import STRATEGIES_CONF_DIR_PATH, AllConnectorSettings

    client_config = load_client_config_map_from_file()
    secrets_manager = ETHKeyFileSecretManger(PAPER_PASSWORD)
    if Security.new_password_required():
        store_password_verification(secrets_manager)
    if not Security.login(secrets_manager):
        raise RuntimeError("Unable to unlock the isolated paper-test configuration.")

    await Security.wait_til_decryption_done()
    await create_yml_files_legacy()
    await read_system_configs_from_yml()
    AllConnectorSettings.initialize_paper_trade_settings(
        client_config.paper_trade.paper_trade_exchanges
    )

    strategy = load_yaml(STRATEGIES_CONF_DIR_PATH / summary["strategy_file"])
    required_values = {
        "strategy": "pure_market_making",
        "exchange": "bitget_paper_trade",
        "market": summary["pair"],
        "bid_spread": 0.25,
        "ask_spread": 0.25,
        "order_levels": 1,
        "inventory_skew_enabled": True,
        "inventory_target_base_pct": 50,
        "ping_pong_enabled": summary["ping_pong_enabled"],
        "add_transaction_costs": True,
    }
    for key, expected in required_values.items():
        if strategy.get(key) != expected:
            raise RuntimeError(f"Unexpected {key} for {summary['instance_id']}.")
    if "bitget_paper_trade" not in AllConnectorSettings.get_connector_settings():
        raise RuntimeError("Bitget paper-trade compatibility is unavailable.")

    connector_settings = AllConnectorSettings.get_connector_settings()
    for connector_name in ("bitget", "bitget_paper_trade"):
        setting = connector_settings[connector_name]
        fee_schema = deepcopy(setting.trade_fee_schema)
        fee_schema.maker_percent_fee_decimal = summary["maker_fee_rate"]
        fee_schema.taker_percent_fee_decimal = summary["taker_fee_rate"]
        fee_schema.validate_schema()
        connector_settings[connector_name] = setting._replace(trade_fee_schema=fee_schema)

    fee_schema = TradeFeeSchemaLoader.configured_schema_for_exchange("bitget")
    if fee_schema.maker_percent_fee_decimal != summary["maker_fee_rate"]:
        raise RuntimeError("The isolated Bitget maker-fee override was not applied.")


def print_summary(summary: dict[str, Any]) -> None:
    print("\nPure Market Making paper-test preflight")
    print(f"  Instance: {summary['instance_id']}")
    print("  Connector: bitget_paper_trade")
    print(f"  Pair: {summary['pair']}")
    print(f"  Ping-pong: {'enabled' if summary['ping_pong_enabled'] else 'disabled'}")
    print(f"  Midpoint: {summary['midpoint']:.8f} USDT")
    print(f"  Paper balance: {summary['paper_quote_balance']:.2f} USDT + "
          f"{summary['paper_base_balance']:.8f} {summary['base_asset']}")
    print(f"  Order: {summary['order_amount_base']:.8f} {summary['base_asset']} "
          f"(~{summary['configured_order_notional_quote']:.2f} USDT)")
    print(f"  Maker/taker fee: {summary['maker_fee_rate']:.4%} / "
          f"{summary['taker_fee_rate']:.4%}")
    print(f"  Minimum: {summary['minimum_notional_quote']} USDT / "
          f"{summary['minimum_order_size']} {summary['base_asset']}")
    print(f"  Runtime: {summary['runtime_root']}")
    print("  Validation complete; no bot process was started by the preflight.")


def prepare_grid_runtime(buy_cap: int) -> dict[str, Any]:
    if buy_cap not in GRID_BUY_CAPS:
        raise RuntimeError(f"Unsupported grid BUY cap: {buy_cap}.")
    root = grid_runtime_dir(buy_cap)
    state = runtime_state(root)
    if state_process_running(state):
        raise RuntimeError(f"{root.name} is already running as PID {state['pid']}.")
    existing_fills = grid_database_fill_count(root)
    if existing_fills:
        raise RuntimeError(
            f"{root.name} already contains {existing_fills} fills; archive that runtime before "
            "preparing or starting it again."
        )

    source = load_yaml(GRID_CONFIG_SOURCE)
    if source.get("connector_name") != "bitget":
        raise RuntimeError("The production Bitget source must be configured with connector_name=bitget.")
    config = deepcopy(source)
    config["paper_trading"] = True
    config["connector_name"] = "bitget_paper_trade"
    config["instance_id"] = grid_instance_id(buy_cap)
    config["total_amount_quote"] = 300
    config["risk_reference_use_live_balance"] = True
    config["risk_capital_cap_quote"] = 300
    config["max_executed_buy_orders_per_executor"] = buy_cap
    config["telegram"] = {"bot_token": "", "chat_id": ""}

    comparison = deepcopy(config)
    comparison.pop("max_executed_buy_orders_per_executor")
    comparison["instance_id"] = "<paper-instance>"

    runtime_conf = root / "conf"
    for directory in (
        runtime_conf,
        runtime_conf / "connectors",
        runtime_conf / "scripts",
        runtime_conf / "controllers",
        runtime_conf / "strategies",
        root / "data",
        root / "logs",
    ):
        directory.mkdir(parents=True, exist_ok=True)
    explicit_config = runtime_conf / "spot_grid_bitget.yaml"
    write_yaml(explicit_config, config)
    write_yaml(
        runtime_conf / "conf_client.yml",
        {
            "rate_limits_share_pct": 5.0,
            "paper_trade": {
                "paper_trade_exchanges": ["bitget"],
                "paper_trade_account_balance": {"USDT": 300.0},
            },
            "market_data_collection": {
                "market_data_collection_enabled": True,
                "market_data_collection_interval": 30,
                "market_data_collection_depth": 20,
            },
        },
    )
    summary = {
        "instance_id": root.name,
        "experiment_type": "multi_coin_grid_bitget_buy_cap",
        "buy_cap": buy_cap,
        "connector": "bitget_paper_trade",
        "config_file": str(explicit_config),
        "config_hash": canonical_hash(config),
        "comparison_config_hash": canonical_hash(comparison),
        "git_sha": git_sha(),
        "paper_quote_balance": 300,
        "order_size_quote": config["min_order_amount_quote"],
        "runtime_root": str(root),
        "prepared_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    write_json(root / "run_manifest.json", summary)
    return summary


async def validate_grid_runtime(summary: dict[str, Any]) -> None:
    from hummingbot.client.config.config_crypt import ETHKeyFileSecretManger, store_password_verification
    from hummingbot.client.config.config_helpers import (
        create_yml_files_legacy,
        load_client_config_map_from_file,
        read_system_configs_from_yml,
    )
    from hummingbot.client.config.security import Security
    from hummingbot.client.settings import AllConnectorSettings
    from multi_coin_grid_pro.spot_bitget.config_manager import SpotGridBitgetConfigManager
    from multi_coin_grid_pro.spot_bitget.config_schema import SpotGridBitgetConfig
    from multi_coin_grid_pro.spot_bitget.controller import SpotGridBitgetController

    client_config = load_client_config_map_from_file()
    secrets_manager = ETHKeyFileSecretManger(PAPER_PASSWORD)
    if Security.new_password_required():
        store_password_verification(secrets_manager)
    if not Security.login(secrets_manager):
        raise RuntimeError("Unable to unlock the isolated grid paper configuration.")
    await Security.wait_til_decryption_done()
    await create_yml_files_legacy()
    await read_system_configs_from_yml()
    AllConnectorSettings.initialize_paper_trade_settings(
        client_config.paper_trade.paper_trade_exchanges
    )

    config_file = summary["config_file"]
    os.environ["MULTI_COIN_GRID_CONFIG_FILE"] = config_file
    manager = SpotGridBitgetConfigManager()
    if manager.get_config_path() != Path(config_file):
        raise RuntimeError("Explicit grid config override was not applied.")
    raw_config = manager.load_config()
    model = SpotGridBitgetConfig(**raw_config)
    if not model.paper_trading or model.connector_name != "bitget_paper_trade":
        raise RuntimeError("Grid paper runtime failed the paper-connector safety check.")
    if model.max_executed_buy_orders_per_executor != summary["buy_cap"]:
        raise RuntimeError("Grid paper BUY cap did not reach the controller config model.")
    if "bitget_paper_trade" not in AllConnectorSettings.get_connector_settings():
        raise RuntimeError("Bitget paper-trade connector is unavailable.")

    controller = object.__new__(SpotGridBitgetController)
    controller.config = model
    effective_cap = controller._executor_open_order_cap(time.time())
    if effective_cap != summary["buy_cap"]:
        raise RuntimeError(
            f"Effective BUY cap {effective_cap} does not match expected {summary['buy_cap']}."
        )
    connectors_dir = Path(summary["runtime_root"]) / "conf" / "connectors"
    if any(connectors_dir.iterdir()):
        raise RuntimeError("Paper runtime unexpectedly contains connector credential files.")


def patch_grid_runtime_paths(root: Path) -> None:
    patch_hummingbot_paths(root)
    os.chdir(root)


def print_grid_summary(summary: dict[str, Any]) -> None:
    print("\nBitget multi-coin grid paper preflight")
    print(f"  Instance: {summary['instance_id']}")
    print("  Connector: bitget_paper_trade")
    print(f"  Effective BUY cap: {summary['buy_cap']}")
    print(f"  Paper balance: {summary['paper_quote_balance']} USDT")
    print(f"  Order size: {summary['order_size_quote']} USDT per level")
    print(f"  Config SHA-256: {summary['config_hash']}")
    print(f"  Comparison SHA-256: {summary['comparison_config_hash']}")
    print(f"  Git SHA: {summary['git_sha']}")
    print(f"  Runtime: {summary['runtime_root']}")
    print("  Validation complete; no bot process was started by the preflight.")


async def start_hummingbot(summary: dict[str, Any], headless: bool) -> None:
    from bin.hummingbot_quickstart import quick_start
    from hummingbot.client.config.config_crypt import ETHKeyFileSecretManger

    args = argparse.Namespace(
        config_file_name=summary["strategy_file"],
        script_conf=None,
        config_password=PAPER_PASSWORD,
        auto_set_permissions=None,
        headless=headless,
    )
    await quick_start(args, ETHKeyFileSecretManger(PAPER_PASSWORD))


def grid_readiness_snapshot(application: Any) -> dict[str, Any]:
    trading_core = getattr(application, "trading_core", None)
    strategy = getattr(trading_core, "strategy", None)
    connectors = list(getattr(strategy, "connectors", {}).values())
    connector = connectors[0] if len(connectors) == 1 else None
    tracker = getattr(connector, "order_book_tracker", None) if connector else None
    order_books = getattr(connector, "order_books", {}) if connector else {}
    trading_pairs = list(getattr(connector, "trading_pairs", [])) if connector else []
    market_data_provider = getattr(strategy, "market_data_provider", None)
    controllers = list(getattr(strategy, "controllers", {}).values()) if strategy else []
    return {
        "core_running": bool(getattr(trading_core, "_strategy_running", False)),
        "connector_class": connector.__class__.__name__ if connector else None,
        "connector_name": getattr(connector, "name", None),
        "paper_display_name": getattr(connector, "display_name", None),
        "connector_ready": bool(getattr(connector, "ready", False)),
        "order_book_tracker_ready": bool(getattr(tracker, "ready", False)),
        "order_book_pairs": sorted(order_books),
        "trading_pairs": sorted(trading_pairs),
        "market_data_provider_ready": bool(
            getattr(market_data_provider, "ready", False)
        ),
        "strategy_ready_to_trade": bool(getattr(strategy, "ready_to_trade", False)),
        "last_on_tick_timestamp": float(
            getattr(strategy, "_last_on_tick_timestamp", 0)
        ),
        "controllers": [
            {
                "controller_name": str(controller.config.controller_name),
                "status": str(controller.status),
                "terminated": controller.terminated.is_set(),
                "executors_update_event": controller.executors_update_event.is_set(),
                "last_trend_update": float(
                    getattr(controller, "_last_trend_update", 0)
                ),
                "last_control_task_timestamp": float(
                    getattr(controller, "_last_control_task_timestamp", 0)
                ),
                "last_processed_data_timestamp": float(
                    getattr(controller, "_last_processed_data_timestamp", 0)
                ),
                "idle_mode_active": bool(
                    getattr(controller, "_idle_mode_active", False)
                ),
                "last_idle_scan_time": float(
                    getattr(controller, "_last_idle_scan_time", 0)
                ),
                "monitored_coins": len(
                    getattr(controller, "monitored_coins", [])
                ),
                "monitored_pairs": sorted(
                    getattr(controller, "monitored_coins", [])
                ),
                "monitored_pair_routes": {
                    pair: (
                        controller._live_bitget_order_book_source().order_book_route(pair)
                        if controller._live_bitget_order_book_source() is not None else None
                    )
                    for pair in getattr(controller, "monitored_coins", [])
                },
                "kill_switch_logged": bool(
                    getattr(controller, "_kill_switch_logged", False)
                ),
                "startup_block_reason": str(
                    getattr(controller, "_startup_block_reason", "")
                ),
            }
            for controller in controllers
        ],
    }


def grid_operational_proof(application: Any, buy_cap: int) -> dict[str, Any] | None:
    trading_core = getattr(application, "trading_core", None)
    strategy = getattr(trading_core, "strategy", None)
    snapshot = grid_readiness_snapshot(application)
    controllers = list(getattr(strategy, "controllers", {}).values()) if strategy else []
    market_data_provider = getattr(strategy, "market_data_provider", None)
    if not all((
        snapshot["core_running"],
        snapshot["paper_display_name"].endswith("_PaperTrade")
        if snapshot["paper_display_name"] else False,
        snapshot["connector_ready"],
        snapshot["order_book_tracker_ready"],
        bool(snapshot["order_book_pairs"]),
        bool(snapshot["trading_pairs"]),
        snapshot["market_data_provider_ready"],
        snapshot["strategy_ready_to_trade"],
        snapshot["last_on_tick_timestamp"] > 0,
        bool(controllers),
    )):
        return None
    if any(
        controller._executor_open_order_cap(float(market_data_provider.time())) != buy_cap
        for controller in controllers
    ):
        return None
    if any(
        float(getattr(controller, "_last_control_task_timestamp", 0)) <= 0
        or float(getattr(controller, "_last_processed_data_timestamp", 0)) <= 0
        for controller in controllers
    ):
        return None
    proof = dict(snapshot)
    proof.update({
        "controller_processed_data": {
            str(controller.config.controller_name): {
                "last_trend_update": float(controller._last_trend_update),
                "effective_buy_cap": controller._executor_open_order_cap(
                    float(market_data_provider.time())
                ),
            }
            for controller in controllers
        },
    })
    return proof


async def start_grid_hummingbot(headless: bool, root: Path, buy_cap: int) -> None:
    from bin.hummingbot_quickstart import quick_start
    from hummingbot.client.config.config_crypt import ETHKeyFileSecretManger
    from hummingbot.client.hummingbot_application import HummingbotApplication

    args = argparse.Namespace(
        config_file_name="spot_grid_bitget.py",
        script_conf=None,
        config_password=PAPER_PASSWORD,
        auto_set_permissions=None,
        headless=headless,
    )
    task = asyncio.create_task(quick_start(args, ETHKeyFileSecretManger(PAPER_PASSWORD)))
    try:
        next_diagnostic = 0.0
        while not task.done():
            application = HummingbotApplication._main_app
            operational_proof = (
                grid_operational_proof(application, buy_cap)
                if application is not None else None
            )
            if operational_proof is not None:
                register_start(root, operational_proof)
                break
            now = time.monotonic()
            if application is not None and now >= next_diagnostic:
                write_json(root / "readiness.json", grid_readiness_snapshot(application))
                next_diagnostic = now + 2.0
            await asyncio.sleep(0.1)
        await task
    finally:
        if not task.done():
            task.cancel()


def register_start(root: Path, operational_proof: dict[str, Any] | None = None) -> None:
    started_at = time.time()
    manifest = read_json(root / "run_manifest.json")
    manifest["started_at"] = started_at
    if operational_proof is not None:
        manifest["operational_proof"] = operational_proof
    write_json(root / "run_manifest.json", manifest)
    write_json(
        root / "run_state.json",
        {
            "pid": os.getpid(),
            "process_start_ticks": process_start_ticks(os.getpid()),
            "started_at": started_at,
            "stopped_at": None,
        },
    )


def register_process(root: Path) -> None:
    write_json(
        root / "run_state.json",
        {
            "pid": os.getpid(),
            "process_start_ticks": process_start_ticks(os.getpid()),
            "started_at": None,
            "stopped_at": None,
        },
    )


def register_stop(root: Path) -> None:
    state = runtime_state(root)
    state["stopped_at"] = time.time()
    write_json(root / "run_state.json", state)


def start_instance(pair: str, ping_pong: str, headless: bool) -> None:
    root = runtime_dir(pair, ping_pong)
    root.mkdir(parents=True, exist_ok=True)
    lock_path = root / ".instance.lock"
    with lock_path.open("a+", encoding="utf-8") as lock_stream:
        try:
            fcntl.flock(lock_stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exception:
            raise RuntimeError(f"{root.name} is already running or starting.") from exception

        RUNTIME_ROOT.mkdir(parents=True, exist_ok=True)
        capacity_lock_path = RUNTIME_ROOT / ".capacity.lock"
        with capacity_lock_path.open("a+", encoding="utf-8") as capacity_stream:
            fcntl.flock(capacity_stream, fcntl.LOCK_EX)
            check_start_capacity()
            summary = prepare_runtime(pair, ping_pong)
            patch_hummingbot_paths(root)
            asyncio.run(validate_runtime(summary))
            register_start(root)

        print_summary(summary)
        try:
            asyncio.run(start_hummingbot(summary, headless))
        finally:
            register_stop(root)


def grid_running_instances() -> list[tuple[str, dict[str, Any], Path]]:
    running = []
    if not GRID_RUNTIME_ROOT.exists():
        return running
    for root in sorted(path for path in GRID_RUNTIME_ROOT.iterdir() if path.is_dir()):
        state = runtime_state(root)
        if state_process_running(state):
            running.append((root.name, state, root))
    return running


def check_grid_start_capacity() -> None:
    running = grid_running_instances()
    if len(running) >= len(GRID_BUY_CAPS):
        raise RuntimeError(
            f"Grid paper capacity reached: {len(running)}/{len(GRID_BUY_CAPS)} instances."
        )
    required_mib = (
        (len(GRID_BUY_CAPS) - len(running)) * GRID_ESTIMATED_RSS_MIB
        + GRID_MEMORY_RESERVE_MIB
    )
    available_mib = available_memory_mib()
    if available_mib < required_mib:
        raise RuntimeError(
            f"Insufficient reserve for another grid paper process: {available_mib} MiB "
            f"available, {required_mib} MiB required for the remaining grid instances."
        )


def start_grid_instance(buy_cap: int, headless: bool) -> None:
    root = grid_runtime_dir(buy_cap)
    root.mkdir(parents=True, exist_ok=True)
    with (root / ".instance.lock").open("a+", encoding="utf-8") as lock_stream:
        try:
            fcntl.flock(lock_stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exception:
            raise RuntimeError(f"{root.name} is already running or starting.") from exception

        GRID_RUNTIME_ROOT.mkdir(parents=True, exist_ok=True)
        with (GRID_RUNTIME_ROOT / ".capacity.lock").open(
            "a+", encoding="utf-8"
        ) as capacity_stream:
            fcntl.flock(capacity_stream, fcntl.LOCK_EX)
            check_grid_start_capacity()
            summary = prepare_grid_runtime(buy_cap)
            patch_grid_runtime_paths(root)
            asyncio.run(validate_grid_runtime(summary))
            register_process(root)

        print_grid_summary(summary)
        try:
            asyncio.run(start_grid_hummingbot(headless, root, buy_cap))
        finally:
            register_stop(root)


def dry_run_grid_instance(buy_cap: int) -> None:
    root = grid_runtime_dir(buy_cap)
    summary = prepare_grid_runtime(buy_cap)
    patch_grid_runtime_paths(root)
    asyncio.run(validate_grid_runtime(summary))
    print_grid_summary(summary)


def grid_telemetry_summary(root: Path) -> dict[str, Any]:
    database = root / "data" / "trading_decision_telemetry_spot_grid_bitget.db"
    result = {
        "configured_caps": [],
        "max_open": 0,
        "max_reserved": 0,
        "max_executed": 0,
        "events": 0,
    }
    if not database.exists():
        return result
    connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
    try:
        table = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='DecisionTelemetryEvent'"
        ).fetchone()
        if not table:
            return result
        caps = connection.execute(
            "SELECT DISTINCT configured_cap FROM DecisionTelemetryEvent "
            "WHERE configured_cap IS NOT NULL ORDER BY configured_cap"
        ).fetchall()
        maxima = connection.execute(
            "SELECT COUNT(*), MAX(open_order_count), MAX(reserved_order_count), "
            "MAX(executed_order_count) FROM DecisionTelemetryEvent"
        ).fetchone()
        result.update(
            {
                "configured_caps": [int(row[0]) for row in caps],
                "events": int(maxima[0] or 0),
                "max_open": int(maxima[1] or 0),
                "max_reserved": int(maxima[2] or 0),
                "max_executed": int(maxima[3] or 0),
            }
        )
    except sqlite3.OperationalError:
        return result
    finally:
        connection.close()
    return result


def status_grid_instance(buy_cap: int) -> None:
    root = grid_runtime_dir(buy_cap)
    manifest = read_json(root / "run_manifest.json")
    if not manifest:
        print(f"{root.name}: not prepared")
        return
    state = runtime_state(root)
    if state_process_running(state):
        status = "RUNNING"
        pid = int(state["pid"])
        process = f"pid={pid}"
    else:
        status = "STOPPED" if state.get("stopped_at") else "PREPARED"
        process = "-"
    telemetry = grid_telemetry_summary(root)
    if telemetry["configured_caps"] and telemetry["configured_caps"] != [buy_cap]:
        status = f"{status}/CAP_MISMATCH"
    print(
        f"{root.name}: {status} connector=bitget_paper_trade cap={buy_cap} "
        f"configured_caps={telemetry['configured_caps']} events={telemetry['events']} "
        f"max_open={telemetry['max_open']} max_reserved={telemetry['max_reserved']} "
        f"max_executed={telemetry['max_executed']} {process}"
    )


def stop_grid_instance(buy_cap: int) -> None:
    root = grid_runtime_dir(buy_cap)
    state = runtime_state(root)
    if not state_process_running(state):
        raise RuntimeError(f"{root.name} is not running.")
    pid = int(state["pid"])
    os.kill(pid, signal.SIGINT)
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if not state_process_running(state):
            register_stop(root)
            print(f"Stopped {root.name} (PID {pid}).")
            return
        time.sleep(0.25)
    raise RuntimeError(
        f"PID {pid} did not stop within 30 seconds after SIGINT; no force-kill was attempted."
    )


def dry_run_instance(pair: str, ping_pong: str) -> None:
    root = runtime_dir(pair, ping_pong)
    summary = prepare_runtime(pair, ping_pong)
    patch_hummingbot_paths(root)
    asyncio.run(validate_runtime(summary))
    print_summary(summary)


def status_instance(pair: str, ping_pong: str) -> None:
    root = runtime_dir(pair, ping_pong)
    state = runtime_state(root)
    manifest = read_json(root / "run_manifest.json")
    if not manifest:
        print(f"{root.name}: not prepared")
        return
    if state_process_running(state):
        pid = int(state["pid"])
        status = "RUNNING"
        elapsed = max(0.0, time.time() - float(state.get("started_at", time.time())))
        try:
            rss_mib = int(Path(f"/proc/{pid}/status").read_text().split("VmRSS:", 1)[1].split()[0]) / 1024
            process = f"pid={pid} rss={rss_mib:.1f}MiB uptime={elapsed / 3600:.2f}h"
        except (FileNotFoundError, ValueError, IndexError):
            process = f"pid={pid} uptime={elapsed / 3600:.2f}h"
    else:
        status = "STOPPED" if state.get("stopped_at") else "PREPARED"
        process = "-"
    database = root / "data" / f"{root.name}.sqlite"
    db_size = f"{database.stat().st_size / 1024 / 1024:.1f}MiB" if database.exists() else "-"
    print(f"{root.name}: {status} pair={manifest.get('pair')} "
          f"ping_pong={manifest.get('ping_pong_enabled')} db={db_size} {process}")


def stop_instance(pair: str, ping_pong: str) -> None:
    root = runtime_dir(pair, ping_pong)
    state = runtime_state(root)
    if not state_process_running(state):
        raise RuntimeError(f"{root.name} is not running.")
    pid = int(state["pid"])
    os.kill(pid, signal.SIGINT)
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if not state_process_running(state):
            register_stop(root)
            print(f"Stopped {root.name} (PID {pid}).")
            return
        time.sleep(0.25)
    raise RuntimeError(
        f"PID {pid} did not stop within 30 seconds after SIGINT; no force-kill was attempted."
    )


def selected_instances(args: argparse.Namespace) -> list[tuple[str, str]]:
    if args.all:
        return [(pair, ping_pong) for pair in SUPPORTED_PAIRS for ping_pong in PING_PONG_VARIANTS]
    if not args.pair or not args.ping_pong:
        raise RuntimeError("--pair and --ping-pong are required unless --all is used.")
    return [(args.pair, args.ping_pong)]


def run_all_dry_runs() -> None:
    failures = 0
    for pair in SUPPORTED_PAIRS:
        for ping_pong in PING_PONG_VARIANTS:
            command = [
                sys.executable,
                str(Path(__file__).resolve()),
                "dry-run",
                "--pair",
                pair,
                "--ping-pong",
                ping_pong,
            ]
            completed = subprocess.run(command, cwd=REPO_ROOT, check=False)
            failures += completed.returncode != 0
    if failures:
        raise RuntimeError(f"{failures} of {MAX_PAPER_INSTANCES} paper-test dry-runs failed.")
    available_mib = available_memory_mib()
    estimated_mib = MAX_PAPER_INSTANCES * ESTIMATED_RSS_MIB
    required_mib = estimated_mib + MEMORY_RESERVE_MIB
    print(
        f"\nCapacity estimate: {estimated_mib} MiB for {MAX_PAPER_INSTANCES} PMM processes + "
        f"{MEMORY_RESERVE_MIB} MiB reserve = {required_mib} MiB; MemAvailable={available_mib} MiB."
    )
    if available_mib < required_mib:
        raise RuntimeError("The conservative capacity estimate does not fit currently available memory.")


def selected_grid_caps(args: argparse.Namespace) -> list[int]:
    if args.all:
        return list(GRID_BUY_CAPS)
    if args.buy_cap is None:
        raise RuntimeError("--buy-cap is required unless --all is used.")
    return [args.buy_cap]


def run_all_grid_dry_runs() -> None:
    failures = 0
    for buy_cap in GRID_BUY_CAPS:
        completed = subprocess.run(
            [
                sys.executable,
                str(Path(__file__).resolve()),
                "grid-dry-run",
                "--buy-cap",
                str(buy_cap),
            ],
            cwd=REPO_ROOT,
            check=False,
        )
        failures += completed.returncode != 0
    if failures:
        raise RuntimeError(f"{failures} of {len(GRID_BUY_CAPS)} grid dry-runs failed.")
    available_mib = available_memory_mib()
    estimated_mib = len(GRID_BUY_CAPS) * GRID_ESTIMATED_RSS_MIB
    required_mib = estimated_mib + GRID_MEMORY_RESERVE_MIB
    print(
        f"\nGrid capacity estimate: {estimated_mib} MiB for 3 processes + "
        f"{GRID_MEMORY_RESERVE_MIB} MiB reserve = {required_mib} MiB; "
        f"MemAvailable={available_mib} MiB."
    )
    if available_mib < required_mib:
        raise RuntimeError("The conservative grid capacity estimate does not fit available memory.")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Manage isolated Bitget PMM and multi-coin grid paper tests."
    )
    parser.add_argument(
        "action",
        choices=(
            "start",
            "dry-run",
            "status",
            "stop",
            "grid-start",
            "grid-dry-run",
            "grid-status",
            "grid-stop",
        ),
    )
    parser.add_argument("--pair", choices=SUPPORTED_PAIRS)
    parser.add_argument("--ping-pong", choices=PING_PONG_VARIANTS)
    parser.add_argument("--buy-cap", type=int, choices=GRID_BUY_CAPS)
    parser.add_argument(
        "--all",
        action="store_true",
        help="Select all PMM or grid variants for dry-run/status.",
    )
    parser.add_argument("--headless", action="store_true", help="Start without the Hummingbot UI.")
    args = parser.parse_args()

    if args.all and args.action not in (
        "dry-run",
        "status",
        "grid-dry-run",
        "grid-status",
    ):
        parser.error("--all is supported only with dry-run or status.")
    if args.all and args.action == "dry-run":
        run_all_dry_runs()
        return
    if args.all and args.action == "grid-dry-run":
        run_all_grid_dry_runs()
        return

    try:
        if args.action.startswith("grid-"):
            for buy_cap in selected_grid_caps(args):
                if args.action == "grid-start":
                    start_grid_instance(buy_cap, args.headless)
                elif args.action == "grid-dry-run":
                    dry_run_grid_instance(buy_cap)
                elif args.action == "grid-status":
                    status_grid_instance(buy_cap)
                else:
                    stop_grid_instance(buy_cap)
            return
        for pair, ping_pong in selected_instances(args):
            if args.action == "start":
                start_instance(pair, ping_pong, args.headless)
            elif args.action == "dry-run":
                dry_run_instance(pair, ping_pong)
            elif args.action == "status":
                status_instance(pair, ping_pong)
            else:
                stop_instance(pair, ping_pong)
    except RuntimeError as exception:
        parser.exit(1, f"ERROR: {exception}\n")


if __name__ == "__main__":
    main()
