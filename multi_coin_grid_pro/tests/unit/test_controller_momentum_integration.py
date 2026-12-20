"""
EPIC v3.4 Story 6: Controller Integration Tests

Tests that momentum guards are properly integrated into the controller:
- MomentumIndicatorService is instantiated
- Metrics are calculated during candidate evaluation
- Metrics are passed to allows_entry()
- Regime is detected and passed
"""
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest


class TestControllerMomentumIntegration:
    """Test momentum service integration in controller"""

    def test_momentum_service_instantiated(self):
        """Test: MomentumIndicatorService is imported and can be instantiated"""
        from multi_coin_grid_pro.indicators.momentum_indicators import MomentumIndicatorService

        # ASSERT: Service can be instantiated with connector_name
        service = MomentumIndicatorService(connector_name="kraken")
        assert service is not None, "MomentumIndicatorService should be instantiated"
        assert service.connector_name == "kraken", "Connector name should be set"

    def test_controller_has_momentum_service_attribute(self):
        """Test: Controller code references momentum_service"""
        import inspect

        from multi_coin_grid_pro.controllers.multi_coin_grid_controller import MultiCoinGridController

        # ASSERT: Check __init__ source code contains momentum_service
        source = inspect.getsource(MultiCoinGridController.__init__)
        assert "momentum_service" in source, "Controller __init__ should create momentum_service"
        assert "MomentumIndicatorService" in source, "Controller should import and instantiate MomentumIndicatorService"

    def test_check_smart_entry_v2_calculates_momentum(self):
        """Test: _check_smart_entry_v2 calculates momentum metrics"""
        import inspect

        from multi_coin_grid_pro.controllers.multi_coin_grid_controller import MultiCoinGridController

        # ASSERT: Check the shared Smart Entry evaluator source code
        source = inspect.getsource(MultiCoinGridController._evaluate_smart_entry_v2)
        assert "momentum_service.calculate_metrics" in source, "Should call calculate_metrics"
        assert "vwap_slope_15m_pct" in source, "Should extract vwap_slope_15m_pct"
        assert "accel_5m_pct" in source, "Should extract accel_5m_pct"
        assert "accel_15m_pct" in source, "Should extract accel_15m_pct"

    def test_allows_entry_receives_momentum_params(self):
        """Test: allows_entry is called with momentum parameters"""
        import inspect

        from multi_coin_grid_pro.controllers.multi_coin_grid_controller import MultiCoinGridController

        # ASSERT: Check the shared evaluator passes params to allows_entry
        source = inspect.getsource(MultiCoinGridController._evaluate_smart_entry_v2)
        assert "vwap_slope_15m_pct=vwap_slope_15m_pct" in source, "Should pass vwap_slope_15m_pct to allows_entry"
        assert "accel_5m_pct=accel_5m_pct" in source, "Should pass accel_5m_pct to allows_entry"
        assert "accel_15m_pct=accel_15m_pct" in source, "Should pass accel_15m_pct to allows_entry"
        assert "regime=regime" in source, "Should pass regime to allows_entry"

    def test_regime_is_detected_and_cached(self):
        """Test: Regime is detected and cached in _last_detected_regime"""
        import inspect

        from multi_coin_grid_pro.controllers.multi_coin_grid_controller import MultiCoinGridController

        # ASSERT: Check control_task caches regime
        source = inspect.getsource(MultiCoinGridController.control_task)
        assert "_last_detected_regime" in source, "Should cache detected regime in _last_detected_regime"

    def test_config_files_have_momentum_guard_config(self):
        """Test: Config files contain momentum guard configuration"""
        import yaml

        # ASSERT: Check spot_grid_kraken_eur.yaml
        with open("/home/mo/repos/hummingbot/multi_coin_grid_pro/config/spot_grid_kraken_eur.yaml") as f:
            config_prod = yaml.safe_load(f)

        assert "vwap_slope_guard_enabled" in config_prod["smart_entry_filter"], "Config should have vwap_slope_guard_enabled"
        assert "parabolic_detector_enabled" in config_prod["smart_entry_filter"], "Config should have parabolic_detector_enabled"
        assert "momentum_thresholds" in config_prod["smart_entry_filter"], "Config should have momentum_thresholds"

        # Check baseline thresholds
        thresholds = config_prod["smart_entry_filter"]["momentum_thresholds"]
        assert "baseline" in thresholds, "Should have baseline thresholds"
        assert "regimes" in thresholds, "Should have regime-specific thresholds"
        assert "BULL" in thresholds["regimes"], "Should have BULL regime thresholds"
        assert "CHOP" in thresholds["regimes"], "Should have CHOP regime thresholds"
        assert "BEAR" in thresholds["regimes"], "Should have BEAR regime thresholds"

        # ASSERT: Check spot_grid_bitget.yaml
        with open("/home/mo/repos/hummingbot/multi_coin_grid_pro/spot_bitget/config/spot_grid_bitget.yaml") as f:
            config_bitget = yaml.safe_load(f)

        assert "vwap_slope_guard_enabled" in config_bitget["smart_entry_filter"], "Bitget config should have vwap_slope_guard_enabled"
        assert "parabolic_detector_enabled" in config_bitget["smart_entry_filter"], "Bitget config should have parabolic_detector_enabled"
        assert "momentum_thresholds" in config_bitget["smart_entry_filter"], "Bitget config should have momentum_thresholds"

    def test_side_effect_free_smart_entry_preserves_live_decision_state(self):
        from multi_coin_grid_pro.controllers.multi_coin_grid_controller import MultiCoinGridController

        controller = object.__new__(MultiCoinGridController)
        controller.trend_calculator = MagicMock()
        controller.trend_calculator.get_trend.return_value = SimpleNamespace(
            candles=[SimpleNamespace()] * 288
        )
        controller._calculate_smart_entry_indicators = MagicMock(return_value=SimpleNamespace(
            price=Decimal("100"),
            rsi_14=50.0,
            vwap=Decimal("99"),
            atr_pct=1.0,
            wick_ratio=0.5,
            trend_1h_pct=0.5,
            trend_4h_pct=0.4,
            trend_24h_pct=1.0,
            change_5m_pct=0.1,
        ))
        controller._check_atr_fee_gate = MagicMock(return_value=(True, "ok"))
        controller.momentum_service = MagicMock()
        controller.momentum_service.calculate_metrics.return_value = SimpleNamespace(
            vwap_slope_15m_pct=0.1,
            accel_5m_pct=0.2,
            accel_15m_pct=0.3,
        )
        controller.smart_entry_v2 = MagicMock()
        controller.smart_entry_v2.allows_entry.return_value = (True, "allowed", MagicMock())
        controller.config = SimpleNamespace(
            connector_name="bitget",
            total_amount_quote=Decimal("40"),
        )
        controller._last_detected_regime = "CHOP"
        controller._last_entry_indicators = {"TEST-USDT": {"before": True}}
        controller._last_smart_entry_trace = "before"
        controller.cooldown_store = None
        controller.debug_trace_enabled = True
        controller._calculate_volatility_based_grid_count = MagicMock(return_value=4)
        controller._log_decision_trace = MagicMock()
        controller._record_entry_reject = MagicMock()
        controller._handle_parabolic_cooldown = MagicMock()
        controller._get_cached_grid_score = MagicMock(return_value=None)
        controller.logger = MagicMock()

        result = controller._evaluate_smart_entry_v2(
            "TEST-USDT",
            side_effect_free=True,
            order_size_quote=10.0,
        )

        assert result["allowed"] is True
        assert controller._last_entry_indicators == {"TEST-USDT": {"before": True}}
        assert controller._last_smart_entry_trace == "before"
        controller.smart_entry_v2.allows_entry.assert_called_once()
        assert controller.smart_entry_v2.allows_entry.call_args.kwargs["side_effect_free"] is True
        controller.momentum_service.calculate_metrics.assert_called_once()
        assert controller.momentum_service.calculate_metrics.call_args.kwargs["side_effect_free"] is True
        controller._log_decision_trace.assert_not_called()
        controller._record_entry_reject.assert_not_called()
        controller._handle_parabolic_cooldown.assert_not_called()

    def test_mtf_shadow_evaluation_fail_closes_without_mutating_state(self):
        from multi_coin_grid_pro.controllers.multi_coin_grid_controller import MultiCoinGridController

        controller = object.__new__(MultiCoinGridController)
        controller.config = SimpleNamespace(
            use_multi_timeframe_buy=True,
        )
        controller.trend_calculator = MagicMock()
        controller.trend_calculator.validate_trend.side_effect = RuntimeError("bad data")
        controller.trend_calculator.get_trend.return_value = SimpleNamespace(
            candles=[SimpleNamespace()] * 288,
        )
        controller._calculate_smart_entry_indicators = MagicMock(
            side_effect=RuntimeError("bad indicators")
        )
        controller.logger = MagicMock()
        controller._last_detected_regime = "CHOP"
        controller._entry_reject_counts = {"BEFORE": 1}
        before = {
            "regime": controller._last_detected_regime,
            "rejects": dict(controller._entry_reject_counts),
            "config": controller.config.__dict__.copy(),
        }

        protection = controller._check_multi_timeframe_buy("TEST-USDT")
        conditions = controller._check_multi_timeframe_buy_conditions(
            "TEST-USDT",
            fail_open_on_error=False,
        )

        assert protection is False
        assert conditions is False
        assert controller._last_detected_regime == before["regime"]
        assert controller._entry_reject_counts == before["rejects"]
        assert controller.config.__dict__ == before["config"]


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
