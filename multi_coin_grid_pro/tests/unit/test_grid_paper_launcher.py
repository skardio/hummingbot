import asyncio
import importlib.util
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from hummingbot.client.config.client_config_map import ClientConfigMap
from hummingbot.client.config.config_helpers import ClientConfigAdapter
from hummingbot.core.trading_core import StrategyType, TradingCore
from hummingbot.strategy.script_strategy_base import ScriptStrategyBase
from multi_coin_grid_pro.spot_bitget.config_schema import SpotGridBitgetConfig
from scripts.spot_grid_bitget import BitgetSpotGridStrategy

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


def _run_async(coro):
    try:
        return asyncio.run(coro)
    finally:
        asyncio.set_event_loop(asyncio.new_event_loop())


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
        _run_async(trading_core._initialize_script_strategy())

    initialized_markets = trading_core.initialize_markets.await_args.args[0]
    assert initialized_markets
    assert {connector for connector, _ in initialized_markets} == {"bitget_paper_trade"}
    assert set(initialized_markets[0][1]) == {"BTC-USDT"}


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
        _run_async(launcher.start_grid_hummingbot(True, root, 2))
    except SystemExit:
        pass
    else:
        raise AssertionError("Expected failed Hummingbot startup to propagate")

    manifest = launcher.read_json(root / "run_manifest.json")
    assert "started_at" not in manifest
    assert launcher.runtime_state(root)["pid"] > 0


def test_script_readiness_uses_paper_ready_but_live_symbol_map():
    class FakePaper:
        ready = True

        def trading_pair_symbol_map_ready(self):
            raise AssertionError("Paper connectors must not use symbol-map readiness")

    paper = FakePaper()

    live = MagicMock()
    live.display_name = "bitget"
    live.ready = False
    live.trading_pair_symbol_map_ready.return_value = True

    with patch(
        "hummingbot.strategy.script_strategy_base.PaperTradeExchange",
        FakePaper,
    ):
        assert ScriptStrategyBase._connector_ready(paper) is True
        assert ScriptStrategyBase._connector_ready(live) is True
    live.trading_pair_symbol_map_ready.assert_called_once()


def test_bitget_paper_seed_pairs_are_current_and_bounded(monkeypatch, tmp_path):
    raw = launcher.load_yaml(launcher.GRID_CONFIG_SOURCE)
    raw["paper_trading"] = True
    raw["connector_name"] = "bitget_paper_trade"
    config_path = tmp_path / "paper.yaml"
    launcher.write_yaml(config_path, raw)
    monkeypatch.setenv("MULTI_COIN_GRID_CONFIG_FILE", str(config_path))
    BitgetSpotGridStrategy.init_markets()

    expected = {"BTC-USDT"}
    assert set(BitgetSpotGridStrategy.markets["bitget_paper_trade"]) == expected


def test_bitget_live_bootstraps_with_a_valid_trading_pair(monkeypatch, tmp_path):
    raw = launcher.load_yaml(launcher.GRID_CONFIG_SOURCE)
    raw["paper_trading"] = False
    raw["connector_name"] = "bitget"
    config_path = tmp_path / "live.yaml"
    launcher.write_yaml(config_path, raw)
    monkeypatch.setenv("MULTI_COIN_GRID_CONFIG_FILE", str(config_path))

    BitgetSpotGridStrategy.init_markets()

    assert set(BitgetSpotGridStrategy.markets["bitget"]) == {"BTC-USDT"}
    for pair in BitgetSpotGridStrategy.markets["bitget"]:
        base, quote = pair.split("-")
        assert (base, quote) == ("BTC", "USDT")


@pytest.mark.parametrize("paper_trading", [False, True])
def test_bitget_bootstrap_requires_configured_live_symbol(monkeypatch, tmp_path, paper_trading):
    raw = launcher.load_yaml(launcher.GRID_CONFIG_SOURCE)
    raw["paper_trading"] = paper_trading
    raw["connector_name"] = "bitget_paper_trade" if paper_trading else "bitget"
    raw["market_regime"].pop("btc_symbol")
    config_path = tmp_path / "no-seed.yaml"
    launcher.write_yaml(config_path, raw)
    monkeypatch.setenv("MULTI_COIN_GRID_CONFIG_FILE", str(config_path))

    with pytest.raises(ValueError, match="market_regime.btc_symbol"):
        BitgetSpotGridStrategy.init_markets()


def test_grid_operational_proof_requires_books_provider_tick_and_cap():
    tracker = SimpleNamespace(ready=True)
    Connector = type("PaperTradeExchange", (), {})
    connector = Connector()
    connector.__dict__.update(
        display_name="bitget_PaperTrade",
        name="bitget",
        ready=True,
        order_book_tracker=tracker,
        order_books={"BTC-USDT": object()},
        trading_pairs=["BTC-USDT"],
    )
    controller = SimpleNamespace(
        config=SimpleNamespace(controller_name="spot_grid_bitget"),
        status="RUNNING",
        terminated=SimpleNamespace(is_set=lambda: False),
        executors_update_event=SimpleNamespace(is_set=lambda: True),
        _last_trend_update=123.0,
        _last_control_task_timestamp=123.0,
        _last_processed_data_timestamp=123.0,
        _executor_open_order_cap=lambda timestamp: 2,
        _live_bitget_order_book_source=lambda: None,
    )
    provider = SimpleNamespace(ready=True, time=lambda: 100.0)
    strategy = SimpleNamespace(
        connectors={"bitget_paper_trade": connector},
        ready_to_trade=True,
        _last_on_tick_timestamp=123.0,
        market_data_provider=provider,
        controllers={"spot_grid_bitget": controller},
    )
    core = SimpleNamespace(_strategy_running=True, strategy=strategy)
    application = SimpleNamespace(trading_core=core)

    proof = launcher.grid_operational_proof(application, 2)

    assert proof is not None
    assert proof["connector_ready"] is True
    assert proof["order_book_tracker_ready"] is True
    assert proof["order_book_pairs"] == ["BTC-USDT"]
    assert proof["controller_processed_data"]["spot_grid_bitget"]["effective_buy_cap"] == 2

    controller._last_processed_data_timestamp = 0
    assert launcher.grid_operational_proof(application, 2) is None


def test_grid_readiness_reports_monitored_live_route_admission():
    source = SimpleNamespace(
        order_book_route=lambda pair: "v2"
    )
    controller = SimpleNamespace(
        config=SimpleNamespace(controller_name="spot_grid_bitget"),
        status="RUNNING",
        terminated=SimpleNamespace(is_set=lambda: False),
        executors_update_event=SimpleNamespace(is_set=lambda: True),
        monitored_coins=["BTC-USDT", "NEAR-USDT"],
        _live_bitget_order_book_source=lambda: source,
    )
    connector = type("PaperTradeExchange", (), {})()
    strategy = SimpleNamespace(
        connectors={"bitget_paper_trade": connector},
        controllers={"spot_grid_bitget": controller},
    )
    application = SimpleNamespace(trading_core=SimpleNamespace(strategy=strategy))

    snapshot = launcher.grid_readiness_snapshot(application)

    assert snapshot["controllers"][0]["monitored_pair_routes"] == {
        "BTC-USDT": "v2",
        "NEAR-USDT": "v2",
    }
