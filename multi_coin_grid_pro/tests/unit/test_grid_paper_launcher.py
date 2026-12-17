import asyncio
import importlib.util
import os
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from hummingbot.client.config.client_config_map import ClientConfigMap
from hummingbot.client.config.config_helpers import ClientConfigAdapter
from hummingbot.core.trading_core import StrategyType, TradingCore
from multi_coin_grid_pro.spot_bitget.config_schema import SpotGridBitgetConfig

REPO_ROOT = Path(__file__).resolve().parents[3]
LAUNCHER_PATH = (
    REPO_ROOT / "paper_tests" / "pmm_bitget_btc_48h" / "start_pmm_paper.py"
)
SPEC = importlib.util.spec_from_file_location("grid_paper_launcher", LAUNCHER_PATH)
assert SPEC is not None and SPEC.loader is not None
launcher = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(launcher)


def _prepare_all(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(launcher, "GRID_RUNTIME_ROOT", tmp_path / "grid_runtime")
    monkeypatch.setattr(launcher, "git_sha", lambda: "0123456789abcdef")
    return [
        (buy_cap, launcher.prepare_grid_runtime(buy_cap))
        for buy_cap in launcher.GRID_BUY_CAPS
    ]


def test_grid_paper_variants_only_differ_by_cap_and_isolation(monkeypatch, tmp_path: Path):
    prepared = _prepare_all(monkeypatch, tmp_path)

    comparison_hashes = {
        summary["comparison_config_hash"] for _, summary in prepared
    }
    config_hashes = {
        summary["config_hash"] for _, summary in prepared
    }

    assert len(comparison_hashes) == 1
    assert len(config_hashes) == 3
    for buy_cap, summary in prepared:
        config = launcher.load_yaml(Path(summary["config_file"]))
        model = SpotGridBitgetConfig(**config)
        assert model.paper_trading is True
        assert model.connector_name == "bitget_paper_trade"
        assert model.instance_id == launcher.grid_instance_id(buy_cap)
        assert model.total_amount_quote == 300
        assert model.min_order_amount_quote == 10
        assert model.max_executed_buy_orders_per_executor == buy_cap
        assert summary["git_sha"] == "0123456789abcdef"


def test_grid_paper_runtime_contains_no_connector_credentials(monkeypatch, tmp_path: Path):
    _, summary = _prepare_all(monkeypatch, tmp_path)[0]
    root = Path(summary["runtime_root"])

    assert list((root / "conf" / "connectors").iterdir()) == []
    assert launcher.load_yaml(root / "conf" / "conf_client.yml")["paper_trade"] == {
        "paper_trade_exchanges": ["bitget"],
        "paper_trade_account_balance": {"USDT": 300.0},
    }


def test_grid_paper_refuses_live_connector_source(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(launcher, "GRID_RUNTIME_ROOT", tmp_path / "grid_runtime")
    source = launcher.load_yaml(launcher.GRID_CONFIG_SOURCE)
    source["connector_name"] = "kraken"
    monkeypatch.setattr(launcher, "load_yaml", lambda path: source if path == launcher.GRID_CONFIG_SOURCE else {})
    monkeypatch.setattr(launcher, "git_sha", lambda: "0123456789abcdef")

    try:
        launcher.prepare_grid_runtime(4)
    except RuntimeError as exc:
        assert "source must be configured with connector_name=bitget" in str(exc)
    else:
        raise AssertionError("Expected non-Bitget source config to be rejected")


def test_grid_strategy_loads_after_isolated_chdir(monkeypatch, tmp_path: Path):
    monkeypatch.chdir(tmp_path)

    trading_core = TradingCore(ClientConfigAdapter(ClientConfigMap()))

    assert trading_core.detect_strategy_type("spot_grid_bitget") is StrategyType.V2
    strategy_class, config = trading_core.load_script_class("spot_grid_bitget")
    assert strategy_class.__name__ == "BitgetSpotGridStrategy"
    assert config is None
    assert trading_core.scripts_path == Path("scripts")
    assert os.getcwd() == str(tmp_path)


def test_grid_strategy_initialization_selects_paper_connector(monkeypatch, tmp_path: Path):
    prepared = _prepare_all(monkeypatch, tmp_path)
    summary = dict(prepared[0][1])
    launcher.patch_hummingbot_paths(Path(summary["runtime_root"]))
    monkeypatch.chdir(Path(summary["runtime_root"]))
    monkeypatch.setenv("MULTI_COIN_GRID_CONFIG_FILE", summary["config_file"])
    trading_core = TradingCore(ClientConfigAdapter(ClientConfigMap()))
    trading_core.strategy_name = "spot_grid_bitget"
    trading_core._strategy_file_name = "spot_grid_bitget"
    trading_core.initialize_markets = AsyncMock()
    strategy_class, _ = trading_core.load_script_class("spot_grid_bitget")

    with patch.object(strategy_class, "__init__", MagicMock(return_value=None)):
        asyncio.run(trading_core._initialize_script_strategy())

    initialized_markets = trading_core.initialize_markets.await_args.args[0]
    assert initialized_markets
    assert {connector for connector, _ in initialized_markets} == {"bitget_paper_trade"}


def test_failed_grid_strategy_start_does_not_open_measurement_window(monkeypatch, tmp_path: Path):
    from hummingbot.client.hummingbot_application import HummingbotApplication

    root = tmp_path / "failed_grid"
    root.mkdir()
    launcher.write_json(
        root / "run_manifest.json",
        {"instance_id": root.name, "buy_cap": 2},
    )
    launcher.register_process(root)

    async def fail_start(*args, **kwargs):
        raise SystemExit(1)

    monkeypatch.setattr("bin.hummingbot_quickstart.quick_start", fail_start)
    HummingbotApplication._main_app = None

    try:
        asyncio.run(launcher.start_grid_hummingbot(True, root))
    except SystemExit:
        pass
    else:
        raise AssertionError("Expected failed Hummingbot startup to propagate")

    manifest = launcher.read_json(root / "run_manifest.json")
    assert "started_at" not in manifest
    assert launcher.runtime_state(root)["pid"] > 0
