#!/usr/bin/env python3
import argparse
import asyncio
import json
import shutil
import sys
from copy import deepcopy
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any
from urllib.request import Request, urlopen

from ruamel.yaml import YAML

TEST_DIR = Path(__file__).resolve().parent
REPO_ROOT = TEST_DIR.parents[1]
RUNTIME_DIR = TEST_DIR / "runtime"
CONFIG_SOURCE = TEST_DIR / "pmm_bitget_btc_48h.yml"
MANIFEST_SOURCE = TEST_DIR / "test_config.yml"
STRATEGY_FILE_NAME = "pmm_bitget_btc_48h.yml"
PAPER_PASSWORD = "pmm-paper-only"
BITGET_API = "https://api.bitget.com/api/v2/spot"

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


def fetch_json(path: str) -> dict[str, Any]:
    request = Request(f"{BITGET_API}/{path}", headers={"User-Agent": "hummingbot-paper-test"})
    with urlopen(request, timeout=15) as response:
        payload = json.load(response)
    if payload.get("code") != "00000":
        raise RuntimeError(f"Bitget API rejected {path}: {payload.get('msg', 'unknown error')}")
    return payload


def prepare_runtime() -> dict[str, Any]:
    manifest = load_yaml(MANIFEST_SOURCE)
    strategy_source = load_yaml(CONFIG_SOURCE)
    expected_exchange = "bitget_paper_trade"

    if manifest.get("exchange") != expected_exchange:
        raise RuntimeError("The manifest must use bitget_paper_trade; refusing to start.")
    if strategy_source.get("exchange") != expected_exchange:
        raise RuntimeError("The PMM strategy must use bitget_paper_trade; refusing to start.")
    if manifest.get("trading_pair") != "BTC-USDT" or strategy_source.get("market") != "BTC-USDT":
        raise RuntimeError("This isolated test is limited to BTC-USDT.")

    symbol_payload = fetch_json("public/symbols?symbol=BTCUSDT")
    ticker_payload = fetch_json("market/tickers?symbol=BTCUSDT")
    symbol = symbol_payload["data"][0]
    ticker = ticker_payload["data"][0]
    if symbol.get("status") != "online":
        raise RuntimeError("Bitget reports BTC-USDT as unavailable.")

    bid = Decimal(ticker["bidPr"])
    ask = Decimal(ticker["askPr"])
    if bid <= 0 or ask <= 0:
        raise RuntimeError("Bitget returned invalid BTC-USDT bid/ask data.")
    midpoint = (bid + ask) / Decimal("2")

    quantity_quantum = Decimal("1").scaleb(-int(symbol["quantityPrecision"]))
    base_value_quote = Decimal(str(manifest["paper_base_value_quote"]))
    target_notional = Decimal(str(manifest["target_order_notional_quote"]))
    paper_base_balance = (base_value_quote / midpoint).quantize(Decimal("0.00000001"), rounding=ROUND_HALF_UP)
    order_amount = (
        target_notional / midpoint / quantity_quantum
    ).quantize(Decimal("1"), rounding=ROUND_HALF_UP) * quantity_quantum
    min_notional = Decimal(symbol["minTradeUSDT"])
    configured_notional = order_amount * bid
    minimum_order_notional = quantity_quantum * bid
    if configured_notional < min_notional or minimum_order_notional > min_notional:
        raise RuntimeError(
            f"PMM order {configured_notional} USDT is below the BTC-USDT minimum {min_notional} USDT."
        )

    runtime_conf = RUNTIME_DIR / "conf"
    runtime_strategies = runtime_conf / "strategies"
    for directory in (
        runtime_conf,
        runtime_strategies,
        runtime_conf / "connectors",
        runtime_conf / "scripts",
        runtime_conf / "controllers",
        RUNTIME_DIR / "data",
        RUNTIME_DIR / "logs",
    ):
        directory.mkdir(parents=True, exist_ok=True)

    strategy = strategy_source.copy()
    strategy["order_amount"] = float(order_amount)
    shutil.copyfile(CONFIG_SOURCE, runtime_strategies / STRATEGY_FILE_NAME)
    write_yaml(runtime_strategies / STRATEGY_FILE_NAME, strategy)

    quote_balance = Decimal(str(manifest["paper_quote_balance"]))
    write_yaml(
        runtime_conf / "conf_client.yml",
        {
            "paper_trade": {
                "paper_trade_exchanges": ["bitget"],
                "paper_trade_account_balance": {
                    "BTC": float(paper_base_balance),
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
            "bitget_maker_percent_fee": float(maker_fee_rate * Decimal("100")),
            "bitget_taker_percent_fee": float(taker_fee_rate * Decimal("100")),
        },
    )

    return {
        "bid": bid,
        "ask": ask,
        "midpoint": midpoint,
        "order_amount_btc": order_amount,
        "configured_order_notional_quote": order_amount * midpoint,
        "paper_btc_balance": paper_base_balance,
        "paper_quote_balance": quote_balance,
        "paper_total_quote": quote_balance + paper_base_balance * midpoint,
        "maker_fee_rate": maker_fee_rate,
        "taker_fee_rate": taker_fee_rate,
        "minimum_order_size": quantity_quantum,
        "minimum_notional_quote": min_notional,
    }


def patch_hummingbot_paths() -> None:
    import hummingbot
    from hummingbot.client import settings

    hummingbot.set_prefix_path(str(RUNTIME_DIR))
    hummingbot.set_data_path(str(RUNTIME_DIR / "data"))

    conf_dir = RUNTIME_DIR / "conf"
    settings.CONF_DIR_PATH = conf_dir
    settings.CLIENT_CONFIG_PATH = conf_dir / "conf_client.yml"
    settings.TRADE_FEES_CONFIG_PATH = conf_dir / "conf_fee_overrides.yml"
    settings.STRATEGIES_CONF_DIR_PATH = conf_dir / "strategies"
    settings.CONNECTORS_CONF_DIR_PATH = conf_dir / "connectors"
    settings.SCRIPT_STRATEGY_CONF_DIR_PATH = conf_dir / "scripts"
    settings.CONTROLLERS_CONF_DIR_PATH = conf_dir / "controllers"
    settings.DEFAULT_LOG_FILE_PATH = RUNTIME_DIR / "logs"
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

    strategy = load_yaml(STRATEGIES_CONF_DIR_PATH / STRATEGY_FILE_NAME)
    if strategy.get("strategy") != "pure_market_making":
        raise RuntimeError("Validated strategy is not pure_market_making.")
    if strategy.get("exchange") != "bitget_paper_trade":
        raise RuntimeError("Validated strategy connector is not bitget_paper_trade.")
    required_values = {
        "market": "BTC-USDT",
        "bid_spread": 0.25,
        "ask_spread": 0.25,
        "order_levels": 1,
        "inventory_skew_enabled": True,
        "inventory_target_base_pct": 50,
        "ping_pong_enabled": True,
        "add_transaction_costs": True,
    }
    for key, expected in required_values.items():
        if strategy.get(key) != expected:
            raise RuntimeError(f"Unexpected {key} in isolated PMM configuration.")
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
    expected_maker_fee = summary["maker_fee_rate"]
    if fee_schema.maker_percent_fee_decimal != expected_maker_fee:
        raise RuntimeError("The isolated Bitget maker-fee override was not applied.")


def print_summary(summary: dict[str, Any], starting: bool) -> None:
    print("\nPure Market Making paper-test preflight")
    print("  Connector: bitget_paper_trade")
    print("  Pair: BTC-USDT")
    print(f"  Bitget midpoint: {summary['midpoint']:.2f} USDT")
    print(f"  Paper balance: {summary['paper_quote_balance']:.2f} USDT + "
          f"{summary['paper_btc_balance']:.8f} BTC")
    print(f"  Paper total: {summary['paper_total_quote']:.2f} USDT")
    print(f"  PMM order: {summary['order_amount_btc']:.6f} BTC "
          f"(~{summary['configured_order_notional_quote']:.2f} USDT)")
    print(f"  Maker fee: {summary['maker_fee_rate']:.4%}; "
          f"taker fee: {summary['taker_fee_rate']:.4%}")
    print(f"  Exchange minimum: {summary['minimum_notional_quote']} USDT / "
          f"{summary['minimum_order_size']} BTC")
    print(f"  Runtime root: {RUNTIME_DIR}")
    if starting:
        print("  Safety: only the paper connector can be loaded; no live API configuration exists.")
    else:
        print("  Validation complete. No bot or order process was started.")


async def start(headless: bool) -> None:
    from bin.hummingbot_quickstart import quick_start
    from hummingbot.client.config.config_crypt import ETHKeyFileSecretManger

    args = argparse.Namespace(
        config_file_name=STRATEGY_FILE_NAME,
        script_conf=None,
        config_password=PAPER_PASSWORD,
        auto_set_permissions=None,
        headless=headless,
    )
    await quick_start(args, ETHKeyFileSecretManger(PAPER_PASSWORD))


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Prepare or manually start the isolated Bitget BTC-USDT PMM paper test."
    )
    parser.add_argument("--dry-run", action="store_true",
                        help="Refresh and validate isolated configuration without starting Hummingbot.")
    parser.add_argument("--headless", action="store_true",
                        help="Run without the interactive Hummingbot UI.")
    args = parser.parse_args()

    summary = prepare_runtime()
    patch_hummingbot_paths()
    asyncio.run(validate_runtime(summary))
    print_summary(summary, starting=not args.dry_run)
    if not args.dry_run:
        asyncio.run(start(args.headless))


if __name__ == "__main__":
    main()
