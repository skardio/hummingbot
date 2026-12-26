"""Synthetic Bitget ticker-to-risk pipeline; no exchange or operational files."""

import asyncio
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from multi_coin_grid_pro.controllers.multi_coin_grid_controller import MultiCoinGridController
from multi_coin_grid_pro.core.risk_buckets import CoinBucket, RiskBucketExposureTracker
from multi_coin_grid_pro.utils.dynamic_pair_manager import DynamicPairManager, PairMetrics, normalize_bitget_pair


class FakeResponse:
    status = 200

    def __init__(self, tickers):
        self.tickers = tickers

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False

    async def json(self):
        return {"code": "00000", "data": self.tickers}


class FakeSession:
    def __init__(self, tickers):
        self.tickers = tickers

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False

    def get(self, *_args, **_kwargs):
        return FakeResponse(self.tickers)


def ticker(symbol, volume=60_000_000, bid=1.0, ask=1.001):
    return {"symbol": symbol, "quoteVolume": str(volume), "lastPr": "1", "bidPr": str(bid), "askPr": str(ask)}


def bare_controller(exchange="bitget", quote="USDT"):
    controller = MultiCoinGridController.__new__(MultiCoinGridController)
    controller.config = SimpleNamespace(
        connector_name=exchange, quote_asset=quote,
        risk_reference_balance=Decimal("164.05"),
        max_exposure_per_coin_pct=Decimal("0.5"),
        max_total_exposure_pct=Decimal("0.7"),
        max_coins_to_monitor=5,
    )
    controller.connector = SimpleNamespace(trading_pair_symbol_map=AsyncMock())
    controller.market_data_provider = SimpleNamespace(time=lambda: 1000.0)
    controller.logger = MagicMock(return_value=MagicMock())
    controller.all_available_pairs = []
    controller.monitored_coins = []
    controller.active_coins = {}
    controller.pair_volumes = {}
    controller.pair_spreads = {}
    controller.current_exposure_per_coin = {}
    controller.auto_blacklisted_coins = set()
    controller.total_exposure = Decimal("0")
    controller.bucket_tracker = RiskBucketExposureTracker(164.05)
    controller._update_monitored_coins_from_pool = AsyncMock()
    return controller


@pytest.mark.asyncio
async def test_bitget_raw_ticker_reaches_refresh_and_risk_bucket():
    controller = bare_controller()
    pair_map = {"ARIAUSDT": "ARIA-USDT", "BTCUSDT": "BTC-USDT", "ETHUSDT": "ETH-USDT"}
    controller._api_call_with_error_handling = AsyncMock(return_value=pair_map)
    raw = [ticker("ARIAUSDT"), ticker("BTCUSDT", 80_000_000), ticker("ETHUSDT", 90_000_000)]
    with patch("aiohttp.ClientSession", return_value=FakeSession(raw)):
        tickers = await controller._get_bitget_ticker_data()
    assert set(tickers) == {"ARIA-USDT", "BTC-USDT", "ETH-USDT"}
    assert normalize_bitget_pair("BTCUSDC") == "BTC-USDC"
    assert normalize_bitget_pair("DOGEBTC") == "DOGE-BTC"

    # Startup discovery and periodic refresh use this same extractor.
    startup_volumes, startup_spreads = controller._ticker_pair_metrics(pair_map, tickers, pair_map.values())
    controller.pair_volumes = startup_volumes
    controller.pair_spreads = startup_spreads
    controller._get_ticker_data_safe = AsyncMock(return_value=tickers)
    await controller._refresh_coin_pool()
    assert controller.pair_volumes == startup_volumes
    assert controller.pair_spreads == startup_spreads
    assert len(controller.pair_volumes) == 3
    assert controller.pair_volumes["ARIA-USDT"] == 60_000_000
    assert controller.pair_spreads["ARIA-USDT"] == pytest.approx(0.001 / 1.001)
    allowed, binding = controller._limit_slot_to_risk_budget("ARIA-USDT", Decimal("155.85"))
    assert allowed > 0 and binding == "risk_bucket"
    assert controller.bucket_tracker._classifier.classify("ARIA-USDT", None).bucket is CoinBucket.BLOCKED


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_ticker", [
    {"quoteVolume": float("nan"), "a": ["1.001"], "b": ["1"]},
    {"quoteVolume": -1, "a": ["1.001"], "b": ["1"]},
    {"quoteVolume": 60_000_000, "a": ["0.9"], "b": ["1"]},
    {"quoteVolume": 60_000_000, "a": ["1.001"]},
    None,
])
async def test_missing_or_invalid_metrics_remain_blocked(bad_ticker):
    controller = bare_controller()
    pair_map = {"ARIAUSDT": "ARIA-USDT"}
    controller._api_call_with_error_handling = AsyncMock(return_value=pair_map)
    controller.pair_volumes = {"ARIA-USDT": 60_000_000}
    controller.pair_spreads = {"ARIA-USDT": 0.001}
    controller._get_ticker_data_safe = AsyncMock(return_value={"ARIA-USDT": bad_ticker} if bad_ticker else {})
    await controller._refresh_coin_pool()
    assert controller.pair_volumes == controller.pair_spreads == {}
    assert controller._limit_slot_to_risk_budget("ARIA-USDT", Decimal("155.85")) == (Decimal("0"), "risk_bucket")


def test_kraken_exchange_symbol_lookup_is_unchanged():
    controller = bare_controller("kraken", "USD")
    volumes, spreads = controller._ticker_pair_metrics(
        {"XBTUSD": "BTC-USD"},
        {"XBTUSD": {"v": [0, 100], "c": ["2"], "a": ["2.01"], "b": ["2"]}},
        ["BTC-USD"],
    )
    assert volumes == {"BTC-USD": 200}
    assert spreads["BTC-USD"] == pytest.approx(0.01 / 2.01)


@pytest.mark.asyncio
@pytest.mark.parametrize("exchange,expected", [("kraken", "kraken"), ("okx", "okx")])
async def test_other_exchanges_keep_their_dynamic_ticker_route(exchange, expected):
    manager = DynamicPairManager(connector=SimpleNamespace(name=exchange), quote_asset="USD")
    manager._fetch_kraken_tickers = AsyncMock(return_value={"route": "kraken"})
    manager._fetch_okx_tickers = AsyncMock(return_value={"route": "okx"})
    manager._fetch_bitget_tickers = AsyncMock(return_value={"route": "bitget"})
    assert await manager._fetch_all_tickers(["BTC-USD"]) == {"route": expected}
    manager._fetch_bitget_tickers.assert_not_awaited()


@pytest.mark.asyncio
async def test_dynamic_bitget_scan_uses_same_internal_pair_key():
    connector = SimpleNamespace(name="bitget", trading_pair_symbol_map=AsyncMock(return_value={"ARIAUSDT": "ARIA-USDT"}))
    manager = DynamicPairManager(connector=connector, quote_asset="USDT")
    with patch("aiohttp.ClientSession", return_value=FakeSession([ticker("ARIAUSDT")])):
        assert await manager.full_scan() == 1
    assert manager.all_pairs["ARIA-USDT"].volume_24h == 60_000_000
    controller = bare_controller()
    controller.dynamic_pair_manager = manager
    with patch("aiohttp.ClientSession", return_value=FakeSession([ticker("ARIAUSDT")])):
        await controller._run_dynamic_pair_scan()
    assert controller.pair_volumes["ARIA-USDT"] == 60_000_000
    assert controller.pair_spreads["ARIA-USDT"] == pytest.approx(0.001)


@pytest.mark.asyncio
async def test_dynamic_scan_does_not_reuse_stale_metrics_after_failed_scan():
    controller = bare_controller()
    old = PairMetrics(symbol="ARIA-USDT", volume_24h=60_000_000, bid=1, ask=1.001, last_scanned=1)
    controller.dynamic_pair_manager = SimpleNamespace(
        all_pairs={"ARIA-USDT": old}, full_scan=AsyncMock(return_value=0)
    )
    await controller._run_dynamic_pair_scan()
    assert controller.pair_volumes == controller.pair_spreads == {}


@pytest.mark.asyncio
async def test_dynamic_scan_caps_union_and_releases_removed_books():
    controller = bare_controller()
    controller.config.max_coins_to_monitor = 2
    controller.monitored_coins = ["OLD-USDT", "BTC-USDT", "EXTRA-USDT"]
    controller.active_coins = {"BTC-USDT": "executor"}
    controller.dynamic_pair_manager = SimpleNamespace(
        all_pairs={}, full_scan=AsyncMock(return_value=1),
        _select_best_pairs=MagicMock(return_value={"ETH-USDT", "SOL-USDT"}),
    )
    controller._unsubscribe_from_orderbook = MagicMock()
    await controller._run_dynamic_pair_scan()
    assert controller.monitored_coins == ["BTC-USDT", "ETH-USDT"]
    assert set(call.args[0] for call in controller._unsubscribe_from_orderbook.call_args_list) == {
        "OLD-USDT", "EXTRA-USDT",
    }
    await controller._run_dynamic_pair_scan()
    assert controller.monitored_coins == ["BTC-USDT", "ETH-USDT"]


@pytest.mark.asyncio
async def test_dynamic_scan_keeps_cooldown_and_fills_small_scan_without_shrinking():
    controller = bare_controller()
    controller.config.max_coins_to_monitor = 3
    controller.config.pool_membership_cooldown_seconds = 100
    controller.monitored_coins = ["OLD-USDT", "BTC-USDT"]
    controller._pool_join_time = {"OLD-USDT": 950, "BTC-USDT": 0}
    controller.dynamic_pair_manager = SimpleNamespace(
        all_pairs={}, full_scan=AsyncMock(return_value=1),
        _select_best_pairs=MagicMock(return_value={"ETH-USDT"}),
    )
    await controller._run_dynamic_pair_scan()
    assert controller.monitored_coins == ["OLD-USDT", "ETH-USDT", "BTC-USDT"]


def test_monitoring_retains_executor_config_pairs_and_exposure_above_limit():
    controller = bare_controller()
    controller.config.max_coins_to_monitor = 1
    controller.executors_info = [
        SimpleNamespace(is_done=False, config=SimpleNamespace(trading_pair="BTC-USDT")),
        SimpleNamespace(is_done=True, config=SimpleNamespace(trading_pair="DONE-USDT")),
    ]
    controller.current_exposure_per_coin = {"ETH-USDT": Decimal("10")}
    assert controller._bounded_monitored_coins(["SOL-USDT"]) == ["BTC-USDT", "ETH-USDT"]


def test_full_data_count_excludes_cached_unmonitored_and_insufficient_pairs():
    controller = bare_controller()
    controller.monitored_coins = ["BTC-USDT", "ETH-USDT"]
    controller.trend_calculator = SimpleNamespace(trends={
        "BTC-USDT": SimpleNamespace(has_sufficient_data=True),
        "ETH-USDT": SimpleNamespace(has_sufficient_data=False),
        "OLD-USDT": SimpleNamespace(has_sufficient_data=True),
    })
    assert controller._monitored_coins_with_full_data() == 1
    controller.monitored_coins.append("MISSING-USDT")
    assert controller._monitored_coins_with_full_data() == 1


V3_TOP = ["rA-USDT", "rB-USDT", "rC-USDT"]
NORMAL = ["AAA-USDT", "BBB-USDT", "CCC-USDT"]


def v3_aware_controller(v3_pairs, max_coins=2):
    """Routes stay unknown (not admissible) until the pool route awaits candidate classification."""
    controller = bare_controller()
    controller.config.max_coins_to_monitor = max_coins
    controller.routes = {}

    async def classify(candidates):
        for pair in candidates:
            controller.routes.setdefault(pair, "v3" if pair in v3_pairs else "v2")

    controller._prepare_monitoring_candidates = AsyncMock(side_effect=classify)
    controller._monitoring_market_supported = lambda pair: controller.routes.get(pair) == "v2"
    controller._subscribe_to_orderbook = MagicMock()
    controller._unsubscribe_from_orderbook = MagicMock()
    return controller


def test_dynamic_pair_manager_preserves_full_fresh_qualified_rank_and_blacklist():
    manager = DynamicPairManager(
        connector=MagicMock(),
        quote_asset="USDT",
        max_active_pairs=30,
        min_volume_24h=2_000_000,
        max_spread_pct=0.2,
        blacklist=["BLOCKED-USDT"],
        require_fresh_metrics=True,
        preserve_full_rank=True,
    )
    manager.last_scan_started = 100.0
    for i in range(80):
        pair = f"P{i:02d}-USDT"
        metric = PairMetrics(
            symbol=pair,
            volume_24h=5_000_000 - i,
            spread_pct=0.1,
            last_scanned=100.0,
        )
        metric.calculate_score()
        manager.all_pairs[pair] = metric

    blocked = PairMetrics(
        symbol="BLOCKED-USDT",
        volume_24h=10_000_000,
        spread_pct=0.1,
        last_scanned=100.0,
    )
    blocked.calculate_score()
    manager.all_pairs[blocked.symbol] = blocked
    stale = PairMetrics(
        symbol="STALE-USDT",
        volume_24h=10_000_000,
        spread_pct=0.1,
        last_scanned=99.0,
    )
    stale.calculate_score()
    manager.all_pairs[stale.symbol] = stale

    active = manager._select_best_pairs(30)

    assert len(active) == 30
    assert "BLOCKED-USDT" not in active
    assert "STALE-USDT" not in active
    assert len(manager.candidate_pairs) == 50
    assert "P79-USDT" in manager.candidate_pairs


def test_dynamic_pair_manager_preserves_legacy_reserve_behavior_by_default():
    manager = DynamicPairManager(connector=MagicMock(), quote_asset="USDC")
    manager.last_scan_started = 100.0
    for i in range(80):
        metric = PairMetrics(
            symbol=f"P{i:02d}-USDC",
            volume_24h=5_000_000 - i,
            spread_pct=0.1,
            last_scanned=99.0 if i == 30 else 100.0,
        )
        metric.calculate_score()
        manager.all_pairs[metric.symbol] = metric

    active = manager._select_best_pairs(30)

    assert len(active) == 30
    assert len(manager.candidate_pairs) == 20
    assert "P30-USDC" in manager.candidate_pairs


@pytest.mark.asyncio
async def test_rotation_drops_invalid_current_route_without_replacement():
    controller = bare_controller()
    controller.config.max_coins_to_monitor = 30
    controller.config.coin_rotation_threshold = 1
    controller.config.pool_membership_cooldown_seconds = 0
    controller.config.min_24h_volume_usdt = 1_000_000
    controller.config.min_24h_volume_eur = Decimal("1_000_000")
    controller.config.get_effective_blacklist = lambda _name: []
    controller.rotation_threshold = 1
    controller.monitored_coins = ["INVALID-USDT", "VALID-USDT"]
    controller.coin_performance = {pair: 2 for pair in controller.monitored_coins}
    controller._pool_join_time = {pair: 0 for pair in controller.monitored_coins}
    controller.all_available_pairs = []
    controller.pair_volumes = {}
    controller.pair_spreads = {}
    controller._monitoring_market_supported = lambda pair: pair == "VALID-USDT"
    controller._subscribe_to_orderbook = MagicMock()
    controller._unsubscribe_from_orderbook = MagicMock()
    controller._prepare_monitoring_candidates = AsyncMock()
    controller._log_monitoring_selection = MagicMock()

    await controller._rotate_underperforming_coins()

    assert controller.monitored_coins == ["VALID-USDT"]
    controller._unsubscribe_from_orderbook.assert_called_once_with("INVALID-USDT")


@pytest.mark.asyncio
async def test_rotation_discards_stale_result_after_concurrent_pool_update():
    controller = bare_controller()
    controller.config.max_coins_to_monitor = 30
    controller.config.min_24h_volume_usdt = 1_000_000
    controller.config.min_24h_volume_eur = Decimal("1_000_000")
    controller.config.pool_membership_cooldown_seconds = 0
    controller.config.get_effective_blacklist = lambda _name: []
    controller.rotation_threshold = 1
    original = [f"O{i:02d}-USDT" for i in range(17)]
    controller.monitored_coins = original.copy()
    controller.coin_performance = {pair: 2 for pair in original}
    controller._pool_join_time = {pair: 0 for pair in original}
    controller.all_available_pairs = ["NEW-USDT"]
    controller.pair_volumes = {"NEW-USDT": 10_000_000}
    controller.pair_spreads = {"NEW-USDT": 0.001}
    controller._monitoring_market_supported = lambda _pair: True
    controller._subscribe_to_orderbook = MagicMock()
    controller._unsubscribe_from_orderbook = MagicMock()
    started = asyncio.Event()
    resume = asyncio.Event()

    async def wait_for_probe(_candidates):
        started.set()
        await resume.wait()

    controller._prepare_monitoring_candidates = AsyncMock(side_effect=wait_for_probe)
    controller._log_monitoring_selection = MagicMock()

    task = asyncio.create_task(controller._rotate_underperforming_coins())
    await asyncio.wait_for(started.wait(), timeout=2)
    controller.monitored_coins.append("DPM18-USDT")
    controller.coin_performance["DPM18-USDT"] = 0
    controller._pool_join_time["DPM18-USDT"] = 123.0
    resume.set()
    await task

    assert controller.monitored_coins == original + ["DPM18-USDT"]
    assert controller._pool_join_time["DPM18-USDT"] == 123.0
    assert controller.coin_performance["DPM18-USDT"] == 0
    controller._subscribe_to_orderbook.assert_not_called()
    controller._unsubscribe_from_orderbook.assert_not_called()


@pytest.mark.asyncio
async def test_refresh_discards_stale_result_after_concurrent_pool_update():
    controller = bare_controller()
    controller.config.max_coins_to_monitor = 30
    controller.config.min_24h_volume_usdt = 0
    controller.config.min_24h_volume_eur = Decimal("0")
    controller.config.pool_membership_cooldown_seconds = 0
    controller.config.get_effective_blacklist = lambda _name: []
    controller.monitored_coins = ["A-USDT"]
    controller.coin_performance = {"A-USDT": 0}
    controller._pool_join_time = {"A-USDT": 0}
    controller._monitoring_market_supported = lambda _pair: True
    controller._subscribe_to_orderbook = MagicMock()
    controller._unsubscribe_from_orderbook = MagicMock()
    started = asyncio.Event()
    resume = asyncio.Event()

    async def wait_for_probe(_candidates):
        started.set()
        await resume.wait()

    controller._prepare_monitoring_candidates = AsyncMock(side_effect=wait_for_probe)
    controller._update_monitored_coins_from_pool = (
        MultiCoinGridController._update_monitored_coins_from_pool.__get__(controller)
    )
    task = asyncio.create_task(controller._update_monitored_coins_from_pool(
        {"A-USDT": 1, "B-USDT": 2},
        {"A-USDT": 0.001, "B-USDT": 0.001},
    ))
    await asyncio.wait_for(started.wait(), timeout=2)
    controller.monitored_coins.append("C-USDT")
    controller.coin_performance["C-USDT"] = 0
    controller._pool_join_time["C-USDT"] = 321.0
    resume.set()
    await task

    assert controller.monitored_coins == ["A-USDT", "C-USDT"]
    assert "B-USDT" not in controller._pool_join_time


@pytest.mark.asyncio
async def test_rotation_replacements_do_not_consume_protected_or_cooldown_slots():
    controller = bare_controller()
    controller.config.max_coins_to_monitor = 30
    controller.config.min_24h_volume_usdt = 1_000_000
    controller.config.min_24h_volume_eur = Decimal("1_000_000")
    controller.config.pool_membership_cooldown_seconds = 1800
    controller.config.get_effective_blacklist = lambda _name: []
    controller.rotation_threshold = 1
    existing = [f"E{i:02d}-USDT" for i in range(30)]
    controller.monitored_coins = existing.copy()
    controller.coin_performance = {pair: 2 for pair in existing}
    now = 10_000.0
    controller.market_data_provider.time = lambda: now
    controller._pool_join_time = {
        pair: now if pair in {existing[2], existing[3]} else now - 3600
        for pair in existing
    }
    controller.active_coins = {existing[0]: "exec-0"}
    controller.current_exposure_per_coin = {existing[1]: Decimal("5")}
    replacements = ["N0-USDT", "N1-USDT"]
    controller.all_available_pairs = replacements
    controller.pair_volumes = {pair: 10_000_000 for pair in replacements}
    controller.pair_spreads = {pair: 0.001 for pair in replacements}
    controller._monitoring_market_supported = lambda _pair: True
    controller._subscribe_to_orderbook = MagicMock()
    controller._unsubscribe_from_orderbook = MagicMock()
    controller._prepare_monitoring_candidates = AsyncMock()
    controller._log_monitoring_selection = MagicMock()
    controller.executors_info = [
        SimpleNamespace(id="exec-0", trading_pair=existing[0], is_done=False)
    ]

    with patch("time.time", return_value=now):
        await controller._rotate_underperforming_coins()

    assert set(existing[:4]) <= set(controller.monitored_coins)
    assert set(replacements) <= set(controller.monitored_coins)
    assert len(controller.monitored_coins) == 30


@pytest.mark.asyncio
async def test_rotation_prioritizes_invalid_current_pair_before_valid_underperformer():
    controller = bare_controller()
    controller.config.max_coins_to_monitor = 17
    controller.config.min_24h_volume_usdt = 1_000_000
    controller.config.min_24h_volume_eur = Decimal("1_000_000")
    controller.config.pool_membership_cooldown_seconds = 0
    controller.config.get_effective_blacklist = lambda _name: []
    controller.rotation_threshold = 1
    valid = [f"V{i:02d}-USDT" for i in range(16)]
    invalid = "INVALID-USDT"
    controller.monitored_coins = valid + [invalid]
    controller.coin_performance = {pair: 2 for pair in controller.monitored_coins}
    controller._pool_join_time = {pair: 0 for pair in controller.monitored_coins}
    controller.all_available_pairs = ["REPLACEMENT-USDT"]
    controller.pair_volumes = {"REPLACEMENT-USDT": 10_000_000}
    controller.pair_spreads = {"REPLACEMENT-USDT": 0.001}
    controller._monitoring_market_supported = lambda pair: pair != invalid
    controller._subscribe_to_orderbook = MagicMock()
    controller._unsubscribe_from_orderbook = MagicMock()
    controller._prepare_monitoring_candidates = AsyncMock()
    controller._log_monitoring_selection = MagicMock()

    await controller._rotate_underperforming_coins()

    assert controller.monitored_coins == valid + ["REPLACEMENT-USDT"]
    controller._unsubscribe_from_orderbook.assert_called_once_with(invalid)


@pytest.mark.asyncio
async def test_rotation_skips_33_unproven_routes_and_fills_from_full_rank():
    controller = bare_controller()
    controller.config.max_coins_to_monitor = 30
    controller.config.min_24h_volume_usdt = 1_000_000
    controller.config.min_24h_volume_eur = Decimal("1_000_000")
    controller.config.coin_rotation_threshold = 1
    controller.config.pool_membership_cooldown_seconds = 0
    controller.config.get_effective_blacklist = lambda _name: []
    controller.rotation_threshold = 1
    controller.insufficient_balance_cooldown_seconds = 60
    controller.monitored_coins = [f"OLD{i:02d}-USDT" for i in range(30)]
    controller.coin_performance = {pair: 2 for pair in controller.monitored_coins}
    controller._pool_join_time = {pair: 0 for pair in controller.monitored_coins}
    candidates = [f"P{i:02d}-USDT" for i in range(80)]
    controller.all_available_pairs = candidates
    controller.pair_volumes = {
        pair: 10_000_000 - i for i, pair in enumerate(candidates)
    }
    controller.pair_spreads = {pair: 0.001 for pair in candidates}
    supported = set(candidates[33:])
    controller._monitoring_market_supported = lambda pair: pair in supported
    controller._monitoring_route_rejected = lambda pair: pair not in supported
    controller._subscribe_to_orderbook = MagicMock()
    controller._unsubscribe_from_orderbook = MagicMock()
    controller._log_monitoring_selection = MagicMock()
    controller._prepare_monitoring_candidates = AsyncMock()

    await controller._rotate_underperforming_coins()

    assert len(controller.monitored_coins) == 30
    assert set(controller.monitored_coins) == set(candidates[33:63])


@pytest.mark.asyncio
async def test_rotation_keeps_only_17_when_only_17_supported_candidates_exist():
    controller = bare_controller()
    controller.config.max_coins_to_monitor = 30
    controller.config.min_24h_volume_usdt = 1_000_000
    controller.config.min_24h_volume_eur = Decimal("1_000_000")
    controller.config.coin_rotation_threshold = 1
    controller.config.pool_membership_cooldown_seconds = 0
    controller.config.get_effective_blacklist = lambda _name: []
    controller.rotation_threshold = 1
    controller.monitored_coins = [f"OLD{i:02d}-USDT" for i in range(30)]
    controller.coin_performance = {pair: 2 for pair in controller.monitored_coins}
    controller._pool_join_time = {pair: 0 for pair in controller.monitored_coins}
    candidates = [f"P{i:02d}-USDT" for i in range(80)]
    controller.all_available_pairs = candidates
    controller.pair_volumes = {pair: 10_000_000 - i for i, pair in enumerate(candidates)}
    controller.pair_spreads = {pair: 0.001 for pair in candidates}
    supported = set(candidates[33:50])
    controller._monitoring_market_supported = lambda pair: pair in supported
    controller._monitoring_route_rejected = lambda pair: pair not in supported
    controller._subscribe_to_orderbook = MagicMock()
    controller._unsubscribe_from_orderbook = MagicMock()
    controller._log_monitoring_selection = MagicMock()
    controller._prepare_monitoring_candidates = AsyncMock()

    await controller._rotate_underperforming_coins()

    assert controller.monitored_coins == candidates[33:50]


@pytest.mark.asyncio
@pytest.mark.parametrize("replacement_count", [0, 2])
async def test_rotation_preserves_17_valid_existing_pairs_without_enough_replacements(
    replacement_count,
):
    controller = bare_controller()
    controller.config.max_coins_to_monitor = 30
    controller.config.min_24h_volume_usdt = 1_000_000
    controller.config.min_24h_volume_eur = Decimal("1_000_000")
    controller.config.coin_rotation_threshold = 1
    controller.config.pool_membership_cooldown_seconds = 0
    controller.config.get_effective_blacklist = lambda _name: []
    controller.rotation_threshold = 1
    existing = [f"OLD{i:02d}-USDT" for i in range(17)]
    controller.monitored_coins = existing.copy()
    controller.coin_performance = {pair: 2 for pair in existing}
    controller._pool_join_time = {pair: 0 for pair in existing}
    replacements = [f"NEW{i:02d}-USDT" for i in range(replacement_count)]
    controller.all_available_pairs = existing + replacements
    controller.pair_volumes = {
        pair: 10_000_000 - i
        for i, pair in enumerate(existing + replacements)
    }
    controller.pair_spreads = {pair: 0.001 for pair in existing + replacements}
    controller._monitoring_market_supported = lambda _pair: True
    controller._subscribe_to_orderbook = MagicMock()
    controller._unsubscribe_from_orderbook = MagicMock()
    controller._prepare_monitoring_candidates = AsyncMock()
    controller._log_monitoring_selection = MagicMock()

    await controller._rotate_underperforming_coins()

    assert len(controller.monitored_coins) == 17
    assert set(existing[replacement_count:]) <= set(controller.monitored_coins)
    assert set(replacements) <= set(controller.monitored_coins)


async def run_initial_discovery(controller):
    pairs = V3_TOP + NORMAL
    controller.config.use_dynamic_pair_discovery = True
    controller.config.manual_trading_pairs = None
    controller.config.min_24h_volume_usdt = 0
    controller.config.min_24h_volume_eur = 0
    controller.config.get_effective_blacklist = lambda _name: []
    controller.connector = SimpleNamespace(
        trading_pair_symbol_map_ready=lambda: True,
        trading_pair_symbol_map=AsyncMock(return_value={pair.replace("-", ""): pair for pair in pairs}),
    )

    async def call(func, *args):
        return await func(*args)

    controller._api_call_with_error_handling = call
    controller._get_ticker_data_safe = AsyncMock(return_value={
        normalize_bitget_pair(pair): {"a": ["1.001"], "b": ["1.0"]} for pair in pairs
    })
    controller._ticker_pair_metrics = MagicMock(return_value=({p: 1000 - i for i, p in enumerate(pairs)}, {}))
    controller.coin_discovery_refresh_interval = 0
    try:
        await controller.update_processed_data()
    except Exception:
        pass  # only the discovery prefix is under test; later stages need a full controller


@pytest.mark.asyncio
async def test_initial_discovery_classifies_v3_top_before_admission_and_uses_pairs_outside_top_n():
    controller = v3_aware_controller(set(V3_TOP))
    await run_initial_discovery(controller)
    assert controller.monitored_coins == ["AAA-USDT", "BBB-USDT"]
    controller._prepare_monitoring_candidates.assert_awaited_once_with(V3_TOP + NORMAL)
    controller._unsubscribe_from_orderbook.assert_not_called()  # r-pairs never entered the pool


@pytest.mark.asyncio
async def test_v2_pair_that_later_requires_v3_is_replaced_after_orderbook_classification():
    controller = v3_aware_controller(set())
    await run_initial_discovery(controller)
    assert controller.monitored_coins == ["rA-USDT", "rB-USDT"]

    controller.routes.update(dict.fromkeys(V3_TOP, "v3"))  # later 40502 learned by the data source
    tracker = SimpleNamespace(
        _initial_order_book_for_trading_pair=AsyncMock(side_effect=IOError("Crossed order book")),
        _trading_pairs=["rA-USDT", "rB-USDT"], _order_books={}, _data_source=None,
    )
    await controller._initialize_orderbook("rA-USDT", tracker)
    assert controller.monitored_coins == ["AAA-USDT", "BBB-USDT"]
    assert {c.args[0] for c in controller._unsubscribe_from_orderbook.call_args_list} == {"rA-USDT", "rB-USDT"}
    assert {"AAA-USDT", "BBB-USDT"} <= {c.args[0] for c in controller._subscribe_to_orderbook.call_args_list}


@pytest.mark.asyncio
async def test_book_unsubscribed_during_initialization_is_discarded():
    controller = v3_aware_controller(set())
    controller.monitored_coins = ["AAA-USDT"]
    tracker = SimpleNamespace(
        _initial_order_book_for_trading_pair=AsyncMock(return_value=MagicMock()),
        _trading_pairs=[], _order_books={}, _data_source=None,
    )
    await controller._initialize_orderbook("rA-USDT", tracker)
    assert tracker._order_books == {}


@pytest.mark.asyncio
async def test_pool_refresh_excludes_v3_but_keeps_protected_exposure():
    controller = v3_aware_controller(set(V3_TOP), max_coins=3)
    controller._update_monitored_coins_from_pool = MultiCoinGridController._update_monitored_coins_from_pool.__get__(
        controller)
    controller.config.min_24h_volume_usdt = 0
    controller.config.min_24h_volume_eur = 0
    controller.config.pool_membership_cooldown_seconds = 0
    controller.config.get_effective_blacklist = lambda _name: []
    controller.monitored_coins = ["rA-USDT", "rC-USDT"]
    controller.current_exposure_per_coin = {"rC-USDT": Decimal("5")}
    pairs = V3_TOP + NORMAL
    await controller._update_monitored_coins_from_pool(
        {p: 1000 - i for i, p in enumerate(pairs)}, {p: 0.001 for p in pairs})
    assert controller.monitored_coins == ["rC-USDT", "AAA-USDT", "BBB-USDT"]
    controller._unsubscribe_from_orderbook.assert_called_once_with("rA-USDT")
    controller._prepare_monitoring_candidates.assert_awaited_once()


@pytest.mark.asyncio
async def test_dynamic_scan_backfills_v3_top_from_ranked_candidates_and_keeps_executor():
    controller = v3_aware_controller(set(V3_TOP))
    controller.monitored_coins = ["rA-USDT"]
    controller.executors_info = [SimpleNamespace(is_done=False, trading_pair="rB-USDT")]
    controller.dynamic_pair_manager = SimpleNamespace(
        all_pairs={}, full_scan=AsyncMock(return_value=1), candidate_pairs=["AAA-USDT", "BBB-USDT"],
        _select_best_pairs=MagicMock(return_value={"rA-USDT", "rB-USDT"}),
    )
    await controller._run_dynamic_pair_scan()
    assert controller.monitored_coins == ["rB-USDT", "AAA-USDT"]
    controller._unsubscribe_from_orderbook.assert_called_once_with("rA-USDT")
    controller._prepare_monitoring_candidates.assert_awaited_once()
