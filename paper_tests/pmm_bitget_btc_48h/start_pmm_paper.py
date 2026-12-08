#!/usr/bin/env python3
import argparse
import asyncio
import fcntl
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


def register_start(root: Path) -> None:
    started_at = time.time()
    manifest = read_json(root / "run_manifest.json")
    manifest["started_at"] = started_at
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


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Manage isolated Bitget BTC/ETH/SOL/XRP/DOGE PMM paper tests."
    )
    parser.add_argument("action", choices=("start", "dry-run", "status", "stop"))
    parser.add_argument("--pair", choices=SUPPORTED_PAIRS)
    parser.add_argument("--ping-pong", choices=PING_PONG_VARIANTS)
    parser.add_argument("--all", action="store_true", help="Select all ten variants for dry-run or status.")
    parser.add_argument("--headless", action="store_true", help="Start without the Hummingbot UI.")
    args = parser.parse_args()

    if args.all and args.action not in ("dry-run", "status"):
        parser.error("--all is supported only with dry-run or status.")
    if args.all and args.action == "dry-run":
        run_all_dry_runs()
        return

    try:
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
