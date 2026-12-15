import importlib.util
from pathlib import Path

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
