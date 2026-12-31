"""
Multi-Coin Grid Trading Controller

Main controller that implements the multi-coin grid trading strategy using
Hummingbot's Strategy V2 architecture.
"""

import asyncio
import json
import logging
import math
import time
import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

from hummingbot.connector.connector_base import ConnectorBase
from hummingbot.core.data_type.common import OrderType
from hummingbot.core.utils.async_utils import safe_ensure_future
from hummingbot.data_feed.market_data_provider import MarketDataProvider
from hummingbot.strategy_v2.controllers.controller_base import ControllerBase
from hummingbot.strategy_v2.executors.grid_executor.data_types import GridExecutorConfig, TripleBarrierConfig
from hummingbot.strategy_v2.executors.position_executor.data_types import TrailingStop
from hummingbot.strategy_v2.models.base import RunnableStatus
from hummingbot.strategy_v2.models.executor_actions import (
    CoalescedExecutorActions,
    CreateExecutorAction,
    ExecutorAction,
    StopExecutorAction,
)
from hummingbot.strategy_v2.models.executors import EarlyStopReason
from hummingbot.strategy_v2.models.executors_info import ExecutorInfo
from multi_coin_grid_pro.alerts.telegram_alerter import TelegramAlerter

# Config parsers
from multi_coin_grid_pro.core.config_loader import (
    MarketRegimeConfig,
    parse_market_regime_config,
    parse_performance_config,
    parse_time_based_config,
)

# Import from multi_coin_grid_pro package (actual implementation)
from multi_coin_grid_pro.core.drawdown_tracker import DrawdownTracker

# Items 1,5,6,8,9,13,14,15: New standalone modules
from multi_coin_grid_pro.core.entry_gateway import EntryGateway
from multi_coin_grid_pro.core.fill_quality_monitor import FillQualityMonitor
from multi_coin_grid_pro.core.global_risk_manager import GlobalRiskManager

# Feature 1.1: Market Regime Filter
from multi_coin_grid_pro.core.market_regime_integration import MarketRegimeIntegration
from multi_coin_grid_pro.core.meta_coin_ranker import MetaCoinRanker

# Feature 1.3: Performance Tracking
from multi_coin_grid_pro.core.performance_tracker import PerformanceTracker

# Phase 1B: Observability
from multi_coin_grid_pro.core.reason_codes import ReasonCode, Stage
from multi_coin_grid_pro.core.risk_buckets import BucketExposureTracker
from multi_coin_grid_pro.core.risk_units import exposure_pct_to_fraction, pct_to_fraction
from multi_coin_grid_pro.core.session_edge_detector import SessionEdgeDetector

# Feature 1.2: Time-Based Trading Rules
from multi_coin_grid_pro.core.time_based_integration import TimeBasedIntegration

# Task 3.1: Dynamic Slot Manager
from multi_coin_grid_pro.execution.dynamic_slot_manager import MIN_VIABLE_LEVELS, DynamicSlotManager

# Momentum sleeve paper trading
from multi_coin_grid_pro.execution.momentum_sleeve_manager import MomentumSleeveManager, build_momentum_sleeve_manager
from multi_coin_grid_pro.filters import CandleIndicators, SmartEntryConfig, SmartEntryFilter

# Story 6 Part 2: Momentum Indicators
from multi_coin_grid_pro.indicators.momentum_indicators import MomentumIndicatorService
from multi_coin_grid_pro.logic.bitget_depth import book_time_ms, capped_quote, check_book
from multi_coin_grid_pro.logic.cap_aware_reservation import (
    calculate_grid_plan,
    minimum_quantized_level_quote,
    spot_minimum_quote,
)
from multi_coin_grid_pro.logic.coin_selector import CoinSelector
from multi_coin_grid_pro.logic.exit_safety import (
    fee_aware_exit_decision,
    position_tracking_cleanup_allowed,
    stop_allowed_after_preclose,
)
from multi_coin_grid_pro.logic.fee_aware_filter import FeeAwareFilter, HourlyProfitEstimate  # noqa: F401
from multi_coin_grid_pro.logic.grid_sizer import DynamicGridSizer as DynamicGridSizerV2

# Hybrid Grid Bot v2.0 - New modular components
from multi_coin_grid_pro.logic.liquidity_aware_sizer import LiquidityAwareSizing
from multi_coin_grid_pro.logic.momentum_candidate_scorer import MomentumCandidateScorer
from multi_coin_grid_pro.logic.smart_entry import SmartEntryBaseConfig, SmartEntryFilter as SmartEntryFilterV2

# Story B2: Execution Audit Records
from multi_coin_grid_pro.models.execution_audit import AuditWriter, create_audit_from_executor
from multi_coin_grid_pro.observability.decision_logger import DecisionLogger
from multi_coin_grid_pro.observability.event_logger import EventLogger
from multi_coin_grid_pro.observability.snapshot_builders import (
    build_bot_state,
    build_filter_checks_from_trace,
    build_market_features,
    build_risk_context,
    build_rotation_context,
    build_strategy_state,
)

# Story 10: Cooldown Persistence
from multi_coin_grid_pro.persistence.cooldown_store import CooldownStore

# T1-K4: Entry Price Persistence
from multi_coin_grid_pro.persistence.entry_price_store import EntryPriceStore

# FIX-002: exactly-once realised PnL propagation
from multi_coin_grid_pro.persistence.realised_pnl_ledger import RealisedPnlLedger
from multi_coin_grid_pro.persistence.regime_telemetry import (
    EXIT_NOT_OBSERVED_RESTART,
    get_regime_store,
    publish_regime,
    publish_regime_failure,
)
from multi_coin_grid_pro.risk.pnl_tracker import RealtimePnLTracker

# US-005: Professional Risk Management
from multi_coin_grid_pro.risk.professional_risk_manager import PortfolioRisk, PositionRisk, ProfessionalRiskManager
from multi_coin_grid_pro.risk.risk_guard import RiskGuardV2
from multi_coin_grid_pro.scoring.atr_calibrator import ATRCalibrator
from multi_coin_grid_pro.scoring.trade_quality_scorer import TradeQualityScorer, quality_size_multiplier

# Story D1: Adaptive Timeout based on volatility
from multi_coin_grid_pro.utils.adaptive_timeout import AdaptiveTimeout, get_recommended_timeout

# US-004: Budget Allocator for capital tracking
from multi_coin_grid_pro.utils.budget_allocator import BudgetAllocator
from multi_coin_grid_pro.utils.candle_indicators import CandleIndicatorsCalculator
from multi_coin_grid_pro.utils.coin_discovery import CoinDiscovery
from multi_coin_grid_pro.utils.decision_trace import PairDecisionTrace
from multi_coin_grid_pro.utils.dynamic_grid_sizer import DynamicGridSizer

# US-007: Dynamic Pair Manager for two-tier pair discovery
from multi_coin_grid_pro.utils.dynamic_pair_manager import DynamicPairManager, normalize_bitget_pair

# Story C1: Log Throttling + Structured Logging
from multi_coin_grid_pro.utils.log_throttle import StructuredLogger, should_log

# US-006: Metrics Calculator for KPI tracking
from multi_coin_grid_pro.utils.metrics_calculator import MetricsCalculator

# US-003: Order Validation before exchange submission
from multi_coin_grid_pro.utils.order_validator import OrderValidator
from multi_coin_grid_pro.utils.trend_calculator import TrendCalculator, TrendStatus

from .multi_coin_grid_config import MultiCoinGridConfig

logger = logging.getLogger(__name__)


class MultiCoinGridController(ControllerBase):
    """
    Multi-Coin Grid Trading Controller

    This controller:
    1. Monitors multiple coins for trend opportunities
    2. Selects the best trending coin
    3. Creates a GridExecutor to trade that coin
    4. Switches to a different coin when trends change

    Uses Hummingbot's GridExecutor for order management, stop-loss, and tracking.
    """

    def __init__(self, config: MultiCoinGridConfig,
                 market_data_provider: MarketDataProvider,
                 actions_queue,
                 connectors: Dict[str, ConnectorBase] = None,
                 update_interval: float = 10.0):
        """
        Initialize the Multi-Coin Grid controller

        Args:
            config: Strategy configuration
            market_data_provider: Market data provider
            actions_queue: Queue for executor actions
            connectors: Dict of exchange connectors
            update_interval: How often to update (seconds)
        """
        try:
            print("\n🎯 CONTROLLER __INIT__ START\n")
            self.logger().info(f"🎯 CONTROLLER __INIT__ START - update_interval={update_interval}s")

            super().__init__(
                config=config,
                market_data_provider=market_data_provider,
                actions_queue=actions_queue,
                update_interval=update_interval
            )

            print("\n✅ super().__init__() completed\n")
            self.logger().info("✅ super().__init__() completed")

            self.config: MultiCoinGridConfig = config
            self.connectors = connectors or {}  # Store connectors dict
            self.logger().info(f"🔌 Available connectors: {list(self.connectors.keys())}")

            print(f"\n🎯 CONTROLLER __INIT__ CALLED - update_interval={update_interval}s\n")
            self.logger().info(f"🎯 MultiCoinGridController INIT - update_interval={update_interval}s")
        except Exception as e:
            print(f"\n❌ CONTROLLER __INIT__ FAILED: {e}\n")
            import traceback
            traceback.print_exc()
            self.logger().error(f"❌ CONTROLLER __INIT__ FAILED: {e}")
            self.logger().error(traceback.format_exc())
            raise

        # Get connector
        self.connector: Optional[ConnectorBase] = None
        self.base_connector: Optional[ConnectorBase] = None  # Base connector for price fetching in paper trading

        # Coin discovery and trend tracking
        self.coin_discovery: Optional[CoinDiscovery] = None
        self.trend_calculator: Optional[TrendCalculator] = None
        self._regime_macro_trends: Dict[str, Any] = {}
        self._lookback_fix_applied = False  # Flag to ensure lookback fix is applied once
        self.monitored_coins: List[str] = []
        self.all_available_pairs: List[str] = []  # All EUR pairs from exchange
        self.pair_volumes: Dict[str, float] = {}  # Store volume data for rotation: {pair: volume_eur}
        self.pair_spreads: Dict[str, float] = {}  # Store spread data: {pair: spread}
        self.coin_performance: Dict[str, int] = {}  # Track updates without trades per coin
        # Get rotation threshold from config, default to 90 if not set
        # Replace coin after X updates without trades
        self.rotation_threshold: int = getattr(config, 'coin_rotation_threshold', 90)

        # Pool membership cooldown (anti-churn): tracks when each coin joined the pool
        self._pool_join_time: Dict[str, float] = {}

        # Periodic coin discovery (auto-refresh pool)
        self.coin_discovery_refresh_interval: int = getattr(config, 'coin_discovery_refresh_interval_seconds', 3600)
        self._last_coin_discovery: float = 0.0  # Timestamp of last discovery scan

        # State tracking - MULTI-COIN SUPPORT
        # Legacy single-coin (for backwards compatibility when max_simultaneous_coins=1)
        self.active_coin: Optional[str] = None
        self.active_executor_id: Optional[str] = None
        # Multi-coin tracking: {coin: executor_id}
        self.active_coins: Dict[str, str] = {}
        self.last_switch_time: float = 0
        self.bot_start_time: float = time.time()  # Track when bot started (for startup delay)
        # Max simultaneous coins from config (default 1 for backwards compatibility)
        self.max_simultaneous_coins: int = getattr(config, 'max_simultaneous_coins', 1)

        # DYNAMIC ALLOCATION: Stores dynamically calculated grid count
        # Set by calculate_optimal_allocation, used by _create_grid_action
        self._dynamic_num_grids: Optional[int] = None

        # US-004: Budget Allocator - tracks reserved capital to prevent over-allocation
        self.budget_allocator = BudgetAllocator(
            fee_buffer_pct=Decimal("0.002"),  # 0.2% for fees
            quote_reserve_pct=Decimal("0.05"),  # Keep 5% reserve
            logger=self.logger()
        )

        # US-003: Order Validator - pre-validates orders before exchange submission
        self.order_validator: Optional[OrderValidator] = None  # Initialized when connector available

        # US-005: Professional Risk Manager - institutional-grade risk controls
        # NOTE: Config stores these as Decimal, but ProfessionalRiskManager expects float
        # max_daily_loss_pct is configured in percent (3.0 = 3%); ProfessionalRiskManager compares fractions.
        self.professional_risk_manager = ProfessionalRiskManager(
            max_daily_loss_pct=pct_to_fraction(getattr(config, 'max_daily_loss_pct', 3.0)),
            max_positions=getattr(config, 'max_simultaneous_coins', 6),
            atr_stop_multiplier=float(getattr(config, 'atr_stop_multiplier', 2.0)),
            min_stop_pct=float(getattr(config, 'min_stop_pct', 0.02)),
            max_stop_pct=float(getattr(config, 'max_stop_pct', 0.08)),
            time_based_stop_minutes=getattr(config, 'time_based_stop_minutes', 360),
            min_win_rate=float(getattr(config, 'min_win_rate', 0.35)),
        )

        # US-006: Metrics Calculator - KPI tracking and export
        from pathlib import Path
        self.metrics_calculator = MetricsCalculator(audit_dir=Path("audits"))
        self._last_metrics_calculation: float = 0.0
        self._metrics_calculation_interval: int = 3600  # Calculate metrics hourly

        # US-007: Dynamic Pair Manager - two-tier pair discovery (optional)
        self.dynamic_pair_manager: Optional[DynamicPairManager] = None
        self._use_dynamic_pair_manager: bool = getattr(config, 'use_dynamic_pair_manager', False)

        # NEW: Tracking voor coin rotation bij monitoring (without execution)
        self.monitoring_coin: Optional[str] = None  # Coin being monitored (maar niet geëxecuteerd)
        self.monitoring_start_time: float = 0  # When monitoring of this coin started
        self.session_blacklist: Dict[str, float] = {}  # {coin: timestamp_when_blacklisted}

        # ==============================================================================
        # STORY A2: SESSION BLACKLIST & ANTI-FLIPFLOP
        # ==============================================================================
        # Track which executors we've already processed for blacklisting (idempotency)
        self._processed_timeout_executors: set = set()  # Set of executor IDs we've already blacklisted

        # Phase 1.1: Stop-Loss tracking
        self.entry_prices: Dict[str, Decimal] = {}  # Track entry price per coin: {coin: entry_price}
        self.stop_loss_triggered: Dict[str, float] = {}  # Track stop-loss events: {coin: timestamp}

        # Phase 1.2: Circuit Breaker state
        self.circuit_breaker_active: bool = False
        self._pair_blocks: Dict[str, float] = {}
        self._pending_pair_exit: Optional[Tuple[str, str]] = None
        self._breaker_reason: str = ""
        self._last_pair_break_at: float = float("-inf")
        self.circuit_breaker_triggered_at: Optional[float] = None

        # Graceful stop: block new entries, stop when all executors finish
        self._graceful_stop_requested: bool = False
        self.price_history_for_volatility: Dict[str, List[Dict]] = {}  # {coin: [{price, timestamp}]}
        self.circuit_breaker_threshold_pct: float = 5.0  # 5% move in 1 minute = circuit breaker
        self.circuit_breaker_window_seconds: int = 60  # 1 minute window

        # Phase 1.3: API Error Handling state (with circuit breaker pattern)
        self.consecutive_api_errors: int = 0
        self.total_api_errors: int = 0  # Track total errors for permanent failure detection
        self.api_error_threshold: int = 10  # Pause after 10 consecutive errors
        self.max_total_errors: int = 100  # Permanent circuit breaker after 100 total errors
        self.api_error_paused: bool = False
        self.api_error_paused_at: Optional[float] = None
        self.last_api_error_time: float = 0
        self.api_error_backoff_seconds: float = 5.0  # Start with 5 second backoff
        self.max_backoff_seconds: float = 300.0  # Max 5 minutes backoff
        self.last_successful_api_call: float = time.time()
        self.permanent_api_failure: bool = False  # Circuit breaker open permanently
        self._last_pnl_reset_day = None
        self._last_pnl_reset_week = None
        self._last_pnl_reset_month = None

        self._last_logged_regime = None
        self._last_detected_regime = None  # Story 6 Part 2: Cache detected regime for momentum guards
        self._last_regime_score: float | None = None  # V2-06: Cache score for auto BEAR-light threshold
        self._last_regime_input_pair: Optional[str] = None
        self._last_regime_input_source: Optional[str] = None
        # V2-02: Regime smoothing — require N consecutive detections before switching
        self._regime_candidate: str | None = None
        self._regime_candidate_count: int = 0

        # ST-11: Idle mode state
        self._idle_mode_active: bool = False
        self._no_edge_cycles: int = 0
        self._idle_mode_log_counter: int = 0
        self._last_idle_scan_time: float = 0.0

        # Phase 1 fee-diagnostic: per-symbol consecutive loss streak tracker
        self._loss_streaks: Dict[str, int] = {}  # {symbol: consecutive_negative_roundtrips}

        # US16: Re-entry price guard — last exit mid-price per symbol
        self._last_exit_prices: Dict[str, float] = {}
        # US14: Hourly reject counters for decision logging
        self._entry_reject_hour: int = -1
        self._entry_reject_counts: Dict[str, int] = {}

        # Phase 1.4: Position Size Limits state
        self.current_exposure_per_coin: Dict[str, Decimal] = {}  # {coin: exposure_amount}
        self.total_exposure: Decimal = Decimal("0")

        # Global risk supervision
        self.risk_manager = GlobalRiskManager(
            reference_balance_quote=self.config.risk_reference_balance,
            limits=self.config.risk_limits,
        )
        # Wire R-unit for daily coin kill switch (item 4)
        self.risk_manager.set_r_unit(getattr(self.config, "r_unit_quote", 5.0))

        # Items 1,5,6,8,9,13,14,15: new module instances
        self.entry_gateway = EntryGateway(self.risk_manager)
        self.quality_scorer = TradeQualityScorer()
        _raw_limits = getattr(self.config, 'risk_bucket_limits', None)
        _bucket_config = None
        if _raw_limits:
            from multi_coin_grid_pro.core.risk_buckets import CoinBucket, RiskBucketConfig
            try:
                _bucket_config = RiskBucketConfig(
                    limits={CoinBucket(k): float(v) for k, v in _raw_limits.items()},
                    evidence_min_volume_usd=float(self.config.bucket_evidence_min_volume_usd),
                    evidence_max_spread_pct=float(self.config.bucket_evidence_max_spread_pct),
                )
            except Exception as _e:
                self.logger().warning(
                    f"⚠️  Item 9: Invalid risk_bucket_limits in config: {_e}. Using defaults."
                )
        self.bucket_tracker = BucketExposureTracker(
            portfolio_value=float(getattr(self.config, 'risk_reference_balance', 300.0)),
            config=_bucket_config,
        )
        self.session_edge_detector = SessionEdgeDetector()
        # Live mode: reference = account equity, optionally capped by the operator
        _cap = getattr(self.config, "risk_capital_cap_quote", None)
        self._risk_capital_cap: Optional[Decimal] = Decimal(str(_cap)) if _cap else None
        self._live_risk_reference_resolved: bool = False
        self._flat_capital_snapshot: Optional[Decimal] = None
        self._realised_since_flat: Decimal = Decimal("0")
        self._startup_reconciled: bool = False
        self._startup_block_reason: str = ""
        self._last_startup_check_ts: float = 0.0
        self._exposure_absent_since: Dict[str, float] = {}
        self.meta_ranker = MetaCoinRanker()
        self.fill_monitor = FillQualityMonitor()
        self.atr_calibrator = ATRCalibrator()
        self._quality_score: float = 50.0  # Last computed quality score (default neutral)
        self._atr_record_counts: Dict[str, int] = {}  # Track recordings per coin for periodic suggest()
        # Item 12/13/14: in-memory trade label buffer (no SQLite needed for session checks)
        self._trade_labels: list = []  # List[TradeLabel] — fed on close
        # Item 12/13/14: in-memory trade label buffer (no SQLite needed for session checks)
        self._trade_labels: list = []  # List[TradeLabel] — fed on close
        self._active_executor_notional: Decimal = Decimal("0")
        self._realised_executors_tracked: Dict[str, Decimal] = {}
        # FIX-002: executors handed over by the strategy just before they are
        # removed from the orchestrator. Without this the controller never sees
        # a closed executor and the kill switch is never fed.
        self._pending_realised_executors: list = []
        self._next_allocation_quote: Optional[Decimal] = None

        # Memory cleanup tracking (TTL-based)
        self._executor_creation_timestamps: Dict[str, float] = {}  # {executor_id: creation_time}
        self._trend_last_seen: Dict[str, float] = {}  # {coin: last_access_time}
        self._last_memory_cleanup_log: float = 0  # Hourly summary

        # Task 3.1: Dynamic Slot Manager
        dynamic_slots_cfg = getattr(config, 'dynamic_slots', {})
        # Add quote_asset for correct currency symbol in logging
        if isinstance(dynamic_slots_cfg, dict):
            dynamic_slots_cfg['quote_asset'] = getattr(config, 'quote_asset', 'EUR')
            # Add order size constraints for feasibility check
            dynamic_slots_cfg['min_order_amount_quote'] = getattr(config, 'min_order_amount_quote', 5)
            dynamic_slots_cfg['num_grids'] = getattr(config, 'num_grids', 8)
            dynamic_slots_cfg['total_amount_quote'] = getattr(config, 'total_amount_quote', None)
        self.dynamic_slot_manager = DynamicSlotManager(
            config=dynamic_slots_cfg,
            logger=self.logger()
        )
        if self.dynamic_slot_manager.enabled:
            self.logger().info(
                f"✅ Dynamic Slot Manager enabled "
                f"(min={self.dynamic_slot_manager.min_slots}, "
                f"max={self.dynamic_slot_manager.max_slots})"
            )
        else:
            self.logger().info(f"ℹ️  Dynamic Slot Manager disabled (using static max_simultaneous_coins={self.max_simultaneous_coins})")

        # Phase 1C: Observability - EventLogger
        observability_cfg = getattr(config, 'observability', {})

        # Robust config reading: support both dict and object/dataclass
        if isinstance(observability_cfg, dict):
            structured_events_enabled = observability_cfg.get('structured_events_enabled', False)
        else:
            structured_events_enabled = getattr(observability_cfg, 'structured_events_enabled', False)

        self.event_logger: Optional[EventLogger] = None

        # Phase 4: Scheduled Reporting - define interval FIRST before using it
        self._last_report_time: float = 0.0  # Track last time we generated report
        self._report_interval_minutes: int = getattr(
            getattr(config, 'observability', {}),
            'report_interval_minutes',
            60  # Default: hourly
        )
        self._console_reporter = None  # Will be initialized below if observability enabled

        if structured_events_enabled:
            try:
                from multi_coin_grid_pro.observability.event_logger import compute_config_hash

                # Robust config reading for nested values
                if isinstance(observability_cfg, dict):
                    events_output_dir = observability_cfg.get('events_output_dir', 'logs/events')
                    buffer_size = observability_cfg.get('buffer_size', 100)
                else:
                    events_output_dir = getattr(observability_cfg, 'events_output_dir', 'logs/events')
                    buffer_size = getattr(observability_cfg, 'buffer_size', 100)

                self.event_logger = EventLogger(
                    enabled=True,
                    output_dir=events_output_dir,
                    buffer_size=buffer_size
                )

                # Initialize ConsoleReporter for scheduled reports (Phase 4)
                try:
                    from pathlib import Path

                    from multi_coin_grid_pro.observability.console_reporter import ConsoleReporter

                    # Include instance_id in bot_name for isolation
                    instance_id = getattr(self.config, 'instance_id', None)
                    if instance_id:
                        bot_name = f"{self.config.connector_name}_multi_coin_grid_{instance_id}"
                    else:
                        bot_name = f"{self.config.connector_name}_multi_coin_grid"
                    self._console_reporter = ConsoleReporter(
                        Path(events_output_dir),
                        logger=self.logger(),
                        bot_name=bot_name,
                        config=self.config  # Pass full config for threshold analysis in US-E3.x v2 reports
                    )
                    self.logger().info(f"✅ ConsoleReporter initialized for {bot_name} (interval={self._report_interval_minutes}m)")
                except Exception as e:
                    self.logger().warning(f"ConsoleReporter initialization failed: {e}")

                # Emit config_loaded event with hash
                config_hash = compute_config_hash(config, logger=self.logger())
                self.event_logger.emit_config_loaded(
                    config_hash=config_hash,
                    config_keys={
                        "connector": config.connector_name,
                        "quote_asset": config.quote_asset,
                        "max_simultaneous_coins": getattr(config, 'max_simultaneous_coins', 1),
                        "use_smart_entry_filter": getattr(config, 'use_smart_entry_filter', False),
                        "use_multi_timeframe": getattr(config, 'use_multi_timeframe', False),
                    }
                )

                self.logger().info(f"✅ EventLogger initialized (buffer={buffer_size}, dir={events_output_dir})")
            except Exception as e:
                self.logger().error(f"Failed to initialize EventLogger: {e}")
                self.event_logger = None
        else:
            self.logger().info("ℹ️  Structured events disabled (observability.structured_events_enabled=false)")

        # AI-F1: Decision Snapshot Logger
        self.decision_logger: Optional[DecisionLogger] = None
        if structured_events_enabled:
            try:
                dl_dir = observability_cfg.get('decision_log_dir', 'data/decision_logs') if isinstance(observability_cfg, dict) else getattr(observability_cfg, 'decision_log_dir', 'data/decision_logs')  # noqa: E501
                dl_retention = observability_cfg.get('decision_log_retention_days', 90) if isinstance(observability_cfg, dict) else getattr(observability_cfg, 'decision_log_retention_days', 90)  # noqa: E501
                self.decision_logger = DecisionLogger(
                    enabled=True,
                    output_dir=dl_dir,
                    retention_days=dl_retention,
                )
                self.logger().info(f"✅ AI-F1 DecisionLogger initialized (dir={dl_dir})")
            except Exception as e:
                self.logger().error(f"DecisionLogger init failed: {e}")

        # Phase 1C: Correlation tracking (for observability)
        self._last_smart_entry_trace = None  # Stores last trace for correlation_id propagation
        self._last_entry_indicators: Dict[str, Any] = {}  # AI-F1: cached indicators per symbol
        self._adaptive_buy_shadow_states: Dict[str, Dict[str, Any]] = {}

        # PHASE 1 FIX #2 & #3: Drawdown tracking
        max_daily_loss_eur = getattr(config, 'max_daily_loss_eur', None)
        if max_daily_loss_eur:
            max_daily_loss_eur = Decimal(str(max_daily_loss_eur))

        self.drawdown_tracker = DrawdownTracker(
            max_daily_loss_pct=Decimal(str(getattr(config, 'max_daily_loss_pct', 5.0))),
            max_weekly_loss_pct=Decimal(str(getattr(config, 'max_weekly_loss_pct', 10.0))),
            max_monthly_loss_pct=Decimal(str(getattr(config, 'max_monthly_loss_pct', 15.0))),
            max_daily_loss_eur=max_daily_loss_eur,
            quote_asset=config.quote_asset,
            portfolio_value_calculator=self._calculate_drawdown_portfolio
        )

        # Phase 3: Switch Logic Improvements state
        self.last_grid_creation_time: float = 0  # Track when grid was created (Phase 4.4)
        self.last_grid_price: Dict[str, Decimal] = {}  # Track price when grid was created: {coin: price} (Phase 4.4)
        self.switch_costs: Dict[str, float] = {}  # Track calculated switch costs: {coin: cost} (Phase 3.2)

        # Insufficient balance cooldown tracking
        # Track when executor failed due to insufficient balance: {coin: timestamp}
        self.last_insufficient_balance_time: Dict[str, float] = {}
        # 30 minutes cooldown before retry (aligned with switch cooldown)
        self.insufficient_balance_cooldown_seconds: int = 1800

        # Automatic blacklist tracking (prevent loops)
        self.coin_error_count: Dict[str, int] = {}  # Track errors per coin: {coin: error_count}
        self.max_errors_per_coin: int = 5  # Auto-blacklist after 5 errors
        self.auto_blacklisted_coins: set = set()  # Coins automatically blacklisted

        # Persistent NL-restricted pairs (survive restarts) — written on first 51155 detection
        connector = getattr(config, 'connector_name', 'exchange')
        self._nl_restricted_file = Path("conf") / f"nl_restricted_{connector}.json"
        self._load_persistent_nl_restrictions()

        # Trend update scheduling
        self._last_trend_update: float = 0.0  # Track last time we fetched ticker data

        # ===== HYBRID GRID: SmartEntry Filter + Dynamic Grid Sizer =====
        # SmartEntry Filter (ML-lite entry decision system)
        self.smart_entry_filter: Optional[SmartEntryFilter] = None
        if getattr(config, 'use_smart_entry_filter', False):
            smart_config_dict = getattr(config, 'smart_entry_filter', {})
            smart_config = SmartEntryConfig(**smart_config_dict) if smart_config_dict else SmartEntryConfig()
            # Pass market_data_provider and connector_name for order book queries
            self.smart_entry_filter = SmartEntryFilter(
                smart_config,
                exchange=self.market_data_provider,
                connector_name=self.config.connector_name
            )
            self.logger().info("🧠 SmartEntryFilter enabled (with slippage + depth protection)")

        # Dynamic Grid Sizer (ATR-based 3-7 grids)
        self.dynamic_grid_sizer: Optional[DynamicGridSizer] = None
        if getattr(config, 'use_dynamic_grid_sizer', False):
            grid_config_dict = getattr(config, 'dynamic_grid_sizer', {})
            self.dynamic_grid_sizer = DynamicGridSizer(**grid_config_dict) if grid_config_dict else DynamicGridSizer()
            self.logger().info("📊 DynamicGridSizer enabled (3-7 grids based on ATR)")

        # Candle Indicators Calculator (for SmartEntry)
        self.candle_calc = CandleIndicatorsCalculator()

        # Story D1: Adaptive Timeout Calculator
        self.adaptive_timeout = AdaptiveTimeout(
            base_timeout_sec=self.config.no_fill_timeout_sec,
            atr_period=14
        )

        # Story 6 Part 2: Momentum Indicator Service
        self.momentum_service = MomentumIndicatorService(connector_name=config.connector_name)
        self.momentum_candidate_scorer: Optional[MomentumCandidateScorer] = None
        self.momentum_sleeve_manager: Optional[MomentumSleeveManager] = None
        self._momentum_rejected_log_ts: Dict[str, float] = {}
        momentum_cfg = getattr(config, 'momentum_sleeve', {}) or {}
        momentum_mode = self._momentum_config_mode(momentum_cfg)
        if momentum_mode in ('detect_only', 'paper'):
            self.momentum_candidate_scorer = MomentumCandidateScorer(
                self._momentum_config_as_dict(momentum_cfg)
            )
            self.logger().info(
                f"📈 MomentumCandidateScorer enabled (mode={momentum_mode}, no real orders)"
            )
        else:
            self.logger().info("📈 MomentumCandidateScorer disabled")
        if momentum_mode == 'paper':
            self.momentum_sleeve_manager = build_momentum_sleeve_manager(
                self._momentum_config_as_dict(momentum_cfg)
            )
            self.logger().info("📈 MomentumSleeveManager enabled (paper mode)")

        # Story 10: Cooldown Persistence (restart-safe parabolic cooldowns)
        self.cooldown_store: Optional[CooldownStore] = None
        self.parabolic_blacklist: Dict[str, float] = {}  # In-memory cache: {symbol: expiry_timestamp}
        self._last_cooldown_cleanup: float = time.time()
        self._cooldown_cleanup_interval: int = 300  # Cleanup expired cooldowns every 5 minutes

        # Initialize CooldownStore if parabolic persistence enabled
        # Use instance_id for DB path isolation (EUR/USD separation)
        smart_cfg = getattr(config, 'smart_entry_filter', {})
        if smart_cfg.get('parabolic_cooldown_persist', False):
            try:
                instance_id = getattr(config, 'instance_id', None)
                if instance_id:
                    db_path = f"data/cooldowns_{instance_id}.db"
                else:
                    db_path = "data/cooldowns.db"
                self.cooldown_store = CooldownStore(db_path)
                self.logger().info(f"✅ Story 10: CooldownStore initialized ({db_path})")
            except Exception as e:
                self.logger().error(f"❌ Story 10: CooldownStore init failed: {e}")
                self.cooldown_store = None

        # T1-K4: Entry Price Persistence
        try:
            instance_id = getattr(config, 'instance_id', None)
            ep_db_path = f"data/entry_prices_{instance_id}.db" if instance_id else "data/entry_prices.db"
            self.entry_price_store = EntryPriceStore(ep_db_path, logger=self.logger())
            self.logger().info(f"✅ T1-K4: EntryPriceStore initialized ({ep_db_path})")
        except Exception as e:
            self.logger().error(f"❌ T1-K4: EntryPriceStore init failed: {e}")
            self.entry_price_store = None

        # FIX-002: durable exactly-once ledger for realised PnL propagation.
        # Guarantees the kill switch, drawdown tracker and phantom-loss
        # correction each see a closed executor once, and once only, across
        # restarts.
        try:
            instance_id = getattr(config, 'instance_id', None)
            rl_db_path = (
                f"data/realised_pnl_ledger_{instance_id}.db" if instance_id
                else "data/realised_pnl_ledger.db"
            )
            self.realised_pnl_ledger = RealisedPnlLedger(rl_db_path, logger=self.logger())
            self.logger().info(f"✅ FIX-002: RealisedPnlLedger initialized ({rl_db_path})")
        except Exception as e:
            self.logger().error(f"❌ FIX-002: RealisedPnlLedger init failed: {e}")
            self.realised_pnl_ledger = None

        # ===== HYBRID GRID BOT V2.0 - New Modular Components =====
        # Telegram Alerter
        telegram_cfg = getattr(config, 'telegram', {})
        self.telegram_alerter = TelegramAlerter(
            bot_token=telegram_cfg.get('bot_token', '') if isinstance(telegram_cfg, dict) else '',
            chat_id=telegram_cfg.get('chat_id', '') if isinstance(telegram_cfg, dict) else '',
            logger=self.logger()
        )

        # Real-time P&L Tracker
        self.pnl_tracker_v2 = RealtimePnLTracker(
            starting_balance=Decimal(str(config.risk_reference_balance)),
            logger=self.logger()
        )

        # Risk Guard v2.0 (Kill Switch)
        self.risk_guard_v2 = RiskGuardV2(
            cfg={
                'max_daily_loss_pct': float(getattr(config, 'max_daily_loss_pct', 3.0)),
                'max_weekly_loss_pct': float(getattr(config, 'max_weekly_loss_pct', 8.0)),
                'max_monthly_loss_pct': float(getattr(config, 'max_monthly_loss_pct', 12.0)),
                'max_daily_loss_eur': float(getattr(config, 'max_daily_loss_eur', 0)) if getattr(config,
                                                                                                 'max_daily_loss_eur', None) else None,  # noqa: E501
                # Config stores fractions (0.15 = 15%); RiskGuard expects percent (15)
                'max_exposure_per_coin_pct': float(
                    exposure_pct_to_fraction(getattr(config, 'max_exposure_per_coin_pct', 0.40))) * 100,
                'max_total_exposure_pct': float(
                    exposure_pct_to_fraction(getattr(config, 'max_total_exposure_pct', 0.80))) * 100,
            },
            pnl_tracker=self.pnl_tracker_v2,
            alerter=self.telegram_alerter,
            logger=self.logger(),
            event_logger=self.event_logger,  # Pass EventLogger for Phase 2 observability
            connector_name=config.connector_name  # Pass connector name for event filtering
        )
        self._kill_switch_logged = False  # Prevent CRITICAL spam every tick

        # SmartEntry Filter v2.0 (with coin profiles)
        self.smart_entry_v2: Optional[SmartEntryFilterV2] = None
        if getattr(config, 'use_smart_entry_filter', False):
            smart_filter_cfg = getattr(config, 'smart_entry_filter', {})
            if smart_filter_cfg:
                base_cfg = SmartEntryBaseConfig(**smart_filter_cfg)
                coin_profiles = getattr(config, 'coin_profiles', None) or {}  # Handle None from YAML
                self.smart_entry_v2 = SmartEntryFilterV2(
                    base_cfg,
                    coin_profiles,
                    self.logger(),
                    exchange_connector=self.market_data_provider,
                    connector_name=config.connector_name,  # FIX: Pass connector name for bid/ask lookup
                    event_logger=self.event_logger
                )
                # RE-01: Store original YAML limits so adaptive baseline can't loosen them
                from dataclasses import asdict
                self._yaml_smart_entry_limits = asdict(base_cfg)
                self.logger().info("🧠 SmartEntry v2.0: ENABLED (with coin profiles)")

        # Dynamic Grid Sizer v2.0 (ATR-based)
        self.grid_sizer_v2: Optional[DynamicGridSizerV2] = None
        if getattr(config, 'use_dynamic_grid_sizer', False):
            grid_sizer_cfg = getattr(config, 'dynamic_grid_sizer', {})
            if grid_sizer_cfg:
                self.grid_sizer_v2 = DynamicGridSizerV2(grid_sizer_cfg, self.logger())
                self.logger().info("📊 DynamicGridSizer v2.0: ENABLED (3-7 ATR-based grids)")

        # Coin Selector v2.0 (Dynamic Discovery)
        core_universe = getattr(config, 'core_universe', None)
        manual_pairs = getattr(config, 'manual_trading_pairs', None)
        blacklist = getattr(config, 'blacklist', None)

        self.coin_selector_v2 = CoinSelector(
            cfg={
                'blacklist': list(blacklist) if blacklist else [],
                'core_universe': list(core_universe) if core_universe else [],
                'min_24h_volume_eur': int(self._minimum_quote_volume()),
                'max_entry_spread_pct': float(getattr(config, 'max_entry_spread_pct', 0.5)),
                'quote_asset': config.quote_asset,
                'use_dynamic_pair_discovery': getattr(config, 'use_dynamic_pair_discovery', True),
                'manual_trading_pairs': list(manual_pairs) if manual_pairs else [],
            },
            logger=self.logger()
        )

        # ===== FEATURE 1.1: MARKET REGIME FILTER =====
        # Store config for lazy initialization (needs trend_calculator which is created later)
        self.market_regime_filter: Optional[MarketRegimeIntegration] = None
        self._market_regime_config: Optional[MarketRegimeConfig] = None
        self._market_regime_enabled: bool = False  # Store enabled flag separately
        regime_dict = getattr(config, 'market_regime', None)
        if regime_dict:
            try:
                # Extract 'enabled' from config dict BEFORE parsing (MarketRegimeConfig doesn't have this field)
                self._market_regime_enabled = regime_dict.get('enabled', False)
                self._market_regime_config = parse_market_regime_config({"market_regime": regime_dict})
                status = "WILL ENABLE" if self._market_regime_enabled else "DISABLED"
                self.logger().info(f"⚪ Feature 1.1: Market Regime config loaded ({status})")
            except Exception as e:
                self.logger().warning(f"⚠️  Feature 1.1 config parse failed: {e}")

        # ===== FEATURE 1.2: TIME-BASED TRADING RULES =====
        self.time_based_filter: Optional[TimeBasedIntegration] = None
        time_dict = getattr(config, 'time_based_rules', None)
        if time_dict:
            try:
                time_config = parse_time_based_config({"time_based_rules": time_dict})
                self.time_based_filter = TimeBasedIntegration(time_config)
                self.logger().info("✅ Feature 1.2: Time-Based Filter initialized")
            except Exception as e:
                self.logger().warning(f"⚠️  Feature 1.2 disabled: {e}")

        # ===== FEATURE 1.2b: LIQUIDITY-AWARE SMART SIZING =====
        self.liquidity_aware_sizer: Optional[LiquidityAwareSizing] = None
        liquidity_dict = getattr(config, 'liquidity_aware_sizing', None)
        if liquidity_dict:
            try:
                self.liquidity_aware_sizer = LiquidityAwareSizing(liquidity_dict, self.logger())
                if liquidity_dict.get('enabled', False):
                    self.logger().info("✅ Feature 1.2b: Liquidity-Aware Sizing initialized")
            except Exception as e:
                self.logger().warning(f"⚠️  Feature 1.2b disabled: {e}")

        # ===== FEATURE 1.3: PERFORMANCE TRACKING =====
        self.performance_tracker: Optional[PerformanceTracker] = None
        self._last_performance_report_time: float = time.time()
        perf_dict = getattr(config, 'performance_tracking', None)
        if perf_dict:
            try:
                perf_config = parse_performance_config({"performance_tracking": perf_dict})
                self.performance_tracker = PerformanceTracker(perf_config)
                self.logger().info("✅ Feature 1.3: Performance Tracker initialized")
            except Exception as e:
                self.logger().warning(f"⚠️  Feature 1.3 disabled: {e}")

        # ===== DECISION TRACE SYSTEM =====
        self.debug_trace_enabled = getattr(config, 'debug_trace_enabled', False)
        self.debug_trace_format = getattr(config, 'debug_trace_format', 'compact')
        self.debug_trace_log_accepted = getattr(config, 'debug_trace_log_accepted', False)
        self.debug_trace_log_rejected = getattr(config, 'debug_trace_log_rejected', True)
        if self.debug_trace_enabled:
            self.logger().info(f"🔍 Decision Trace: ENABLED (format={self.debug_trace_format})")

        # ===== US-008: STALENESS GUARD =====
        from multi_coin_grid_pro.utils.staleness_guard import StalenessGuard
        self.staleness_guard: Optional[StalenessGuard] = None
        staleness_enabled = getattr(config, 'staleness_guard_enabled', True)
        if staleness_enabled:
            self.staleness_guard = StalenessGuard(
                max_price_age_ms=getattr(config, 'max_price_age_ms', 2000),
                max_orderbook_age_ms=getattr(config, 'max_orderbook_age_ms', 5000),
                enabled=True,
                logger=self.logger()
            )
            self.logger().info("🕐 US-008: StalenessGuard ENABLED")
        else:
            self.logger().info("ℹ️  US-008: StalenessGuard DISABLED")

        # ===== US-009: CONFIG SANITY CHECK =====
        from multi_coin_grid_pro.utils.config_validator import ConfigValidator
        try:
            validator = ConfigValidator(config, self.logger())
            # Block on critical in production (paper_trading=False)
            paper_trading = getattr(config, 'paper_trading', True)
            validation_result = validator.validate_and_log(
                block_on_critical=not paper_trading
            )
            if validation_result.has_critical and paper_trading:
                self.logger().warning(
                    "⚠️  US-009: Critical config issues found - continuing in paper trading mode"
                )
        except Exception as e:
            self.logger().error(f"❌ US-009: Config validation failed: {e}")

        # ===== US-002: PAIR HEALTH MONITOR (AUTO-QUARANTINE) =====
        from multi_coin_grid_pro.utils.pair_health_monitor import PairHealthMonitor
        quarantine_cfg = getattr(config, 'auto_quarantine', {})
        self.pair_health_monitor: Optional[PairHealthMonitor] = None
        if quarantine_cfg.get('enabled', True):  # Enabled by default
            self.pair_health_monitor = PairHealthMonitor(
                quarantine_threshold=quarantine_cfg.get('threshold', 10),
                quarantine_window_sec=quarantine_cfg.get('window_sec', 120),
                quarantine_duration_sec=quarantine_cfg.get('duration_sec', 900),
                enabled=True,
                logger=self.logger(),
                event_logger=self.event_logger
            )
        else:
            self.logger().info("ℹ️  US-002: PairHealthMonitor DISABLED")

        # ===== ADAPTIVE REGIME DETECTION (Phase 1: Logging Only) =====
        self.regime_detector = None

        # ===== ORDERBOOK PREFETCH (Phase 1: Shadow Mode) =====
        from collections import deque
        self.prefetch_timestamps: deque = deque(maxlen=100)  # Track prefetch attempts for rate limiting
        self.filter_resolver = None
        regime_detection_cfg = getattr(config, 'adaptive_regime_detection', None)
        if regime_detection_cfg and regime_detection_cfg.get('enabled', False):
            try:
                self.logger().info("🌡️  Loading Adaptive Regime Detection modules...")
                from multi_coin_grid_pro.utils.adaptive_filter_resolver import AdaptiveFilterResolver
                from multi_coin_grid_pro.utils.regime_detector import RegimeDetector

                self.logger().info("   ✅ Modules imported successfully")
                self.regime_detector = RegimeDetector(regime_detection_cfg, self.logger())
                self.logger().info("   ✅ RegimeDetector initialized")

                adaptive_filters_cfg = getattr(config, 'adaptive_filters', {})
                self.filter_resolver = AdaptiveFilterResolver(adaptive_filters_cfg, self.logger())
                self.logger().info("   ✅ AdaptiveFilterResolver initialized")

                logging_only = regime_detection_cfg.get('logging_only', True)
                mode_str = "LOGGING ONLY" if logging_only else "ACTIVE"
                self.logger().info(f"🌡️  Adaptive Regime Detection: ENABLED ({mode_str})")
                self.logger().info(f"   Bull threshold: >={regime_detection_cfg.get('bull_score_min', 5.0)}")
                self.logger().info(f"   Chop range: [{regime_detection_cfg.get('chop_score_min', -3.0)}, {regime_detection_cfg.get('bull_score_min', 5.0)})")
                self.logger().info(f"   Bear threshold: <{regime_detection_cfg.get('bear_score_max', -3.0)}")
            except Exception as e:
                import traceback
                self.logger().error(f"❌ Adaptive Regime Detection failed to initialize: {e}")
                self.logger().error(f"   Full traceback:\n{traceback.format_exc()}")
                self.regime_detector = None
                self.filter_resolver = None

        # ===== GRID SUITABILITY SCORER (Per-Coin Mean-Reversion Fitness) =====
        self.grid_suitability_scorer = None
        grid_suitability_cfg = getattr(config, 'grid_suitability', None)
        if grid_suitability_cfg and grid_suitability_cfg.get('enabled', False):
            try:
                from multi_coin_grid_pro.utils.grid_suitability_scorer import GridSuitabilityScorer
                self.grid_suitability_scorer = GridSuitabilityScorer(grid_suitability_cfg, self.logger())
                mode_str = "LOGGING ONLY" if grid_suitability_cfg.get('logging_only', True) else "ACTIVE"
                self.logger().info(f"📐 Grid Suitability Scorer: ENABLED ({mode_str})")
                self.logger().info(f"   Min score: {grid_suitability_cfg.get('min_grid_score', 0.30)}")
                self.logger().info(f"   Lookback: {grid_suitability_cfg.get('lookback_candles', 48)} candles")
            except Exception as e:
                self.logger().error(f"❌ Grid Suitability Scorer failed to initialize: {e}")
                self.grid_suitability_scorer = None

        self.logger().info("=" * 80)
        self.logger().info("🚀 MULTI-COIN GRID CONTROLLER INITIALIZED (v3.3)")
        self.logger().info("=" * 80)
        self.logger().info(f"Exchange: {config.connector_name}")
        self.logger().info(f"Quote Asset: {config.quote_asset}")
        self.logger().info(f"Max Coins: {config.max_coins_to_monitor}")
        self.logger().info(f"Trend Lookback: {config.trend_lookback_minutes} min")
        self.logger().info(f"Min Trend: {config.trend_min_change_pct}%")
        self.logger().info(f"Switch Cooldown: {config.min_switch_interval_seconds / 60:.0f} min")
        self.logger().info(f"Grid Capital: €{config.total_amount_quote}")
        if config.stop_loss_pct is not None:
            self.logger().info(f"Stop Loss: -{config.stop_loss_pct * 100}%")
        else:
            self.logger().info("Stop Loss: DISABLED (relying on trend/emergency exits)")
        if self.smart_entry_filter:
            self.logger().info("🧠 SmartEntry (legacy): ENABLED")
        if self.smart_entry_v2:
            self.logger().info("🧠 SmartEntry v2.0: ENABLED")
        if self.dynamic_grid_sizer:
            self.logger().info("📊 Dynamic Grids (legacy): ENABLED (3-7)")
        if self.grid_sizer_v2:
            self.logger().info("📊 DynamicGridSizer v2.0: ENABLED")
        self.logger().info("🛡️  RiskGuard v2.0: ENABLED")
        self.logger().info("💰 P&L Tracker v2.0: ENABLED")
        if self.telegram_alerter.enabled:
            self.logger().info("📱 Telegram Alerts: ENABLED")
        if self.market_regime_filter:
            self.logger().info("🌍 Feature 1.1: Market Regime Filter ENABLED")
        if self.time_based_filter:
            self.logger().info("⏰ Feature 1.2: Time-Based Filter ENABLED")
        if self.performance_tracker:
            self.logger().info("📊 Feature 1.3: Performance Tracker ENABLED")
        self.logger().info("=" * 80)

    @property
    def _balance_currency(self) -> str:
        """Return the configured balance currency, falling back to quote asset."""
        return getattr(self.config, "balance_currency", None) or self.config.quote_asset

    def _spot_cap2_enabled(self) -> bool:
        config = getattr(self, "config", None)
        if not issubclass(type(config), MultiCoinGridConfig) or config.spot_cap2_market is None:
            return False
        # Recheck after programmatic updates, including unvalidated model_copy().
        config.validate_spot_cap2_market()
        return True

    def _grid_rule_minimum(self, rules, price: Decimal, upper_price: Decimal) -> Decimal:
        if self._spot_cap2_enabled():
            if (
                str(self.config.connector_name).removesuffix("_paper_trade") == "kraken"
                and not Decimal(str(rules.min_notional_size)).is_finite()
            ):
                raise ValueError("Kraken costmin is not finite")
            if (
                str(self.config.connector_name).removesuffix("_paper_trade") == "kraken"
                and Decimal(str(rules.min_notional_size)) <= 0
            ):
                raise ValueError("Kraken costmin is unavailable")
            return spot_minimum_quote(rules, max(price, upper_price))
        return Decimal(str(rules.min_notional_size))

    def _cap_aware_reservation_enabled(self) -> bool:
        if self._spot_cap2_enabled():
            return True
        connector = str(getattr(self.config, "connector_name", "")).removesuffix("_paper_trade")
        return bool(
            connector == "bitget"
            and str(getattr(self.config, "quote_asset", "")).upper() == "USDT"
            and getattr(self.config, "cap_aware_reservation_enabled", False) is True
        )

    def _effective_buy_cap_for_reservation(self, timestamp: Optional[float] = None) -> Optional[int]:
        cap = self._executor_open_order_cap(
            self.market_data_provider.time() if timestamp is None else timestamp
        )
        return cap if cap is None or cap > 0 else None

    def _minimum_cap_aware_reservation(self, symbol: str) -> Optional[Tuple[Decimal, Decimal]]:
        if not self._cap_aware_reservation_enabled():
            minimum_grid = Decimal(str(self.config.min_order_amount_quote)) * MIN_VIABLE_LEVELS
            return minimum_grid, minimum_grid
        try:
            trend = self.trend_calculator.get_trend(symbol)
            rules = self.connector.trading_rules[symbol]
            price = Decimal(str(trend.current_price))
            quote_per_level = minimum_quantized_level_quote(
                price=price,
                min_order_amount_quote=Decimal(str(self.config.min_order_amount_quote)),
                min_notional_size=self._grid_rule_minimum(rules, price, price),
                min_base_amount_increment=Decimal(str(rules.min_base_amount_increment)),
            )
            minimum_grid = quote_per_level * MIN_VIABLE_LEVELS
            cap = self._effective_buy_cap_for_reservation()
            executable = int(MIN_VIABLE_LEVELS) if cap is None else min(int(MIN_VIABLE_LEVELS), cap)
            return minimum_grid, quote_per_level * Decimal(str(executable))
        except Exception as exc:
            fallback = Decimal(str(self.config.min_order_amount_quote)) * MIN_VIABLE_LEVELS
            self.logger().warning(
                "[CAP_AWARE_RESERVATION] symbol=%s binding_limit=PREVIEW "
                "reason=CONSERVATIVE_MINIMUM_FALLBACK detail=%s",
                symbol,
                exc,
            )
            return fallback, fallback

    def _reservation_for_executor_config(
        self,
        executor_config,
    ) -> Tuple[Decimal, Decimal, Decimal]:
        theoretical = Decimal(str(executor_config.total_amount_quote))
        custom = executor_config.custom_info if isinstance(executor_config.custom_info, dict) else {}
        enabled = bool(
            self._cap_aware_reservation_enabled()
            and custom.get("cap_aware_reservation_enabled") is True
        )
        if not enabled:
            return theoretical, theoretical, Decimal(
                str(self.config.min_order_amount_quote)
            ) * MIN_VIABLE_LEVELS
        try:
            reservation = Decimal(str(custom["financial_reservation"]))
            minimum_grid = Decimal(str(custom["minimum_grid_budget"]))
        except (ArithmeticError, KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"invalid CAP-aware reservation metadata: {exc}") from exc
        if not reservation.is_finite() or reservation <= 0:
            raise ValueError("invalid CAP-aware financial reservation")
        if not minimum_grid.is_finite() or minimum_grid <= 0:
            raise ValueError("invalid CAP-aware minimum grid budget")
        if self._spot_cap2_enabled():
            # Never grant a reduced reservation for a foreign or incomplete executor plan.
            if (
                getattr(executor_config, "connector_name", None) != self.config.connector_name
                or not str(getattr(executor_config, "trading_pair", "")).endswith(f"-{self.config.quote_asset}")
                or getattr(executor_config, "max_executed_open_orders", None) != 2
                or custom.get("executable_buy_levels") != 2
                or custom.get("effective_buy_cap") != 2
            ):
                raise ValueError("CAP 2 executor scope or buy limit mismatch")
            levels = custom.get("planned_grid_levels")
            commitments = custom.get("buy_level_commitments")
            if (
                type(levels) is not int or levels < int(MIN_VIABLE_LEVELS)
                or not isinstance(commitments, dict) or len(commitments) != levels
            ):
                raise ValueError("incomplete CAP 2 grid")
            try:
                per_level = Decimal(str(custom["quote_per_level"]))
                if (
                    not theoretical.is_finite() or not per_level.is_finite() or per_level <= 0
                    or minimum_grid > theoretical or per_level * levels > theoretical
                    or per_level * 2 != reservation
                    or any(Decimal(str(commitments[f"L{i}"])) != per_level for i in range(levels))
                ):
                    raise ValueError("inconsistent CAP 2 reservation")
            except (ArithmeticError, KeyError, TypeError) as exc:
                raise ValueError("invalid CAP 2 commitments") from exc
        return theoretical, reservation, minimum_grid

    def _reservation_for_grid_action(self, grid_action) -> Tuple[Decimal, Decimal, Decimal]:
        return self._reservation_for_executor_config(grid_action.executor_config)

    def _minimum_quote_volume(self) -> Decimal:
        """Return the connector's existing effective quote-volume threshold."""
        connector = str(getattr(self.config, "connector_name", "")).removesuffix("_paper_trade")
        if connector == "bitget" and str(getattr(self.config, "quote_asset", "")).upper() == "USDT":
            if hasattr(self.config, "min_24h_volume_usdt"):
                value = self.config.min_24h_volume_usdt
                if value is None:
                    raise ValueError("Bitget min_24h_volume_usdt is unresolved")
                return Decimal(str(value))
            return Decimal(str(self.config.min_24h_volume_eur))
        return Decimal(str(getattr(
            self.config,
            "min_24h_volume_usdt",
            self.config.min_24h_volume_eur,
        )))

    def _get_quote_balances_for_allocation(self) -> Tuple[Decimal, Decimal, Decimal]:
        """
        Return raw quote balance, effective quote balance, and internally reserved quote.

        The BudgetAllocator subtracts reservations during check_budget(). Allocation
        should size from effective balance, but budget checks must receive raw balance
        to avoid subtracting the same reservation twice.
        """
        try:
            connector = getattr(self, "connector", None)
            if connector is None:
                connector = self.connectors.get(self.config.connector_name)
            balance_ccy = self._balance_currency
            fresh, fresh_reason = self._balance_data_fresh()
            if not fresh:
                raise RuntimeError(fresh_reason)
            raw_available_balance = Decimal(str(connector.get_available_balance(balance_ccy)))
            self.logger().debug(
                f"📊 Available balance for grid: {raw_available_balance} {balance_ccy}"
            )
        except Exception as e:
            # Fail closed: never size from a nominal config amount when the real balance is unknown
            if should_log("balance_unavailable_for_sizing", interval_sec=300):
                self.logger().warning(f"Available balance unavailable ({e}) - no new entries sized")
            raw_available_balance = Decimal("0")

        budget_reserved = self.budget_allocator.total_reserved
        effective_available_balance = max(Decimal("0"), raw_available_balance - budget_reserved)

        if budget_reserved > Decimal("0"):
            self.logger().debug(
                f"📊 Effective balance after reservations: {effective_available_balance} "
                f"(raw: {raw_available_balance}, reserved: {budget_reserved})"
            )

        return raw_available_balance, effective_available_balance, budget_reserved

    @staticmethod
    def _early_stop_reason_from_stop_reason(
        stop_reason: Optional[str],
        emergency: bool = False,
    ) -> Optional[EarlyStopReason]:
        reason = (stop_reason or "").lower()
        if reason == "stop_loss":
            return EarlyStopReason.STOP_LOSS
        if reason == "hard_stop_exit":
            return EarlyStopReason.HARD_STOP_EXIT
        if reason == "emergency_exit":
            return EarlyStopReason.EMERGENCY_EXIT
        if reason == "profit_lock":
            return EarlyStopReason.PROFIT_LOCK
        if reason == "time_stop":
            return EarlyStopReason.TIME_STOP
        if reason == "api_error_threshold":
            return EarlyStopReason.RISK_GUARD
        if "switch" in reason:
            return EarlyStopReason.STRATEGY_SWITCH
        if emergency:
            return EarlyStopReason.EMERGENCY_EXIT
        return None

    def stop(self):
        """
        Explicit cleanup on controller shutdown.

        Phase 1C: Flush EventLogger if present to ensure all events are written.
        Call this from strategy stop() or cleanup path.
        """
        try:
            if hasattr(self, 'event_logger') and self.event_logger:
                self.event_logger.close()
                self.logger().info("✅ EventLogger flushed and closed")
        except Exception as e:
            self.logger().error(f"Error closing EventLogger: {e}")
        try:
            if hasattr(self, 'decision_logger') and self.decision_logger:
                self.decision_logger.close()
                stats = self.decision_logger.stats
                self.logger().info(
                    f"✅ AI-F1 DecisionLogger closed "
                    f"(logged={stats['total_logged']}, errors={stats['total_errors']})"
                )
        except Exception as e:
            self.logger().error(f"Error closing DecisionLogger: {e}")

    def _log_decision_trace(self, trace: PairDecisionTrace):
        """
        Log decision trace based on config settings.

        Phase 1C: Also emit structured events if EventLogger is enabled.

        Correlation ID Pattern:
            - Generated per candidate evaluation (e.g., UUID at start of determine_executor_actions)
            - Stored in trace.correlation_id (single source of truth)
            - Passed via trace through all stages (SmartEntry, MTF, Risk, Execution)
            - No global state (_current_correlation_id) - explicit parameter passing only
            - Links all rejection/acceptance events for same trading decision

        Args:
            trace: PairDecisionTrace instance with stage, reason_code, correlation_id populated
        """
        if not trace.enabled:
            return

        # Phase 1C: Emit structured event if configured
        # Fix: Only require trace.stage (success has no reason_code)
        if self.event_logger and trace.stage:
            try:
                if trace.accepted:
                    self.event_logger.emit_gate_passed(
                        correlation_id=trace.correlation_id or "unknown",
                        symbol=trace.trading_pair,
                        stage=trace.stage,
                        metadata={
                            "exchange": trace.exchange,
                            "strategy": trace.strategy,
                            "final_reason": trace.final_reason or "all checks passed"
                        },
                        connector=self.config.connector_name
                    )
                else:
                    # Denied events MUST have reason_code
                    if trace.reason_code:
                        self.event_logger.emit_gate_denied(
                            correlation_id=trace.correlation_id or "unknown",
                            symbol=trace.trading_pair,
                            stage=trace.stage,
                            reason_code=trace.reason_code,
                            reason_msg=trace.final_reason or "rejected",
                            metadata={
                                "exchange": trace.exchange,
                                "strategy": trace.strategy,
                                "rejected_by": trace.rejected_by
                            },
                            connector=self.config.connector_name
                        )
                    else:
                        self.logger().warning(f"Denied event missing reason_code: {trace.trading_pair}")
            except Exception as e:
                # Event emission errors should never break trading
                self.logger().error(f"Error emitting structured event: {e}")

        # Original logging behavior
        should_log = (
            (trace.accepted and self.debug_trace_log_accepted)
            or (not trace.accepted and self.debug_trace_log_rejected)
        )

        if not should_log:
            return

        # Choose format based on config
        try:
            if self.debug_trace_format == "detailed":
                self.logger().info(trace.to_detailed_log())
            elif self.debug_trace_format == "json":
                self.logger().info(f"DECISION_TRACE: {trace.to_json()}")
            else:  # compact (default)
                self.logger().info(trace.to_compact_log())
        except Exception as e:
            # Trace errors should never break trading
            self.logger().error(f"Error logging decision trace: {e}")

    # ── AI-F1: Decision Snapshot Logging ──────────────────────────

    def _log_entry_decision(
        self,
        symbol: str,
        accepted: bool,
        rejected_by: Optional[str] = None,
        reason_code: Optional[str] = None,
        reason_msg: Optional[str] = None,
        trace=None,
    ) -> None:
        """Log an entry decision snapshot.  Never raises."""
        if not self.decision_logger:
            return
        try:
            snap = self.decision_logger.create_snapshot("entry", symbol, self.config.connector_name)
            snap.outcome = "accepted" if accepted else "rejected"
            snap.rejected_by = rejected_by
            snap.reason_code = reason_code
            snap.reason_msg = reason_msg
            snap.market = build_market_features(
                symbol, self.trend_calculator,
                last_entry_indicators=self._last_entry_indicators,
            )
            snap.strategy = build_strategy_state(
                self.active_coins, self._get_current_max_slots(),
                self.monitored_coins, self.config,
            )
            snap.bot_state = build_bot_state(
                self.bot_start_time,
                self.circuit_breaker_active,
                self.api_error_paused,
                paper_trading=getattr(self.config, "paper_trading", False),
            )
            snap.risk = build_risk_context(self.risk_manager, self.drawdown_tracker)
            snap.filter_checks = build_filter_checks_from_trace(trace)
            self.decision_logger.log(snap)
        except Exception as e:
            self.logger().error(f"AI-F1 _log_entry_decision failed (non-fatal): {e}")

    def _v204_shadow_log(self, est) -> None:
        """
        V2-04: Write hourly-profit estimate to a persistent daily JSONL file.

        Survives log rotation; use this data to calibrate fills_calibration_factor.
        File: data/v204_shadow/v204_YYYY-MM-DD.jsonl
        Each line: {"ts":..., "symbol":..., "atr_pct":..., "spacing_pct":...,
                    "fills_per_h":..., "net_per_level_pct":...,
                    "expected_hourly_pct":..., "threshold":..., "passed":...}
        """
        try:
            import json
            import time
            from datetime import datetime, timezone
            from pathlib import Path

            shadow_dir = Path("data/v204_shadow")
            shadow_dir.mkdir(parents=True, exist_ok=True)
            today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            path = shadow_dir / f"v204_{today}.jsonl"

            record = {
                "ts": round(time.time(), 3),
                "symbol": est.symbol,
                "atr_pct": round(est.atr_pct, 4),
                "spacing_pct": round(est.grid_level_spacing_pct, 4),
                "fills_per_h": round(est.fills_per_hour, 3),
                "net_per_level_pct": round(est.net_profit_per_level_pct, 4),
                "expected_hourly_pct": round(est.expected_hourly_profit_pct, 4),
                "threshold": round(est.min_profit_per_hour_pct, 4),
                "passed": est.passed,
            }
            with path.open("a") as fh:
                fh.write(json.dumps(record) + "\n")
        except Exception:
            pass  # shadow logging never blocks trading

    def _log_rotation_decision(
        self,
        symbol: str,
        accepted: bool,
        from_coin: Optional[str] = None,
        rejected_by: Optional[str] = None,
        reason_msg: Optional[str] = None,
        hold_time_sec: float = 0.0,
        from_trend_pct: float = 0.0,
        to_trend_pct: float = 0.0,
        switch_cost: Optional[float] = None,
    ) -> None:
        """Log a rotation/switch decision snapshot.  Never raises."""
        if not self.decision_logger:
            return
        try:
            snap = self.decision_logger.create_snapshot("rotation", symbol, self.config.connector_name)
            snap.outcome = "accepted" if accepted else "rejected"
            snap.rejected_by = rejected_by
            snap.reason_msg = reason_msg
            snap.market = build_market_features(
                symbol, self.trend_calculator,
                last_entry_indicators=self._last_entry_indicators,
            )
            snap.strategy = build_strategy_state(
                self.active_coins, self._get_current_max_slots(),
                self.monitored_coins, self.config,
            )
            snap.bot_state = build_bot_state(
                self.bot_start_time,
                self.circuit_breaker_active,
                self.api_error_paused,
                paper_trading=getattr(self.config, "paper_trading", False),
            )
            snap.risk = build_risk_context(self.risk_manager, self.drawdown_tracker)
            snap.rotation = build_rotation_context(
                from_coin=from_coin,
                to_coin=symbol,
                from_trend_pct=from_trend_pct,
                to_trend_pct=to_trend_pct,
                hold_time_sec=hold_time_sec,
                switch_cost=switch_cost,
            )
            self.decision_logger.log(snap)
        except Exception as e:
            self.logger().error(f"AI-F1 _log_rotation_decision failed (non-fatal): {e}")

    def _log_selection_trace(
        self,
        top_coins: list,
        best_coin: Optional[str],
        candidate_rejections: list,
        rejection_reason: Optional[str],
    ) -> None:
        """ST-06a: Log a single structured selection funnel summary per tick.

        Captures the entire decision chain from monitored pool to final
        selection in one log entry so operators can explain why a coin
        was or wasn't selected.  Never raises.
        """
        try:
            monitored = len(self.monitored_coins)
            active = len(self.active_coins)

            # Gather trend-calculator debug info
            debug = getattr(self.trend_calculator, '_debug_info', {})
            sufficient_data = debug.get('sufficient', 0)
            total_tracked = debug.get('total', 0)
            qualifying = debug.get('all_count', 0)
            depth_filtered = debug.get('depth_filtered', 0)

            # Summarise per-filter rejection counts
            reject_counts: dict = {}
            for rej in candidate_rejections:
                key = rej.get("filter", "unknown")
                reject_counts[key] = reject_counts.get(key, 0) + 1

            funnel = {
                "monitored_pool": monitored,
                "active_grids": active,
                "sufficient_data": sufficient_data,
                "total_tracked": total_tracked,
                "qualifying_coins": qualifying,
                "depth_filtered": depth_filtered,
                "top_coins": len(top_coins),
                "rejections": reject_counts,
                "best_coin": best_coin,
                "rejection_reason": rejection_reason,
            }

            self.logger().info(f"📊 Selection funnel: {funnel}")

            # Also log to DecisionLogger JSONL if available
            if self.decision_logger:
                snap = self.decision_logger.create_snapshot(
                    "selection_funnel", best_coin or "NONE",
                    self.config.connector_name,
                )
                snap.outcome = "selected" if best_coin else "no_selection"
                snap.reason_msg = rejection_reason
                snap.filter_checks = funnel
                self.decision_logger.log(snap)
        except Exception:
            pass  # Non-critical observability — never block trading

    def _handle_parabolic_cooldown(self, symbol: str, reason: str):
        """
        Story 10: Handle parabolic detection cooldown persistence

        Args:
            symbol: Trading pair symbol
            reason: Rejection reason containing parabolic trigger info
        """
        try:
            # Get cooldown duration from config
            smart_cfg = getattr(self.config, 'smart_entry_filter', {})
            cooldown_minutes = smart_cfg.get('parabolic_cooldown_minutes', 30)
            cooldown_sec = cooldown_minutes * 60
            shadow_mode = smart_cfg.get('parabolic_detector_shadow_mode', True)

            # Update in-memory cache
            expiry_ts = time.time() + cooldown_sec
            self.parabolic_blacklist[symbol] = expiry_ts

            # Persist to database if enabled (and NOT in shadow mode)
            if self.cooldown_store and not shadow_mode:
                self.cooldown_store.set_cooldown(
                    connector=self.config.connector_name,
                    symbol=symbol,
                    reason="PARABOLIC",
                    cooldown_sec=cooldown_sec
                )
                self.logger().info(
                    f"✅ Story 10: Parabolic cooldown persisted for {symbol} ({cooldown_minutes}min)"
                )
            elif shadow_mode:
                self.logger().info(
                    f"[SHADOW] Story 10: Would persist cooldown for {symbol} ({cooldown_minutes}min)"
                )

        except Exception as e:
            self.logger().error(f"❌ Story 10: Failed to handle cooldown for {symbol}: {e}")

    def _calculate_portfolio_value(self) -> Decimal:
        """
        Calculate the BOT's portfolio value in quote asset.

        Uses executor data (position_size_quote, position_pnl_quote) to value
        coins held by active executors, avoiding reliance on connector balance
        lookups which can fail silently (e.g. asset name mismatches, stale data).

        Returns:
            Bot portfolio value in quote asset
        """
        try:
            quote_balance = self.connector.get_balance(self._balance_currency)
            total_value = quote_balance
            coin_value_total = Decimal("0")

            # Add market value of coins held by ACTIVE executors
            # position_size_quote + position_pnl_quote + position_fees_quote
            # = position_size_base × mid_price (true mark-to-market)
            if hasattr(self, 'executors_info') and self.executors_info:
                for ei in self.executors_info:
                    if not ei.is_active:
                        continue
                    ci = ei.custom_info or {}
                    pos_size = Decimal(str(ci.get('position_size_quote', 0)))
                    pos_pnl = Decimal(str(ci.get('position_pnl_quote', 0)))
                    pos_fees = Decimal(str(ci.get('position_fees_quote', 0)))
                    coin_value = pos_size + pos_pnl + pos_fees
                    if coin_value > 0:
                        coin_value_total += coin_value

            # Add value of held positions (executors that closed with POSITION_HOLD)
            if hasattr(self, 'positions_held') and self.positions_held:
                for pos in self.positions_held:
                    # amount × breakeven_price = cost basis; unrealized_pnl = market move
                    held_value = pos.amount * pos.breakeven_price + pos.unrealized_pnl_quote
                    if held_value > 0:
                        coin_value_total += held_value

            total_value += coin_value_total

            if coin_value_total > 0:
                self.logger().debug(
                    f"📊 Portfolio: quote={quote_balance:.2f} + coins={coin_value_total:.2f} "
                    f"= {total_value:.2f} {self._balance_currency}"
                )

            return total_value

        except Exception as e:
            self.logger().error(f"Error calculating portfolio value: {e}")
            return self.connector.get_balance(self._balance_currency)

    def _calculate_drawdown_portfolio(self) -> Decimal:
        """
        Calculate WORKING CAPITAL for drawdown tracking.

        Excludes positions_held (orphaned/frozen positions from previous runs)
        because their price fluctuations should not trigger drawdown limits
        on active trading capital. Only includes:
        - Quote asset balance (free cash)
        - Active executor positions (coins currently being traded)

        This prevents phantom drawdown from orphan coin price swings and
        ensures the drawdown limit is meaningful relative to tradeable capital.

        Returns:
            Working capital in quote asset
        """
        try:
            quote_balance = self.connector.get_balance(self._balance_currency)
            total_value = quote_balance
            active_coin_value = Decimal("0")

            # Only count ACTIVE executor positions (not positions_held)
            if hasattr(self, 'executors_info') and self.executors_info:
                for ei in self.executors_info:
                    if not ei.is_active:
                        continue
                    ci = ei.custom_info or {}
                    pos_size = Decimal(str(ci.get('position_size_quote', 0)))
                    pos_pnl = Decimal(str(ci.get('position_pnl_quote', 0)))
                    pos_fees = Decimal(str(ci.get('position_fees_quote', 0)))
                    coin_value = pos_size + pos_pnl + pos_fees
                    if coin_value > 0:
                        active_coin_value += coin_value

            total_value += active_coin_value

            return total_value

        except Exception as e:
            self.logger().error(f"Error calculating drawdown portfolio: {e}")
            return self.connector.get_balance(self._balance_currency)

    def _get_current_max_slots(self) -> int:
        """
        Task 3.1: Get current max slots based on dynamic slot manager or static config.

        Returns dynamic slots if enabled, otherwise falls back to static max_simultaneous_coins.

        Returns:
            int: Current maximum simultaneous trading slots
        """
        if not self.dynamic_slot_manager.enabled:
            self.logger().info(
                f"[REGIME_ROUTE] source=static detected=None normalized=static "
                f"slots={self.max_simultaneous_coins} balance=n/a"
            )
            return self.max_simultaneous_coins

        # Get current portfolio value. Bitget sizes slots on working capital only:
        # positions_held are unreconciled history (orphan fills), not tradeable capital.
        slot_basis = (
            "working_capital"
            if str(getattr(self.config, "connector_name", "")).lower().startswith("bitget")
            else "portfolio"
        )
        try:
            if slot_basis == "working_capital":
                account_balance = self._calculate_drawdown_portfolio()
            else:
                account_balance = self._calculate_portfolio_value()
        except Exception as e:
            self.logger().warning(f"Failed to calculate portfolio value for dynamic slots: {e}, using static fallback")
            cached_regime = getattr(self, "_last_detected_regime", None)
            self.logger().info(
                f"[REGIME_ROUTE] source=portfolio_error detected={cached_regime or 'None'} "
                f"normalized={cached_regime or 'baseline'} slots={self.max_simultaneous_coins} balance=n/a"
            )
            return self.max_simultaneous_coins

        # Get current regime
        regime_source = "baseline_fallback"
        detected_regime = None
        try:
            current_regime = None
            if self.market_regime_filter:
                regime_state = self.market_regime_filter.get_market_regime_state()
                if regime_state:
                    raw_regime = getattr(regime_state, "regime", None)
                    if raw_regime:
                        current_regime = str(raw_regime).upper()
                    elif hasattr(regime_state, "is_favorable"):
                        current_regime = "BULL" if regime_state.is_favorable else "BEAR"
                    detected_regime = current_regime
                    regime_source = "market_regime_filter"

            if not current_regime:
                cached_regime = getattr(self, "_last_detected_regime", None)
                current_regime = cached_regime or "baseline"
                detected_regime = cached_regime
                regime_source = "adaptive_cached" if cached_regime else "baseline_fallback"
        except Exception as e:
            self.logger().warning(f"Failed to get regime for dynamic slots: {e}, using cached/baseline")
            cached_regime = getattr(self, "_last_detected_regime", None)
            current_regime = cached_regime or "baseline"
            detected_regime = cached_regime
            regime_source = "adaptive_cached" if cached_regime else "baseline_fallback"

        # Calculate dynamic slots
        dynamic_slots = self.dynamic_slot_manager.get_dynamic_slots(
            account_balance_eur=account_balance,
            current_regime=current_regime,
            static_fallback=self.max_simultaneous_coins
        )

        self.logger().info(
            f"[REGIME_ROUTE] source={regime_source} detected={detected_regime or 'None'} "
            f"normalized={current_regime} slots={dynamic_slots} balance={account_balance} basis={slot_basis}"
        )

        return dynamic_slots

    def _get_dynamic_slots_count(self) -> int:
        """Compatibility alias for dynamic slot routing tests."""
        return self._get_current_max_slots()

    async def _handle_api_error(self, error: Exception, operation: str) -> None:
        """
        Phase 1.3: Handle API errors with consecutive counting, exponential backoff,
        and circuit breaker pattern (max retries before permanent failure)

        Args:
            error: The exception that occurred
            operation: Description of the operation that failed
        """
        current_time = time.time()
        self.last_api_error_time = current_time
        self.consecutive_api_errors += 1
        self.total_api_errors += 1

        # Circuit breaker: Check for permanent failure
        if self.total_api_errors >= self.max_total_errors:
            if not self.permanent_api_failure:
                self.permanent_api_failure = True
                self.logger().critical(
                    f"🔴 CIRCUIT BREAKER OPEN - PERMANENT FAILURE!\n"
                    f"   Total API errors: {self.total_api_errors}\n"
                    f"   Bot will stop trading permanently\n"
                    f"   Manual intervention required - check API keys, network, exchange status"
                )
            return

        # Detect specific error types
        error_msg = str(error).lower()
        is_rate_limit = any(term in error_msg for term in ['rate limit', '429', 'too many requests'])
        is_maintenance = any(term in error_msg for term in ['maintenance', '503', 'service unavailable'])
        is_timeout = any(term in error_msg for term in ['timeout', 'timed out', 'connection'])

        # Exponential backoff for rate limits
        if is_rate_limit:
            self.api_error_backoff_seconds = min(
                self.api_error_backoff_seconds * 2,
                self.max_backoff_seconds
            )
            self.logger().warning(
                f"⚠️  Rate limit hit - backing off for {self.api_error_backoff_seconds:.1f}s"
            )

        # Log error details
        error_type = (
            "RATE_LIMIT" if is_rate_limit else
            "MAINTENANCE" if is_maintenance else
            "TIMEOUT" if is_timeout else
            "API_ERROR"
        )

        self.logger().warning(
            f"⚠️  API Error ({error_type}) in {operation}: {error}\n"
            f"   Consecutive errors: {self.consecutive_api_errors}/{self.api_error_threshold}"
        )

        # Check if we should pause
        if self.consecutive_api_errors >= self.api_error_threshold:
            if not self.api_error_paused:
                self.api_error_paused = True
                self.api_error_paused_at = current_time
                self.logger().critical(
                    "🛑 API ERROR THRESHOLD REACHED!\n"
                    f"   {self.consecutive_api_errors} consecutive errors\n"
                    "   Trading PAUSED - Manual resume required\n"
                    f"   Last error: {error_type} in {operation}"
                )

                # Stop active executor if exists
                if self.active_coin and self.active_executor_id and self._is_executor_actually_active():
                    self.logger().critical("🛑 Stopping active executor due to API errors")
                    stop_action = self._create_stop_action(
                        emergency=True,
                        stop_reason="api_error_threshold",
                    )
                    if stop_action:
                        # Note: We can't append to actions here, but we log it
                        self.logger().warning("⚠️  Stop action should be created in determine_executor_actions")

    async def _api_call_with_error_handling(self, func, *args, **kwargs) -> Optional[any]:
        """
        Phase 1.3: Wrapper for API calls with circuit breaker and error handling

        Args:
            func: Async function to call
            *args, **kwargs: Arguments to pass to function

        Returns:
            Result of function call, or None if error occurred or circuit breaker open
        """
        # Circuit breaker: Immediately return if permanently failed
        if self.permanent_api_failure:
            return None

        # Check if we're paused due to API errors
        if self.api_error_paused:
            # Check if enough time has passed to retry (exponential backoff)
            time_since_pause = time.time() - (self.api_error_paused_at or 0)
            if time_since_pause < self.api_error_backoff_seconds:
                return None
            # Try to resume if backoff period passed
            # (For now, manual resume only - can add auto-resume later)

        try:
            # Apply exponential backoff if we have recent errors
            if self.consecutive_api_errors > 0:
                time_since_last_error = time.time() - self.last_api_error_time
                if time_since_last_error < self.api_error_backoff_seconds:
                    await asyncio.sleep(self.api_error_backoff_seconds - time_since_last_error)

            # Make the API call
            result = await func(*args, **kwargs)

            # Success - reset error counters
            if self.consecutive_api_errors > 0:
                self.logger().info(
                    f"✅ API call successful - resetting error counter "
                    f"(was {self.consecutive_api_errors} errors)"
                )
            self.consecutive_api_errors = 0
            self.api_error_backoff_seconds = 1.0  # Reset backoff
            self.last_successful_api_call = time.time()

            return result

        except NotImplementedError as e:
            # Special handling for NotImplementedError (paper trading connector)
            # If this is get_last_traded_prices, try fallback to base connector first, then get_mid_price
            func_name = func.__name__ if hasattr(func, '__name__') else str(func)
            if 'get_last_traded_prices' in func_name:
                trading_pairs = args[0] if args else []
                if isinstance(trading_pairs, list) and len(trading_pairs) > 0:
                    # FIRST: Try base connector (has access to all coins via live exchange)
                    if self.base_connector:
                        try:
                            prices_dict = await self.base_connector.get_last_traded_prices(trading_pairs)
                            if prices_dict:
                                self.logger().debug(
                                    f"✅ Using base connector for price fetching: {
                                        len(prices_dict)} prices")
                                return prices_dict
                        except Exception as base_error:
                            self.logger().debug(f"Base connector price fetch failed: {base_error}")

                    # SECOND: Try get_mid_price from paper connector (only works if order book exists)
                    if self.connector:
                        try:
                            prices_dict = {}
                            for pair in trading_pairs:
                                try:
                                    mid_price = self.connector.get_mid_price(pair)
                                    prices_dict[pair] = float(mid_price) if mid_price else None
                                except Exception:
                                    # Order book doesn't exist for this coin - skip
                                    continue
                            if prices_dict:
                                self.logger().debug(f"✅ Using get_mid_price fallback: {len(prices_dict)} prices")
                                return prices_dict
                        except Exception as fallback_error:
                            self.logger().debug(f"Fallback to get_mid_price failed: {fallback_error}")

            # If fallback didn't work, treat as normal error
            await self._handle_api_error(e, func_name)
            return None

        except Exception as e:
            await self._handle_api_error(e, func.__name__ if hasattr(func, '__name__') else str(func))
            return None

    async def _get_ticker_data_safe(self) -> Dict[str, Any]:
        """
        Safely get ticker data from connector.

        This method attempts to use the connector's ticker data method if available.
        For Kraken specifically, this provides volume and spread data needed for
        coin selection. For Bitget, we use their public tickers API.
        Falls back to empty dict if method doesn't exist.

        IMPORTANT: This method makes a single API call to get ALL tickers (rate limit: 1 call/second).
        Only call this method when necessary (e.g., during coin discovery at startup).

        Returns:
            Dict of ticker data keyed by exchange symbol, or empty dict if unavailable
        """
        if not self.connector:
            self.logger().warning("⚠️  Connector not initialized, cannot fetch ticker data")
            return {}

        # Rate limiting: Ensure we don't call this too frequently
        current_time = time.time()
        if hasattr(self, '_last_ticker_call_time'):
            time_since_last_call = current_time - self._last_ticker_call_time
            if time_since_last_call < 1.5:  # Wait at least 1.5 seconds between calls
                wait_time = 1.5 - time_since_last_call
                self.logger().debug(f"⏳ Rate limiting ticker call - waiting {wait_time:.2f}s...")
                await asyncio.sleep(wait_time)

        # Check connector type and use appropriate method
        connector_name = self.config.connector_name.lower()

        # Bitget-specific ticker fetcher
        if 'bitget' in connector_name:
            ticker_data = await self._get_bitget_ticker_data()
            self._last_ticker_call_time = time.time()
            return ticker_data

        # Kraken and others with _get_ticker_data method
        if hasattr(self.connector, '_get_ticker_data'):
            # Phase 1.3: Use error handling wrapper
            if asyncio.iscoroutinefunction(self.connector._get_ticker_data):
                ticker_data = await self._api_call_with_error_handling(
                    self.connector._get_ticker_data
                )
            else:
                # Sync method - wrap in async
                try:
                    ticker_data = self.connector._get_ticker_data()
                    self.consecutive_api_errors = 0  # Reset on success
                    self.last_successful_api_call = time.time()
                except Exception as e:
                    await self._handle_api_error(e, "_get_ticker_data")
                    ticker_data = None

            # Update last call time
            self._last_ticker_call_time = time.time()

            return ticker_data if ticker_data is not None else {}
        else:
            # Connector doesn't support ticker data - use fallback approach
            self.logger().warning(
                f"⚠️  Connector {type(self.connector).__name__} doesn't support ticker data. "
                "Volume-based selection will be limited."
            )
            return {}

    def _connector_symbol_map_ready(self) -> bool:
        return self.connector.trading_pair_symbol_map_ready()

    async def _connector_symbol_map(self):
        return await self.connector.trading_pair_symbol_map()

    async def _get_bitget_ticker_data(self) -> Dict[str, Any]:
        """
        Fetch ticker data from Bitget's public API.

        Bitget API: GET /api/v2/spot/market/tickers
        Returns 24h volume, bid/ask prices, last price for all trading pairs.

        Returns:
            Dict keyed by symbol (e.g., "BTCUSDT") with volume/spread data
            Format compatible with Kraken ticker format for consistency
        """
        try:
            import aiohttp

            url = "https://api.bitget.com/api/v2/spot/market/tickers"

            async with aiohttp.ClientSession() as session:
                async with session.get(url, timeout=aiohttp.ClientTimeout(total=10)) as response:
                    if response.status != 200:
                        self.logger().warning(f"⚠️  Bitget ticker API returned status {response.status}")
                        return {}

                    data = await response.json()

                    if data.get('code') != '00000':
                        self.logger().warning(f"⚠️  Bitget ticker API error: {data.get('msg')}")
                        return {}

                    tickers = data.get('data', [])

                    # Convert to Kraken-compatible format
                    # Kraken format: {symbol: {"v": [vol_today, vol_24h], "c": [last_price], "a": [ask], "b": [bid]}}
                    result = {}
                    for ticker in tickers:
                        symbol = ticker.get('symbol', '')  # e.g., "BTCUSDT"

                        hb_symbol = normalize_bitget_pair(symbol)

                        # Extract data - Bitget format:
                        # quoteVolume = 24h volume in quote currency (USDT)
                        # baseVolume = 24h volume in base currency
                        # askPr = best ask price
                        # bidPr = best bid price
                        # lastPr = last traded price
                        try:
                            quote_vol = float(ticker.get('quoteVolume', 0) or 0)
                            last_price = float(ticker.get('lastPr', 0) or 0)
                            ask_price = float(ticker.get('askPr', 0) or 0)
                            bid_price = float(ticker.get('bidPr', 0) or 0)
                        except (TypeError, ValueError):
                            continue
                        if not all(math.isfinite(v) for v in (quote_vol, last_price, ask_price, bid_price)):
                            continue

                        # Store in Kraken-compatible format
                        result[hb_symbol] = {
                            'v': [0, quote_vol / last_price if last_price > 0 else 0],  # base volume
                            'c': [str(last_price)],
                            'a': [str(ask_price)],
                            'b': [str(bid_price)],
                            # Also store raw Bitget data for convenience
                            'quoteVolume': quote_vol,
                            'baseVolume': float(ticker.get('baseVolume', 0) or 0),
                        }

                    self.logger().info(f"✅ Bitget ticker data: {len(result)} pairs with volume data")
                    self.consecutive_api_errors = 0
                    self.last_successful_api_call = time.time()
                    return result

        except asyncio.TimeoutError:
            self.logger().warning("⚠️  Bitget ticker API timeout")
            return {}
        except Exception as e:
            self.logger().warning(f"⚠️  Bitget ticker API error: {e}")
            return {}

    def _initialize_components(self):
        """Initialize coin discovery and trend calculator"""
        if not self.connector:
            # Get connector from connectors dict
            # Note: connectors dict is passed from the strategy which has access to all exchange connectors
            connectors = getattr(self, 'connectors', {})

            # Enhanced logging for debugging
            self.logger().info(f"🔍 Looking for connector: '{self.config.connector_name}'")
            self.logger().info(f"🔍 Available connectors: {list(connectors.keys()) if connectors else 'NONE'}")
            self.logger().info(f"🔍 Connectors dict type: {type(connectors)}, empty: {not connectors}")

            if not connectors:
                self.logger().error("❌ No connectors available! Make sure connectors are passed to controller.")
                self.logger().error(f"❌ Expected connector name: '{self.config.connector_name}'")
                self.logger().error("❌ To fix this:")
                self.logger().error(f"   1. In Hummingbot CLI, run: connect {self.config.connector_name}")
                self.logger().error("   2. Enter your API keys when prompted")
                self.logger().error("   3. Verify with: list connectors")
                self.logger().error("   4. Then run: start --script futures_grid_bitget.py")
                return

            # Auto-adjust connector name if paper trading is enabled
            paper_trading_config = getattr(self.config, 'paper_trading', False)
            if paper_trading_config and not self.config.connector_name.endswith('_paper_trade'):
                original_connector_name = self.config.connector_name
                self.config.connector_name = f"{original_connector_name}_paper_trade"
                self.logger().info(
                    f"🔧 Paper trading enabled: Auto-adjusting connector name "
                    f"'{original_connector_name}' → '{self.config.connector_name}'"
                )

            self.connector = connectors.get(self.config.connector_name)

            if not self.connector:
                self.logger().error(f"❌ Connector '{self.config.connector_name}' not found in connectors dict!")
                self.logger().error(f"❌ Available connectors: {list(connectors.keys())}")
                self.logger().error(f"❌ Expected connector name: '{self.config.connector_name}'")
                self.logger().error("❌ To fix this:")
                self.logger().error(f"   1. In Hummingbot CLI, run: connect {self.config.connector_name}")
                self.logger().error("   2. Enter your API keys when prompted")
                self.logger().error("   3. Verify with: list connectors")
                self.logger().error("   4. Then run: start --script futures_grid_bitget.py")

            # If paper trading connector exists, also store base connector for price fetching
            if self.connector and self.config.connector_name.endswith('_paper_trade'):
                base_connector_name = self.config.connector_name.replace('_paper_trade', '')
                self.base_connector = connectors.get(base_connector_name)
                if self.base_connector:
                    self.logger().info(f"✅ Base connector '{base_connector_name}' stored for price fetching")

            # CRITICAL: If paper trading connector not found, try to create it manually
            # This is a workaround for Hummingbot not creating paper trading connectors correctly
            if not self.connector and self.config.connector_name.endswith('_paper_trade'):
                base_connector_name = self.config.connector_name.replace('_paper_trade', '')
                paper_trading_config = getattr(self.config, 'paper_trading', False)

                # Try to create paper trading connector manually
                try:
                    from hummingbot.connector.exchange.paper_trade import create_paper_trade_market

                    # Get trading pairs from base connector if available
                    base_connector = connectors.get(base_connector_name)
                    # Store base connector for price fetching (paper trading connector doesn't
                    # have order books for all coins)
                    self.base_connector = base_connector
                    if base_connector:
                        trading_pairs = list(base_connector.trading_pairs)
                    else:
                        # Fallback: use EUR pairs
                        trading_pairs = [f"{coin}-{self.config.quote_asset}" for coin in ["BTC", "ETH", "EUR"]]

                    self.logger().info(
                        f"🔧 Paper trading connector '{self.config.connector_name}' not found in connectors dict. "
                        "Attempting to create it manually..."
                    )

                    # Create paper trading connector
                    paper_connector = create_paper_trade_market(
                        exchange_name=base_connector_name,
                        trading_pairs=trading_pairs
                    )

                    # Set paper trade balances from config
                    # Try to get balances from HummingbotApplication singleton
                    try:
                        from hummingbot.client.hummingbot_application import HummingbotApplication
                        app = HummingbotApplication.main_application()
                        if app and hasattr(app, 'client_config_map'):
                            paper_trade_balance = app.client_config_map.paper_trade.paper_trade_account_balance
                            if paper_trade_balance:
                                for asset, balance in paper_trade_balance.items():
                                    paper_connector.set_balance(asset, float(balance))
                                self.logger().info(
                                    f"✅ Set paper trading balances: {paper_trade_balance}"
                                )
                            else:
                                # Fallback: set EUR balance from config file (150 EUR)
                                paper_connector.set_balance("EUR", 150.0)
                                self.logger().info("✅ Set default paper trading balance: EUR=150.0")
                        else:
                            # Fallback: set EUR balance from config file (150 EUR)
                            paper_connector.set_balance("EUR", 150.0)
                            self.logger().info("✅ Set default paper trading balance: EUR=150.0")
                    except Exception as e:
                        # Fallback: set EUR balance from config file (150 EUR)
                        paper_connector.set_balance("EUR", 150.0)
                        self.logger().warning(f"⚠️  Could not set paper trading balances from config: {e}")
                        self.logger().info("✅ Set default paper trading balance: EUR=150.0")

                    # Add to connectors dict
                    connectors[self.config.connector_name] = paper_connector
                    self.connector = paper_connector
                    # Store base connector for price fetching (paper trading connector doesn't
                    # have order books for all coins)
                    self.base_connector = base_connector

                    self.logger().info(
                        f"✅ Successfully created paper trading connector '{self.config.connector_name}' manually!"
                    )
                    if self.base_connector:
                        self.logger().info(
                            f"✅ Base connector '{base_connector_name}' stored for price fetching"
                        )

                except Exception as e:
                    # Manual creation failed - stop bot if paper trading is enabled
                    self.logger().error("=" * 80)
                    self.logger().error("🚨🚨🚨 CRITICAL SAFETY ERROR 🚨🚨🚨")
                    self.logger().error(
                        f"❌ Paper trading connector '{self.config.connector_name}' not found and could not be created!"
                    )
                    self.logger().error(f"   Error: {e}")
                    self.logger().error("=" * 80)

                    # Check if paper trading is enabled in config
                    if paper_trading_config:
                        # Paper trading is enabled but connector not found - STOP THE BOT
                        self.logger().error(
                            f"🛑 STOPPING BOT: Paper trading is enabled but connector not available!\n"
                            f"   This prevents accidental live trading with real money.\n"
                            f"   Available connectors: {list(connectors.keys())}\n"
                            f"\n"
                            f"   TO FIX:\n"
                            f"   1. In Hummingbot CLI, type: config paper_trade_exchanges\n"
                            f"   2. Add '{base_connector_name}' to the list\n"
                            f"   3. Restart the bot\n"
                            f"\n"
                            f"   DO NOT USE LIVE TRADING WHEN PAPER TRADING IS ENABLED!"
                        )
                        self.logger().error("=" * 80)
                        # Don't set connector - bot will fail safely
                        return
                else:
                    # Paper trading not enabled in config, but connector name suggests it should be
                    # This is a configuration mismatch - warn but allow fallback
                    self.logger().warning(
                        f"⚠️  WARNING: Connector name suggests paper trading but config says paper_trading=False\n"
                        f"   Falling back to '{base_connector_name}' (LIVE TRADING)"
                    )
                    self.connector = connectors.get(base_connector_name)
                    if self.connector:
                        self.config.connector_name = base_connector_name

            if not self.connector:
                available = list(connectors.keys())
                self.logger().error(f"❌ Connector '{self.config.connector_name}' not found! Available: {available}")
                return

        # Initialize coin discovery
        if not self.coin_discovery:
            self.coin_discovery = CoinDiscovery(
                connector=self.connector,
                quote_asset=self.config.quote_asset,
                min_24h_volume=self._minimum_quote_volume(),
                max_coins=self.config.max_coins_to_monitor,
                exclude_expensive=self.config.exclude_expensive_coins
            )

        # US-003: Initialize Order Validator (requires connector)
        if not self.order_validator and self.connector:
            self.order_validator = OrderValidator(
                connector=self.connector,
                min_notional_buffer_pct=0.10,  # 10% buffer above min notional
                balance_reserve_pct=0.05,      # 5% reserve for fees/slippage
                log_skipped_orders=True
            )
            self.logger().info("✅ US-003: OrderValidator initialized")

        # US-007: Initialize Dynamic Pair Manager (optional, requires connector)
        if self._use_dynamic_pair_manager and not self.dynamic_pair_manager and self.connector:
            self.dynamic_pair_manager = DynamicPairManager(
                connector=self.connector,
                quote_asset=self.config.quote_asset,
                max_active_pairs=getattr(self.config, 'max_coins_to_monitor', 25),
                min_volume_24h=float(self._minimum_quote_volume()),
                max_spread_pct=getattr(self.config, 'max_spread_pct', 0.5),
                scan_interval_seconds=getattr(self.config, 'pair_scan_interval_seconds', 300),
                blacklist=list(self.config.get_effective_blacklist(self.config.connector_name)),
                require_fresh_metrics="bitget" in self.config.connector_name.lower(),
                preserve_full_rank="bitget" in self.config.connector_name.lower(),
            )
            self.logger().info("✅ US-007: DynamicPairManager initialized (two-tier pair discovery enabled)")

        # Initialize trend calculator
        if not self.trend_calculator:
            # Phase 2.5: Pass bot start time for warm-up mode
            bot_start_time = getattr(self, '_bot_start_time', None)
            if bot_start_time is None:
                bot_start_time = self.market_data_provider.time()
                self._bot_start_time = bot_start_time

            self.trend_calculator = TrendCalculator(
                connector=self.connector,
                lookback_minutes=self.config.trend_lookback_minutes,
                bot_start_time=bot_start_time,
                base_connector=self.base_connector,  # Pass base connector for price fetching in paper trading
                warmup_max_minutes=getattr(self.config, 'warmup_max_minutes', 120),
                use_time_based_validation_warmup=True,
            )

        # Ensure correct lookback_seconds for 60h of historical 5m candles
        if self.trend_calculator and not self._lookback_fix_applied:
            _correct_lookback_hours = 65  # 65 hours to preserve 60h of historical 5m candles
            _correct_lookback_seconds = _correct_lookback_hours * 3600
            self.trend_calculator.lookback_seconds = _correct_lookback_seconds
            self._lookback_fix_applied = True
            self.logger().info(f"Lookback configured: {_correct_lookback_hours}h ({_correct_lookback_seconds}s)")

            # Phase 2.5: Set multi-timeframe lookback periods if configured
            if hasattr(self.config, 'trend_lookback_short_minutes'):
                self.trend_calculator.trend_lookback_short_minutes = self.config.trend_lookback_short_minutes
            if hasattr(self.config, 'trend_lookback_mid_minutes'):
                self.trend_calculator.trend_lookback_mid_minutes = self.config.trend_lookback_mid_minutes
            if hasattr(self.config, 'trend_lookback_long_minutes'):
                self.trend_calculator.trend_lookback_long_minutes = self.config.trend_lookback_long_minutes

            # ===== FEATURE 1.1: LAZY INITIALIZATION (needs trend_calculator) =====
            if self._market_regime_config and not self.market_regime_filter:
                try:
                    # Use stored enabled flag (MarketRegimeConfig dataclass doesn't have 'enabled' field)
                    self.market_regime_filter = MarketRegimeIntegration(
                        trend_calculator=self.trend_calculator,
                        regime_config=self._market_regime_config,
                        enabled=self._market_regime_enabled
                    )
                    if self._market_regime_enabled:
                        self.logger().info("✅ Feature 1.1: Market Regime Filter initialized (ACTIVE)")
                    else:
                        self.logger().info("⚪ Feature 1.1: Market Regime Filter initialized (DISABLED)")
                except Exception as e:
                    self.logger().warning(f"⚠️  Feature 1.1 initialization failed: {e}")

    def _regime_bot_key(self) -> str:
        # Same key the executors read from custom_info['bot_instance_id']
        return str(getattr(self.config, 'instance_id', None) or self.config.controller_name)

    def _init_regime_telemetry(self) -> None:
        """Mark exits lost to a previous process and publish an explicit state when no detector runs."""
        try:
            store = get_regime_store()
            if store is not None:
                lost = store.mark_unobserved_exits(self._regime_bot_key(), self.config.connector_name)
                if lost:
                    self.logger().warning(
                        f"[REGIME_TELEMETRY] {lost} executor(s) of a previous run have no observed exit "
                        f"(exit_state={EXIT_NOT_OBSERVED_RESTART})"
                    )
            if not self.regime_detector:
                publish_regime_failure(
                    self._regime_bot_key(), "regime_detector", "regime detector disabled or unavailable",
                    float(self.market_data_provider.time()))
        except Exception as e:
            self.logger().warning(f"[REGIME_TELEMETRY] init failed (trading unaffected): {e}")

    async def on_start(self):
        """Override to log when control_loop starts"""
        self.logger().info("🚀 Controller.on_start() called - control_loop is starting!")
        self._init_regime_telemetry()

        # Story 10: Load active cooldowns from database on startup
        if self.cooldown_store:
            try:
                active_cooldowns = self.cooldown_store.load_active()
                self.parabolic_blacklist.update(active_cooldowns)
                if active_cooldowns:
                    self.logger().info(f"✅ Story 10: Loaded {len(active_cooldowns)} active cooldowns from database")
                    for symbol, expiry_ts in active_cooldowns.items():
                        remaining = int(expiry_ts - time.time())
                        self.logger().info(f"   - {symbol}: {remaining}s remaining")
                else:
                    self.logger().info("ℹ️  Story 10: No active cooldowns to restore")
            except Exception as e:
                self.logger().error(f"❌ Story 10: Failed to load cooldowns: {e}")

        # T1-K4: Load persisted entry prices on startup
        if self.entry_price_store:
            try:
                persisted_prices = self.entry_price_store.load_all()
                if persisted_prices:
                    self.entry_prices.update(persisted_prices)
                    self.logger().info(
                        f"✅ T1-K4: Loaded {len(persisted_prices)} entry prices from database"
                    )
                    for symbol, price in persisted_prices.items():
                        self.logger().info(f"   - {symbol}: €{price:.4f}")
                else:
                    self.logger().info("ℹ️  T1-K4: No persisted entry prices to restore")
            except Exception as e:
                self.logger().error(f"❌ T1-K4: Failed to load entry prices: {e}")

        # Item 9: Restore bucket tracker state for already-active executors.
        # bucket_tracker starts empty on every restart; without this pass can_add()
        # thinks there is 0% exposure in every bucket and will not honour caps for
        # executors that survived the restart.
        # Manual-override coins (PENGU, SOL, …) never need metrics here.
        # Unknown coins skip silently with a warning rather than crashing on_start.
        self._restore_bucket_tracker_state()

        # External Fill Reconciliation: Reset daily loss if suspiciously high
        # This catches cases where bot missed fill events (network issues, restarts)
        await self._reconcile_external_fills()

        # Orphaned Position Recovery: Detect coins in wallet without active executor
        # This catches cases where buy orders filled but sell orders were never placed
        await self._detect_orphaned_positions()

        # US7: Blacklist / coin_profiles consistency check.
        # Warn when a coin appears in both the effective blacklist (global + per-connector)
        # and coin_profiles so the operator can resolve the ambiguity before trading starts.
        self._warn_blacklist_profile_overlap()

        # US8: BEAR regime config consistency check.
        # Warn on contradictory or redundant BEAR settings before trading starts.
        self._validate_bear_config()

        await super().on_start()

    def _warn_blacklist_profile_overlap(self) -> None:
        """US7: Warn when a coin appears in both the effective blacklist and coin_profiles.

        A coin that has a profile but is also blacklisted will never be traded yet
        its profile settings still consume config space and can confuse debugging.
        Log a clear WARNING for each overlap so the operator can clean up the config.
        """
        coin_profiles = self.config.coin_profiles or {}
        if not coin_profiles:
            return

        effective_bl = self.config.get_effective_blacklist(self.config.connector_name)
        # Normalise: profiles keys may be "XDC" or "XDC-USD"; blacklist entries are
        # typically full trading pairs.  Match on prefix (BASE part before "-").
        overlapping = []
        for profile_key in coin_profiles:
            base = profile_key.split("-")[0]
            # Check both the raw profile key and the base-quote form
            quote = self.config.quote_asset
            full_pair = f"{base}-{quote}"
            if profile_key in effective_bl or full_pair in effective_bl:
                overlapping.append((profile_key, full_pair))

        for profile_key, full_pair in overlapping:
            self.logger().warning(
                f"⚠️  US7 CONFIG INCONSISTENCY: coin_profiles entry '{profile_key}' "
                f"({full_pair}) is also in the effective blacklist for "
                f"'{self.config.connector_name}'. The coin will NOT be traded. "
                f"Consider moving the profile to disabled_coin_profiles or removing "
                f"it from the blacklist."
            )

    def _validate_bear_config(self) -> None:
        """US8: Validate BEAR regime settings for internal consistency at startup.

        Checks for contradictory or redundant BEAR config combinations and logs
        a clear WARNING so the operator can resolve them before live trading.
        The three scenarios:

        1. Conservative  — bear_allow_meanrev=false + bear_auto_light=false
                           → all new BEAR entries blocked (intended for live).
        2. Lenient       — bear_allow_meanrev=true → unrestricted BEAR trading.
        3. Auto-light    — bear_allow_meanrev=false + bear_auto_light=true
                           → 1 grid allowed only when BEAR score > threshold.

        CONTRADICTIONS:
        - bear_allow_meanrev=true AND max_active_grids=0 → allows trading but
          no slots: grids will never open (silent deadlock).
        - bear_allow_meanrev=true AND bear_auto_light=true → auto-light is
          redundant since meanrev already allows unrestricted trading.
        """
        regime_detection_cfg = getattr(self.config, 'adaptive_regime_detection', {}) or {}
        adaptive_filters = getattr(self.config, 'adaptive_filters', {}) or {}
        bear_filters = adaptive_filters.get('BEAR', {})

        bear_allow_meanrev = bear_filters.get('bear_allow_meanrev', False)
        bear_auto_light = regime_detection_cfg.get('bear_auto_light_enabled', False)
        bear_max_grids = bear_filters.get('max_active_grids', None)

        if bear_allow_meanrev and bear_max_grids is not None and int(bear_max_grids) == 0:
            self.logger().warning(
                f"⚠️  US8 BEAR CONFIG INCONSISTENCY: bear_allow_meanrev=true "
                f"but adaptive_filters.BEAR.max_active_grids=0 on "
                f"'{self.config.connector_name}'. "
                f"BEAR trading is allowed but no grid slots are available — "
                f"no grids will ever open in BEAR regime."
            )

        if bear_allow_meanrev and bear_auto_light:
            self.logger().warning(
                f"⚠️  US8 BEAR CONFIG REDUNDANT: bear_allow_meanrev=true AND "
                f"bear_auto_light_enabled=true on '{self.config.connector_name}'. "
                f"bear_allow_meanrev already permits unrestricted BEAR trading; "
                f"bear_auto_light is redundant and can be removed."
            )

        if not bear_allow_meanrev and not bear_auto_light:
            self.logger().info(
                f"🐻 US8 BEAR CONFIG: Conservative BEAR mode active on "
                f"'{self.config.connector_name}' — "
                f"bear_allow_meanrev=false, bear_auto_light_enabled=false. "
                f"All new grid entries will be blocked in BEAR regime."
            )

    def _restore_bucket_tracker_state(self) -> None:
        """
        Re-populate the bucket tracker from any executors that are still active
        after a restart.

        The bucket tracker is in-memory only and starts empty.  This method
        calls set_pending() for each active executor so that can_add() sees the
        correct bucket exposure from the very first tick.

        Coins in the manual-override list (BTC, ETH, PENGU, SOL, …) work
        without metrics.  Truly unknown coins are skipped with a WARNING so
        startup is never blocked — but the missing exposure is logged so the
        operator can act.
        """
        restored = 0
        skipped = 0
        self._unrestored_bucket_reservations = {}
        for executor in self.executors_info:
            if not executor.is_active:
                continue
            cfg = getattr(executor, "config", None)
            trading_pair = getattr(cfg, "trading_pair", None)
            try:
                _, reservation, _ = self._reservation_for_executor_config(cfg)
            except Exception as exc:
                self.logger().warning(
                    "[CAP_AWARE_RESTORE] pair=%s reason=INVALID_RESERVATION detail=%s; "
                    "using conservative full grid budget",
                    trading_pair,
                    exc,
                )
                reservation = Decimal(str(getattr(cfg, "total_amount_quote", 0) or 0))
            notional = float(reservation)
            if not trading_pair or reservation <= 0:
                continue
            executor_id = getattr(executor, "id", None) or getattr(executor, "config_id", None)
            if not executor_id:
                self.logger().warning("[BUCKET_RESTORE] %s active executor has no id", trading_pair)
            else:
                self.active_coins[trading_pair] = executor_id
                self.budget_allocator.reserve(
                    executor_id=executor_id,
                    symbol=trading_pair,
                    amount=reservation,
                    grid_levels=getattr(cfg, "max_open_orders", self.config.num_grids),
                    timestamp=float(getattr(cfg, "timestamp", self.market_data_provider.time())),
                )
                self._executor_creation_timestamps[executor_id] = float(
                    getattr(cfg, "timestamp", self.market_data_provider.time())
                )
            existing = self.current_exposure_per_coin.get(trading_pair, Decimal("0"))
            planned = reservation
            if existing != planned:
                self._update_exposure_tracking(trading_pair, planned - existing)
            self.risk_manager.restore_open_allocation(
                symbol=trading_pair,
                notional=planned,
                opened_at=float(getattr(cfg, "timestamp", self.market_data_provider.time())),
            )
            try:
                self.bucket_tracker.set_pending(
                    trading_pair,
                    notional,
                    metrics=self._entry_market_metrics(trading_pair),
                )
                restored += 1
            except ValueError as exc:
                self._unrestored_bucket_reservations[trading_pair] = Decimal(str(notional))
                self.logger().warning(
                    f"⚠️  Item 9: Cannot restore bucket state for {trading_pair} "
                    f"(notional={notional:.2f}): {exc}. "
                    "New entries stay blocked until metrics or executor close reconcile exposure."
                )
                skipped += 1
            except Exception as exc:
                self._unrestored_bucket_reservations[trading_pair] = Decimal(str(notional))
                self.logger().warning(
                    f"⚠️  Item 9: Unexpected error restoring bucket state for {trading_pair}: {exc}; "
                    "new entries are blocked"
                )
                skipped += 1

        self.logger().info(
            f"✅ Item 9: Bucket tracker restored — {restored} executor(s) loaded"
            + (f", {skipped} skipped (unknown asset, no metrics)" if skipped else "")
        )

    async def _reconcile_external_fills(self):
        """
        Reconcile tracked PnL with actual exchange fills.

        Problem: Bot tracks fills via websocket. If a fill event is missed
        (network issue, restart), the bot thinks it has unrealized losses
        when actually the position was closed profitably.

        Solution: On startup, check if daily loss is suspiciously high (>10%).
        If so, query recent trades from exchange and verify. If actual trades
        show profit (or smaller loss), reset the daily loss counter.
        """
        try:
            # Check if we have a suspiciously high daily loss
            tracked_loss_pct = float(self.risk_manager.daily_loss_pct)
            tracked_loss_quote = float(self.risk_manager.cumulative_daily_loss_quote)

            if tracked_loss_pct < 5.0:
                # Loss is reasonable, no reconciliation needed
                self.logger().debug(f"📊 Reconciliation: Daily loss {tracked_loss_pct:.2f}% is within normal range")
                return

            self.logger().warning(
                f"🔍 RECONCILIATION: Detected high daily loss ({tracked_loss_pct:.2f}%, "
                f"${tracked_loss_quote:.2f}). Checking for external fills..."
            )

            # Get recent trades from exchange (last 2 hours)
            connector_name = self.config.connector_name
            if connector_name not in self._strategy.connectors:
                self.logger().warning("⚠️ Reconciliation: Connector not available")
                return

            connector = self._strategy.connectors[connector_name]

            # Check balance discrepancy as a simpler reconciliation method
            quote_asset = self._balance_currency
            try:
                available_balance = connector.get_available_balance(quote_asset)
                total_balance = connector.get_balance(quote_asset)

                self.logger().info(
                    f"📊 Reconciliation: {quote_asset} available=${float(available_balance):.2f}, "
                    f"total=${float(total_balance):.2f}"
                )

                # If we have more balance than expected after "losses",
                # the losses were likely tracking errors
                reference_balance = float(self.config.risk_reference_balance)

                if float(total_balance) >= reference_balance * 0.95:
                    # Balance is still ~95%+ of reference - losses are likely tracking errors
                    self.logger().warning(
                        f"✅ RECONCILIATION: Balance ${float(total_balance):.2f} is still >= 95% of "
                        f"reference ${reference_balance:.2f}. Tracked losses appear to be "
                        f"tracking errors (missed fill events). Resetting daily loss."
                    )
                    self.risk_manager.reset_daily_loss(reason="external_fill_reconciliation")
                    return

                # Calculate actual loss from balance
                actual_loss_pct = ((reference_balance - float(total_balance)) / reference_balance) * 100

                if actual_loss_pct < tracked_loss_pct * 0.5:
                    # Actual loss is less than half of tracked loss - clear tracking error
                    adjustment = Decimal(str(tracked_loss_quote - (reference_balance - float(total_balance))))
                    self.logger().warning(
                        f"✅ RECONCILIATION: Actual loss ~{actual_loss_pct:.2f}% << tracked {tracked_loss_pct:.2f}%. "
                        f"Adjusting daily loss by ${float(adjustment):.2f}"
                    )
                    self.risk_manager.adjust_daily_loss(
                        adjustment,
                        reason=f"balance_reconciliation (actual={actual_loss_pct:.1f}%)"
                    )
                else:
                    self.logger().info(
                        f"📊 Reconciliation: Actual loss ~{actual_loss_pct:.2f}% is consistent with "
                        f"tracked {tracked_loss_pct:.2f}%. No adjustment needed."
                    )

            except Exception as e:
                self.logger().warning(f"⚠️ Reconciliation balance check failed: {e}")

                # Fallback: If loss is extremely high (>15%) and we can't verify,
                # assume it's a tracking error and reset
                if tracked_loss_pct > 15.0:
                    self.logger().warning(
                        f"⚠️ RECONCILIATION FALLBACK: Loss {tracked_loss_pct:.2f}% is suspiciously high "
                        f"and balance check failed. Resetting as likely tracking error."
                    )
                    self.risk_manager.reset_daily_loss(reason="high_loss_fallback_reconciliation")

        except Exception as e:
            self.logger().error(f"❌ Reconciliation failed: {e}")

    async def _detect_orphaned_positions(self):
        """
        Detect orphaned positions: coins in wallet that have no active executor.

        Problem: If bot restarts after buy orders filled but before sell orders
        were placed, the coins remain in wallet without any tracking. This leads
        to "stuck" positions that never get sold.

        Solution: At startup, scan all non-zero base asset balances and check
        if there's an active executor for each. Log warnings for orphaned positions
        and optionally create sell orders to recover.

        This is similar to futures' _place_tpsl_for_existing_positions().
        """
        import asyncio

        try:
            # Wait for connector to initialize balances
            await asyncio.sleep(5)

            if not self.connector:
                self.logger().warning("⚠️ Orphan detection: No connector available")
                return

            quote_asset = self.config.quote_asset
            min_notional = float(self.config.min_notional)
            orphaned_positions = []

            # Get all account balances
            if not hasattr(self.connector, '_account_balances'):
                self.logger().debug("ℹ️ Orphan detection: Connector doesn't support balance enumeration")
                return

            balances = self.connector._account_balances

            # Get set of coins that have active executors
            active_executor_coins = set()
            if hasattr(self, 'executors_info') and self.executors_info:
                for executor_info in self.executors_info:
                    executor = executor_info.get('executor')
                    if executor and hasattr(executor, 'trading_pair'):
                        # Extract base asset from trading pair (e.g., "HYPE-USD" -> "HYPE")
                        base_asset = executor.trading_pair.split('-')[0]
                        active_executor_coins.add(base_asset)

            # Also check active_coins dict
            for coin in self.active_coins.keys():
                base_asset = coin.split('-')[0]
                active_executor_coins.add(base_asset)

            # Get coins that are in the bot's market_list (configured trading pairs)
            # Only check these - ignore manually bought coins not in market_list
            bot_managed_coins = set()
            if hasattr(self.config, 'market_list') and self.config.market_list:
                for trading_pair in self.config.market_list:
                    base_asset = trading_pair.split('-')[0]
                    bot_managed_coins.add(base_asset)

            self.logger().info(
                f"🔍 Orphan detection: Checking balances "
                f"(bot_managed: {len(bot_managed_coins)} coins, active_executors: {active_executor_coins})"
            )

            for asset, amount in balances.items():
                # Skip quote asset
                if asset == quote_asset:
                    continue

                # Skip coins NOT in market_list (manually bought, not bot-managed)
                if bot_managed_coins and asset not in bot_managed_coins:
                    continue

                # Skip dust amounts
                if amount < Decimal("0.0001"):
                    continue

                # Check if this asset has an active executor
                if asset in active_executor_coins:
                    continue

                # Get trading pair and price
                trading_pair = f"{asset}-{quote_asset}"

                try:
                    mid_price = self.connector.get_mid_price(trading_pair)
                    if not mid_price or mid_price <= Decimal("0"):
                        continue

                    # Calculate notional value
                    notional_value = float(amount * mid_price)

                    # Skip if below min notional (dust)
                    if notional_value < min_notional:
                        continue

                    # This is an orphaned position!
                    orphaned_positions.append({
                        'asset': asset,
                        'trading_pair': trading_pair,
                        'amount': float(amount),
                        'price': float(mid_price),
                        'notional': notional_value
                    })

                except Exception:
                    # These are normal pairs without price data
                    pass

            # Log results
            if orphaned_positions:
                self.logger().warning(
                    f"⚠️ ORPHANED POSITIONS DETECTED: Found {len(orphaned_positions)} coins "
                    f"in wallet without active executors!"
                )

                total_value = Decimal("0")
                for pos in orphaned_positions:
                    self.logger().warning(
                        f"   🔴 ORPHAN: {pos['asset']} | "
                        f"Amount: {pos['amount']:.6f} | "
                        f"Price: ${pos['price']:.4f} | "
                        f"Value: ${pos['notional']:.2f}"
                    )
                    total_value += Decimal(str(pos['notional']))

                self.logger().warning(
                    f"💰 Total orphaned value: ${float(total_value):.2f}"
                )

                # Send Telegram alert for orphaned positions
                if hasattr(self, 'telegram_alerter') and self.telegram_alerter.enabled:
                    orphan_lines = ["<b>🔴 ORPHANED POSITIONS DETECTED</b>\n"]
                    for pos in orphaned_positions:
                        orphan_lines.append(
                            f"• <b>{pos['asset']}</b>: {pos['amount']:.6f} @ ${pos['price']:.4f} = ${pos['notional']:.2f}"
                        )
                    orphan_lines.append(f"\n<b>Total: ${float(total_value):.2f}</b>")

                # Store orphaned positions for potential recovery
                self._orphaned_positions = orphaned_positions

                # === AUTO-SELL ORPHANED POSITIONS ===
                auto_sell = getattr(self.config, 'auto_sell_orphaned_positions', False)
                if auto_sell:
                    await self._sell_orphaned_positions(orphaned_positions)
                else:
                    self.logger().warning(
                        "⚠️ auto_sell_orphaned_positions is disabled — skipping auto-sell"
                    )
                    if hasattr(self, 'telegram_alerter') and self.telegram_alerter.enabled:
                        self.telegram_alerter.warning("\n".join(orphan_lines) + "\n\n⚠️ Auto-sell disabled")
            else:
                self.logger().info("✅ Orphan detection: No orphaned positions found")
                self._orphaned_positions = []

            # Also check for stale open orders (positions stuck in limit orders)
            await self._cleanup_stale_orders()

        except Exception as e:
            self.logger().error(f"❌ Orphan detection failed: {e}")
            import traceback
            self.logger().error(traceback.format_exc())

    async def _sell_orphaned_positions(self, orphaned_positions: list):
        """
        Auto-sell orphaned positions via market orders.

        Called during startup after detecting coins in wallet without active executors.
        Cancels any open orders for the orphaned pair first (to unlock balance),
        waits briefly, then places a market sell for the full balance.
        """
        import asyncio

        sold = []
        failed = []

        for pos in orphaned_positions:
            asset = pos['asset']
            trading_pair = pos['trading_pair']

            try:
                # Step 1: Cancel any open orders for this pair to unlock balance
                if hasattr(self.connector, '_in_flight_orders'):
                    for order_id, order in list(self.connector._in_flight_orders.items()):
                        if hasattr(order, 'trading_pair') and order.trading_pair == trading_pair:
                            self.logger().info(
                                f"🧹 ORPHAN-SELL: Canceling stale order {order_id} for {trading_pair}"
                            )
                            try:
                                self.connector.cancel(trading_pair, order_id)
                            except Exception as cancel_err:
                                self.logger().warning(
                                    f"⚠️ Failed to cancel order {order_id}: {cancel_err}"
                                )

                # Step 2: Wait for cancel to settle and balance to unlock
                await asyncio.sleep(3)

                # Step 3: Get TOTAL balance (not available — available may be 0 if locked)
                balance = self.connector.get_balance(asset)
                if balance is None or balance <= Decimal("0"):
                    self.logger().info(f"ℹ️ ORPHAN-SELL: {asset} balance is 0 after cancel — already sold")
                    sold.append(asset)
                    continue

                # Step 4: Validate against trading rules
                trading_rule = self.connector.trading_rules.get(trading_pair)
                if not trading_rule:
                    failed.append((asset, "no trading rules"))
                    self.logger().warning(f"⚠️ ORPHAN-SELL: No trading rules for {trading_pair}")
                    continue

                min_order_size = trading_rule.min_order_size
                if balance < min_order_size:
                    self.logger().info(
                        f"ℹ️ ORPHAN-SELL: {asset} balance {balance} < min_order_size {min_order_size} — dust"
                    )
                    sold.append(asset)  # Count as resolved (dust)
                    continue

                # Quantize the order amount per exchange rules
                sell_amount = self.connector.quantize_order_amount(trading_pair, balance)
                if sell_amount <= Decimal("0"):
                    self.logger().info(f"ℹ️ ORPHAN-SELL: {asset} quantized to 0 — dust")
                    sold.append(asset)
                    continue

                mid_price = self.connector.get_mid_price(trading_pair)
                if not mid_price or mid_price <= Decimal("0"):
                    failed.append((asset, "no price data"))
                    self.logger().warning(f"⚠️ ORPHAN-SELL: No price data for {trading_pair}")
                    continue

                # Step 5: Place market sell order
                self.logger().warning(
                    f"🔄 ORPHAN-SELL: Selling {sell_amount} {asset} @ market "
                    f"(~${float(sell_amount * mid_price):.2f})"
                )

                order_id = self.connector.sell(
                    trading_pair=trading_pair,
                    amount=sell_amount,
                    order_type=OrderType.MARKET,
                    price=mid_price,
                )

                self.logger().warning(
                    f"✅ ORPHAN-SELL: Market sell placed for {sell_amount} {asset} "
                    f"(order_id={order_id})"
                )
                sold.append(asset)

            except Exception as e:
                failed.append((asset, str(e)))
                self.logger().error(f"❌ ORPHAN-SELL: Failed to sell {asset}: {e}")

        # Summary
        if sold:
            self.logger().warning(
                f"✅ ORPHAN-SELL COMPLETE: Sold {len(sold)}/{len(orphaned_positions)} "
                f"orphaned positions: {sold}"
            )
        if failed:
            self.logger().error(
                f"❌ ORPHAN-SELL FAILURES: {len(failed)}/{len(orphaned_positions)} "
                f"failed: {failed}"
            )

        # Send Telegram summary
        if hasattr(self, 'telegram_alerter') and self.telegram_alerter.enabled:
            lines = ["<b>🔄 ORPHAN AUTO-SELL RESULTS</b>\n"]
            for asset in sold:
                lines.append(f"✅ {asset}: sold")
            for asset, reason in failed:
                lines.append(f"❌ {asset}: {reason}")
            self.telegram_alerter.warning("\n".join(lines))

    async def _cleanup_stale_orders(self):
        """
        Detect and clean up stale open orders - orders for coins without active executors.

        Problem: If TIME_STOP triggers but executor ID is not found in orchestrator,
        the limit sell order remains open on the exchange indefinitely.

        Solution: Check for open orders on trading pairs where:
        1. We have no active executor
        2. The order has been open longer than max_hold_time
        3. The pair is in our market_list (ignore manual orders on other pairs)

        Action: Alert via Telegram - manual intervention required.
        """
        import time as time_module

        try:
            if not self.connector:
                return

            # Get all open orders from connector
            if not hasattr(self.connector, '_in_flight_orders'):
                self.logger().debug("ℹ️ Stale order cleanup: Connector doesn't support in_flight_orders")
                return

            in_flight_orders = self.connector._in_flight_orders
            if not in_flight_orders:
                return

            max_order_age_minutes = float(getattr(self.config, 'max_hold_time_minutes', 1440))  # Default 24h
            stale_threshold_minutes = max_order_age_minutes + 60  # Give 1 hour buffer

            # Get active executor trading pairs
            active_executor_pairs = set(self.active_coins.keys())

            # Safety: Only check pairs in market_list (ignore manual orders on other pairs)
            market_list_pairs = set()
            if hasattr(self.config, 'market_list') and self.config.market_list:
                market_list_pairs = set(self.config.market_list)
            elif hasattr(self.config, 'whitelisted_pairs') and self.config.whitelisted_pairs:
                market_list_pairs = set(self.config.whitelisted_pairs)

            stale_orders = []
            current_time = time_module.time()

            for order_id, order in in_flight_orders.items():
                trading_pair = order.trading_pair

                # Safety: Skip pairs NOT in market_list (these are manual orders)
                if market_list_pairs and trading_pair not in market_list_pairs:
                    continue

                # Skip if we have an active executor for this pair
                if trading_pair in active_executor_pairs:
                    continue

                # Skip buy orders (we only care about stuck sell orders)
                if not order.is_sell:
                    continue

                # Check order age
                order_age_minutes = (current_time - order.creation_timestamp) / 60

                if order_age_minutes > stale_threshold_minutes:
                    stale_orders.append({
                        'order_id': order_id,
                        'trading_pair': trading_pair,
                        'amount': float(order.amount),
                        'price': float(order.price) if order.price else 0,
                        'age_minutes': order_age_minutes,
                        'order': order
                    })

            if stale_orders:
                self.logger().warning(
                    f"⚠️ STALE ORDERS DETECTED: Found {len(stale_orders)} orphaned limit orders!"
                )

                for stale in stale_orders:
                    self.logger().warning(
                        f"   🔴 STALE ORDER: {stale['trading_pair']} | "
                        f"Sell {stale['amount']:.6f} @ ${stale['price']:.6f} | "
                        f"Age: {stale['age_minutes']:.0f} min"
                    )

                # T2-O1: Auto-cancel stale orders
                auto_cancel = getattr(self.config, 'auto_cancel_stale_orders', True)
                cancelled = []
                for stale in stale_orders:
                    if auto_cancel:
                        try:
                            self.connector.cancel(
                                stale['trading_pair'],
                                stale['order_id'],
                            )
                            cancelled.append(stale)
                            self.logger().info(
                                f"🗑️ T2-O1: Auto-cancelled stale order "
                                f"{stale['order_id']} on {stale['trading_pair']}"
                            )
                        except Exception as cancel_err:
                            self.logger().error(
                                f"❌ T2-O1: Failed to cancel stale order "
                                f"{stale['order_id']}: {cancel_err}"
                            )

                # Send Telegram alert
                if hasattr(self, 'telegram_alerter') and self.telegram_alerter.enabled:
                    stale_lines = ["<b>🔴 STALE LIMIT ORDERS DETECTED</b>\n"]
                    for stale in stale_orders:
                        stale_lines.append(
                            f"• <b>{stale['trading_pair']}</b>: Sell {stale['amount']:.6f} @ ${stale['price']:.6f}"
                        )
                        stale_lines.append(f"  Age: {stale['age_minutes']:.0f} minutes")
                    if cancelled:
                        stale_lines.append(f"\n✅ Auto-cancelled {len(cancelled)}/{len(stale_orders)} orders")
                    else:
                        stale_lines.append("\n⚠️ Auto-cancel disabled - cancel manually")
                    self.telegram_alerter.warning("\n".join(stale_lines))

                self._stale_orders = stale_orders
            else:
                self._stale_orders = []

        except Exception as e:
            self.logger().debug(f"Stale order cleanup check failed: {e}")

    async def control_task(self):
        """Override to always update trends and determine actions, even if market_data_provider isn't ready"""
        self._last_control_task_timestamp = time.time()
        mdp_ready = self.market_data_provider.ready if self.market_data_provider else False

        # HYBRID GRID v2.0: Check RiskGuard before any trading operations
        try:
            if not self.risk_guard_v2.check_limits():
                if not self._kill_switch_logged:
                    self.logger().critical("🚨 RiskGuard v2.0: Kill switch activated - trading disabled")
                    self._kill_switch_logged = True
                # T1-K2: Stop ALL active executors — don't just skip this tick
                await self._kill_switch_stop_all_executors()
                return  # Stop all trading activity
            else:
                # Reset flag when limits are OK again (e.g. after daily reset)
                self._kill_switch_logged = False
        except Exception as e:
            self.logger().critical(f"🛑 FAIL-CLOSED: RiskGuard check error, blocking all trading: {e}")
            await self._kill_switch_stop_all_executors()
            return  # T0-Q6: Fail closed — block trading if risk guard errors

        # PnL tracker resets (UTC-based)
        now_utc = datetime.utcnow()
        current_day = now_utc.date()
        current_week = now_utc.isocalendar().week
        current_month = (now_utc.year, now_utc.month)

        if self._last_pnl_reset_day != current_day:
            self.pnl_tracker_v2.on_new_day()
            self._last_pnl_reset_day = current_day

        if self._last_pnl_reset_week != current_week:
            self.pnl_tracker_v2.on_new_week()
            self._last_pnl_reset_week = current_week

        if self._last_pnl_reset_month != current_month:
            self.pnl_tracker_v2.on_new_month()
            self._last_pnl_reset_month = current_month

        # Story 10: Periodic cooldown cleanup (every 5 minutes)
        current_time = time.time()
        if self.cooldown_store and (current_time - self._last_cooldown_cleanup) >= self._cooldown_cleanup_interval:
            try:
                deleted = self.cooldown_store.cleanup_expired()
                if deleted > 0:
                    self.logger().debug(f"🧹 Story 10: Cleaned up {deleted} expired cooldowns")
                # Also cleanup in-memory cache
                expired_symbols = [sym for sym, expiry in self.parabolic_blacklist.items() if expiry <= current_time]
                for sym in expired_symbols:
                    del self.parabolic_blacklist[sym]
                self._last_cooldown_cleanup = current_time
            except Exception as e:
                self.logger().error(f"❌ Story 10: Cooldown cleanup failed: {e}")

        # US-006: Periodic metrics calculation (hourly)
        if hasattr(self, 'metrics_calculator') and self.metrics_calculator:
            if (current_time - self._last_metrics_calculation) >= self._metrics_calculation_interval:
                try:
                    metrics = self.metrics_calculator.calculate_period_metrics(days=1)
                    if metrics and metrics.total_executions > 0:
                        self.logger().info(
                            f"📊 US-006 Metrics (24h): "
                            f"Executions={metrics.total_executions}, "
                            f"WinRate={metrics.win_rate:.1%}, "
                            f"PnL={metrics.total_pnl_net}, "
                            f"PnL/Hour={metrics.pnl_per_hour}"
                        )
                    self._last_metrics_calculation = current_time
                except Exception as e:
                    self.logger().debug(f"US-006: Metrics calculation skipped: {e}")
                    self._last_metrics_calculation = current_time

        # US-007: Dynamic Pair Manager periodic scan (if enabled)
        if self._use_dynamic_pair_manager and self.dynamic_pair_manager:
            if (current_time - self.dynamic_pair_manager.last_full_scan) >= self.dynamic_pair_manager.scan_interval_seconds:
                try:
                    # Run async scan in background
                    asyncio.create_task(self._run_dynamic_pair_scan())
                except Exception as e:
                    self.logger().debug(f"US-007: Dynamic pair scan skipped: {e}")

        # Phase 6: Periodic memory cleanup (every 5 minutes) - PRODUCTION-GRADE MEMORY LEAK FIX
        if (current_time - getattr(self, '_last_memory_cleanup', 0)) >= 300:  # 5 minutes
            try:
                import os

                import psutil

                cleanup_stats = {}
                process = psutil.Process(os.getpid())
                rss_before_mb = process.memory_info().rss / 1024 / 1024

                # Hard caps
                MAX_REALISED_TRACKED = 300
                MAX_TIMEOUT_TRACKED = 200
                MAX_EXECUTOR_TIMES = 500
                MAX_TREND_DATA = 50  # Keep max 50 trends (more than monitored_coins)

                # Get current state (safe iteration with list())
                active_coins_set = set(self.active_coins.keys())
                monitored_set = set(self.monitored_coins) if hasattr(self, 'monitored_coins') else set()
                current_executor_ids = {e.id for e in self.executors_info}
                cooldown_pairs = set(self.session_blacklist.keys()) if hasattr(self, 'session_blacklist') else set()
                important_coins = active_coins_set | monitored_set | cooldown_pairs

                # 1. Clean up price histories (keep only important coins + TTL grace)
                stale_price_histories = [
                    coin for coin in list(self.price_history_for_volatility.keys())
                    if coin not in important_coins
                ]

                for coin in stale_price_histories:
                    del self.price_history_for_volatility[coin]

                if stale_price_histories:
                    cleanup_stats['price_histories'] = len(stale_price_histories)

                # 2. Clean up _executor_creation_times for terminated executors
                if hasattr(self, '_executor_creation_times'):
                    stale_exec_times = [
                        exec_id for exec_id in list(self._executor_creation_times.keys())
                        if exec_id not in current_executor_ids
                    ]

                    for exec_id in stale_exec_times:
                        del self._executor_creation_times[exec_id]
                        if hasattr(self, '_executor_creation_timestamps') and exec_id in self._executor_creation_timestamps:
                            del self._executor_creation_timestamps[exec_id]

                    # Hard cap enforcement (FIFO - oldest first)
                    if len(self._executor_creation_times) > MAX_EXECUTOR_TIMES:
                        excess = len(self._executor_creation_times) - MAX_EXECUTOR_TIMES
                        oldest_ids = list(self._executor_creation_times.keys())[:excess]
                        for exec_id in oldest_ids:
                            del self._executor_creation_times[exec_id]
                            if hasattr(self, '_executor_creation_timestamps') and exec_id in self._executor_creation_timestamps:
                                del self._executor_creation_timestamps[exec_id]
                        stale_exec_times.extend(oldest_ids)

                    if stale_exec_times:
                        cleanup_stats['executor_times'] = len(stale_exec_times)

                # 3. Clean up trend_calculator.trends (keep only monitored + hard cap)
                if hasattr(self, 'trend_calculator') and self.trend_calculator and hasattr(self.trend_calculator, 'trends'):
                    self._cache_regime_macro_trends(remove_from_grid_trends=False)
                    # Remove coins not in monitored set
                    stale_trends = [
                        coin for coin in list(self.trend_calculator.trends.keys())
                        if coin not in monitored_set
                    ]

                    for coin in stale_trends:
                        del self.trend_calculator.trends[coin]

                    # Enforce hard cap even for monitored coins (keep most recent)
                    if len(self.trend_calculator.trends) > MAX_TREND_DATA:
                        excess = len(self.trend_calculator.trends) - MAX_TREND_DATA
                        # Remove oldest (assuming dict insertion order)
                        oldest_trend_coins = list(self.trend_calculator.trends.keys())[:excess]
                        for coin in oldest_trend_coins:
                            del self.trend_calculator.trends[coin]
                        stale_trends.extend(oldest_trend_coins)

                    # MEMORY FIX: Only trim price_history here
                    # NOTE: Candles trimming is handled by trend_calculator itself (720 limit)
                    # DO NOT trim candles here - it breaks WARMUP which needs 360+ candles
                    MAX_PRICE_HISTORY_PER_COIN = 500   # ~25 min at 30s intervals
                    trimmed_count = 0
                    for coin, trend in self.trend_calculator.trends.items():
                        if hasattr(trend, 'price_history') and len(trend.price_history) > MAX_PRICE_HISTORY_PER_COIN:
                            trend.price_history = trend.price_history[-MAX_PRICE_HISTORY_PER_COIN:]
                            trimmed_count += 1
                    if trimmed_count > 0:
                        cleanup_stats['price_history_trimmed'] = trimmed_count

                    if stale_trends:
                        cleanup_stats['trend_data'] = len(stale_trends)

                # 3b. NEW: Clean up auxiliary dicts for non-monitored coins
                aux_dicts_to_clean = [
                    ('pair_volumes', self.pair_volumes),
                    ('pair_spreads', self.pair_spreads),
                    ('coin_performance', self.coin_performance),
                    ('entry_prices', self.entry_prices),
                    ('stop_loss_triggered', self.stop_loss_triggered),
                    ('last_grid_price', self.last_grid_price),
                    ('switch_costs', self.switch_costs),
                    ('last_insufficient_balance_time', self.last_insufficient_balance_time),
                    ('coin_error_count', self.coin_error_count),
                    ('current_exposure_per_coin', self.current_exposure_per_coin),
                ]
                aux_cleaned = 0
                for dict_name, aux_dict in aux_dicts_to_clean:
                    if aux_dict:
                        stale_keys = [k for k in list(aux_dict.keys()) if k not in important_coins]
                        for k in stale_keys:
                            del aux_dict[k]
                            aux_cleaned += 1
                if aux_cleaned > 0:
                    cleanup_stats['aux_dicts'] = aux_cleaned

                # 4. Clean up _realised_executors_tracked - ALWAYS clean stale, not just when > cap
                # FIX: Previously only cleaned when > 300, causing memory leak with few executors
                stale_tracked = [
                    exec_id for exec_id in list(self._realised_executors_tracked.keys())
                    if exec_id not in current_executor_ids
                ]
                # Remove all stale executors (those no longer active)
                for exec_id in stale_tracked:
                    del self._realised_executors_tracked[exec_id]

                # Also enforce hard cap if needed
                if len(self._realised_executors_tracked) > MAX_REALISED_TRACKED:
                    excess = len(self._realised_executors_tracked) - MAX_REALISED_TRACKED
                    oldest_ids = list(self._realised_executors_tracked.keys())[:excess]
                    for exec_id in oldest_ids:
                        del self._realised_executors_tracked[exec_id]
                    stale_tracked.extend(oldest_ids)

                if stale_tracked:
                    cleanup_stats['realised_tracked'] = len(stale_tracked)

                # 5. Clean up _processed_timeout_executors - ALWAYS clean stale
                # FIX: Previously only cleaned when > cap, causing memory leak
                stale_timeout = [
                    exec_id for exec_id in list(self._processed_timeout_executors)
                    if exec_id not in current_executor_ids
                ]
                for exec_id in stale_timeout:
                    self._processed_timeout_executors.discard(exec_id)

                # Enforce hard cap if needed
                    if len(self._processed_timeout_executors) > MAX_TIMEOUT_TRACKED:
                        excess = len(self._processed_timeout_executors) - MAX_TIMEOUT_TRACKED
                        oldest_ids = list(self._processed_timeout_executors)[:excess]
                        for exec_id in oldest_ids:
                            self._processed_timeout_executors.discard(exec_id)
                        stale_timeout.extend(oldest_ids)

                    if stale_timeout:
                        cleanup_stats['timeout_executors'] = len(stale_timeout)

                # 6. Garbage collection removed (T0-Q4: gc.collect() in hot path causes 50-200ms STW pause per tick)

                # Measure RSS after cleanup
                rss_after_mb = process.memory_info().rss / 1024 / 1024
                rss_delta = rss_after_mb - rss_before_mb

                # Log only if something was cleaned OR hourly summary
                should_log = bool(cleanup_stats) or (current_time - getattr(self, '_last_memory_cleanup_log', 0)) >= 3600

                if should_log:
                    trend_count = len(self.trend_calculator.trends) if hasattr(self, 'trend_calculator') and self.trend_calculator and hasattr(self.trend_calculator, 'trends') else 0
                    exec_times_count = len(self._executor_creation_times) if hasattr(self, '_executor_creation_times') else 0

                    if cleanup_stats:
                        stats_str = ', '.join(f"{v} {k}" for k, v in cleanup_stats.items())
                        self.logger().info(
                            f"🧹 Memory cleanup: Removed {stats_str} | "
                            f"RSS: {rss_after_mb:.1f}MB ({rss_delta:+.1f}MB) | "
                            f"Tracking: {len(self._realised_executors_tracked)} executors, "
                            f"{len(self.price_history_for_volatility)} prices, "
                            f"{trend_count} trends, {exec_times_count} exec_times"
                        )
                    else:
                        # Hourly summary even if nothing cleaned
                        self.logger().info(
                            f"🧠 Memory status: RSS: {rss_after_mb:.1f}MB | "
                            f"Tracking: {len(self._realised_executors_tracked)} executors, "
                            f"{len(self.price_history_for_volatility)} prices, "
                            f"{trend_count} trends, {exec_times_count} exec_times"
                        )

                    if not hasattr(self, '_last_memory_cleanup_log'):
                        self._last_memory_cleanup_log = 0
                    self._last_memory_cleanup_log = current_time

                self._last_memory_cleanup = current_time
            except Exception as e:
                self.logger().error(f"❌ Memory cleanup failed: {e}")

        # ===== ADAPTIVE REGIME DETECTION (Phase 1: Logging Only) =====
        if hasattr(self, 'regime_detector') and self.regime_detector:
            try:
                # Detect regime periodically (once per control cycle)
                regime_state = await self._detect_current_regime()
                if regime_state:
                    detected = regime_state.regime

                    # V2-02: Regime smoothing — require N consecutive identical detections
                    # before accepting a regime switch. Prevents flicker from causing
                    # unnecessary grid resets or filter swaps.
                    smoothing_count = 1  # default: immediate switch (backward-compatible)
                    regime_cfg_raw = getattr(self.config, 'adaptive_regime_detection', None)
                    if isinstance(regime_cfg_raw, dict):
                        smoothing_count = regime_cfg_raw.get('regime_smoothing_count', 1)

                    if detected == self._last_detected_regime:
                        # Same as current confirmed regime — reset candidate
                        self._regime_candidate = None
                        self._regime_candidate_count = 0
                        accepted_regime = detected
                    elif smoothing_count <= 1:
                        # Smoothing disabled (count=1) — accept immediately
                        accepted_regime = detected
                        self._regime_candidate = None
                        self._regime_candidate_count = 0
                    else:
                        # Different from current: accumulate candidate confirmations
                        if detected != self._regime_candidate:
                            self._regime_candidate = detected
                            self._regime_candidate_count = 1
                        else:
                            self._regime_candidate_count += 1

                        if self._regime_candidate_count >= smoothing_count:
                            # Threshold reached — accept the switch
                            accepted_regime = detected
                            self._regime_candidate = None
                            self._regime_candidate_count = 0
                        else:
                            # Still accumulating — stay on current regime
                            accepted_regime = self._last_detected_regime or detected
                            self.logger().debug(
                                f"regime_candidate | {detected} "
                                f"({self._regime_candidate_count}/{smoothing_count})"
                            )

                    # Story 6 Part 2: Cache smoothed regime for momentum guards
                    self._last_detected_regime = accepted_regime
                    self._last_regime_score = regime_state.score  # V2-06: cache raw score
                    publish_regime(
                        self._regime_bot_key(), accepted_regime,
                        f"regime_detector:{getattr(self, '_last_regime_input_source', None) or 'unknown'}/"
                        f"{getattr(self, '_last_regime_input_pair', None) or 'unknown'}",
                        float(self.market_data_provider.time()), float(regime_state.score))

                    regime_changed = accepted_regime != self._last_logged_regime
                    if regime_changed:
                        source = getattr(self, "_last_regime_input_source", None) or "unknown"
                        pair = getattr(self, "_last_regime_input_pair", None) or "unknown"
                        if self._last_logged_regime is None:
                            self.logger().info(
                                f"🌡️ REGIME (initial boot): {accepted_regime} "
                                f"(score: {regime_state.score:.1f}, "
                                f"confidence: {regime_state.confidence:.2f}, "
                                f"duration: {regime_state.duration_minutes}m, "
                                f"source: {source}/{pair})\n"
                                f"   {regime_state.reason}"
                            )
                        else:
                            self.logger().info(
                                f"🌡️  REGIME: {accepted_regime} "
                                f"(score: {regime_state.score:.1f}, "
                                f"confidence: {regime_state.confidence:.2f}, "
                                f"duration: {regime_state.duration_minutes}m)\n"
                                f"   {regime_state.reason}"
                            )
                        self._last_logged_regime = accepted_regime

                    # Resolve filters based on smoothed regime
                    if hasattr(self, 'filter_resolver') and self.filter_resolver:
                        # Pass accepted regime into the filter resolver via a lightweight wrapper

                        class _SmoothedRegimeState:
                            def __init__(self, inner, regime: str):
                                self._inner = inner
                                self.regime = regime

                            def __getattr__(self, name):
                                return getattr(self._inner, name)

                        smoothed_state = _SmoothedRegimeState(regime_state, accepted_regime)
                        active_filters = self.filter_resolver.resolve_filters(smoothed_state)
                        if regime_changed:
                            self.logger().info(self.filter_resolver.explain_active_filters())

                        # Apply filters if not in logging-only mode
                        logging_only = True
                        if isinstance(regime_cfg_raw, dict):
                            logging_only = regime_cfg_raw.get('logging_only', True)
                        elif regime_cfg_raw is not None:
                            logging_only = getattr(regime_cfg_raw, 'logging_only', True)

                        if not logging_only:
                            # Phase 2: Apply adaptive filters to SmartEntry
                            self._apply_adaptive_filters(active_filters)
                            if regime_changed:
                                self.logger().info("✅ Adaptive filters applied to SmartEntry")
                else:
                    publish_regime_failure(
                        self._regime_bot_key(), "regime_detector",
                        "detection returned no regime (no trend input or detector error)",
                        float(self.market_data_provider.time()))
            except Exception as e:
                self.logger().error(f"❌ Regime detection error: {e}")
                publish_regime_failure(
                    self._regime_bot_key(), "regime_detector", f"detection error: {e}",
                    float(self.market_data_provider.time()))

        # ===== FEATURE 1.3: PERIODIC PERFORMANCE REPORTING =====
        if self.performance_tracker:
            current_time = time.time()
            time_since_last_report = current_time - self._last_performance_report_time
            report_interval = self.performance_tracker.config.report_interval_hours * 3600

            if time_since_last_report >= report_interval:
                try:
                    report = self.performance_tracker.generate_report()
                    self.logger().info(
                        f"\n{
                            '='
                            * 80}\n📊 PERFORMANCE REPORT (Feature 1.3)\n{
                            '='
                            * 80}\n{report}\n{
                            '='
                            * 80}")

                    # Check performance thresholds
                    acceptable, issues = self.performance_tracker.is_performance_acceptable()
                    if not acceptable:
                        self.logger().warning(
                            "⚠️  Performance issues detected:\n"
                            + "\n".join(f"   - {issue}" for issue in issues)
                        )

                    self._last_performance_report_time = current_time
                except Exception as e:
                    self.logger().error(f"❌ Feature 1.3: Failed to generate performance report: {e}")

        # ===== PHASE 4 (US-E3): SCHEDULED "WHY NO TRADE?" REPORTING =====
        if self._console_reporter and self._report_interval_minutes > 0:
            current_time = time.time()
            time_since_last_report = current_time - self._last_report_time
            report_interval = self._report_interval_minutes * 60  # Convert to seconds

            if time_since_last_report >= report_interval:
                try:
                    self.logger().info("\n" + "=" * 80)
                    self.logger().info(f"📊 WHY NO TRADE REPORT (every {self._report_interval_minutes}m)")
                    self.logger().info("=" * 80)
                    # Flush buffered events to disk before reading (events may still be in memory)
                    if self.event_logger:
                        self.event_logger.flush()
                    self._console_reporter.report_summary(hours=1, breaker_status=self._breaker_status())
                    self._last_report_time = current_time
                except Exception as e:
                    self.logger().error(f"❌ US-E3: Failed to generate scheduled report: {e}")

        # ===== ST-11: IDLE MODE SCAN THROTTLE =====
        # When idle mode is active, skip expensive processing unless enough time elapsed
        if self._should_skip_idle_cycle(time.time()):
            return

        # CRITICAL FIX: Always update trends and determine actions, even if mdp_ready is False
        # Market data provider might not be ready if no candle feeds are configured,
        # but we still need to update price data for trend calculation and coin selection
        if not mdp_ready:
            # If market data provider isn't ready, update trends and determine actions anyway
            # This is needed because we don't use candle feeds, we fetch prices directly
            try:
                await self.update_processed_data()
                # Also determine executor actions after updating trends
                executor_actions = self.determine_executor_actions()
                if len(executor_actions) > 0:
                    self.logger().debug(f"Sending actions: {executor_actions}")
                    await self.send_actions(executor_actions)
            except Exception as e:
                self.logger().error(f"❌ Error updating trends/actions (mdp_ready=False): {e}")
                import traceback
                self.logger().error(traceback.format_exc())

        self.logger().info(f"🔍 control_task: mdp_ready={mdp_ready}")
        await super().control_task()

    async def update_processed_data(self):
        """
        Update market data and trends

        This method is called periodically by the controller base.
        """
        self.logger().info("🔄 Controller update started")

        # Initialize components if needed
        if not self.connector:
            self.logger().info("🔧 Initializing connector...")
            self._initialize_components()
            if not self.connector:
                self.logger().error("❌ Failed to initialize connector")
                return
            self.logger().info(f"✅ Connector initialized: {self.config.connector_name}")

        # Debug: Check monitored_coins state BEFORE reset
        # Discover coins ONLY ONCE at startup - keep them persistent for trend tracking
        # Don't reset every cycle! Trend data needs to accumulate over 30 minutes
        if not self.monitored_coins:
            # BUGFIX: Check use_dynamic_pair_discovery FIRST before checking manual_trading_pairs
            use_dynamic = getattr(self.config, 'use_dynamic_pair_discovery', True)
            manual_pairs = getattr(self.config, 'manual_trading_pairs', None)

            if not use_dynamic and manual_pairs and isinstance(manual_pairs, list) and len(manual_pairs) > 0:
                # Use manual trading pairs - validate and set them
                self.logger().info("=" * 80)
                self.logger().info("🎯 Using MANUAL trading pairs from config (use_dynamic_pair_discovery=False)...")
                self.logger().info("=" * 80)

                # Validate manual pairs format and filter blacklist
                validated_pairs = []
                blacklist = self.config.get_effective_blacklist(self.config.connector_name)

                for pair in manual_pairs:
                    pair = pair.strip().upper()
                    # Convert / to - (some users might use XRP/EUR format)
                    if "/" in pair:
                        pair = pair.replace("/", "-")
                    # Ensure format is correct (BASE-QUOTE)
                    if "-" not in pair:
                        # Try to add quote asset if missing
                        if not pair.endswith(f"-{self.config.quote_asset}"):
                            pair = f"{pair}-{self.config.quote_asset}"

                    # Check blacklist
                    if pair in blacklist:
                        self.logger().warning(f"⚠️  Skipping blacklisted pair: {pair}")
                        continue

                    validated_pairs.append(pair)

                if not validated_pairs:
                    self.logger().error("❌ No valid manual trading pairs after validation!")
                    return

                self.monitored_coins = validated_pairs
                self.logger().info(f"✅ Using {len(self.monitored_coins)} manual trading pairs:")
                for i, pair in enumerate(self.monitored_coins, 1):
                    self.logger().info(f"   {i}. {pair}")
                self.logger().info("=" * 80)

                # Still populate all_available_pairs for potential future rotation (if enabled)
                # But for now, manual pairs means no rotation
                self.all_available_pairs = self.monitored_coins.copy()

                # PHASE 2.6: Load historical data from Kraken for manual pairs
                # This allows us to calculate accurate 24h trends from minute 1!
                if self.monitored_coins and hasattr(self, 'trend_calculator'):
                    if not self.trend_calculator._historical_data_loaded:
                        self.logger().info("=" * 80)
                        self.logger().info("📥 LOADING HISTORICAL DATA FROM KRAKEN...")
                        self.logger().info("=" * 80)
                        try:
                            await self.trend_calculator.load_historical_data(self.monitored_coins)
                            self.logger().info("=" * 80)
                            self.logger().info("✅ Historical data loaded - ready for accurate 24h trends!")
                            self.logger().info("=" * 80)

                            # DEBUG: Verify loaded data
                            for symbol in self.monitored_coins[:3]:  # First 3 for debugging
                                if symbol in self.trend_calculator.trends:
                                    trend = self.trend_calculator.trends[symbol]
                                    if len(trend.price_history) > 1:
                                        first = float(trend.price_history[0]['price'])
                                        last = float(trend.price_history[-1]['price'])
                                        change = ((last - first) / first) * 100 if first > 0 else 0
                                        self.logger().info(
                                            f"  🔍 DEBUG {symbol}: {len(trend.price_history)} points, "
                                            f"first=€{first:.4f}, last=€{last:.4f}, Δ{change:+.2f}%"
                                        )
                                    else:
                                        self.logger().warning(f"  ⚠️ {symbol}: Only {len(trend.price_history)} points!")
                                else:
                                    self.logger().warning(f"  ⚠️ {symbol}: No trend data!")

                            # CRITICAL: Update with real-time prices RIGHT AFTER loading historical data!
                            self.logger().info("🔄 Adding real-time prices to complete the dataset...")
                            try:
                                # Build orderbook config for early filtering (if enabled)
                                orderbook_config = self._build_orderbook_config()
                                await self._update_grid_and_macro_trend_prices(
                                    load_history=True,
                                    orderbook_config=orderbook_config,
                                )
                                self.logger().info("✅ Real-time prices added - dataset is now complete!")
                            except Exception as update_error:
                                self.logger().warning(f"⚠️  Failed to add real-time prices: {update_error}")

                            # Manually force trend calculation from historical data
                            self.logger().info("=" * 80)
                            self.logger().info("🔧 FORCING MANUAL TREND CALCULATION from historical data")
                            self.logger().info("=" * 80)
                            for symbol in self.monitored_coins:
                                if symbol in self.trend_calculator.trends:
                                    trend = self.trend_calculator.trends[symbol]
                                    if len(trend.price_history) >= 2:
                                        # Manual: compare current price to oldest price for 24h trend
                                        current_price = float(trend.current_price) if trend.current_price else float(
                                            trend.price_history[-1]['price'])
                                        oldest_price = float(trend.price_history[0]['price'])
                                        manual_24h = (
                                            (current_price - oldest_price) / oldest_price * 100) if oldest_price > 0 else 0.0  # noqa: E501

                                        # Calculate 4h and 1h from subset of data
                                        now_ts = time.time()
                                        # 4h trend: last 4 hours of data
                                        prices_4h = [
                                            p for p in trend.price_history if (
                                                now_ts
                                                - p['timestamp']) <= (
                                                4
                                                * 3600)]
                                        if len(prices_4h) >= 2:
                                            manual_4h = (
                                                (float(prices_4h[-1]['price']) - float(prices_4h[0]['price'])) / float(prices_4h[0]['price']) * 100)  # noqa: E501
                                        else:
                                            manual_4h = manual_24h * 0.4

                                        # 1h trend: last 1 hour of data
                                        prices_1h = [
                                            p for p in trend.price_history if (
                                                now_ts - p['timestamp']) <= 3600]
                                        if len(prices_1h) >= 2:
                                            manual_1h = (
                                                (float(prices_1h[-1]['price']) - float(prices_1h[0]['price'])) / float(prices_1h[0]['price']) * 100)  # noqa: E501
                                        else:
                                            manual_1h = manual_24h * 0.2

                                        # FORCE the trend attributes
                                        trend.trend_1440m = manual_24h
                                        trend.trend_240m = manual_4h
                                        trend.trend_60m = manual_1h
                                        trend.trend_score = 0.2 * manual_1h + 0.4 * manual_4h + 0.4 * manual_24h
                                        trend.trend_pct = trend.trend_score
                                        trend.consensus_trend_pct = trend.trend_score

                                        self.logger().info(
                                            f"✅ {symbol}: trends = "
                                            f"1h:{manual_1h:+.2f}%, 4h:{manual_4h:+.2f}%, 24h:{manual_24h:+.2f}%, score:{trend.trend_score:+.2f}% "  # noqa: E501
                                            f"({len(trend.price_history)} pts)"
                                        )
                            self.logger().info("=" * 80)

                            # ===== FEATURE 1.1: INITIALIZE MARKET REGIME FILTER =====
                            if self.market_regime_filter:
                                try:
                                    self.logger().info("🌍 Initializing Market Regime Filter...")
                                    await self.market_regime_filter.initialize()
                                except Exception as regime_error:
                                    self.logger().warning(
                                        f"⚠️  Failed to initialize Market Regime Filter: {regime_error}")

                        except Exception as e:
                            self.logger().error(f"❌ Failed to load historical data: {e}")
                            import traceback
                            self.logger().error(traceback.format_exc())

            else:
                # Auto-discovery mode
                self.logger().info("💫 First run - discovering coins automatically...")
                self.logger().info("DEBUG: INSIDE if not self.monitored_coins block!")
                try:
                    # 🔧 FIX: Don't wait for ALL order books to be ready (connector.ready)
                    # Only check if trading_pair_symbol_map is available (essential for coin discovery)
                    # This fixes the "kraken is not ready" spam (was waiting for 40 order books)
                    if not self._connector_symbol_map_ready():
                        self.logger().warning(
                            f"⏳ Connector {
                                self.config.connector_name} symbol map not ready yet, waiting...")
                        return

                    self.logger().info("=" * 80)
                    self.logger().info("🚀 Discovering coins dynamically from exchange...")
                    self.logger().info("=" * 80)

                    # Get trading pairs DIRECTLY from connector
                    # trading_pair_symbol_map returns bidict: {exchange_symbol: hb_symbol}
                    # e.g. {"XRPEUR": "XRP-EUR"}
                    # Phase 1.3: Use error handling wrapper
                    trading_pair_map = await self._api_call_with_error_handling(
                        self._connector_symbol_map
                    )
                    if trading_pair_map is None:
                        self.logger().error("❌ Failed to get trading pair map - API error")
                        return

                    # Filter for EUR pairs using Hummingbot format (with dash)
                    quote = self.config.quote_asset
                    eur_pairs = [hb_pair for kraken_pair, hb_pair in trading_pair_map.items()
                                 if hb_pair.endswith(f"-{quote}")]

                    self.logger().info(
                        f"📊 Found {
                            len(eur_pairs)} {quote} pairs from {
                            len(trading_pair_map)} total pairs")

                    # Store ALL available pairs for rotation later
                    self.all_available_pairs = eur_pairs

                    # Fetch 24h volumes for all EUR pairs to sort by liquidity
                    self.logger().info("📊 Fetching 24h volumes for all pairs...")

                    # Get ticker data using public API where possible
                    # Note: For Kraken, we need ticker data with volume/spread which isn't available
                    # via public connector API, so we use a helper method that safely accesses it
                    ticker_data = await self._get_ticker_data_safe()

                    # Build volume map: {hb_symbol: volume_24h_in_quote}
                    pair_volumes = {}
                    pair_spreads = {}

                    pair_volumes, pair_spreads = self._ticker_pair_metrics(trading_pair_map, ticker_data, eur_pairs)
                    is_bitget = 'bitget' in self.config.connector_name.lower()

                    # Store volume and spread data for rotation
                    self.pair_volumes = pair_volumes
                    self.pair_spreads = pair_spreads

                    # Sort pairs by 24h EUR volume (descending)
                    # If no volume data available (empty pair_volumes), use all pairs sorted alphabetically
                    if pair_volumes:
                        sorted_pairs = sorted(pair_volumes.items(), key=lambda x: x[1], reverse=True)
                    else:
                        # No volume data - use all pairs with volume=0
                        sorted_pairs = [(pair, 0) for pair in eur_pairs]
                        self.logger().warning("⚠️  No volume data available - using all pairs")

                    # Take top N by volume that meet minimum threshold and not blacklisted
                    min_volume = self._minimum_quote_volume() if pair_volumes or is_bitget else 0
                    blacklist = self.config.get_effective_blacklist(self.config.connector_name)
                    threshold_pairs = {
                        pair for pair, volume in sorted_pairs
                        if volume >= min_volume
                        and (not ticker_data or pair_spreads.get(pair, 1.0) <= 0.005)
                    }
                    filtered_pairs = [(pair, vol) for pair, vol in sorted_pairs if vol
                                      >= min_volume and pair not in blacklist]

                    # Pairs with a proven unusable route must not occupy the volume-ranked window,
                    # otherwise they block every deeper candidate on each discovery cycle.
                    window_pairs = [(pair, vol) for pair, vol in filtered_pairs
                                    if not self._monitoring_route_rejected(pair)]
                    route_rejected = len(filtered_pairs) - len(window_pairs)
                    if route_rejected:
                        self.logger().info(
                            f"📊 Discovery skipped {route_rejected} pairs with a proven unsupported order-book route")
                    # Spread check: only include coins with spread < 0.5% using ticker bid/ask
                    spread_limit = 0.005  # 0.5%
                    spread_checked_pairs = []

                    # If no ticker data available, skip spread check and use all filtered pairs
                    if not ticker_data:
                        self.logger().info("📊 No ticker data - using all pairs without spread check")
                        for pair, vol in window_pairs:
                            spread_checked_pairs.append((pair, vol, 0.0))  # spread=0 indicates no data
                    else:
                        # Retain the full threshold-qualified ranking. Route classification
                        # keeps its own bounded probe budget and can advance on later cycles
                        # as unsupported/unknown routes become cached.
                        for pair, vol in window_pairs:
                            # For Bitget: use hb_symbol directly, for Kraken: find exchange_symbol
                            if is_bitget:
                                ticker_key = normalize_bitget_pair(pair)
                            else:
                                # Find exchange_symbol for this pair
                                ticker_key = None
                                for k, v in trading_pair_map.items():
                                    if v == pair:
                                        ticker_key = k
                                        break

                            if ticker_key and ticker_key in ticker_data:
                                ticker = ticker_data[ticker_key]
                                try:
                                    best_ask = float(ticker["a"][0]) if "a" in ticker and ticker["a"] else None
                                    best_bid = float(ticker["b"][0]) if "b" in ticker and ticker["b"] else None
                                    if best_bid and best_ask and best_ask > 0:
                                        spread = (best_ask - best_bid) / best_ask
                                        if spread <= spread_limit:
                                            spread_checked_pairs.append((pair, vol, spread))
                                except Exception as e:
                                    self.logger().warning(f"Spread calc failed for {pair}: {e}")

                    # Sort by volume again, just in case
                    spread_checked_pairs.sort(key=lambda x: x[1], reverse=True)  # Sort by volume descending

                    # Log ALL selected coins with full details
                    max_coins = self.config.max_coins_to_monitor
                    self.logger().info("=" * 80)
                    self.logger().info(f"📊 COIN DISCOVERY - VOLLEDIGE LIJST VAN {max_coins} COINS")
                    self.logger().info("=" * 80)
                    for i, (pair, vol, spread) in enumerate(spread_checked_pairs[:max_coins], 1):
                        self.logger().info(
                            f"  {i:2}. {pair:15} | Volume: €{vol:>12,.0f} | Spread: {spread * 100:>5.3f}%"
                        )
                    self.logger().info("=" * 80)
                    self._monitoring_candidates = [pair for pair, _, _ in spread_checked_pairs]
                    await self._prepare_monitoring_candidates(self._monitoring_candidates)
                    selected_coins = self._bounded_monitored_coins(self._monitoring_candidates)
                    if not selected_coins and self.monitored_coins:
                        # The US-007 pair scan filled the pool while route probes were awaited; keep it.
                        self.logger().info(
                            f"📊 Discovery found 0 pairs; keeping {len(self.monitored_coins)} coins "
                            f"selected meanwhile by the pair scan")
                        return
                    self.monitored_coins = selected_coins

                    self._log_monitoring_selection(
                        method="startup",
                        available=len(eur_pairs),
                        threshold_qualified=len(threshold_pairs),
                        blacklist_excluded=len(threshold_pairs & set(blacklist)),
                        candidates=self._monitoring_candidates,
                    )
                    self.logger().info(f"💡 Pool size: {len(self.all_available_pairs)} pairs available for rotation")

                    if not self.monitored_coins:
                        self.logger().error("❌ No coins discovered!")
                        return

                    self.logger().info("=" * 80)
                    self.logger().info(f"✅ Discovery complete: Monitoring {len(self.monitored_coins)} coins")
                    self.logger().info(f"✅ Top 20: {', '.join(self.monitored_coins[:20])}")
                    self.logger().info("=" * 80)

                    # US-005: Subscribe to orderbooks for all discovered coins
                    # This ensures orderbook data is available for depth/spread checks
                    self.logger().info("📚 Subscribing to orderbooks for discovered coins...")
                    subscribed_count = 0
                    for symbol in self.monitored_coins:
                        try:
                            self._subscribe_to_orderbook(symbol)
                            subscribed_count += 1
                        except Exception as sub_e:
                            self.logger().warning(f"⚠️  Failed to subscribe to {symbol}: {sub_e}")
                    self.logger().info(f"✅ Subscribed to {subscribed_count}/{len(self.monitored_coins)} orderbooks")

                    # Mark initial discovery timestamp for periodic refresh
                    self._last_coin_discovery = time.time()

                except Exception as e:
                    self.logger().error(f"❌ EXCEPTION during DIRECT discovery: {e}")
                    import traceback
                    self.logger().error(traceback.format_exc())
                    # Use fallback list on error (use - format, not / format); same pool admission as discovery
                    self.monitored_coins = self._bounded_monitored_coins([
                        f"XRP-{self.config.quote_asset}",
                        f"ADA-{self.config.quote_asset}",
                        f"DOT-{self.config.quote_asset}",
                        f"SOL-{self.config.quote_asset}",
                        f"LINK-{self.config.quote_asset}",
                    ])
                    self.logger().warning(f"⚠️  Using emergency fallback: {self.monitored_coins}")

                # PHASE 2.6: Load historical data from Kraken after coin discovery
                # This allows us to calculate accurate 24h trends from minute 1!
                # CRITICAL FIX: Move OUTSIDE except block so it runs after SUCCESSFUL discovery too!
                if self.monitored_coins and hasattr(self, 'trend_calculator'):
                    if not self.trend_calculator._historical_data_loaded:
                        self.logger().info("=" * 80)
                        self.logger().info("📥 LOADING HISTORICAL DATA FROM KRAKEN...")
                        self.logger().info("=" * 80)
                        try:
                            await self.trend_calculator.load_historical_data(self.monitored_coins)
                            self.logger().info("=" * 80)
                            self.logger().info("✅ Historical data loaded - ready for accurate 24h trends!")
                            self.logger().info("=" * 80)

                            # DEBUG: Verify loaded data
                            for symbol in self.monitored_coins[:3]:  # First 3 for debugging
                                if symbol in self.trend_calculator.trends:
                                    trend = self.trend_calculator.trends[symbol]
                                    if len(trend.price_history) > 1:
                                        first = float(trend.price_history[0]['price'])
                                        last = float(trend.price_history[-1]['price'])
                                        change = ((last - first) / first) * 100 if first > 0 else 0
                                        self.logger().info(
                                            f"  🔍 DEBUG {symbol}: {len(trend.price_history)} points, "
                                            f"first=€{first:.4f}, last=€{last:.4f}, Δ{change:+.2f}%"
                                        )
                                    else:
                                        self.logger().warning(f"  ⚠️ {symbol}: Only {len(trend.price_history)} points!")
                                else:
                                    self.logger().warning(f"  ⚠️ {symbol}: No trend data!")

                            # CRITICAL: Update with real-time prices RIGHT AFTER loading historical data!
                            # This ensures we have data points up to NOW, not just up to 20 seconds ago
                            self.logger().info("🔄 Adding real-time prices to complete the dataset...")
                            try:
                                # Build orderbook config for early filtering (if enabled)
                                orderbook_config = self._build_orderbook_config()
                                await self._update_grid_and_macro_trend_prices(
                                    load_history=True,
                                    orderbook_config=orderbook_config,
                                )
                                self.logger().info("✅ Real-time prices added - dataset is now complete!")
                            except Exception as update_error:
                                self.logger().warning(f"⚠️  Failed to add real-time prices: {update_error}")

                            # Manually force trend calculation (bypass cached update_all_trends_v2)
                            # Historical data has trends, but update_all_trends_v2 uses old cached code → 0%
                            self.logger().info("=" * 80)
                            self.logger().info("🔧 FORCING MANUAL TREND CALCULATION from historical data")
                            self.logger().info("=" * 80)
                            for symbol in self.monitored_coins:  # ALL monitored coins (was [:10] - BUG!)
                                if symbol in self.trend_calculator.trends:
                                    trend = self.trend_calculator.trends[symbol]
                                    if len(trend.price_history) >= 2:
                                        # Manual: compare current price to oldest price for 24h trend
                                        current_price = float(trend.current_price) if trend.current_price else float(
                                            trend.price_history[-1]['price'])
                                        oldest_price = float(trend.price_history[0]['price'])
                                        manual_24h = (
                                            (current_price - oldest_price) / oldest_price * 100) if oldest_price > 0 else 0.0  # noqa: E501

                                        # Calculate 4h and 1h from subset of data
                                        now_ts = time.time()
                                        # 4h trend: last 4 hours of data
                                        prices_4h = [
                                            p for p in trend.price_history if (
                                                now_ts
                                                - p['timestamp']) <= (
                                                4
                                                * 3600)]
                                        if len(prices_4h) >= 2:
                                            manual_4h = (
                                                (float(prices_4h[-1]['price']) - float(prices_4h[0]['price'])) / float(prices_4h[0]['price']) * 100)  # noqa: E501
                                        else:
                                            manual_4h = manual_24h * 0.4

                                        # 1h trend: last 1 hour of data
                                        prices_1h = [
                                            p for p in trend.price_history if (
                                                now_ts - p['timestamp']) <= 3600]
                                        if len(prices_1h) >= 2:
                                            manual_1h = (
                                                (float(prices_1h[-1]['price']) - float(prices_1h[0]['price'])) / float(prices_1h[0]['price']) * 100)  # noqa: E501
                                        else:
                                            manual_1h = manual_24h * 0.2

                                        # FORCE the trend attributes
                                        trend.trend_1440m = manual_24h
                                        trend.trend_240m = manual_4h
                                        trend.trend_60m = manual_1h
                                        trend.trend_score = 0.2 * manual_1h + 0.4 * manual_4h + 0.4 * manual_24h
                                        trend.trend_pct = trend.trend_score
                                        trend.consensus_trend_pct = trend.trend_score
                                        # Note: has_sufficient_data is a computed property, no need to set it

                                        self.logger().info(
                                            f"✅ {symbol}: trends = "
                                            f"1h:{manual_1h:+.2f}%, 4h:{manual_4h:+.2f}%, 24h:{manual_24h:+.2f}%, score:{trend.trend_score:+.2f}% "  # noqa: E501
                                            f"({len(trend.price_history)} pts)"
                                        )
                            self.logger().info("=" * 80)

                            # ===== FEATURE 1.1: INITIALIZE MARKET REGIME FILTER =====
                            if self.market_regime_filter:
                                try:
                                    self.logger().info("🌍 Initializing Market Regime Filter...")
                                    await self.market_regime_filter.initialize()
                                except Exception as regime_error:
                                    self.logger().warning(
                                        f"⚠️  Failed to initialize Market Regime Filter: {regime_error}")

                        except Exception as e:
                            self.logger().error(f"❌ Failed to load historical data: {e}")
                            import traceback
                            self.logger().error(traceback.format_exc())
                            self.logger().warning("⚠️  Continuing with warm-up mode...")

        # Rotate underperforming coins if we have a pool to rotate from
        # BUT: Skip rotation if manual trading pairs are configured (user wants specific coins)
        manual_pairs = getattr(self.config, 'manual_trading_pairs', None)
        if not manual_pairs or len(manual_pairs) == 0:
            # Only rotate in auto-discovery mode
            if len(self.all_available_pairs) > len(self.monitored_coins):
                await self._rotate_underperforming_coins()
        else:
            self.logger().debug("⏭️  Skipping coin rotation (manual trading pairs mode)")

        # PERIODIC COIN DISCOVERY: Refresh the coin pool if interval has passed
        if self.coin_discovery_refresh_interval > 0:  # 0 = disabled
            time_since_last_discovery = time.time() - self._last_coin_discovery
            if time_since_last_discovery >= self.coin_discovery_refresh_interval:
                self.logger().info("=" * 80)
                self.logger().info(f"🔄 PERIODIC COIN DISCOVERY: Refreshing pool after {time_since_last_discovery / 60:.0f} min")
                self.logger().info("=" * 80)
                try:
                    await self._refresh_coin_pool()
                    self._last_coin_discovery = time.time()
                    self.logger().info("✅ Coin pool refreshed successfully")
                except Exception as e:
                    self.logger().error(f"❌ Error refreshing coin pool: {e}")
                    import traceback
                    self.logger().error(traceback.format_exc())

        # Update trends for all monitored coins (respect configured refresh interval)
        min_update_interval = max(1.0, float(getattr(self.config, "price_update_interval", 30)))
        time_since_last_update = time.time() - getattr(self, "_last_trend_update", 0.0)

        if time_since_last_update < min_update_interval:
            self.logger().debug(
                f"⏳ Skipping trend update ({time_since_last_update:.1f}s since last fetch, "
                f"min interval {min_update_interval:.1f}s)"
            )
        else:
            self.logger().info(
                f"📊 Updating trends for {len(self.monitored_coins)} coins "
                f"(last refresh {time_since_last_update:.1f}s ago)"
            )
            try:
                # Build orderbook config for early filtering (if enabled)
                orderbook_config = self._build_orderbook_config()
                await self._update_grid_and_macro_trend_prices(
                    load_history=True,
                    orderbook_config=orderbook_config,
                )
                self._last_trend_update = time.time()

                # US-008: Update staleness timestamps for all coins that have fresh data
                if self.staleness_guard:
                    if self._bitget_live_depth() is True:
                        self._sync_bitget_freshness()
                    else:
                        for symbol in self.monitored_coins:
                            trend = self.trend_calculator.get_trend(symbol)
                            if trend and trend.current_price and trend.current_price > 0:
                                # Update price timestamp
                                self.staleness_guard.update_price(symbol, float(trend.current_price))
                            # Update orderbook timestamp if orderbook is available
                            if self.connector and hasattr(self.connector, 'get_order_book'):
                                try:
                                    ob = self.connector.get_order_book(trading_pair=symbol)
                                    if ob and hasattr(ob, 'snapshot') and ob.snapshot:
                                        bids, asks = ob.snapshot
                                        if bids is not None and asks is not None:
                                            # Check if orderbook has data
                                            has_bids = (hasattr(bids, '__len__') and len(bids) > 0) or (hasattr(bids, 'empty') and not bids.empty)
                                            has_asks = (hasattr(asks, '__len__') and len(asks) > 0) or (hasattr(asks, 'empty') and not asks.empty)
                                            if has_bids and has_asks:
                                                self.staleness_guard.update_orderbook(symbol)
                                except Exception as e:
                                    self.logger().debug(f"Staleness guard orderbook check failed for {symbol}: {e}")
            except Exception as e:
                self.logger().error(f"❌ Error updating trends: {e}")
                import traceback
                self.logger().error(traceback.format_exc())
                # Don't update _last_trend_update on error, so we retry sooner
                # This ensures we don't skip updates when API is having issues

        # 🔧 CRITICAL FIX: Auto-load historical data if candle count is insufficient
        # This runs AFTER the trend update and REGARDLESS of coin discovery state.
        # Fixes the bug where historical data was only loaded during discovery,
        # causing SmartEntry v2 to reject ALL trades with "Insufficient candle data".
        await self._ensure_historical_data_loaded()
        self._last_processed_data_timestamp = time.time()

    def _active_trading_state_reason(self) -> Optional[str]:
        """Return why full controller cadence must remain enabled."""
        if any(getattr(executor, "is_active", False) for executor in (self.executors_info or [])):
            return "active executor"

        if self.active_coin or self.active_coins or self.active_executor_id:
            return "tracked active executor"

        if any(
            Decimal(str(exposure or 0)) > 0
            for exposure in (getattr(self, "current_exposure_per_coin", {}) or {}).values()
        ) or Decimal(str(getattr(self, "total_exposure", 0) or 0)) > 0:
            return "open exposure"

        connector = self.connector or self.connectors.get(self.config.connector_name)
        if connector is not None:
            in_flight = getattr(connector, "in_flight_orders", None)
            if in_flight:
                return "pending order"
            private_in_flight = getattr(connector, "_in_flight_orders", None)
            if private_in_flight:
                return "pending order"

        return None

    def _reset_idle_mode(self) -> None:
        self._idle_mode_active = False
        self._no_edge_cycles = 0
        self._idle_mode_log_counter = 0

    def _should_skip_idle_cycle(self, current_time: float) -> bool:
        """Throttle idle scans only when the bot has no owned trading state."""
        idle_cfg = getattr(self.config, 'idle_mode', {}) or {}
        if not idle_cfg.get('enabled', True) or not self._idle_mode_active:
            return False

        active_reason = self._active_trading_state_reason()
        if active_reason:
            self.logger().info(
                f"🔔 IDLE MODE: Deactivated — {active_reason}; restoring normal controller cadence"
            )
            self._reset_idle_mode()
            return False

        idle_interval = idle_cfg.get('idle_scan_interval_seconds', 120)
        elapsed = current_time - self._last_idle_scan_time
        if elapsed < idle_interval:
            return True
        self._last_idle_scan_time = current_time
        return False

    def _update_idle_mode_after_no_edge(self) -> None:
        idle_cfg = getattr(self.config, 'idle_mode', {}) or {}
        if not idle_cfg.get('enabled', True):
            return

        active_reason = self._active_trading_state_reason()
        if active_reason:
            if self._idle_mode_active:
                self.logger().info(
                    f"🔔 IDLE MODE: Not applied — {active_reason}; normal controller cadence retained"
                )
            self._reset_idle_mode()
            return

        self._no_edge_cycles += 1
        cycles_to_idle = idle_cfg.get('no_edge_cycles_to_idle', 10)
        log_interval = idle_cfg.get('log_interval_cycles', 5)

        if self._no_edge_cycles >= cycles_to_idle and not self._idle_mode_active:
            self._idle_mode_active = True
            self.logger().info(
                f"💤 IDLE MODE: Activated after {self._no_edge_cycles} cycles "
                "with no edge — reducing scan frequency"
            )

        if self._idle_mode_active:
            self._idle_mode_log_counter += 1
            if self._idle_mode_log_counter % log_interval == 0:
                self.logger().info(
                    f"💤 IDLE MODE: {self._no_edge_cycles} cycles without edge "
                    f"(scanning every "
                    f"{idle_cfg.get('idle_scan_interval_seconds', 120)}s)"
                )

    async def _ensure_historical_data_loaded(self) -> None:
        """
        Ensure all monitored coins have sufficient historical candle data.

        This method runs every cycle and checks if any coin has fewer candles
        than required for SmartEntry v2 (minimum 14 candles). If so, it triggers
        a historical data load for coins that need it.

        This fixes the critical bug where bots that ran for extended periods
        without a full restart would never load historical data, causing
        SmartEntry v2 to reject ALL entries with "Insufficient candle data".
        """
        if not self.monitored_coins or not hasattr(self, 'trend_calculator'):
            return

        # Only check once per minute to avoid spamming the exchange API
        check_interval = 60.0  # seconds
        last_check = getattr(self, '_last_historical_check', 0.0)
        if time.time() - last_check < check_interval:
            return

        self._last_historical_check = time.time()

        # Check how many coins have insufficient candle data
        min_candles = 14  # SmartEntry v2 minimum requirement
        coins_needing_data = []

        for symbol in self.monitored_coins:
            trend = self.trend_calculator.get_trend(symbol)
            if not trend or not trend.candles or len(trend.candles) < min_candles:
                candle_count = len(trend.candles) if trend and trend.candles else 0
                coins_needing_data.append((symbol, candle_count))

        if not coins_needing_data:
            return  # All coins have sufficient data

        # Log the situation
        self.logger().warning(
            f"🔧 AUTO-FIX: {len(coins_needing_data)}/{len(self.monitored_coins)} coins have "
            f"insufficient candle data for SmartEntry v2 (< {min_candles} candles)"
        )
        for symbol, count in coins_needing_data[:5]:  # Log first 5
            self.logger().warning(f"   - {symbol}: only {count} candles")

        # Trigger historical data load
        try:
            self.logger().info("=" * 80)
            self.logger().info("📥 AUTO-LOADING HISTORICAL DATA (candle count fix)...")
            self.logger().info("=" * 80)

            await self.trend_calculator.load_historical_data(self.monitored_coins)

            # Verify the fix worked
            fixed_count = 0
            for symbol in self.monitored_coins:
                trend = self.trend_calculator.get_trend(symbol)
                if trend and trend.candles and len(trend.candles) >= min_candles:
                    fixed_count += 1

            self.logger().info("=" * 80)
            self.logger().info(
                f"✅ Historical data loaded: {fixed_count}/{len(self.monitored_coins)} coins "
                f"now have >= {min_candles} candles"
            )
            self.logger().info("=" * 80)

        except Exception as e:
            self.logger().error(f"❌ Failed to auto-load historical data: {e}")
            import traceback
            self.logger().error(traceback.format_exc())

    def _ticker_pair_metrics(self, trading_pair_map, ticker_data, quote_pairs):
        """Return validated quote volume and fractional spread under internal pair keys."""
        volumes, spreads = {}, {}
        is_bitget = 'bitget' in self.config.connector_name.lower()
        allowed_pairs = set(quote_pairs)
        for exchange_symbol, hb_symbol in trading_pair_map.items():
            if hb_symbol not in allowed_pairs:
                continue
            ticker_key = normalize_bitget_pair(hb_symbol) if is_bitget else exchange_symbol
            ticker = ticker_data.get(ticker_key)
            if not isinstance(ticker, dict):
                continue
            if not is_bitget:
                # Preserve the exchange-symbol lookup and existing Kraken/OKX semantics.
                try:
                    volume_24h = float(ticker['v'][1]) if ticker.get('v') else 0
                    last_price = float(ticker['c'][0]) if ticker.get('c') else 0
                    volume = volume_24h * last_price
                    volumes[hb_symbol] = volume
                    ask = float(ticker['a'][0])
                    bid = float(ticker['b'][0])
                    if bid > 0 and ask > 0:
                        spreads[hb_symbol] = (ask - bid) / ask
                except (KeyError, IndexError, TypeError, ValueError):
                    pass
                continue
            try:
                ask = float(ticker['a'][0])
                bid = float(ticker['b'][0])
                volume = float(ticker['quoteVolume'])
                if not all(math.isfinite(v) for v in (volume, ask, bid)) or not (
                    volume > 0 and bid > 0 and ask >= bid
                ):
                    continue
            except (KeyError, IndexError, TypeError, ValueError):
                continue
            volumes[hb_symbol] = volume
            spreads[hb_symbol] = (ask - bid) / ask
        return volumes, spreads

    async def _refresh_coin_pool(self):
        """
        Refresh the coin pool by rescanning ALL available pairs from the exchange.
        This updates self.all_available_pairs, self.pair_volumes, and self.pair_spreads.
        Called periodically based on coin_discovery_refresh_interval_seconds.
        """
        try:
            # Phase 1.3: Use error handling wrapper
            trading_pair_map = await self._api_call_with_error_handling(
                self.connector.trading_pair_symbol_map
            )
            if trading_pair_map is None:
                self.logger().error("❌ Failed to get trading pair map during refresh")
                return

            # Filter for quote pairs
            quote = self.config.quote_asset
            quote_pairs = [hb_pair for kraken_pair, hb_pair in trading_pair_map.items()
                           if hb_pair.endswith(f"-{quote}")]

            old_pool_size = len(self.all_available_pairs)
            self.all_available_pairs = quote_pairs

            # Fetch fresh ticker data
            ticker_data = await self._get_ticker_data_safe()

            pair_volumes, pair_spreads = self._ticker_pair_metrics(trading_pair_map, ticker_data, quote_pairs)

            # Update stored data
            self.pair_volumes = pair_volumes
            self.pair_spreads = pair_spreads

            # Log changes
            new_pairs = set(quote_pairs) - set([p for p in self.all_available_pairs if p in quote_pairs[:old_pool_size]])
            if new_pairs:
                self.logger().info(f"🆕 Found {len(new_pairs)} NEW pairs since last scan: {sorted(new_pairs)[:10]}...")

            self.logger().info(
                f"✅ Pool refreshed: {len(self.all_available_pairs)} total pairs, "
                f"{len(pair_volumes)} with volume data"
            )

            # === NEW: Update monitored_coins based on fresh volume/spread data ===
            await self._update_monitored_coins_from_pool(pair_volumes, pair_spreads)
            self._log_monitoring_selection(
                method="refresh",
                available=len(quote_pairs),
                threshold_qualified=sum(
                    volume >= float(self._minimum_quote_volume())
                    and pair_spreads.get(pair, 1.0) <= 0.005
                    for pair, volume in pair_volumes.items()
                ),
                blacklist_excluded=len(set(quote_pairs) & set(self._monitoring_blacklist())),
                candidates=getattr(self, "_monitoring_candidates", []),
            )

        except Exception as e:
            self.logger().error(f"❌ Error refreshing coin pool: {e}")
            import traceback
            self.logger().error(traceback.format_exc())

    def _monitoring_market_supported(self, pair: str) -> bool:
        """Connector-specific hook: False keeps an unprotected pair out of the monitoring pool."""
        return True

    def _monitoring_route_rejected(self, pair: str) -> bool:
        """Connector-specific hook: True only when the pair's market route is proven unsupported."""
        return False

    def _monitoring_blacklist(self) -> set:
        """Effective (global + connector) blacklist, as applied by the initial discovery."""
        config = self.config
        if hasattr(config, 'get_effective_blacklist'):
            return set(config.get_effective_blacklist(config.connector_name) or [])
        return set(getattr(config, 'blacklist', None) or [])

    def _optional_monitoring_pair_allowed(self, pair: str, blacklist: set) -> bool:
        return pair not in blacklist and self._monitoring_market_supported(pair)

    async def _prepare_monitoring_candidates(self, candidates: List[str]) -> None:
        """Connector-specific hook: classify candidates before the pool is bounded."""
        return None

    async def _resync_monitoring_pool(self) -> None:
        """Replace unsupported, unprotected monitored pairs with the next ranked supported candidates."""
        current = list(self.monitored_coins)
        blacklist = self._monitoring_blacklist()
        if all(self._optional_monitoring_pair_allowed(pair, blacklist) for pair in current):
            return
        pool_candidates = current + list(getattr(self, '_monitoring_candidates', []))
        await self._prepare_monitoring_candidates(pool_candidates)
        new_monitored = self._bounded_monitored_coins(pool_candidates)
        if not self._monitored_pool_unchanged(current):
            return  # another pool update ran while candidates were classified
        removed = [pair for pair in current if pair not in new_monitored]
        added = [pair for pair in new_monitored if pair not in current]
        if not removed:
            return
        self.monitored_coins = new_monitored
        join_times = getattr(self, '_pool_join_time', None)
        now = self.market_data_provider.time()
        for pair in removed:
            if join_times is not None:
                join_times.pop(pair, None)
            self._unsubscribe_from_orderbook(pair)
        for pair in added:
            if join_times is not None:
                join_times[pair] = now
            self._subscribe_to_orderbook(pair)
        self.logger().warning(
            "[MONITORING] replaced %s unsupported pairs %s with %s",
            len(removed), removed[:5], added[:5],
        )

    @staticmethod
    def _pool_membership_snapshot(pairs) -> tuple:
        return tuple(pairs)

    def _monitored_pool_unchanged(self, snapshot) -> bool:
        return tuple(self.monitored_coins) == self._pool_membership_snapshot(snapshot)

    def _apply_monitored_pool(
        self,
        expected,
        desired,
        now: float,
    ) -> bool:
        """Atomically apply a pool result if no concurrent update superseded it."""
        if not self._monitored_pool_unchanged(expected):
            self.logger().debug(
                "[MONITORING] stale pool result discarded expected=%s actual=%s",
                list(expected),
                self.monitored_coins,
            )
            return False

        old = list(self.monitored_coins)
        new = list(desired)
        removed = [pair for pair in old if pair not in new]
        added = [pair for pair in new if pair not in old]
        self.monitored_coins = new
        join_times = getattr(self, "_pool_join_time", None)
        performance = getattr(self, "coin_performance", None)
        for pair in removed:
            if performance is not None:
                performance.pop(pair, None)
            if join_times is not None:
                join_times.pop(pair, None)
            self._unsubscribe_from_orderbook(pair)
        for pair in added:
            if performance is not None:
                performance[pair] = 0
            if join_times is not None:
                join_times[pair] = now
            self._subscribe_to_orderbook(pair)
        return True

    def _monitoring_route_counts(self, candidates) -> Dict[str, int]:
        source = self._live_bitget_order_book_source() if hasattr(self, "_live_bitget_order_book_source") else None
        counts = {"v2": 0, "v3": 0, "unknown": 0}
        for pair in dict.fromkeys(candidates):
            if source is not None:
                route = source.order_book_route(pair)
            elif self.config.connector_name.removesuffix("_paper_trade") == "bitget":
                route = None
            else:
                route = "v2" if self._monitoring_market_supported(pair) else "v3"
            route = route if route in ("v2", "v3") else "unknown"
            counts[route] += 1
        return counts

    def _log_monitoring_selection(
        self,
        method: str,
        available: int,
        threshold_qualified: int,
        blacklist_excluded: int,
        candidates,
        reason: Optional[str] = None,
    ) -> None:
        routes = self._monitoring_route_counts(candidates)
        protected = len(set(self._bounded_monitored_coins([])))
        max_size = int(getattr(self.config, "max_coins_to_monitor", 0))
        final_count = len(self.monitored_coins)
        if reason is None:
            reason = "filled" if final_count >= max_size else "insufficient_proven_v2_candidates"
        self.logger().info(
            "[MONITORING_SELECTION] method=%s available=%s threshold_qualified=%s "
            "blacklist_excluded=%s v2=%s v3=%s unknown=%s protected=%s final=%s/%s "
            "reason=%s symbols=%s",
            method,
            available,
            threshold_qualified,
            blacklist_excluded,
            routes["v2"],
            routes["v3"],
            routes["unknown"],
            protected,
            final_count,
            max_size,
            reason,
            self.monitored_coins,
        )

    def _bounded_monitored_coins(self, candidates: List[str]) -> List[str]:
        protected = set(self.active_coins)
        protected.update(
            pair for pair, exposure in getattr(self, 'current_exposure_per_coin', {}).items()
            if exposure > 0
        )
        for executor in getattr(self, 'executors_info', []):
            if getattr(executor, 'is_done', False):
                continue
            pair = getattr(executor, 'trading_pair', None)
            if not pair:
                pair = getattr(getattr(executor, 'config', None), 'trading_pair', None)
            if pair:
                protected.add(pair)
        result = sorted(protected)
        limit = max(self.config.max_coins_to_monitor, len(result))
        blacklist = self._monitoring_blacklist()
        for pair in candidates:
            if (pair not in result and len(result) < limit
                    and self._optional_monitoring_pair_allowed(pair, blacklist)):
                result.append(pair)
        if len(protected) > self.config.max_coins_to_monitor:
            self.logger().warning(
                "[MONITORING] %s protected pairs exceed monitoring limit %s; no optional pairs added",
                len(protected), self.config.max_coins_to_monitor,
            )
        return result

    async def _update_monitored_coins_from_pool(self, pair_volumes: dict, pair_spreads: dict):
        """
        Update monitored_coins list based on fresh volume/spread data.
        Preserves coins that currently have active positions (grids).
        Respects pool_membership_cooldown_seconds to prevent rapid churn.
        Called during periodic coin pool refresh.

        NOTE: If no volume data available (e.g., Bitget), keeps existing monitored_coins.
        """
        try:
            # If no volume data, skip update (keep existing coins)
            if not pair_volumes:
                self.logger().info("📊 No volume data available - keeping existing monitored coins")
                return

            import time as _time
            now = _time.time()

            max_coins = self.config.max_coins_to_monitor
            min_volume = float(self._minimum_quote_volume())
            spread_limit = 0.005  # 0.5%
            blacklist = self.config.get_effective_blacklist(self.config.connector_name)
            cooldown = getattr(self.config, 'pool_membership_cooldown_seconds', 0)

            # Get coins with active positions (must keep these!)
            active_coins = set(self._bounded_monitored_coins([]))

            # Build list of candidate coins sorted by volume
            candidates = []
            for pair, volume in pair_volumes.items():
                if pair in blacklist:
                    continue
                if pair in getattr(self, 'auto_blacklisted_coins', set()):
                    continue
                if volume < min_volume:
                    continue
                spread = pair_spreads.get(pair, 1.0)
                if spread > spread_limit:
                    continue
                candidates.append((pair, volume, spread))

            # Sort by volume (highest first)
            candidates.sort(key=lambda x: x[1], reverse=True)

            # Top-N candidate set
            top_n_pairs = {pair for pair, _, _ in candidates[:max_coins]}

            # Seed join times for existing monitored coins that don't have one yet
            if not hasattr(self, '_pool_join_time'):
                self._pool_join_time = {}
            for coin in self.monitored_coins:
                if coin not in self._pool_join_time:
                    self._pool_join_time[coin] = now

            expected_monitored = list(self.monitored_coins)

            # Determine which current coins should be kept (cooldown / active protection)
            kept_coins = []
            for coin in self.monitored_coins:
                if coin in active_coins:
                    kept_coins.append(coin)
                    continue
                if coin in top_n_pairs:
                    kept_coins.append(coin)
                    continue
                # Coin fell out of top-N: check cooldown
                join_time = self._pool_join_time.get(coin, 0)
                if cooldown > 0 and (now - join_time) < cooldown:
                    kept_coins.append(coin)  # Cooldown protects
                    continue
                # Coin can be removed

            # Build new monitored list: kept coins first, then fill from candidates
            self._monitoring_candidates = [pair for pair, _, _ in candidates]
            await self._prepare_monitoring_candidates(kept_coins + self._monitoring_candidates)
            new_monitored = self._bounded_monitored_coins(
                kept_coins + self._monitoring_candidates
            )

            # Check if list changed
            if not self._apply_monitored_pool(expected_monitored, new_monitored, now):
                return
            old_set = set(expected_monitored)
            new_set = set(new_monitored)

            added = new_set - old_set
            removed = old_set - new_set

            if added or removed:
                self.logger().info("=" * 80)
                self.logger().info("🔄 MONITORED COINS LIST UPDATED")
                self.logger().info("=" * 80)
                if removed:
                    self.logger().info(f"➖ Removed: {sorted(removed)}")
                if added:
                    self.logger().info(f"➕ Added: {sorted(added)}")

                # Log new list with volumes
                self.logger().info(f"📊 NEW MONITORED COINS ({len(new_monitored)}):")
                for i, pair in enumerate(new_monitored[:12], 1):
                    vol = pair_volumes.get(pair, 0)
                    spread = pair_spreads.get(pair, 0)
                    active = "🔒" if pair in active_coins else "  "
                    self.logger().info(
                        f"  {active} {i:2}. {pair:15} | Vol: €{vol:>12,.0f} | Spread: {spread * 100:.3f}%"
                    )
                self.logger().info("=" * 80)

                # Load historical data for newly added coins
                if added and hasattr(self, 'trend_calculator'):
                    self.logger().info(f"📥 Loading historical data for {len(added)} new coins...")
                    await self.trend_calculator.load_historical_data(list(added))
                    self.logger().info("✅ Historical data loaded for new coins")
            else:
                self.logger().info("📊 Monitored coins unchanged (same top coins by volume)")

        except Exception as e:
            self.logger().error(f"❌ Error updating monitored coins: {e}")
            import traceback
            self.logger().error(traceback.format_exc())

    async def _rotate_underperforming_coins(self):
        """
        Replace coins that haven't had trades in X updates with new coins from the pool.
        Uses volume-based selection and respects blacklist + pool membership cooldown.
        """
        import time as _time
        now = _time.time()

        # Track updates for each coin (increment counter)
        for coin in self.monitored_coins:
            if coin not in self.coin_performance:
                self.coin_performance[coin] = 0
            self.coin_performance[coin] += 1

        # Ensure _pool_join_time exists
        if not hasattr(self, '_pool_join_time'):
            self._pool_join_time = {}

        cooldown = getattr(self.config, 'pool_membership_cooldown_seconds', 0)

        # Get coins with active executors (NEVER rotate these out)
        protected_coins = set(self._bounded_monitored_coins([]))

        # Find coins to replace (no trades for rotation_threshold updates)
        # Respect cooldown: skip coins that joined recently
        coins_to_replace = []
        for coin in self.monitored_coins:
            if coin in protected_coins:
                continue  # Never rotate out a coin with an active grid
            if self.coin_performance.get(coin, 0) < self.rotation_threshold:
                continue
            # Check cooldown
            join_time = self._pool_join_time.get(coin, 0)
            if cooldown > 0 and (now - join_time) < cooldown:
                continue  # Cooldown protects this coin
            coins_to_replace.append(coin)

        if not coins_to_replace:
            return

        # Get blacklist and use the same route admission gate as discovery/refresh.
        blacklist = self.config.get_effective_blacklist(self.config.connector_name)
        min_volume = float(self._minimum_quote_volume())
        spread_limit = 0.005  # 0.5%

        # Find new coins not yet monitored, sorted by volume (highest first)
        candidate_pairs = []
        for pair in self.all_available_pairs:
            if pair in self.monitored_coins:
                continue
            if pair in blacklist:
                continue
            if pair in self.auto_blacklisted_coins:
                continue
            if pair not in self.pair_volumes:
                continue
            if self.pair_volumes[pair] < min_volume:
                continue
            if pair in self.pair_spreads and self.pair_spreads[pair] > spread_limit:
                continue

            candidate_pairs.append((pair, self.pair_volumes[pair]))

        # Sort by volume (descending) - highest volume first
        candidate_pairs.sort(key=lambda x: x[1], reverse=True)

        if not candidate_pairs:
            self.logger().info("💡 No suitable replacement coins found (all blacklisted or below volume threshold)")
            for coin in coins_to_replace:
                self.coin_performance[coin] = 0
            invalid_current = [
                pair for pair in self.monitored_coins
                if not self._optional_monitoring_pair_allowed(pair, set(blacklist))
            ]
            valid_current = [
                pair for pair in self.monitored_coins
                if pair not in invalid_current
            ]
            if invalid_current:
                old_set = set(self.monitored_coins)
                self.monitored_coins = self._bounded_monitored_coins(valid_current)
                for pair in old_set - set(self.monitored_coins):
                    self.coin_performance.pop(pair, None)
                    self._pool_join_time.pop(pair, None)
                    self._unsubscribe_from_orderbook(pair)
            self._log_monitoring_selection(
                method="rotation",
                available=len(self.all_available_pairs),
                threshold_qualified=0,
                blacklist_excluded=len(set(self.all_available_pairs) & set(blacklist)),
                candidates=[],
                reason="no_supported_replacements",
            )
            return

        current = list(self.monitored_coins)
        ranked = [pair for pair, _volume in candidate_pairs]
        await self._prepare_monitoring_candidates(ranked)
        replacement_pairs_ranked = [
            pair for pair in ranked
            if self._optional_monitoring_pair_allowed(pair, set(blacklist))
            and pair not in set(current)
        ]

        protected = set(self._bounded_monitored_coins([]))
        invalid_current = [
            pair for pair in current
            if pair not in protected
            and not self._optional_monitoring_pair_allowed(pair, set(blacklist))
        ]
        eligible_current = [
            pair for pair in current
            if pair in set(coins_to_replace)
            and pair not in protected
            and pair not in invalid_current
        ]
        replacement_plan = {}
        for pair in invalid_current + eligible_current:
            if not replacement_pairs_ranked:
                break
            replacement_plan[pair] = replacement_pairs_ranked.pop(0)

        retained = []
        for pair in current:
            if pair in replacement_plan:
                retained.append(replacement_plan[pair])
            elif pair in invalid_current:
                continue
            else:
                retained.append(pair)
        new_monitored = self._bounded_monitored_coins(retained)
        if not self._apply_monitored_pool(current, new_monitored, now):
            return
        replacement_pairs = [
            (old, new, self.pair_volumes.get(new, 0))
            for old, new in replacement_plan.items()
            if old in current and new in new_monitored
        ]

        if replacement_pairs:
            self.logger().info(f"🔄 Rotated {len(replacement_pairs)} underperforming coins (volume-based selection):")
            for old, new, vol in replacement_pairs:
                self.logger().info(f"   {old} → {new} (€{vol:,.0f} volume)")
        self._log_monitoring_selection(
            method="rotation",
            available=len(self.all_available_pairs),
            threshold_qualified=len(candidate_pairs),
            blacklist_excluded=len(
                set(self.all_available_pairs) & set(blacklist)
            ),
            candidates=[pair for pair, _volume in candidate_pairs],
            reason=(
                "no_replacement_needed"
                if not coins_to_replace
                else "filled" if len(self.monitored_coins) >= self.config.max_coins_to_monitor
                else "insufficient_proven_v2_replacements"
            ),
        )

    def determine_executor_actions(self) -> List[ExecutorAction]:
        """
        Main decision logic

        Determines whether to:
        - Create a new grid on the best coin
        - Switch to a different coin
        - Stop trading (no coin meets criteria)

        Returns:
            List of executor actions (create/stop)
        """
        actions = CoalescedExecutorActions(finalizer=self._finalize_stop_action_events)
        self._entry_gate_tick = getattr(self, "_entry_gate_tick", 0) + 1
        self._sync_risk_state()
        self._reconcile_stale_exposure()
        try:
            self._run_adaptive_buy_shadow()
        except Exception as exc:
            self.logger().error("Adaptive BUY shadow evaluation failed (non-trading): %s", exc)

        # US-005: Check professional exit signals (ATR-based stops, time stops, profit locks)
        exit_actions = self._check_professional_exit_signals()
        if exit_actions:
            actions.extend(exit_actions)

        if self._pair_exit_pending():
            self._request_breaker_exit(actions)
            return actions

        # ===== GRACEFUL STOP: block new entries, stop when all executors finish =====
        if self._graceful_stop_requested:
            active_count = len([e for e in self.executors_info if e.is_active])
            if active_count == 0:
                if not getattr(self, '_graceful_stop_complete', False):
                    self.logger().info(
                        "🛑 GRACEFUL STOP: All executors finished — "
                        "run 'stop' to shut down."
                    )
                    self._graceful_stop_complete = True
            else:
                self._graceful_stop_complete = False
                self.logger().info(
                    f"⏳ GRACEFUL STOP: Waiting for {active_count} active executor(s) to finish..."
                )
            return actions  # No new entries — flag stays True until manual 'stop'

        # Fail-closed: no new entries while untracked exchange exposure exists (restart safety)
        if not self._startup_exposure_gate():
            return actions

        # Fail-closed: no new entries until the live risk reference is known (opt-in)
        if not self._ensure_risk_reference():
            return actions

        # ===== FEATURE 1.2: TIME-BASED FILTER CHECK =====
        if self.time_based_filter:
            time_decision = self.time_based_filter.check_trading_permission()
            if not time_decision.can_enter_trades():
                self.logger().info(f"⏸️  Feature 1.2: {time_decision.reason}")
                self._note_schedule_pause(time_decision.reason)
                # Allow exits but block new entries
                if not (self.active_coin and self.active_executor_id):
                    return actions
                # Continue to allow monitoring of active positions
            else:
                self._note_schedule_pause(None)

        now_ts = self.market_data_provider.time()
        risk_block_new_entries = False
        daily_loss_pct = self.risk_manager.daily_loss_pct
        if daily_loss_pct >= self.config.risk_limits.max_daily_loss_pct:
            risk_block_new_entries = True
            self.logger().critical(
                f"🛑 Daily loss limit reached ({daily_loss_pct:.2f}% ≥ "
                f"{self.config.risk_limits.max_daily_loss_pct}%) - blocking new entries"
            )
        switch_remaining = self.risk_manager.switch_cooldown_remaining(now_ts)
        if switch_remaining > 0 and not self.active_coin:
            risk_block_new_entries = True
            self.logger().info(
                f"⏳ Global switch cooldown active - {switch_remaining / 60:.1f} min remaining"
            )
        self._risk_block_new_entries = risk_block_new_entries

        # Preserve the original fail-closed empty-pool behavior for every connector.
        # Bitget Spot alone defers this entry-only return until active-position exits
        # and blacklist emergency checks have completed.
        if (
            not self.trend_calculator
            or (
                not self.monitored_coins
                and not self._bitget_spot_entry_pool_guard_enabled()
            )
        ):
            self.logger().debug("⚠️  No trend data available yet")
            return actions

        # Phase 1.2: Check circuit breaker - if active, pause trading
        if self.circuit_breaker_active:
            if self.active_coin and self.active_executor_id:
                # Cancel all orders and stop executor
                if self._is_executor_actually_active():
                    self.logger().critical(
                        f"🛑 CIRCUIT BREAKER ACTIVE - Stopping executor for {self.active_coin}"
                    )
                    stop_action = self._create_stop_action(
                        emergency=True,
                        stop_reason="circuit_breaker",
                    )
                    if stop_action:
                        actions.append(stop_action)
            # Don't create new executors while circuit breaker is active
            self.logger().warning("🛑 Circuit breaker active - trading paused")
            return actions

        # Phase 1.3: Check API error pause - if active, pause trading
        if self.api_error_paused:
            if self.active_coin and self.active_executor_id:
                # Stop executor if exists
                if self._is_executor_actually_active():
                    self.logger().critical(
                        f"🛑 API ERROR PAUSE ACTIVE - Stopping executor for {self.active_coin}"
                    )
                    stop_action = self._create_stop_action(
                        emergency=True,
                        stop_reason="api_error_pause",
                    )
                    if stop_action:
                        actions.append(stop_action)
            # Don't create new executors while API errors are paused
            time_since_pause = self.market_data_provider.time() - (self.api_error_paused_at or 0)
            self.logger().warning(
                f"🛑 API errors paused - trading paused "
                f"({time_since_pause / 60:.1f} min since pause, "
                f"{self.consecutive_api_errors} consecutive errors)"
            )
            return actions

        # Phase 1.1 & 1.2: Monitor stop-loss and volatility for active executor
        if self.active_coin and self.active_executor_id and self._is_executor_actually_active():
            self._monitor_stop_loss_and_volatility()
            if self._pair_exit_pending() or (self.circuit_breaker_active and self._pair_breaker_enabled()):
                # Do not fall through to rotation or create a new executor on the trigger tick.
                self._request_breaker_exit(actions)
                return actions

        if self._bitget_spot_entry_pool_guard_enabled() and not self.monitored_coins:
            config_blacklist = self.config.get_effective_blacklist(self.config.connector_name)
            if self.active_coin and self.active_coin in config_blacklist:
                if self.active_executor_id and self._is_executor_actually_active():
                    try:
                        stop_action = self._create_stop_action(
                            emergency=True,
                            stop_reason="blacklist_violation",
                        )
                        if stop_action:
                            actions.append(stop_action)
                    except Exception as e:
                        self.logger().error(
                            f"❌ Error creating stop action for blacklisted coin: {e}"
                        )

            use_multi_timeframe = getattr(self.config, 'use_multi_timeframe', True)
            if self.active_coin and self.active_executor_id and use_multi_timeframe:
                exit_reason = self.should_exit_position(self.active_coin)
                emergency_reasons = {"emergency_exit", "hard_stop_exit", "stop_loss"}
                reason = self._early_stop_reason_from_stop_reason(
                    exit_reason, emergency=exit_reason in emergency_reasons
                )
                if (
                    exit_reason
                    and self._is_executor_actually_active()
                    and not actions.has_at_least_priority(
                        getattr(self.config, "id", None)
                        or getattr(self.config, "controller_name", "multi_coin_grid"),
                        self.active_executor_id,
                        reason,
                    )
                ):
                    self.logger().critical(
                        f"🚨 PRO EXIT SYSTEM: {self.active_coin} exit triggered - reason: {exit_reason}"
                    )
                    try:
                        stop_action = self._create_stop_action(
                            emergency=exit_reason in emergency_reasons,
                            stop_reason=exit_reason,
                        )
                        if stop_action:
                            actions.append(stop_action)
                            from multi_coin_grid_pro.core.exit_types import ExitType
                            self.risk_manager.note_exit(
                                self.active_coin, now_ts,
                                exit_type=ExitType.STOP_LOSS,
                            )
                            if exit_reason in emergency_reasons:
                                cooldown_sec = getattr(
                                    self.config, 'emergency_exit_cooldown_sec', 1800
                                )
                                self._add_to_blacklist(
                                    self.active_coin,
                                    f"T1-K3:{exit_reason}",
                                    now_ts,
                                )
                                self.logger().critical(
                                    f"🚫 T1-K3: {self.active_coin} blacklisted "
                                    f"for {cooldown_sec // 60}m after {exit_reason}"
                                )
                    except Exception as e:
                        self.logger().error(f"❌ Error creating stop action for exit: {e}")

            self._new_entry_pool_available()
            return actions

        # Find best coin
        self.logger().info("🔎 Analyzing coins for best trading opportunity...")
        self.logger().info(f"🎯 Looking for trend >= {self.config.trend_min_change_pct}%")
        self.logger().info(f"🔧 DEBUG: trend_calculator exists = {self.trend_calculator is not None}")
        self.logger().info(
            f"🔧 DEBUG: trend_calculator.trends has {len(self.trend_calculator.trends) if self.trend_calculator else 0} coins")  # noqa: E501

        # ===== FEATURE 1.1: MARKET REGIME FILTER CHECK =====
        if self.market_regime_filter and self.market_regime_filter.enabled:
            regime_state = self.market_regime_filter.get_market_regime_state()
            if regime_state and not regime_state.is_favorable:
                self.logger().info(f"🌍 Feature 1.1: {regime_state.reason}")
                # Block new entries but allow exits
                if not (self.active_coin and self.active_executor_id):
                    return actions
                # Continue to monitor active positions but don't create new ones

        # ===== TIER 2: BEAR REGIME KILL SWITCH (with V2-06 auto BEAR-light) =====
        # Default: block all new entries in BEAR. Exception: auto BEAR-light when score
        # is above `bear_auto_light_threshold` (shallow BEAR) — allows 1 grid with smaller size.
        if self._last_detected_regime == "BEAR" and not (self.active_coin and self.active_executor_id):
            adaptive_filters_cfg = getattr(self.config, 'adaptive_filters', None) or {}
            bear_cfg = adaptive_filters_cfg.get('BEAR', {})
            bear_allow_meanrev = bear_cfg.get('bear_allow_meanrev', False)

            # V2-06: Check auto BEAR-light threshold
            regime_detection_cfg = getattr(self.config, 'adaptive_regime_detection', {}) or {}
            bear_auto_light_enabled = regime_detection_cfg.get('bear_auto_light_enabled', False)
            bear_auto_light_threshold = float(regime_detection_cfg.get('bear_auto_light_threshold', -5.0))
            current_score = self._last_regime_score

            in_bear_light = (
                bear_auto_light_enabled
                and current_score is not None
                and current_score > bear_auto_light_threshold
            )

            if not bear_allow_meanrev and not in_bear_light:
                score_str = f"{current_score:.1f}" if current_score is not None else "?"
                self.logger().info(
                    f"🐻 REGIME KILL: BEAR regime (score={score_str}, "
                    f"threshold={bear_auto_light_threshold}), "
                    "bear_allow_meanrev=false, bear_auto_light off → blocking new entries"
                )
                return actions

            if in_bear_light:
                self.logger().info(
                    f"🐻✨ BEAR-LIGHT: shallow BEAR score={current_score:.1f} > "
                    f"threshold={bear_auto_light_threshold} → allowing 1 grid with reduced size"
                )

        # Filter out coins that are in cooldown due to insufficient balance
        coins_in_cooldown = []
        current_time = self.market_data_provider.time()
        for coin, failure_time in list(self.last_insufficient_balance_time.items()):
            time_since_failure = current_time - failure_time
            if time_since_failure < self.insufficient_balance_cooldown_seconds:
                coins_in_cooldown.append(coin)
                remaining_cooldown = self.insufficient_balance_cooldown_seconds - time_since_failure
                self.logger().debug(
                    f"⏳ {coin} in cooldown: {remaining_cooldown / 60:.1f} min remaining"
                )
            else:
                # Cooldown expired - remove from tracking
                del self.last_insufficient_balance_time[coin]
                self.logger().info(f"✅ Cooldown expired for {coin} - can retry")

        # CRITICAL: Check if active coin is in blacklist - force stop if so
        config_blacklist = self.config.get_effective_blacklist(self.config.connector_name)
        if self.active_coin and self.active_coin in config_blacklist:
            self.logger().critical(
                f"🚨 BLACKLIST VIOLATION: Active coin {self.active_coin} is in blacklist! "
                f"Force stopping executor immediately."
            )
            if self.active_executor_id and self._is_executor_actually_active():
                try:
                    stop_action = self._create_stop_action(
                        emergency=True,
                        stop_reason="blacklist_violation",
                    )
                    if stop_action:
                        actions.append(stop_action)
                        return actions
                except Exception as e:
                    self.logger().error(f"❌ Error creating stop action for blacklisted coin: {e}")

        try:
            # Phase 2.5: Check if multi-timeframe is enabled
            use_multi_timeframe = getattr(self.config, 'use_multi_timeframe', True)

            # Get config blacklist
            config_blacklist = self.config.get_effective_blacklist(self.config.connector_name)

            # ==============================================================================
            # STORY A2: PURGE EXPIRED BLACKLIST & ADD TO EXCLUSIONS
            # ==============================================================================
            # First, purge any expired blacklist entries
            self._purge_expired_blacklist(current_time)

            # Add currently blacklisted coins to exclusions
            blacklisted_coins = set(self.session_blacklist.keys())

            # Log blacklisted coins if any (max once per coin per cycle)
            if blacklisted_coins:
                for coin in blacklisted_coins:
                    blacklist_info = self._get_blacklist_info(coin, current_time)
                    if blacklist_info:
                        self.logger().debug(f"🚫 BLACKLIST_SKIP | Story A2: {coin} ({blacklist_info})")

            # Exit cooldown enforced by risk manager
            exit_cooldown_map = self.risk_manager.coins_in_exit_cooldown(current_time)
            if exit_cooldown_map:
                for coin, remaining_seconds in exit_cooldown_map.items():
                    self.logger().debug(
                        f"⏳ {coin} exit cooldown: {remaining_seconds / 60:.1f} min remaining"
                    )

            # Combine cooldown coins, auto-blacklisted coins, config blacklist, and Story A2 blacklist
            excluded_coins = (
                set(coins_in_cooldown)
                | self.auto_blacklisted_coins
                | config_blacklist
                | set(exit_cooldown_map.keys())
                | self._blocked_pairs()
                | blacklisted_coins  # Story A2: Add session blacklist
                | self._entry_pool_exclusions()
            )
            if excluded_coins:
                self.logger().debug(f"🚫 Excluding coins: {excluded_coins}")
                if config_blacklist:
                    self.logger().debug(f"   Config blacklist: {config_blacklist}")
                if self.auto_blacklisted_coins:
                    self.logger().debug(f"   Auto-blacklisted: {self.auto_blacklisted_coins}")
                if coins_in_cooldown:
                    self.logger().debug(f"   In cooldown: {coins_in_cooldown}")
                if blacklisted_coins:
                    self.logger().debug(f"   Story A2 session blacklist: {blacklisted_coins}")

            # MULTI-COIN: Get top N coins (where N = available slots)
            # Task 3.1: Calculate dynamic slots if enabled
            max_slots = self._get_current_max_slots()

            # Calculate how many slots are available
            available_slots = max_slots - len(self.active_coins)

            # Add currently active coins to exclusion list (avoid selecting coins we're already trading)
            excluded_coins_with_active = excluded_coins | set(self.active_coins.keys())

            if available_slots <= 0:
                # ENHANCED: Get top candidate BEFORE rejecting, so we can see what we missed
                orderbook_config = self._build_orderbook_config()
                atr_selection_config = self._build_atr_selection_config()

                # Get top 3 candidates even though we have no slots (for observability)
                missed_candidates = self.trend_calculator.get_top_n_coins(
                    n=3,
                    min_trend_pct=float(self.config.trend_min_change_pct),
                    exclude_coins=list(excluded_coins_with_active) if excluded_coins_with_active else None,
                    orderbook_config=orderbook_config,
                    trade_direction=self._get_trade_direction_for_discovery(),
                    atr_selection_config=atr_selection_config,
                )

                self.logger().info(
                    f"📊 Multi-coin mode: All {max_slots} slots filled "
                    f"({list(self.active_coins.keys())}) - no room for new coins"
                )

                if missed_candidates:
                    self.logger().info(f"   📉 Missed opportunities: {missed_candidates}")

                # Phase 3: Emit SLOT_FULL event for observability
                # This helps identify capacity constraints in production
                correlation_id = str(uuid.uuid4())

                # Use first missed candidate as symbol (if any), otherwise N/A
                missed_symbol = missed_candidates[0] if missed_candidates else "N/A"

                self._emit_execution_denial(
                    symbol=missed_symbol,
                    reason_code=ReasonCode.SLOT_FULL,
                    reason_msg=f"All {max_slots} slots filled",
                    correlation_id=correlation_id,
                    metadata={
                        "max_slots": max_slots,
                        "active_coins": list(self.active_coins.keys()),
                        "missed_candidates": missed_candidates[:3],  # Top 3 missed opportunities
                        "timestamp": self.market_data_provider.time()
                    }
                )

                top_coins = []  # No slots available
            else:

                # Clean up expired session blacklist entries and add to exclusion.
                # session_blacklist stores expiry_time (set by _add_to_blacklist),
                # so compare directly against current_time — do NOT treat it as
                # a start timestamp.
                current_time = self.market_data_provider.time()
                expired_coins = []

                for coin, expiry_time in list(self.session_blacklist.items()):
                    if current_time >= expiry_time:
                        expired_coins.append(coin)

                # Remove expired entries
                for coin in expired_coins:
                    del self.session_blacklist[coin]
                    self.logger().info(
                        f"✅ {coin} verwijderd uit session blacklist (expired) "
                        f"- mag weer geprobeerd worden"
                    )

                # Add remaining blacklisted coins to exclusion
                if self.session_blacklist:
                    excluded_coins_with_active = excluded_coins_with_active | set(self.session_blacklist.keys())
                    remaining_times = []
                    for coin, expiry_time in self.session_blacklist.items():
                        time_remaining = expiry_time - current_time
                        remaining_times.append(f"{coin}({time_remaining / 60:.0f}m)")
                    self.logger().debug(f"🚫 Session blacklist (tijdelijk): {', '.join(remaining_times)}")

                # Request TOP N coins where N = available slots
                # With depth filtering enabled from orderbook_liquidity config
                orderbook_config = self._build_orderbook_config()
                atr_selection_config = self._build_atr_selection_config()
                # When grid suitability scoring is active, request a wider candidate
                # pool so the scorer can rank over more options before trimming to
                # available_slots.  logging_only=True means the scorer is observing
                # only — treat it the same as inactive for pool expansion.
                _grid_scorer_live = (
                    self.grid_suitability_scorer is not None
                    and not getattr(self.grid_suitability_scorer, 'logging_only', True)
                )
                candidate_multiplier = getattr(
                    self.config, 'grid_suitability_candidate_multiplier', 3
                )
                candidate_n = (
                    available_slots * candidate_multiplier
                    if _grid_scorer_live
                    else available_slots
                )
                top_coins = self.trend_calculator.get_top_n_coins(
                    n=candidate_n,
                    min_trend_pct=float(self.config.trend_min_change_pct),
                    exclude_coins=list(excluded_coins_with_active) if excluded_coins_with_active else None,
                    orderbook_config=orderbook_config,
                    trade_direction=self._get_trade_direction_for_discovery(),
                    atr_selection_config=atr_selection_config,
                )

                # ===== GRID SUITABILITY FILTER =====
                if self.grid_suitability_scorer and top_coins:
                    candles_map = {}
                    for sym in top_coins:
                        trend = self.trend_calculator.get_trend(sym)
                        if trend and hasattr(trend, 'candles') and trend.candles:
                            candles_map[sym] = trend.candles
                    top_coins = self.grid_suitability_scorer.filter_coins(
                        top_coins, candles_map
                    )
                    # Trim back to available_slots after scoring the wider pool
                    top_coins = top_coins[:available_slots]

                max_slots = self._get_current_max_slots()
                self.logger().info(
                    f"📊 Multi-coin mode: {len(self.active_coins)}/{max_slots} slots used, "
                    f"{len(top_coins)} qualifying coins found for available slots"
                )

            # ===== ORDERBOOK PREFETCH (Shadow Mode) =====
            # Observe orderbook cache status for top candidates BEFORE SmartEntry validation
            self.logger().debug(f"[PREFETCH] Hook triggered - top_coins length: {len(top_coins) if top_coins else 0}")
            if top_coins:
                self._prefetch_orderbooks_shadow(top_coins)
            else:
                self.logger().debug("[PREFETCH] No top_coins to prefetch")

            self._log_momentum_candidates_detect_only(top_coins)

            # For compatibility with existing single-coin logic, set best_coin to first coin
            # (We'll process all coins in the loop below)
            # 🔧 FIX: Use helper to skip coins with active grids
            best_coin = self.pick_first_inactive(top_coins) if top_coins else None

            # ===== V2-06: BEAR-LIGHT DIVERGENCE FILTER =====
            # In BEAR-light mode, only allow coins that are holding up better than BTC.
            # Divergence: coin 24h trend > BTC 24h trend (less negative or positive).
            if (
                best_coin
                and self._last_detected_regime == "BEAR"
                and (getattr(self.config, 'adaptive_regime_detection', {}) or {}).get('bear_auto_light_enabled', False)
            ):
                quote = self.config.quote_asset
                btc_pair = f"BTC-{quote}"
                # BTC may be tracked only as macro pair (outside the monitoring pool).
                btc_trend_obj = self._get_macro_trend(btc_pair)
                coin_trend_obj = self.trend_calculator.trends.get(best_coin)
                if btc_trend_obj is not None and coin_trend_obj is not None:
                    btc_24h = float(getattr(btc_trend_obj, 'trend_1440m', 0.0) or 0.0)
                    coin_24h = float(getattr(coin_trend_obj, 'trend_1440m', 0.0) or 0.0)
                    if coin_24h <= btc_24h:
                        self.logger().info(
                            f"🐻✨ BEAR-LIGHT DIVERGENCE FAIL: {best_coin} 24h={coin_24h:.2f}% ≤ "
                            f"BTC 24h={btc_24h:.2f}% → skipping (no positive divergence)"
                        )
                        best_coin = None
                    else:
                        self.logger().info(
                            f"🐻✨ BEAR-LIGHT DIVERGENCE OK: {best_coin} 24h={coin_24h:.2f}% > "
                            f"BTC 24h={btc_24h:.2f}% → allowed"
                        )
                # If BTC data not available, skip divergence check (don't block)

            # Double-check: reject if somehow a blacklisted coin was selected (config or runtime)
            if best_coin and (best_coin in config_blacklist or best_coin in self.auto_blacklisted_coins):
                blacklist_type = "config" if best_coin in config_blacklist else "runtime (NL-restriction/error-loop)"
                self.logger().warning(
                    f"🚨 CRITICAL: {best_coin} is in blacklist ({blacklist_type}) but was selected! Rejecting..."
                )

                # Phase 3: Emit BLACKLIST denial event
                correlation_id = str(uuid.uuid4())
                self._emit_execution_denial(
                    symbol=best_coin,
                    reason_code=ReasonCode.BLACKLIST,
                    reason_msg=f"{best_coin} is in {blacklist_type} blacklist",
                    correlation_id=correlation_id,
                    metadata={
                        "blacklist_type": blacklist_type,
                        "blacklist_size": len(config_blacklist),
                        "timestamp": self.market_data_provider.time()
                    }
                )

                best_coin = None

            # SMART SELECTION: Check SmartEntry BEFORE finalizing coin selection
            # This prevents selecting coins that will be rejected anyway
            rejection_reason = None
            candidate_rejections = []
            if best_coin and not self._entry_candidate_allowed(best_coin):
                gate = self._record_entry_rejection(candidate_rejections, best_coin)
                self.logger().warning(
                    f"⚠️  {best_coin} rejected by {gate} - checking fallbacks..."
                )

                fallback_coin = self._select_entry_fallback(
                    excluded_coins | config_blacklist, use_multi_timeframe, candidate_rejections
                )
                if fallback_coin:
                    best_coin = fallback_coin
                else:
                    best_coin = None
                    rejection_reason = self._entry_rejection_reason(candidate_rejections)
                    self.logger().warning(f"⚠️  No valid coin found in top 10: {rejection_reason}")

            elif best_coin and not self._check_multi_timeframe_buy(best_coin):
                self._record_entry_rejection(candidate_rejections, best_coin, "multi_timeframe")
                self.logger().warning(
                    f"⏱️  {best_coin} rejected by multi-timeframe protection - checking fallbacks..."
                )

                fallback_coin = self._select_entry_fallback(
                    excluded_coins | config_blacklist, use_multi_timeframe, candidate_rejections
                )
                if fallback_coin:
                    best_coin = fallback_coin
                else:
                    best_coin = None
                    rejection_reason = self._entry_rejection_reason(candidate_rejections)
                    self.logger().warning(f"⚠️  No valid coin found in top 10: {rejection_reason}")

            # Phase 2.5: Apply multi-timeframe buy conditions if enabled (only if not already checked above)
            if best_coin and use_multi_timeframe and rejection_reason is None:
                if not self._check_multi_timeframe_buy_conditions(best_coin):
                    # Phase 1C: Instrument MTF rejection inline (no helper method)
                    # Get rejection reason from trend data
                    trend_obj = self.trend_calculator.get_trend(best_coin)
                    reason_code = ReasonCode.MTF_INSUFFICIENT  # Default

                    if trend_obj and hasattr(trend_obj, 'trend_240m') and hasattr(trend_obj, 'trend_60m'):
                        if hasattr(trend_obj, 'long_trend_warmup') and trend_obj.long_trend_warmup:
                            if trend_obj.trend_240m <= 0.75:
                                rejection_reason = f"4h trend ({
                                    trend_obj.trend_240m:+.2f}%) <= +0.75% (warm-up requires > +0.75%)"
                                reason_code = ReasonCode.MTF_INSUFFICIENT
                            elif trend_obj.trend_60m < 0.15:
                                # Fix #4: < 0.15 is insufficient, not crash
                                rejection_reason = f"1h trend ({
                                    trend_obj.trend_60m:+.2f}%) < +0.15% (warm-up requires >= +0.15%)"
                                reason_code = ReasonCode.MTF_INSUFFICIENT
                            else:
                                rejection_reason = "Warm-up mode: trends niet sterk genoeg"
                                reason_code = ReasonCode.MTF_INSUFFICIENT
                        else:
                            if trend_obj.trend_1440m <= 1.0:
                                rejection_reason = f"24h trend ({trend_obj.trend_1440m:+.2f}%) <= +1%"
                                reason_code = ReasonCode.MTF_INSUFFICIENT
                            elif trend_obj.trend_240m <= 1.0:
                                rejection_reason = f"4h trend ({trend_obj.trend_240m:+.2f}%) <= +1%"
                                reason_code = ReasonCode.MTF_INSUFFICIENT
                            elif trend_obj.trend_60m < 0.0:
                                # Fix #4: Only negative trends are crashes
                                rejection_reason = f"1h trend ({trend_obj.trend_60m:+.2f}%) < 0% (crash detected)"
                                reason_code = ReasonCode.MTF_CRASH_DETECTED
                            else:
                                rejection_reason = "Multi-timeframe buy conditions niet voldaan"
                                reason_code = ReasonCode.MTF_INSUFFICIENT
                    else:
                        rejection_reason = "Multi-timeframe data niet beschikbaar"
                        reason_code = ReasonCode.MTF_INSUFFICIENT

                    # Phase 1C: Create trace inline and populate stage + reason_code
                    # Fix #1: Reuse correlation_id from SmartEntry trace (single source of truth)
                    last_trace = getattr(self, '_last_smart_entry_trace', None)
                    correlation_id = last_trace.correlation_id if last_trace and last_trace.correlation_id else str(__import__('uuid').uuid4())

                    mtf_trace = PairDecisionTrace(
                        trading_pair=best_coin,
                        exchange=self.config.connector_name,
                        enabled=True,
                        strategy="spot_grid"
                    )
                    mtf_trace.finalize(accepted=False, rejected_by="mtf", final_reason=rejection_reason)
                    mtf_trace.reason_code = reason_code.value
                    mtf_trace.stage = Stage.MTF.value
                    mtf_trace.correlation_id = correlation_id  # Fix #1: Reuse correlation_id

                    # Event emission happens centrally in _log_decision_trace()
                    self._log_decision_trace(mtf_trace)

                    self.logger().warning(
                        f"❌ {best_coin} does not meet multi-timeframe buy conditions - trying fallbacks..."
                    )
                    # Fallback: same full entry validation as the other fallback paths
                    mtf_fallback_found = False
                    fallback_coin = self._select_entry_fallback(
                        excluded_coins | config_blacklist, use_multi_timeframe, candidate_rejections
                    )
                    if fallback_coin:
                        self.logger().info(f"✅ MTF Fallback: {fallback_coin} passes ALL entry filters")
                        best_coin = fallback_coin
                        rejection_reason = None
                        mtf_fallback_found = True
                    if not mtf_fallback_found:
                        self.logger().warning(
                            "⚠️  No fallback coin passes MTF conditions - will retry next cycle"
                        )
                        best_coin = None
                else:
                    # Fix #2: MTF passed - emit gate_passed event
                    last_trace = getattr(self, '_last_smart_entry_trace', None)
                    if last_trace and last_trace.correlation_id:
                        mtf_pass_trace = PairDecisionTrace(
                            trading_pair=best_coin,
                            exchange=self.config.connector_name,
                            enabled=True,
                            strategy="spot_grid"
                        )
                        mtf_pass_trace.finalize(accepted=True, final_reason="MTF buy conditions passed")
                        mtf_pass_trace.stage = Stage.MTF.value
                        mtf_pass_trace.correlation_id = last_trace.correlation_id
                        self._log_decision_trace(mtf_pass_trace)

            # ST-06a: Structured selection funnel trace
            self._log_selection_trace(
                top_coins=top_coins,
                best_coin=best_coin,
                candidate_rejections=candidate_rejections,
                rejection_reason=rejection_reason,
            )

            # Log debug info from trend_calculator
            if hasattr(self.trend_calculator, '_debug_info'):
                info = self.trend_calculator._debug_info
                self.logger().info(f"🔍 Analysis: {info['sufficient']}/{info['total']} coins with sufficient data")

                # DEBUG: Show first 5 coins with their data points
                for i, (symbol, trend) in enumerate(list(self.trend_calculator.trends.items())[:5]):
                    self.logger().info(
                        f"  Sample {i + 1}: {symbol} has {len(trend.price_history)} points, "
                        f"sufficient={trend.has_sufficient_data}"
                    )

                self.logger().info(f"🔍 Found {info['all_count']} coins meeting criteria (min {info['min_trend']}%)")

                if info.get('top_10'):
                    self.logger().info("🔝 Top 10 trends:")
                    for i, (sym, tr) in enumerate(info['top_10'], 1):
                        # Get detailed trend info for top coins
                        trend_obj = self.trend_calculator.trends.get(sym)
                        if trend_obj:
                            trend_24h = getattr(trend_obj, 'trend_1440m', 0.0)
                            trend_4h = getattr(trend_obj, 'trend_240m', 0.0)
                            trend_1h = getattr(trend_obj, 'trend_60m', 0.0)
                            points = len(trend_obj.price_history)
                            self.logger().info(
                                f"  {i}. {sym}: {tr:+.3f}% "
                                f"(24h: {trend_24h:+.2f}%, 4h: {trend_4h:+.2f}%, 1h: {trend_1h:+.2f}%, "
                                f"{points} points)"
                            )
                        else:
                            self.logger().info(f"  {i}. {sym}: {tr:+.3f}%")

                if info.get('best'):
                    sym, tr = info['best']
                    self.logger().info(f"🏆 BEST: {sym} with {tr:+.2f}% trend")
                else:
                    self.logger().info(f"❌ No coin >= {info['min_trend']}% threshold")

                # MONITORING: Show validation summary for top coins
                try:
                    top_symbols = [sym for sym, _ in info.get('top_10', [])[:5]]  # Top 5 only
                    if top_symbols:
                        self.logger().info("📊 VALIDATION STATUS (Top 5):")
                        for sym in top_symbols:
                            validation = self.trend_calculator.validate_trend(sym)
                            if validation:
                                status_icon = "✅" if validation.passes else "❌"
                                self.logger().info(
                                    f"   {status_icon} {sym:12s} | {validation.status.value:8s} | "
                                    f"Score: {validation.trend_score_pct:+6.2f}% | Candles: {validation.candle_count:3d}"  # noqa: E501
                                )
                except Exception as e:
                    self.logger().debug(f"Could not generate validation summary: {e}")

            # Only log selected coin if one was found
            if best_coin:
                # MONITORING: Log trend validation status using new validate_trend() framework
                try:
                    validation = self.trend_calculator.validate_trend(best_coin)
                    if validation:
                        status_emoji = {
                            TrendStatus.BULLISH: "📈",
                            TrendStatus.SIDEWAYS: "➡️",
                            TrendStatus.BEARISH: "📉",
                            TrendStatus.WARMUP: "⏳"
                        }.get(validation.status, "❓")

                        self.logger().info(
                            f"📊 TREND VALIDATION: {best_coin} | "
                            f"Status: {status_emoji} {validation.status.value} | "
                            f"Score: {validation.trend_score_pct:+.2f}% | "
                            f"Passes: {'✅' if validation.passes else '❌'} | "
                            f"Candles: {validation.candle_count} | "
                            f"Timeframes (1h/4h/24h): {validation.trend_1h:+.2f}% / {validation.trend_4h:+.2f}% / {validation.trend_24h:+.2f}%"  # noqa: E501
                        )

                        # Optional: Log warning if passes=False but coin was still selected
                        if not validation.passes:
                            if validation.status == TrendStatus.WARMUP:
                                self.logger().debug(
                                    f"ℹ️  Note: {best_coin} in WARMUP mode (only {
                                        validation.candle_count} candles, need 360+)")
                            elif validation.status == TrendStatus.SIDEWAYS:
                                self.logger().debug(
                                    f"ℹ️  Note: {best_coin} in SIDEWAYS trend ({
                                        validation.trend_score_pct:+.2f}% < +0.5% threshold)")
                            elif validation.status == TrendStatus.BEARISH:
                                self.logger().warning(
                                    f"⚠️  Warning: {best_coin} has BEARISH trend ({
                                        validation.trend_score_pct:+.2f}% < -0.5%)")
                except Exception as e:
                    self.logger().debug(f"Could not validate trend for {best_coin}: {e}")

                # NEW: Check if we've been monitoring this coin too long without execution
                current_time = self.market_data_provider.time()
                max_monitoring_seconds = getattr(
                    self.config,
                    'max_coin_monitoring_seconds',
                    60)  # Default 60s (was 300s)

                if best_coin == self.monitoring_coin and self.monitoring_start_time > 0:
                    # Same coin being monitored - check timeout
                    time_monitoring = current_time - self.monitoring_start_time
                    if time_monitoring > max_monitoring_seconds:
                        self.logger().warning(
                            f"⏰ MONITORING TIMEOUT: {best_coin} heeft {time_monitoring / 60:.1f} minuten "
                            f"gemonitord zonder trade (max: {max_monitoring_seconds / 60:.1f} min). "
                            f"Forceer rotatie naar volgende coin..."
                        )
                        # Use _add_to_blacklist() so expiry semantics are consistent
                        # everywhere. session_blacklist_duration_seconds (default 2h)
                        # is intentionally longer than blacklist_after_timeout_sec (30m).
                        _bl_dur = getattr(
                            self.config, 'session_blacklist_duration_seconds', 7200
                        )
                        self._add_to_blacklist(
                            best_coin, "MONITORING_TIMEOUT", current_time,
                            duration_override=_bl_dur,
                        )
                        # Reset monitoring en zoek opnieuw
                        self.monitoring_coin = None
                        self.monitoring_start_time = 0
                        return actions  # Return nu, next cycle selecteert andere coin
                elif best_coin != self.monitoring_coin:
                    # Nieuwe coin - start monitoring tracking
                    self.monitoring_coin = best_coin
                    self.monitoring_start_time = current_time
                    self.logger().info(f"🔍 Start monitoring: {best_coin}")

                self.logger().info(f"🔍 Selected coin: {best_coin}")
                # MONITORING FIX: Also log in format collector can easily find
                self.logger().info(f"📊 MONITORING: Active Coin: {best_coin}")
            else:
                # Reset monitoring als geen coin gevonden
                self.monitoring_coin = None
                self.monitoring_start_time = 0
                self.logger().info("🔍 Selected coin: None (no coin meets criteria)")
                # MONITORING FIX: Log None explicitly
                self.logger().info("📊 MONITORING: Active Coin: None")

                # Log WHY no coin was selected (helpful debugging)
                if hasattr(self.trend_calculator, '_debug_info'):
                    info = self.trend_calculator._debug_info
                    if info.get('best'):
                        sym, tr = info['best']
                        trend_obj = self.trend_calculator.trends.get(sym)
                        if trend_obj:
                            trend_24h = getattr(trend_obj, 'trend_1440m', 0.0)
                            trend_4h = getattr(trend_obj, 'trend_240m', 0.0)
                            trend_1h = getattr(trend_obj, 'trend_60m', 0.0)
                            use_multi_timeframe = getattr(self.config, 'use_multi_timeframe', True)
                            warmup_mode = hasattr(trend_obj, 'long_trend_warmup') and trend_obj.long_trend_warmup

                            # Build rejection reason message
                            reason_msg = ""
                            if rejection_reason:
                                reason_msg = f"\n   - REDEN: {rejection_reason}"

                            self.logger().warning(
                                f"⚠️  Best coin {sym} (consensus: {tr:+.2f}%) werd afgewezen:\n"
                                f"   - Consensus trend: {tr:+.2f}% (overall score)\n"
                                f"   - 24h trend: {trend_24h:+.2f}%\n"
                                f"   - 4h trend: {trend_4h:+.2f}%\n"
                                f"   - 1h trend: {trend_1h:+.2f}%\n"
                                f"   - Multi-timeframe: {'AAN' if use_multi_timeframe else 'UIT'}\n"
                                f"   - Warm-up mode: {'AAN' if warmup_mode else 'UIT'}"
                                f"{reason_msg}"
                            )
        except Exception as e:
            self.logger().error(f"💥 CRASH in get_best_coin(): {e}")
            import traceback
            self.logger().error(traceback.format_exc())
            return actions

        # PRO EXIT SYSTEM: Check exit conditions for active coin (5-layer stack)
        use_multi_timeframe = getattr(self.config, 'use_multi_timeframe', True)
        if self.active_coin and self.active_executor_id and use_multi_timeframe:
            exit_reason = self.should_exit_position(self.active_coin)
            if exit_reason:
                self.logger().critical(
                    f"🚨 PRO EXIT SYSTEM: {self.active_coin} exit triggered - reason: {exit_reason}"
                )
                reason = self._early_stop_reason_from_stop_reason(exit_reason, emergency=exit_reason in {
                    "emergency_exit", "hard_stop_exit", "stop_loss",
                })
                if (
                    self._is_executor_actually_active()
                    and not actions.has_at_least_priority(
                        getattr(self.config, "id", None)
                        or getattr(self.config, "controller_name", "multi_coin_grid"),
                        self.active_executor_id,
                        reason,
                    )
                ):
                    try:
                        emergency_reasons = {"emergency_exit", "hard_stop_exit", "stop_loss"}
                        stop_action = self._create_stop_action(
                            emergency=exit_reason in emergency_reasons,
                            stop_reason=exit_reason,
                        )
                        if stop_action:
                            actions.append(stop_action)
                            if self.active_coin:
                                from multi_coin_grid_pro.core.exit_types import ExitType
                                self.risk_manager.note_exit(
                                    self.active_coin, now_ts,
                                    exit_type=ExitType.STOP_LOSS,
                                )
                                if exit_reason in emergency_reasons:
                                    cooldown_sec = getattr(
                                        self.config,
                                        'emergency_exit_cooldown_sec',
                                        1800,
                                    )
                                    self._add_to_blacklist(
                                        self.active_coin,
                                        f"T1-K3:{exit_reason}",
                                        now_ts,
                                    )
                                    self.logger().critical(
                                        f"🚫 T1-K3: {self.active_coin} blacklisted "
                                        f"for {cooldown_sec // 60}m after {exit_reason}"
                                    )
                            return actions
                    except Exception as e:
                        self.logger().error(f"❌ Error creating stop action for exit: {e}")

        # No coin meets criteria - check if we should stop active executor
        if not best_coin:
            self.logger().info(f"❌ No coin found with trend >= {self.config.trend_min_change_pct}%")

            # AI-F1: Log rejected entry (no qualifying coin)
            self._log_entry_decision(
                symbol="NONE", accepted=False,
                rejected_by="no_qualifying_coin",
                reason_msg=rejection_reason or f"No coin >= {self.config.trend_min_change_pct}%",
            )

            # ===== ST-11: IDLE MODE =====
            self._update_idle_mode_after_no_edge()

            # PHASE 2 FIX: "No better coin" does NOT force close!
            # Risk management (stop loss, P&L targets) controls exits, NOT coin selection
            # Coin selection only decides what NEW positions to open

            if self.active_coin:
                self.logger().info(
                    f"✅ No better coin found, but keeping {self.active_coin} running. "
                    f"Risk management will handle exit if needed."
                )

            # Just pause new entries - don't touch active positions!
            return actions

        # ===== ST-11: EXIT IDLE MODE =====
        if self._idle_mode_active:
            self.logger().info(
                f"🔔 IDLE MODE: Deactivated — edge found ({best_coin}) "
                f"after {self._no_edge_cycles} idle cycles"
            )
        self._reset_idle_mode()

        # Check if risk controls allow new entries
        if risk_block_new_entries:
            self.logger().info("🛑 Risk controls blocking new executor creation this cycle")
            return actions

        # PHASE 1 FIX #2 & #3: Check drawdown limits
        try:
            was_paused = self.drawdown_tracker.is_paused
            current_balance = self.connector.get_balance(self.config.quote_asset)
            allowed, reason = self.drawdown_tracker.check_drawdown_limits(current_balance)
            if not allowed:
                self.logger().critical(f"🛑 DRAWDOWN LIMIT: {reason}")
                return actions  # No new trades allowed
            elif was_paused:
                # Log recovery through controller's logger (always visible in bot logs)
                pv = self.drawdown_tracker._last_portfolio_value
                self.logger().info(
                    f"✅ DRAWDOWN RECOVERED: Trading resumed! "
                    f"Working capital: {pv:.2f} {self.config.quote_asset}"
                    if pv else "✅ DRAWDOWN RECOVERED: Trading resumed!"
                )
        except Exception as e:
            self.logger().critical(f"🛑 FAIL-CLOSED: Drawdown check error, blocking trades: {e}")
            return actions  # T0-Q5: Fail closed — block trading if risk check errors

        # ===== ST-12: ECONOMIC EDGE GATE =====
        edge_cfg = getattr(self.config, 'economic_edge_gate', {}) or {}
        if edge_cfg.get('enabled', True):
            try:
                fee_cfg = getattr(self.config, 'fee_aware_filter', {}) or {}
                # US1: Per-connector overrides take precedence over global fee/edge config.
                # Allows Kraken (high fees) to use a stricter model than Bitget/OKX.
                _conn_overrides_st12 = self.config.resolve_connector_config(self.config.connector_name)
                fee_cfg = {**fee_cfg, **_conn_overrides_st12.get('fee_aware_filter', {})}
                edge_cfg = {**edge_cfg, **_conn_overrides_st12.get('economic_edge_gate', {})}
                taker_fee = fee_cfg.get('taker_fee_pct', 0.26)
                maker_fee = fee_cfg.get('maker_fee_pct', 0.16)
                fee_model = fee_cfg.get('fee_model', 'worst_case')

                if fee_model == 'best_case':
                    rt_fee_pct = maker_fee * 2
                elif fee_model == 'average':
                    rt_fee_pct = taker_fee + maker_fee
                else:
                    rt_fee_pct = taker_fee * 2

                # Expected grid spread per level — use ATR-computed range if available,
                # otherwise fall back to static config (avoids phantom edge for low-ATR coins).
                range_down = float(getattr(self.config, 'grid_range_pct_down', 3))
                range_up = float(getattr(self.config, 'grid_range_pct_up', 3))
                num_grids = max(1, int(getattr(self.config, 'num_grids', 5)))

                # Try to get actual ATR-based range (same logic as SmartEntry / _compute_grid_range)
                actual_range_pct: float | None = None
                # Use same ATR multipliers as grid creation for accurate range estimate
                _atr_mult_down = float(getattr(self.config, 'atr_multiplier_down', 1.5))
                _atr_mult_up = float(getattr(self.config, 'atr_multiplier_up', 2.0))
                _atr_total_mult = _atr_mult_down + _atr_mult_up  # e.g. 3.5× ATR matches grid creation
                if hasattr(self, '_last_atr_range_computed'):
                    actual_range_pct = self._last_atr_range_computed.get(best_coin)
                if actual_range_pct is None and self.trend_calculator:
                    try:
                        _trend_eg = self.trend_calculator.get_trend(best_coin)
                        if _trend_eg and len(_trend_eg.candles) >= 14:
                            _highs = [c.high for c in _trend_eg.candles[-14:]]
                            _lows = [c.low for c in _trend_eg.candles[-14:]]
                            _tr = [max(h - l, abs(h - _trend_eg.candles[-14:][i - 1].close if i > 0 else h - l),
                                       abs(l - _trend_eg.candles[-14:][i - 1].close if i > 0 else 0))
                                   for i, (h, l) in enumerate(zip(_highs, _lows))]
                            _atr_raw = sum(_tr) / len(_tr)
                            _mid = _trend_eg.candles[-1].close
                            if _mid > 0:
                                # Match grid creation: ATR × (atr_mult_down + atr_mult_up)
                                actual_range_pct = float(_atr_raw / _mid * 100) * _atr_total_mult
                    except Exception:
                        pass

                total_range = actual_range_pct if actual_range_pct is not None else (range_down + range_up)
                # Divide by (num_grids - 1) gaps — grid creation spaces levels over n-1 intervals
                grid_spread_pct = total_range / max(1, num_grids - 1)
                # Apply same min_spacing floor as grid creation — without this ST-12 underestimates
                # actual spacing and blocks coins that would have profitable grids.
                _cfg_min_spacing = float(getattr(self.config, 'min_grid_level_spacing_pct', 0.60))
                # US5/US1: reuse the connector override dict already fetched above
                _cfg_min_spacing = float(_conn_overrides_st12.get('min_grid_level_spacing_pct', _cfg_min_spacing))
                grid_spread_pct = max(grid_spread_pct, _cfg_min_spacing)

                # Total costs
                total_cost = rt_fee_pct
                if edge_cfg.get('include_spread_cost', True):
                    total_cost += rt_fee_pct * 0.5  # Spread cost ~50% of fees
                slippage = edge_cfg.get('include_slippage_buffer_pct', 0.05)
                total_cost += slippage

                expected_edge = grid_spread_pct - total_cost
                min_edge = edge_cfg.get('min_edge_pct', 0.10)

                if expected_edge < min_edge:
                    self.logger().info(
                        f"🚧 ST-12 EDGE GATE: {best_coin} rejected — "
                        f"edge {expected_edge:.3f}% < min {min_edge:.3f}% "
                        f"(spread/level={grid_spread_pct:.3f}%, "
                        f"costs={total_cost:.3f}%, "
                        f"fee_model={fee_model}, "
                        f"connector={self.config.connector_name})"
                    )
                    if hasattr(self, 'event_logger') and self.event_logger and self.event_logger.enabled:
                        self.event_logger.emit_gate_denied(
                            correlation_id=str(uuid.uuid4()),
                            symbol=best_coin,
                            stage=Stage.EDGE_GATE,
                            reason_code=ReasonCode.EDGE_GATE_REJECTED,
                            reason_msg=f"edge {expected_edge:.3f}% < min {min_edge:.3f}%",
                            metadata={
                                "grid_spread_pct": round(grid_spread_pct, 4),
                                "total_cost_pct": round(total_cost, 4),
                                "expected_edge_pct": round(expected_edge, 4),
                                "min_edge_pct": min_edge,
                                "fee_model": fee_model,
                            }
                        )
                    return actions
            except Exception as e:
                self.logger().error(f"❌ ST-12: Edge gate error (fail-open): {e}")

        # ===== V2-04: EXPECTED-FILL HOURLY PROFIT CHECK =====
        try:
            fee_cfg_v204 = getattr(self.config, 'fee_aware_filter', {}) or {}
            if fee_cfg_v204.get('hourly_profit_check_enabled', False) or fee_cfg_v204.get('enabled', True):
                range_down_v204 = float(getattr(self.config, 'grid_range_pct_down', 3))
                range_up_v204 = float(getattr(self.config, 'grid_range_pct_up', 3))
                total_range_v204 = range_down_v204 + range_up_v204
                num_grids_v204 = max(1, int(getattr(self.config, 'num_grids', 5)))

                # Get ATR for best_coin via candle_calc (same source as SmartEntry)
                atr_pct_v204 = 0.0
                if self.trend_calculator:
                    try:
                        trend_v204 = self.trend_calculator.get_trend(best_coin)
                        if trend_v204 and len(trend_v204.candles) >= 14:
                            highs_v204 = [c.high for c in trend_v204.candles]
                            lows_v204 = [c.low for c in trend_v204.candles]
                            closes_v204 = [c.close for c in trend_v204.candles]
                            atr_pct_v204 = self.candle_calc.calculate_atr_pct(
                                highs_v204, lows_v204, closes_v204, period=14
                            ) or 0.0
                    except Exception:
                        pass  # use fallback below
                if atr_pct_v204 <= 0:
                    atr_pct_v204 = 1.5  # fallback when candle data unavailable

                faf_v204 = FeeAwareFilter(config=fee_cfg_v204)
                hourly_est = faf_v204.estimate_hourly_profit(
                    symbol=best_coin,
                    grid_range_pct=total_range_v204,
                    num_grids=num_grids_v204,
                    atr_pct=atr_pct_v204,
                )

                # Write to persistent daily JSONL (survives log rotation)
                self._v204_shadow_log(hourly_est)

                if not hourly_est.passed:
                    return actions
        except Exception as e:
            self.logger().error(f"❌ V2-04: Hourly profit check error (fail-open): {e}")

        # Check if we should create/switch grid
        # Note: best_coin is already filtered to exclude coins in cooldown
        if self._check_entry_trend_filter(best_coin) and self._should_create_new_grid(best_coin):
            # AI-F1: Log accepted entry decision
            self._log_entry_decision(
                symbol=best_coin, accepted=True,
                trace=getattr(self, '_last_smart_entry_trace', None),
            )
            # PHASE 1 FIX #1: Check slippage/spread before entry (skip for paper trading)
            paper_trading = getattr(self.config, 'paper_trading', False)

            if not paper_trading:
                # Live trading: Check spread + depth before creating executor
                spread_acceptable = self._check_spread_acceptable(best_coin)

                # PHASE 2: Check order book depth (calculate order size first)
                total_capital = self._next_allocation_quote if self._next_allocation_quote else Decimal(
                    str(self.config.total_amount_quote))
                per_coin_capital = total_capital / Decimal(str(self.max_simultaneous_coins))
                order_size_eur = float(per_coin_capital)

                depth_acceptable = self._check_order_book_depth(best_coin, order_size_eur)

                if not spread_acceptable or not depth_acceptable:
                    rejection_reason = []
                    if not spread_acceptable:
                        rejection_reason.append("spread too wide")
                    if not depth_acceptable:
                        rejection_reason.append("insufficient depth")

                    self.logger().warning(
                        f"🚫 Rejecting {best_coin}: {' + '.join(rejection_reason)}"
                    )

                    # 🔧 FALLBACK: Try next coins in top 10 when spread check fails
                    self.logger().info("🔄 Trying fallback coins (top 10)...")
                    if hasattr(self.trend_calculator, '_debug_info'):
                        top_10 = self.trend_calculator._debug_info.get('top_10', [])
                        # Build exclusion set inline (same logic as in determine_executor_actions)
                        config_blacklist = self.config.get_effective_blacklist(self.config.connector_name)
                        excluded_coins = config_blacklist | self.auto_blacklisted_coins | self._blocked_pairs()

                        for i, (fallback_coin, fallback_trend) in enumerate(
                                top_10[1:], start=2):  # Skip #1 (already rejected)
                            if not self._entry_pool_allows(fallback_coin):
                                continue
                            if fallback_coin in excluded_coins:
                                self.logger().debug(f"   {i}. {fallback_coin}: SKIPPED (excluded)")
                                continue

                            # Check spread + depth for fallback coin
                            fallback_spread_ok = self._check_spread_acceptable(fallback_coin)
                            fallback_depth_ok = self._check_order_book_depth(fallback_coin, order_size_eur)

                            if fallback_spread_ok and fallback_depth_ok:
                                # Also check trend conditions
                                if self._check_multi_timeframe_buy_conditions(fallback_coin):
                                    self.logger().info(
                                        f"✅ FALLBACK: {fallback_coin} (#{i}) passes spread + depth + trend checks! "
                                        f"Trend: {fallback_trend:+.2f}%"
                                    )
                                    best_coin = fallback_coin
                                    break
                                else:
                                    self.logger().debug(f"   {i}. {fallback_coin}: spread+depth OK but trend rejected")
                            else:
                                rejection = []
                                if not fallback_spread_ok:
                                    rejection.append("spread")
                                if not fallback_depth_ok:
                                    rejection.append("depth")
                                self.logger().debug(f"   {i}. {fallback_coin}: {'+'.join(rejection)} check failed")
                        else:
                            # No fallback coin found
                            self.logger().warning("⚠️  No fallback coin with valid order book - waiting for better conditions")  # noqa: E501
                            return actions
                    else:
                        return actions

            # For paper trading, we can skip order book check if we have price from trend data
            # The GridExecutor will use fallback logic to get price from base connector if needed
            order_book_ready = False

            if paper_trading:
                # Paper trading: Check if we have price from trend data (sufficient for grid creation)
                trend = self.trend_calculator.get_trend(best_coin)
                if trend and trend.current_price and trend.current_price > 0:
                    # We have price from trend data - order book not strictly required
                    # GridExecutor will use base connector fallback if order book doesn't exist
                    self.logger().info(
                        f"📊 Paper trading: Using price from trend data for {best_coin} "
                        f"(€{trend.current_price:.4f}) - order book check skipped"
                    )
                    order_book_ready = True  # Allow executor creation
                else:
                    self.logger().warning(
                        f"⚠️  Paper trading: No trend price available for {best_coin} - "
                        f"cannot create executor without price data"
                    )
                    return actions
            else:
                # Live trading: Order book is required
                # FIRST: Check if pair is actually in connector's trading pairs
                if not self._is_trading_pair_tradeable(best_coin):
                    self.logger().warning(
                        f"⚠️ {best_coin} is NOT tradeable - trying fallback coins..."
                    )
                    # Try fallback coins
                    if hasattr(self.trend_calculator, '_debug_info'):
                        top_10 = self.trend_calculator._debug_info.get('top_10', [])
                        config_blacklist = self.config.get_effective_blacklist(self.config.connector_name)
                        excluded_coins = config_blacklist | self.auto_blacklisted_coins | self._blocked_pairs()

                        for i, (fallback_coin, fallback_trend) in enumerate(top_10[1:], start=2):
                            if not self._entry_pool_allows(fallback_coin):
                                continue
                            if fallback_coin in excluded_coins:
                                continue
                            if self._is_trading_pair_tradeable(fallback_coin):
                                if self._check_multi_timeframe_buy_conditions(fallback_coin):
                                    self.logger().info(
                                        f"✅ FALLBACK: {fallback_coin} (#{i}) is tradeable! "
                                        f"Trend: {fallback_trend:+.2f}%"
                                    )
                                    best_coin = fallback_coin
                                    order_book_ready = True
                                    break
                        else:
                            self.logger().warning("⚠️ No tradeable fallback coin found - waiting")
                            return actions
                    else:
                        return actions
                else:
                    # Pair is tradeable, verify order book
                    try:
                        order_book = self.connector.get_order_book(best_coin)
                        if order_book is not None:
                            order_book_ready = True
                            self.logger().debug(f"✅ Order book exists for {best_coin}")
                        else:
                            self.logger().warning(f"⚠️ Order book is None for {best_coin}")
                    except (ValueError, KeyError) as e:
                        self.logger().warning(f"⚠️ Order book not found for {best_coin}: {e}")
                        # Order book doesn't exist - try to initialize
                        loop = asyncio.get_event_loop()
                        if loop.is_running():
                            try:
                                safe_ensure_future(self._ensure_order_book_exists(best_coin))
                                self.logger().info(
                                    f"⏳ Order book initialization scheduled for {best_coin} - will retry next cycle")
                                return actions
                            except Exception as init_error:
                                self.logger().error(f"❌ Failed to schedule order book initialization: {init_error}")
                                return actions
                        else:
                            order_book_ready = loop.run_until_complete(self._ensure_order_book_exists(best_coin))
                            if not order_book_ready:
                                self.logger().error(
                                    f"❌ Cannot create executor for {best_coin} - order book initialization failed")
                                return actions
                    except Exception as e:
                        self.logger().error(f"❌ Error checking order book for {best_coin}: {e}")
                        return actions

                # Final check - don't create executor if order book is not ready
                if not order_book_ready:
                    self.logger().warning(f"⚠️ Order book not ready for {best_coin} - skipping executor creation")
                    return actions

            # 🔧 MULTI-COIN FIX: Only "switch" if all slots are full
            # If we have free slots, we ADD coins, not SWITCH them
            max_slots = self._get_current_max_slots()
            slots_available = len(self.active_coins) < max_slots

            # Stop old executor if exists and is actually active (ONLY in single-coin mode or when slots full)
            if not slots_available and self.active_coin and self.active_executor_id and self._is_executor_actually_active():
                # 🛡️ GRACE PERIOD: Professional traders give positions time to develop
                # Check executor age - only allow switching after grace period
                executor_info = self._get_executor_info(self.active_executor_id)
                if executor_info:
                    current_time = self.market_data_provider.time()
                    grid_age_seconds = current_time - executor_info.timestamp
                    grace_period = getattr(self.config, 'switch_grace_period_seconds', 600)  # Default 10 min

                    if grid_age_seconds < grace_period:
                        # Task 2.2: Check if grace period should be bypassed
                        should_bypass, bypass_reason = self._should_bypass_grace_period(executor_info, self.active_coin)

                        if should_bypass:
                            self.logger().info(
                                f"✅ GRACE BYPASS: {self.active_coin} rotation allowed - {bypass_reason} "
                                f"(age: {grid_age_seconds / 60:.1f} min, grace: {grace_period / 60:.1f} min)"
                            )
                            # Continue to rotation logic below
                        else:
                            remaining = grace_period - grid_age_seconds
                            self.logger().info(
                                f"🛡️  GRACE PERIOD: {self.active_coin} is only {grid_age_seconds / 60:.1f} min old - "
                                f"wait {remaining / 60:.1f} more minutes before switching (professional practice: "
                                f"give trades room to breathe)"
                            )
                            # Grace period active - only emergency exits allowed (stop-loss will override this)
                            # Don't create new executor, don't switch
                            return actions

                self.logger().info(
                    f"🔄 SWITCHING: {self.active_coin} → {best_coin} (all {max_slots} slots full)"
                )

                # CRITICAL: Check if executor has open position before switching
                executor_info = self._get_executor_info(self.active_executor_id)
                has_open_position = False
                if executor_info:
                    custom_info = executor_info.custom_info
                    position_size_quote = custom_info.get("position_size_quote", Decimal("0"))
                    if isinstance(position_size_quote, (int, float)):
                        position_size_quote = Decimal(str(position_size_quote))

                    if position_size_quote == Decimal("0"):
                        filled_amount = executor_info.filled_amount_quote
                        if filled_amount and filled_amount > Decimal("0"):
                            has_open_position = True
                    elif position_size_quote > Decimal("0"):
                        has_open_position = True

                if has_open_position:
                    self.logger().warning(
                        f"⚠️  Executor {self.active_executor_id[:8]}... has open position - "
                        f"will stop and close position before switching to {best_coin}"
                    )
                    # Don't create new executor in same cycle - wait for position to close
                    # The stop_action will trigger early_stop() which closes the position
                    # Next cycle, if executor is stopped, we can create new one
                    try:
                        stop_action = self._create_stop_action(stop_reason="switch_with_open_position")
                        if stop_action:
                            actions.append(stop_action)
                            # Don't create new executor yet - return and wait for position to close
                            self.logger().info(
                                f"⏳ Waiting for {self.active_coin} position to close before switching to {best_coin}"
                            )
                            if self.active_coin:
                                from multi_coin_grid_pro.core.exit_types import ExitType as _ExitType
                                self.risk_manager.note_exit(
                                    self.active_coin, now_ts,
                                    exit_type=_ExitType.TREND_EXIT,
                                )
                            return actions
                        else:
                            self.logger().warning(f"⚠️  Failed to create stop action for {self.active_coin}")
                    except Exception as e:
                        self.logger().error(f"❌ Error creating stop action: {e}")
                        import traceback
                        self.logger().error(traceback.format_exc())
                        return actions
                else:
                    # No open position - safe to switch immediately
                    try:
                        stop_action = self._create_stop_action(stop_reason="switch_without_open_position")
                        if stop_action:
                            actions.append(stop_action)
                            if self.active_coin:
                                from multi_coin_grid_pro.core.exit_types import ExitType as _ExitType
                                self.risk_manager.note_exit(
                                    self.active_coin, now_ts,
                                    exit_type=_ExitType.TREND_EXIT,
                                )
                        else:
                            self.logger().warning(f"⚠️  Failed to create stop action for {self.active_coin}")
                            return actions
                    except Exception as e:
                        self.logger().error(f"❌ Error creating stop action: {e}")
                        import traceback
                        self.logger().error(traceback.format_exc())
                        return actions
            else:
                self.logger().info(f"✨ STARTING new grid on {best_coin}")

            # Create new grid executor
            primary_created = False
            try:
                # ============================================================
                # FULLY DYNAMIC ALLOCATION - Works with any account size
                # ============================================================
                raw_available_balance, available_balance, budget_reserved = self._get_quote_balances_for_allocation()

                # Get current regime for slot calculation
                current_regime = getattr(self, "_last_detected_regime", None) or "baseline"
                try:
                    if self.market_regime_filter:
                        regime_state = self.market_regime_filter.get_market_regime_state()
                        if regime_state:
                            current_regime = "BULL" if regime_state.is_favorable else "BEAR"
                except Exception:
                    pass

                # Use DynamicSlotManager to calculate optimal allocation
                allocation = self.dynamic_slot_manager.calculate_optimal_allocation(
                    available_balance=available_balance,
                    min_order_amount=Decimal(str(self.config.min_order_amount_quote)),
                    preferred_grids=self.config.num_grids,
                    max_coins=self.max_simultaneous_coins,
                    current_regime=current_regime
                )

                if not allocation.is_feasible:
                    if should_log("insufficient_capital", interval_sec=300):
                        self.logger().warning(
                            f"❌ Cannot create grid: {allocation.reason} "
                            f"(available: {available_balance:.2f} {self.config.quote_asset}) "
                            f"— waiting for positions to close"
                        )
                    return actions

                # Use the dynamically calculated values
                total_capital = allocation.available_capital
                current_max_slots = allocation.num_coins
                dynamic_num_grids = allocation.num_grids

                self.logger().info(
                    f"💰 DYNAMIC ALLOCATION: €{available_balance:.2f} → "
                    f"{current_max_slots} coin(s) × {dynamic_num_grids} grids = "
                    f"€{allocation.amount_per_grid_level:.2f}/level"
                )

                # Store dynamic grid count for _create_grid_action
                self._dynamic_num_grids = allocation.num_grids

                adjusted_size = self._calculate_entry_notional(
                    best_coin, allocation, raw_available_balance
                )
                if adjusted_size is None:
                    self._release_capital_skipped_monitoring(best_coin)
                    return actions

                self.logger().info(
                    f"💰 Capital allocation: €{total_capital} / {current_max_slots} coins"
                    f" = €{allocation.capital_per_coin:.2f} per coin"
                )

                # 🔧 RACE CONDITION GUARD: Final check before creating grid
                # Even with filtering, coin could become active between selection and creation
                if best_coin in self.active_coins:
                    self.logger().warning(
                        f"⏭️  {best_coin} became active just now (race condition) - skipping create"
                    )
                    return actions

                if self._cap_aware_reservation_enabled():
                    preview_action = self._create_grid_action(best_coin, adjusted_size)
                    if preview_action is None:
                        return actions
                    adjusted_size = self._finalize_entry_notional(
                        best_coin,
                        adjusted_size,
                        raw_available_balance,
                        grid_action=preview_action,
                    )
                    if adjusted_size is None:
                        return actions
                    grid_action = preview_action
                else:
                    adjusted_size = self._finalize_entry_notional(
                        best_coin,
                        adjusted_size,
                        raw_available_balance,
                    )
                    if adjusted_size is None:
                        return actions
                    grid_action = self._create_grid_action(best_coin, adjusted_size)
                    if grid_action is None:
                        return actions
                if grid_action and self._register_grid_reservations(
                    best_coin, grid_action, now_ts, primary=True
                ):
                    actions.append(grid_action)
                    primary_created = True
                else:
                    self.logger().error(f"❌ Failed to create grid action for {best_coin}")
            except Exception as e:
                self.logger().error(f"❌ Error creating grid action for {best_coin}: {e}")
                import traceback
                self.logger().error(traceback.format_exc())

            if primary_created:
                if best_coin in self.coin_performance:
                    self.coin_performance[best_coin] = 0
                self.active_coin = best_coin
                self.last_switch_time = self.market_data_provider.time()

        # MULTI-COIN: Process remaining coins from top_coins (if any slots still available)
        max_slots_for_loop = self._get_current_max_slots()
        if len(top_coins) > 1 and len(self.active_coins) < max_slots_for_loop:
            self.logger().info(
                f"\n🔄 MULTI-COIN: Processing remaining {len(top_coins) - 1} qualifying coins..."
            )

            for coin_index, candidate_coin in enumerate(top_coins[1:], start=2):  # Skip first coin (already processed)
                # Check if we've filled all slots
                if len(self.active_coins) >= max_slots_for_loop:
                    self.logger().info(
                        f"📊 All {max_slots_for_loop} slots filled - stopping coin processing"
                    )
                    break

                # Skip if coin is already active (shouldn't happen due to exclusion, but safety check)
                if not self._entry_pool_allows(candidate_coin):
                    continue
                if candidate_coin in self._blocked_pairs():
                    continue
                if candidate_coin in self.active_coins:
                    self.logger().debug(f"   {coin_index}. {candidate_coin}: SKIP (already active)")
                    continue

                self.logger().info(f"\n   {coin_index}. Evaluating {candidate_coin}...")

                # Apply all the same checks as for best_coin
                # 1. Multi-timeframe buy conditions
                if use_multi_timeframe and not self._check_multi_timeframe_buy_conditions(candidate_coin):
                    self.logger().debug("      ❌ Multi-timeframe buy conditions not met")
                    continue

                # 2. SmartEntry filter
                if not self._entry_candidate_allowed(candidate_coin):
                    self.logger().debug(f"      ❌ Entry gate rejected ({self._last_entry_gate_rejection})")
                    continue

                # 2b. Multi-timeframe buy protection
                if not self._check_multi_timeframe_buy(candidate_coin):
                    self.logger().debug("      ❌ Multi-timeframe protection rejected")
                    continue

                # 2c. Minimum entry trend score
                if not self._check_entry_trend_filter(candidate_coin):
                    self.logger().debug("      ❌ Entry trend filter rejected")
                    continue

                # 3. Check if should create new grid
                if not self._should_create_new_grid(candidate_coin):
                    self.logger().debug("      ❌ _should_create_new_grid returned False")
                    continue

                # 4. Spread check (for live trading)
                paper_trading = getattr(self.config, 'paper_trading', False)
                if not paper_trading:
                    if not self._check_spread_acceptable(candidate_coin):
                        self.logger().debug("      ❌ Spread check failed")
                        continue

                    if not self._is_trading_pair_tradeable(candidate_coin):
                        self.logger().debug("      ❌ Trading pair not tradeable")
                        continue

                    # Order book check
                    try:
                        order_book = self.connector.get_order_book(candidate_coin)
                        if order_book is None:
                            self.logger().debug("      ❌ Order book is None")
                            continue
                    except Exception as e:
                        self.logger().debug(f"      ❌ Order book error: {e}")
                        continue

                # 5. Position limits are enforced on the final amount inside _create_grid_action

                # All checks passed - create executor for this coin
                self.logger().info(f"      ✅ All checks passed - creating executor for {candidate_coin}")

                try:
                    # ============================================================
                    # FULLY DYNAMIC ALLOCATION (same logic as first coin)
                    # ============================================================
                    raw_available_balance, available_balance, _budget_reserved = self._get_quote_balances_for_allocation()

                    # Reuse the allocation from first coin (should still be valid)
                    # The _dynamic_num_grids is already set
                    loop_current_regime = (
                        current_regime if 'current_regime' in dir()
                        else (getattr(self, "_last_detected_regime", None) or "baseline")
                    )
                    allocation = self.dynamic_slot_manager.calculate_optimal_allocation(
                        available_balance=available_balance,
                        min_order_amount=Decimal(str(self.config.min_order_amount_quote)),
                        preferred_grids=self.config.num_grids,
                        max_coins=self.max_simultaneous_coins,
                        current_regime=loop_current_regime
                    )

                    if not allocation.is_feasible:
                        self.logger().warning(
                            f"      ❌ Not enough capital for {candidate_coin}: {allocation.reason}"
                        )
                        continue

                    self._dynamic_num_grids = allocation.num_grids
                    adjusted_size = self._calculate_entry_notional(
                        candidate_coin, allocation, raw_available_balance
                    )
                    if adjusted_size is None:
                        continue

                    self.logger().info(
                        f"      💰 Allocating €{allocation.capital_per_coin:.2f} "
                        f"(adjusted: €{adjusted_size:.2f})"
                    )

                    if self._cap_aware_reservation_enabled():
                        preview_action = self._create_grid_action(candidate_coin, adjusted_size)
                        if preview_action is None:
                            continue
                        adjusted_size = self._finalize_entry_notional(
                            candidate_coin,
                            adjusted_size,
                            raw_available_balance,
                            grid_action=preview_action,
                        )
                        if adjusted_size is None:
                            continue
                        grid_action = preview_action
                    else:
                        adjusted_size = self._finalize_entry_notional(
                            candidate_coin,
                            adjusted_size,
                            raw_available_balance,
                        )
                        if adjusted_size is None:
                            continue
                        grid_action = self._create_grid_action(candidate_coin, adjusted_size)
                        if grid_action is None:
                            continue
                    if grid_action and self._register_grid_reservations(
                        candidate_coin, grid_action, now_ts, primary=False
                    ):
                        actions.append(grid_action)
                        self.logger().info(
                            f"      📊 Added {candidate_coin} to active coins: "
                            f"{list(self.active_coins.keys())} ({len(self.active_coins)}/{max_slots_for_loop})"  # noqa: E501
                        )

                        # Reset performance counter
                        if candidate_coin in self.coin_performance:
                            self.coin_performance[candidate_coin] = 0

                        self.logger().info(f"      ✨ Successfully started grid on {candidate_coin}")
                    else:
                        self.logger().warning(f"      ⚠️  Failed to create grid action for {candidate_coin}")

                except Exception as e:
                    self.logger().error(f"      ❌ Error creating executor for {candidate_coin}: {e}")
                    import traceback
                    self.logger().error(traceback.format_exc())

        return actions

    def _load_persistent_nl_restrictions(self) -> None:
        """Load NL-restricted coins from disk and pre-populate auto_blacklisted_coins."""
        if not self._nl_restricted_file.exists():
            return
        try:
            data = json.loads(self._nl_restricted_file.read_text())
            coins = set(data.get('coins', []))
            if coins:
                self.auto_blacklisted_coins.update(coins)
                self.logger().info(
                    f"🚫 Loaded {len(coins)} persistent NL-restricted coins: {sorted(coins)}"
                )
        except Exception as e:
            self.logger().warning(f"Could not load NL-restricted file {self._nl_restricted_file}: {e}")

    def _save_persistent_nl_restriction(self, coin: str) -> None:
        """Persist a newly discovered NL-restricted coin to disk so it survives restarts."""
        try:
            existing: set = set()
            if self._nl_restricted_file.exists():
                data = json.loads(self._nl_restricted_file.read_text())
                existing = set(data.get('coins', []))
            if coin in existing:
                return  # Already saved
            existing.add(coin)
            self._nl_restricted_file.parent.mkdir(parents=True, exist_ok=True)
            self._nl_restricted_file.write_text(json.dumps({'coins': sorted(existing)}, indent=2))
            self.logger().info(
                f"✅ Persisted NL-restriction for {coin} → {self._nl_restricted_file} "
                f"(total: {sorted(existing)})"
            )
        except Exception as e:
            self.logger().warning(f"Could not persist NL-restriction for {coin}: {e}")

    def _get_executor_info(self, executor_id: str) -> Optional[ExecutorInfo]:
        """
        Get executor info by ID

        Args:
            executor_id: Executor ID to look up

        Returns:
            ExecutorInfo if found, None otherwise
        """
        if not executor_id:
            return None
        return next(
            (e for e in self.executors_info if e.id == executor_id),
            None
        )

    def _is_executor_actually_active(self) -> bool:
        """
        Check if the tracked executor is actually active

        Returns:
            True if executor exists and is active
        """
        if not self.active_executor_id:
            return False

        # Check if executor exists in executors_info
        active_executor = next(
            (e for e in self.executors_info
             if e.id == self.active_executor_id and e.is_active),
            None
        )

        if not active_executor:
            # BUG FIX: Add grace period - newly created executors need time to appear in executors_info
            # Check if this executor was just created (within last 30 seconds)
            if not hasattr(self, '_executor_creation_times'):
                self._executor_creation_times = {}

            current_time = self.market_data_provider.time()
            creation_time = self._executor_creation_times.get(self.active_executor_id)

            if creation_time:
                time_since_creation = current_time - creation_time
                if time_since_creation < 30:  # 30 second grace period
                    self.logger().debug(
                        f"⏳ Executor {self.active_executor_id[:8]}... created {time_since_creation:.1f}s ago - "
                        f"waiting for orchestrator sync (grace period: 30s)"
                    )
                    return True  # Assume it's still active during grace period
            # Executor doesn't exist or is not active - check why it failed
            failed_executor = self._get_executor_info(self.active_executor_id)
            if failed_executor is None:
                self.logger().warning(
                    "Executor %s is temporarily absent from executors_info; "
                    "treating ownership as conservatively active",
                    self.active_executor_id[:8],
                )
                return True

            # CRITICAL: Check for NL-restriction errors FIRST (immediate blacklist, no retry)
            # Note: Check custom_info for nl_restricted flag set by executor
            if failed_executor and failed_executor.custom_info.get('nl_restricted'):
                restricted_coin = failed_executor.custom_info.get('nl_restricted_coin') or self.active_coin
                if restricted_coin:
                    self.logger().warning(
                        f"\ud83d\udeab NL-RESTRICTION DETECTED: {restricted_coin} is restricted for NL accounts\\n"
                        f"   \u2192 AUTO-BLACKLISTING immediately to prevent retries"
                    )
                    # Add to auto-blacklist (runtime)
                    self.auto_blacklisted_coins.add(restricted_coin)
                    # Persist to disk so this coin is skipped on every future restart
                    self._save_persistent_nl_restriction(restricted_coin)
                    # Reset error counter (not needed for NL-restrictions, but clean up)
                    if restricted_coin in self.coin_error_count:
                        del self.coin_error_count[restricted_coin]
                    # Clear state and continue to next coin
                    self.active_coin = None
                    self.active_executor_id = None
                    self.global_risk_manager.reset_exposure()
                    return

            # Track errors for this coin (for automatic blacklisting)
            # BUT: Skip 0-fill EARLY_STOP — these are controller-initiated stops
            # (e.g., coin disqualification), NOT actual coin/exchange errors.
            is_zero_fill_early_stop = False
            if failed_executor and not failed_executor.is_active:
                close_type_val = failed_executor.close_type
                filled_quote = failed_executor.filled_amount_quote or Decimal("0")
                if isinstance(filled_quote, str):
                    filled_quote = Decimal(filled_quote)
                # CloseType.EARLY_STOP = 5
                is_early_stop = (
                    str(close_type_val) == "CloseType.EARLY_STOP"
                    or str(close_type_val) == "5"
                    or (hasattr(close_type_val, 'value') and close_type_val.value == 5)
                )
                is_zero_fill_early_stop = is_early_stop and filled_quote == Decimal("0")

            if self.active_coin and not is_zero_fill_early_stop:
                if self.active_coin not in self.coin_error_count:
                    self.coin_error_count[self.active_coin] = 0
                self.coin_error_count[self.active_coin] += 1

                # Auto-blacklist if too many errors
                if self.coin_error_count[self.active_coin] >= self.max_errors_per_coin:
                    if self.active_coin not in self.auto_blacklisted_coins:
                        self.auto_blacklisted_coins.add(self.active_coin)
                        self.logger().critical(
                            f"🚨 AUTO-BLACKLIST: {self.active_coin} has {self.coin_error_count[self.active_coin]} errors "  # noqa: E501
                            f"(threshold: {self.max_errors_per_coin}) - adding to blacklist to prevent loops"
                        )
                        # Also add to config blacklist if possible (persistent)
                        if hasattr(self.config, 'blacklist'):
                            if self.config.blacklist is None:
                                self.config.blacklist = []
                            if self.active_coin not in self.config.blacklist:
                                self.config.blacklist.append(self.active_coin)
                                self.logger().info(f"✅ Added {self.active_coin} to persistent blacklist")
            elif self.active_coin and is_zero_fill_early_stop:
                self.logger().debug(
                    f"📋 {self.active_coin}: 0-fill EARLY_STOP — not counting as coin error"
                )

            # Check if executor failed due to insufficient balance OR stop-loss
            if failed_executor and not failed_executor.is_active:
                close_type = str(failed_executor.close_type) if failed_executor.close_type else ""
                close_type_str = close_type.upper()

                # Check for insufficient balance indicators
                is_insufficient_balance = (
                    'INSUFFICIENT_BALANCE' in close_type_str
                    or 'INSUFFICIENT' in close_type_str
                    or ('BALANCE' in close_type_str and 'NOT ENOUGH' in close_type_str)
                    or 'budget' in close_type.lower()
                    or 'Not enough budget' in close_type
                )

                # Check for stop-loss trigger
                is_stop_loss = 'STOP_LOSS' in close_type_str

                if is_insufficient_balance:
                    # Executor failed due to insufficient balance - set cooldown
                    if self.active_coin:
                        self.logger().warning(
                            f"⚠️  Executor {self.active_executor_id[:8]}... failed due to insufficient balance "
                            f"(close_type: {close_type}). Setting 5-minute cooldown for {self.active_coin} before retry."  # noqa: E501
                        )
                        # Set cooldown: don't retry this coin for 5 minutes
                        self.last_insufficient_balance_time[self.active_coin] = self.market_data_provider.time()
                elif is_stop_loss:
                    # 🔧 CRITICAL FIX: Stop-loss triggered - set switch cooldown to prevent immediate re-entry
                    current_time = self.market_data_provider.time()
                    self.last_switch_time = current_time
                    if self.active_coin:
                        self.logger().critical(
                            f"🛑 STOP-LOSS EXIT: {self.active_coin} executor stopped due to stop-loss. "
                            f"Setting switch cooldown ({self.config.min_switch_interval_seconds}s) to prevent immediate re-entry."
                        )
                else:
                    # Log other failure reasons for debugging
                    self.logger().debug(
                        f"Executor {self.active_executor_id[:8]}... failed with close_type: {close_type}"
                    )

            self.logger().warning(
                "Tracked executor %s is inactive; terminal cleanup uses the "
                "confirmed-close/reconciliation path",
                self.active_executor_id[:8],
            )
            return False

        return True

    def _should_bypass_grace_period(self, executor_info: ExecutorInfo, trading_pair: str) -> tuple[bool, str]:
        """
        Task 2.2: Check if grace period should be bypassed for immediate rotation/exit

        Args:
            executor_info: Executor to check
            trading_pair: Trading pair (e.g., "BTC-EUR")

        Returns:
            (should_bypass, reason) tuple
        """
        # Check 1: Executor in error state (always allowed — real error)
        if getattr(self.config, 'grace_bypass_on_executor_error', True):
            if executor_info and not executor_info.is_active:
                close_type = str(executor_info.close_type) if executor_info.close_type else ""
                if 'FAILED' in close_type or 'ERROR' in close_type or 'INSUFFICIENT_BALANCE' in close_type:
                    return True, f"executor error: {close_type}"

        # Check 2: Stop-loss hit (always allowed — risk event)
        if getattr(self.config, 'grace_bypass_on_sl_hit', True):
            if executor_info and executor_info.custom_info:
                sl_hit = executor_info.custom_info.get('stop_loss_hit', False)
                if sl_hit:
                    return True, "stop-loss triggered"

        # === MINIMUM AGE GUARD ===
        # Checks 3-5 are "soft" bypasses (better opportunity, regime change, etc.)
        # They must NOT fire on young executors to prevent the EARLY_STOP cascade
        # where executors are created and killed within seconds.
        min_bypass_age = getattr(self.config, 'min_bypass_age_seconds', 120)
        if executor_info and min_bypass_age > 0:
            current_time = self.market_data_provider.time()
            executor_age = current_time - executor_info.timestamp
            if executor_age < min_bypass_age:
                self.logger().debug(
                    f"🛡️ YOUNG EXECUTOR PROTECTED: {trading_pair} is only "
                    f"{executor_age:.0f}s old (min_bypass_age={min_bypass_age}s) — "
                    f"blocking soft grace bypasses"
                )
                return False, ""

        # Check 3: Regime flip (BULL→BEAR or vice versa)
        if getattr(self.config, 'grace_bypass_on_regime_flip', True):
            if hasattr(self, 'market_regime_filter') and self.market_regime_filter:
                entry_regime = executor_info.custom_info.get('entry_regime') if executor_info and executor_info.custom_info else None
                current_regime = self.market_regime_filter.get_current_regime()

                # Extreme flip: BULL→BEAR or BEAR→BULL
                if entry_regime and current_regime:
                    if (entry_regime == 'BULL' and current_regime == 'BEAR') or \
                       (entry_regime == 'BEAR' and current_regime == 'BULL'):
                        return True, f"regime flip: {entry_regime}→{current_regime}"

        # Check 4: Slot pressure (all slots full + better opportunity)
        if getattr(self.config, 'grace_bypass_on_slot_pressure', True):
            # Check if all slots are full
            active_count = len([e for e in self.executors_info if e.is_active])
            max_grids = getattr(self.config, 'max_simultaneous_coins', 2)
            if active_count >= max_grids:
                return True, f"slot pressure ({active_count}/{max_grids} full)"

        # Check 5: Stale/unavailable market data
        if getattr(self.config, 'grace_bypass_on_stale_data', True):
            # Check if market data provider marks this symbol as stale
            if hasattr(self.market_data_provider, '_stale_symbols'):
                if trading_pair in self.market_data_provider._stale_symbols:
                    return True, "stale market data"

            # Also check if we can't get current price
            try:
                current_price = self.connector.get_mid_price(trading_pair)
                if current_price is None or current_price <= 0:
                    return True, "no price data available"
            except Exception:
                return True, "market data error"

        return False, ""

    def _can_safely_close_position(self, trading_pair: str, executor_info: ExecutorInfo) -> tuple[bool, str]:
        """
        Task 2.3: Pre-close validation to prevent FAILED closes and dust issues

        Args:
            trading_pair: Trading pair (e.g., "BTC-EUR")
            executor_info: Executor information

        Returns:
            (can_close, reason) tuple
        """
        try:
            connector = getattr(self, "connector", None)
            if connector is None:
                connector = getattr(self, "connectors", {}).get(self.config.connector_name)
            if connector is None:
                return False, "No connector available for pre-close validation"

            # Extract base asset from trading pair (e.g., "BTC" from "BTC-EUR")
            base_asset = trading_pair.split("-")[0]

            # Get actual exchange balance (NOT bot's tracked balance)
            try:
                actual_balance = connector.get_balance(base_asset)
            except Exception as e:
                return False, f"Can't query balance: {e}"
            if hasattr(actual_balance, "__await__"):
                try:
                    actual_balance.close()
                except Exception:
                    pass
                return True, "Validation skipped: async balance unavailable"
            try:
                actual_balance = Decimal(str(actual_balance))
            except Exception:
                return True, "Validation skipped: exchange balance unavailable"

            # Get exchange trading rules (min order size varies per pair!)
            try:
                trading_rule = connector.trading_rules.get(trading_pair)
                if not trading_rule:
                    return False, f"No trading rules found for {trading_pair}"

                min_order_size = trading_rule.min_order_size
                # Keep compatibility with legacy rule adapters used by pre-close validation;
                # current Hummingbot TradingRule instances expose min_notional_size.
                min_notional = getattr(trading_rule, "min_notional", None)
                if min_notional is None:
                    min_notional = getattr(trading_rule, "min_notional_size", Decimal("0"))
                try:
                    min_order_size = Decimal(str(min_order_size))
                    min_notional = Decimal(str(min_notional))
                except Exception:
                    return True, "Validation skipped: trading rule limits unavailable"
            except Exception as e:
                return False, f"Can't get trading rules: {e}"

            # Check 1: Do we have enough tokens to place close order?
            if actual_balance < min_order_size:
                mid_for_value = connector.get_mid_price(trading_pair) if hasattr(connector, "get_mid_price") else None
                value_eur = actual_balance * mid_for_value if mid_for_value else Decimal("0")
                return False, f"Dust: {actual_balance:.8f} {base_asset} < min {min_order_size:.8f} (€{value_eur:.2f})"

            # Check 2: Is value > min notional?
            mid_price = connector.get_mid_price(trading_pair) if hasattr(connector, "get_mid_price") else None
            if mid_price is None or mid_price <= 0:
                return False, "No price data available"

            order_value = actual_balance * mid_price
            if order_value < min_notional:
                return False, f"Below min notional: €{order_value:.2f} < €{min_notional:.2f}"

            # Check 3: Verify position size matches executor tracking
            if executor_info and executor_info.custom_info:
                tracked_position = executor_info.custom_info.get('position_size_base', Decimal("0"))
                if tracked_position > 0:
                    # Allow 1% tolerance for rounding
                    diff_pct = abs(actual_balance - tracked_position) / tracked_position
                    if diff_pct > Decimal("0.01"):
                        self.logger().warning(
                            f"⚠️ Position mismatch for {trading_pair}: "
                            f"exchange={actual_balance:.8f}, tracked={tracked_position:.8f} "
                            f"(diff={diff_pct * 100:.2f}%)"
                        )

            return True, "OK"

        except Exception as e:
            self.logger().error(f"Error in pre-close validation for {trading_pair}: {e}")
            return False, f"Validation error: {e}"

    def _clear_position_tracking_after_confirmed_close(
        self,
        trading_pair: Optional[str],
        executor_id: Optional[str],
        reason: str = "confirmed_close",
    ) -> bool:
        """Clear entry/exposure only after the executor is confirmed closed."""
        if not trading_pair:
            return True
        tracked_executor_id = self.active_coins.get(trading_pair)
        if (
            tracked_executor_id is None
            and self.active_coin == trading_pair
            and self.active_executor_id
        ):
            tracked_executor_id = self.active_executor_id
        if (
            tracked_executor_id is None
            and reason == "reconciled_executor_absent"
            and trading_pair in self.current_exposure_per_coin
        ):
            tracked_executor_id = executor_id
        if not executor_id or tracked_executor_id != executor_id:
            self.logger().debug(
                "[CLOSE_OWNERSHIP] pair=%s ignored executor_id=%s current=%s",
                trading_pair,
                executor_id,
                tracked_executor_id,
            )
            return True

        if trading_pair in self.current_exposure_per_coin:
            exposure = self.current_exposure_per_coin[trading_pair]
            try:
                self._update_exposure_tracking(trading_pair, -exposure)
            except Exception as exc:
                if reason != "reconciled_executor_absent":
                    pending = getattr(self, "_pending_position_cleanups", None)
                    if pending is None:
                        pending = self._pending_position_cleanups = {}
                    pending[trading_pair] = executor_id
                self.logger().warning(
                    "[EXPOSURE_RETAINED] pair=%s reason=%s detail=%s",
                    trading_pair,
                    reason,
                    exc,
                )
                return False
            self.logger().info(
                f"📊 Cleared exposure tracking for {trading_pair} after confirmed close "
                f"(was €{exposure:.2f}, reason={reason})"
            )

        if trading_pair in self.entry_prices:
            entry_price = self.entry_prices[trading_pair]
            del self.entry_prices[trading_pair]
            entry_price_store = getattr(self, "entry_price_store", None)
            if entry_price_store and reason != "create_persistence_failed":
                try:
                    entry_price_store.delete(trading_pair)
                except Exception:
                    pass
            self.logger().info(
                f"📌 Cleared entry price tracking for {trading_pair} after confirmed close "
                f"(was €{entry_price:.4f}, reason={reason})"
            )

        released_reservation = None
        if hasattr(self, 'budget_allocator'):
            released_reservation = self.budget_allocator.release(tracked_executor_id)
        self.active_coins.pop(trading_pair, None)
        self.logger().info(
            f"📊 Removed {trading_pair} from active_coins after confirmed close: "
            f"{list(self.active_coins.keys())}"
        )

        bucket_snapshot = None
        try:
            bucket_tracker = getattr(self, "bucket_tracker", None)
            if bucket_tracker:
                bucket_snapshot = bucket_tracker.bucket_snapshot(trading_pair)
                bucket_tracker.clear_coin(trading_pair)
        except Exception as _bte:
            self.logger().warning(f"⚠️  Bucket tracker clear_coin failed: {_bte}")
        unrestored = getattr(self, "_unrestored_bucket_reservations", None)
        if unrestored is not None:
            unrestored.pop(trading_pair, None)
        if released_reservation is not None and self._cap_aware_reservation_enabled():
            remaining_bucket_exposure = 0.0
            if bucket_snapshot:
                try:
                    from multi_coin_grid_pro.core.risk_buckets import CoinBucket

                    remaining_bucket_exposure = self.bucket_tracker.get_bucket_total(
                        CoinBucket(bucket_snapshot["bucket"])
                    )
                except Exception:
                    remaining_bucket_exposure = 0.0
            self.logger().info(
                "[CAP_AWARE_RELEASED] symbol=%s executor_id=%s "
                "released_reservation=%s remaining_bucket_exposure=%s",
                trading_pair,
                executor_id,
                released_reservation,
                remaining_bucket_exposure,
            )

        price_history = getattr(self, "price_history_for_volatility", {})
        if trading_pair in price_history:
            del price_history[trading_pair]
            self.logger().debug(f"🧹 Cleaned up price history for {trading_pair}")

        if self.active_coin == trading_pair and (executor_id is None or self.active_executor_id == executor_id):
            self.active_coin = None
            self.active_executor_id = None
            self._active_executor_notional = Decimal("0")

        if executor_id and getattr(self, "_pending_pair_exit", None) == (trading_pair, executor_id):
            self._pending_pair_exit = None
            self.logger().info("[PAIR_BREAKER] close confirmed pair=%s reason=%s", trading_pair, reason)
        pending = getattr(self, "_pending_position_cleanups", None)
        if pending is not None:
            pending.pop(trading_pair, None)
        return True

    def _retry_pending_position_cleanups(self) -> None:
        pending = getattr(self, "_pending_position_cleanups", None)
        if not pending:
            return
        for trading_pair, executor_id in list(pending.items()):
            if self._clear_position_tracking_after_confirmed_close(
                trading_pair,
                executor_id,
                reason="retry_confirmed_close",
            ):
                self.risk_manager.release_allocation(trading_pair)

    def _fee_aware_non_emergency_exit_allowed(
        self,
        trading_pair: str,
        executor_info: Optional[ExecutorInfo],
        current_price: Decimal,
        proposed_close_reason: str,
    ) -> bool:
        """
        Prevent trend/max-hold rotation exits from selling below fee-aware
        break-even. Emergency exits deliberately bypass this guard.
        """
        emergency_reasons = {"emergency_exit", "hard_stop_exit", "stop_loss"}
        fee_cfg = getattr(self.config, 'fee_aware_filter', {}) or {}
        taker_fee_pct = Decimal(str(fee_cfg.get('taker_fee_pct', 0.35)))
        expected_exit_fee_rate = taker_fee_pct / Decimal("100")

        if proposed_close_reason in emergency_reasons:
            self.logger().warning(
                f"🧮 FEE_AWARE_EXIT_CHECK controller: avg_entry=0, break_even=0, "
                f"expected_exit_fee=0, current_price={current_price:.10f}, "
                f"proposed_close_reason={proposed_close_reason}, allowed=True emergency_bypass=True"
            )
            return True

        if executor_info is None or not executor_info.custom_info:
            self.logger().warning(
                f"🧮 FEE_AWARE_EXIT_CHECK controller: missing executor state for {trading_pair}; "
                f"proposed_close_reason={proposed_close_reason}, allowed=True"
            )
            return True

        custom_info = executor_info.custom_info
        avg_entry = Decimal(str(
            custom_info.get("break_even_price")
            or custom_info.get("entry_price")
            or self.entry_prices.get(trading_pair, Decimal("0"))
        ))
        position_size_quote = Decimal(str(custom_info.get("position_size_quote", Decimal("0"))))
        position_fees_quote = Decimal(str(custom_info.get("position_fees_quote", Decimal("0"))))

        if avg_entry <= Decimal("0") or position_size_quote <= Decimal("0"):
            self.logger().info(
                f"🧮 FEE_AWARE_EXIT_CHECK controller: avg_entry={avg_entry:.10f}, "
                f"break_even=0, expected_exit_fee=0, current_price={current_price:.10f}, "
                f"proposed_close_reason={proposed_close_reason}, allowed=True no_open_position=True"
            )
            return True

        position_size_base = position_size_quote / avg_entry
        decision = fee_aware_exit_decision(
            side="BUY",
            avg_entry=avg_entry,
            position_size_base=position_size_base,
            buy_fees_quote=position_fees_quote,
            current_price=current_price,
            expected_exit_fee_rate=expected_exit_fee_rate,
        )

        log_payload = (
            f"avg_entry={decision.avg_entry:.10f}, "
            f"break_even={decision.break_even:.10f}, "
            f"expected_exit_fee={decision.expected_exit_fee:.8f}, "
            f"current_price={current_price:.10f}, "
            f"proposed_close_reason={proposed_close_reason}, "
            f"allowed={decision.allowed}"
        )
        if decision.allowed:
            self.logger().info(f"🧮 FEE_AWARE_EXIT_CHECK controller: {log_payload}")
        else:
            self.logger().warning(f"🛡️ FEE_AWARE_EXIT_BLOCKED controller: {log_payload}")
        return decision.allowed

    def _pair_breaker_enabled(self) -> bool:
        return False

    def _breaker_sample(self, price: float, now: float) -> Optional[dict]:
        return None

    def _pair_breaker_duration(self, history: list, now: float) -> Tuple[int, str]:
        return 0, "global_policy"

    def _pair_exit_pending(self) -> bool:
        return getattr(self, "_pending_pair_exit", None) is not None

    def _blocked_pairs(self) -> set:
        if not getattr(self, "_pair_blocks", None):
            return set()
        now = self.market_data_provider.time()
        self._pair_blocks = {pair: end for pair, end in self._pair_blocks.items() if end > now}
        return set(self._pair_blocks)

    def _breaker_status(self) -> str:
        parts = []
        if getattr(self, "circuit_breaker_active", False):
            parts.append("GLOBAL manual reset required " + getattr(self, "_breaker_reason", ""))
        if self._pair_exit_pending():
            parts.append(f"EXIT_PENDING {self._pending_pair_exit[0]}")
        for pair in sorted(self._blocked_pairs()):
            remaining = self._pair_blocks[pair] - self.market_data_provider.time()
            parts.append(f"PAIR {pair} {max(0, remaining):.0f}s left")
        return " | ".join(parts) or "clear"

    def _finalize_stop_action_events(self, actions: list) -> None:
        """Emit deferred exit telemetry only for winning coalesced stop actions."""
        if not self.event_logger:
            return
        for action in actions:
            event = getattr(action, "stop_event", None)
            if not isinstance(event, dict):
                continue
            try:
                self.event_logger.emit_gate_denied(**event)
            except Exception as exc:
                self.logger().debug("Failed to emit finalized stop event: %s", exc)

    def _request_breaker_exit(self, actions: list) -> None:
        """Use the existing emergency path. Missing executor info never confirms an exit."""
        target = (self.active_coin, self.active_executor_id)
        if self._pair_exit_pending() and self._pending_pair_exit != target:
            return
        executor = next((e for e in self.executors_info if e.id == self.active_executor_id), None)
        if executor is None or not executor.is_active:
            return
        if getattr(getattr(executor, "status", None), "name", None) == "SHUTTING_DOWN":
            return
        controller_id = getattr(self.config, "id", None) or getattr(
            self.config, "controller_name", "multi_coin_grid"
        )
        if isinstance(actions, CoalescedExecutorActions) and actions.has_at_least_priority(
            controller_id, self.active_executor_id, EarlyStopReason.EMERGENCY_EXIT
        ):
            return
        stop = self._create_stop_action(emergency=True, stop_reason="circuit_breaker")
        if stop:
            actions.append(stop)

    def _try_pair_break(self, history: list, now: float, move: float) -> bool:
        try:
            duration, reason = self._pair_breaker_duration(history, now)
        except Exception as exc:
            duration, reason = 0, f"invalid_evidence:{type(exc).__name__}"
        if not duration or not self.active_executor_id:
            self._breaker_reason = f"{self.active_coin} range={move:.2f}% {reason}"
            return False
        self._pending_pair_exit = (self.active_coin, self.active_executor_id)
        self._last_pair_break_at = now
        self._pair_blocks[self.active_coin] = max(now + duration, self._pair_blocks.get(self.active_coin, 0))
        self.logger().critical("[PAIR_BREAKER] pair=%s range=%.2f%% until=%.3f reason=%s",
                               self.active_coin, move, self._pair_blocks[self.active_coin], reason)
        return True

    def _monitor_stop_loss_and_volatility(self) -> None:
        """
        Phase 1.1 & 1.2: Monitor stop-loss and volatility for active executor

        - Checks if stop-loss was triggered (via executor status)
        - Monitors volatility for circuit breaker
        - Logs stop-loss events
        """
        if not self.active_coin:
            return

        try:
            # Get current price for active coin
            trend = self.trend_calculator.get_trend(self.active_coin)
            if not trend:
                return

            current_price = Decimal(str(trend.current_price))
            current_time = self.market_data_provider.time()

            # Phase 1.1: Check stop-loss status
            entry_price = self.entry_prices.get(self.active_coin)
            if entry_price and self.config.stop_loss_pct is not None:
                # Calculate current loss percentage
                loss_pct = float((current_price - entry_price) / entry_price * 100)
                stop_loss_price = entry_price * (Decimal('1') - self.config.stop_loss_pct)

                # Check if executor was stopped due to stop-loss
                executor = next(
                    (e for e in self.executors_info if e.id == self.active_executor_id),
                    None
                )

                if executor and not executor.is_active:
                    # Executor stopped - check if it was due to stop-loss
                    if executor.close_type and 'STOP_LOSS' in str(executor.close_type):
                        if self.active_coin not in self.stop_loss_triggered:
                            self.stop_loss_triggered[self.active_coin] = current_time
                            self.logger().critical(
                                f"🛑 STOP-LOSS TRIGGERED for {self.active_coin}!\n"
                                f"   Entry Price: €{entry_price:.4f}\n"
                                f"   Stop Price: €{stop_loss_price:.4f}\n"
                                f"   Current Price: €{current_price:.4f}\n"
                                f"   Loss: {loss_pct:.2f}%\n"
                                f"   Executor stopped - clearing position"
                            )
                            # Clear entry price tracking
                            if self.active_coin in self.entry_prices:
                                del self.entry_prices[self.active_coin]
                                # T1-K4: Remove from SQLite
                                if self.entry_price_store:
                                    try:
                                        self.entry_price_store.delete(self.active_coin)
                                    except Exception:
                                        pass

                            # T1-K3: Blacklist coin after stop-loss
                            self._add_to_blacklist(
                                self.active_coin,
                                "T1-K3:stop_loss",
                                current_time,
                            )

                # Log stop-loss proximity warning
                if loss_pct <= -float(self.config.stop_loss_pct) * 50:  # 50% of stop-loss threshold
                    self.logger().warning(
                        f"⚠️  Stop-loss proximity: {self.active_coin} at {loss_pct:.2f}% "
                        f"(stop-loss: {float(self.config.stop_loss_pct) * 100:.1f}%)"
                    )

            # Phase 1.2: Monitor volatility for circuit breaker
            # Track price history for volatility calculation
            if self.active_coin not in self.price_history_for_volatility:
                self.price_history_for_volatility[self.active_coin] = []

            # Add current price to history
            sample: Dict[str, Any] = {'price': float(current_price), 'timestamp': current_time}
            try:
                market = self._breaker_sample(float(current_price), current_time)
                if market is not None:
                    sample['market'] = market
            except Exception as exc:
                # Evidence is optional. Its absence must never suppress the original breaker.
                self.logger().warning("[PAIR_BREAKER] evidence unavailable: %s", type(exc).__name__)
            self.price_history_for_volatility[self.active_coin].append(sample)

            # Remove old data points (keep only last 60 seconds)
            cutoff_time = current_time - self.circuit_breaker_window_seconds
            self.price_history_for_volatility[self.active_coin] = [
                p for p in self.price_history_for_volatility[self.active_coin]
                if p['timestamp'] > cutoff_time
            ]

            # Calculate volatility if we have enough data points
            price_history = self.price_history_for_volatility[self.active_coin]
            if len(price_history) >= 2:
                prices = [p['price'] for p in price_history]
                min_price = min(prices)
                max_price = max(prices)

                # Calculate percentage change
                if min_price > 0:
                    volatility_pct = ((max_price - min_price) / min_price) * 100

                    # Check if volatility exceeds threshold
                    if volatility_pct >= self.circuit_breaker_threshold_pct:
                        if not self.circuit_breaker_active:
                            if self._try_pair_break(price_history, current_time, volatility_pct):
                                return
                            self.circuit_breaker_active = True
                            self.circuit_breaker_triggered_at = current_time
                            self.logger().critical("[GLOBAL_BREAKER] %s", self._breaker_reason)
                            self.logger().critical(
                                f"🛑 CIRCUIT BREAKER TRIGGERED!\n"
                                f"   Coin: {self.active_coin}\n"
                                f"   Volatility: {volatility_pct:.2f}% in {self.circuit_breaker_window_seconds}s\n"
                                f"   Threshold: {self.circuit_breaker_threshold_pct}%\n"
                                f"   Price Range: €{min_price:.4f} - €{max_price:.4f}\n"
                                f"   Trading PAUSED - Manual resume required"
                            )
                    else:
                        # Volatility normalized - check if we should auto-resume
                        # (For now, manual resume only - can add auto-resume later)
                        pass

        except Exception as e:
            self.logger().error(f"❌ Error in stop-loss/volatility monitoring: {e}")
            import traceback
            self.logger().error(traceback.format_exc())

    def reset_circuit_breaker(self) -> None:
        """
        Phase 1.2: Manually reset circuit breaker to resume trading

        Call this method to resume trading after circuit breaker was triggered.
        """
        if self.circuit_breaker_active:
            self.circuit_breaker_active = False
            self.circuit_breaker_triggered_at = None
            # Clear volatility history
            self.price_history_for_volatility.clear()
            self.logger().info("✅ Circuit breaker RESET - Trading resumed")
        else:
            self.logger().info("ℹ️  Circuit breaker not active - no reset needed")

    def reset_api_errors(self) -> None:
        """
        Phase 1.3: Manually reset API error pause to resume trading

        Call this method to resume trading after API errors were paused.
        """
        if self.api_error_paused:
            self.api_error_paused = False
            self.api_error_paused_at = None
            self.consecutive_api_errors = 0
            self.api_error_backoff_seconds = 1.0
            self.logger().info("✅ API error pause RESET - Trading resumed")
        else:
            self.logger().info("ℹ️  API errors not paused - no reset needed")

    # ==============================================================================
    # STORY A2: SESSION BLACKLIST & ANTI-FLIPFLOP
    # ==============================================================================

    def _is_blacklisted(self, symbol: str, now: float) -> bool:
        """
        Check if symbol is currently blacklisted (Story A2)

        Args:
            symbol: Trading pair (e.g., 'BTC-EUR')
            now: Current timestamp

        Returns:
            True if blacklisted and not expired, False otherwise
        """
        if symbol not in self.session_blacklist:
            return False

        expiry_time = self.session_blacklist[symbol]
        return now < expiry_time

    def _add_to_blacklist(self, symbol: str, reason: str, now: float,
                          duration_override: Optional[float] = None) -> None:
        """
        Add symbol to session blacklist (Story A2)

        Args:
            symbol: Trading pair to blacklist
            reason: Reason for blacklisting (e.g., 'NO_FILL_TIMEOUT')
            now: Current timestamp
            duration_override: If set, use this duration instead of config default
        """
        # Get blacklist duration from config (default 30 min = 1800 sec)
        if duration_override is not None:
            blacklist_duration = duration_override
        else:
            blacklist_duration = getattr(self.config, 'blacklist_after_timeout_sec', 1800)

        # If duration is 0, blacklisting is disabled
        if blacklist_duration <= 0:
            self.logger().debug(f"Story A2: Blacklisting disabled (duration=0), skipping {symbol}")
            return

        expiry_time = now + blacklist_duration
        self.session_blacklist[symbol] = expiry_time

        expiry_datetime = datetime.fromtimestamp(expiry_time).strftime('%H:%M:%S')
        self.logger().info(
            f"🚫 BLACKLIST_ADD | Story A2: {symbol} blacklisted until {expiry_datetime} "
            f"({blacklist_duration / 60:.0f}m) | Reason: {reason}"
        )

    def _purge_expired_blacklist(self, now: float) -> None:
        """
        Remove expired entries from session blacklist (Story A2)

        Args:
            now: Current timestamp
        """
        expired = [sym for sym, expiry in self.session_blacklist.items() if now >= expiry]

        for symbol in expired:
            del self.session_blacklist[symbol]
            self.logger().info(f"✅ BLACKLIST_EXPIRE | Story A2: {symbol} blacklist expired - now selectable")

    def _get_blacklist_info(self, symbol: str, now: float) -> Optional[str]:
        """
        Get blacklist expiry info for a symbol (for logging)

        Args:
            symbol: Trading pair
            now: Current timestamp

        Returns:
            Formatted string with expiry info, or None if not blacklisted
        """
        if symbol not in self.session_blacklist:
            return None

        expiry_time = self.session_blacklist[symbol]
        if now >= expiry_time:
            return None

        remaining_sec = int(expiry_time - now)
        expiry_datetime = datetime.fromtimestamp(expiry_time).strftime('%H:%M:%S')
        return f"expires in {remaining_sec // 60}m at {expiry_datetime}"

    # ==========================================================================
    # T1-K2: KILL SWITCH — STOP ALL ACTIVE EXECUTORS
    # ==========================================================================

    async def _kill_switch_stop_all_executors(self) -> None:
        """
        Emergency stop: issue StopExecutorAction for every active executor.

        Called when RiskGuardV2.check_limits() returns False or errors.
        Without this, the old code only skipped the current tick — active
        executors (open grids, open orders) kept running indefinitely.
        """
        if not hasattr(self, '_kill_switch_actions_sent'):
            self._kill_switch_actions_sent = False

        # Only send stop actions once per kill-switch activation
        if self._kill_switch_actions_sent:
            return

        controller_id = getattr(self.config, 'id', None) or getattr(
            self.config, 'controller_name', 'multi_coin_grid'
        )

        stop_count = 0
        for executor in self.executors_info:
            if executor.is_active:
                try:
                    stop_action = StopExecutorAction(
                        controller_id=controller_id,
                        executor_id=executor.id,
                        keep_position=False,  # Close positions, don't leave them open
                    )
                    self.executors_update_event.set()
                    # Use the executor handler to process the stop action
                    if hasattr(self, 'executor_orchestrator'):
                        self.executor_orchestrator.execute_action(stop_action)
                    stop_count += 1
                    tp = getattr(
                        getattr(executor, "config", None), "trading_pair", "?"
                    )
                    self.logger().critical(
                        f"🛑 T1-K2: Stopping executor {executor.id[:8]}... "
                        f"({tp}) — kill switch"
                    )
                except Exception as e:
                    self.logger().error(
                        f"T1-K2: Failed to stop executor {executor.id[:8]}...: {e}"
                    )

        self._kill_switch_actions_sent = True

        summary = self.pnl_tracker_v2.get_summary()
        msg = (
            f"🚨 KILL SWITCH: Stopped {stop_count} active executors.\n"
            f"   Daily PnL: {summary['daily_pnl_pct']:.2f}%\n"
            f"   Realized: €{summary['realized_pnl']:+.2f}\n"
            f"   Equity: €{summary['equity']:.2f}"
        )
        self.logger().critical(msg)
        if hasattr(self, 'telegram_alerter'):
            self.telegram_alerter.critical(msg)

    def enqueue_realised_executor(self, executor_info) -> None:
        """Hand over a closed executor for realised-PnL processing (FIX-002).

        Called by the strategy from ``store_actions_proposal()``, at the only
        moment that is both deterministic and still has the executor in hand:
        immediately before the orchestrator writes it to the database and drops
        it from ``active_executors``.

        Delivery is idempotent. The durable ledger decides whether the executor
        is actually processed, so enqueuing the same executor repeatedly - or
        after a restart - is harmless.
        """
        if executor_info is None:
            return
        executor_id = getattr(executor_info, "id", None)
        if not executor_id:
            return
        if any(getattr(e, "id", None) == executor_id for e in self._pending_realised_executors):
            return
        self._pending_realised_executors.append(executor_info)

    def _collect_realised_candidates(self) -> List:
        """Return closed executors whose realised PnL still needs propagating.

        Two sources, in order of reliability:

        1. ``_pending_realised_executors`` - explicitly handed over by the
           strategy. Deterministic.
        2. ``executors_info`` filtered on TERMINATED - the original path. It
           effectively never fires (see the comment at the call site) but is
           kept as a safety net against framework changes.

        The durable ledger is the gate: a candidate is only returned when the
        claim succeeds, which can happen exactly once per executor id across the
        lifetime of the ledger. On any ledger failure the candidate is skipped -
        failing closed, because a missed PnL update is recoverable while double
        counting a loss into the kill switch is not.
        """
        pending = self._pending_realised_executors
        self._pending_realised_executors = []

        seen_ids = {getattr(e, "id", None) for e in pending}
        fallback = [
            executor for executor in self.executors_info
            if getattr(executor, "status", None) == RunnableStatus.TERMINATED
            and getattr(executor, "id", None) not in seen_ids
        ]
        if fallback:
            self.logger().info(
                f"♻️ FIX-002 fallback: {len(fallback)} terminated executor(s) found in the snapshot"
            )

        claimed = []
        for executor in pending + fallback:
            executor_id = getattr(executor, "id", None)
            if not executor_id:
                continue
            if self.realised_pnl_ledger is None:
                # No durable ledger: fall back to the in-memory guard only.
                if executor_id not in self._realised_executors_tracked:
                    claimed.append(executor)
                continue
            if self.realised_pnl_ledger.claim(
                executor_id,
                controller_id=getattr(self.config, "id", None),
                trading_pair=getattr(getattr(executor, "config", None), "trading_pair", None),
                close_timestamp=getattr(executor, "close_timestamp", None),
                realised_pnl=getattr(executor, "net_pnl_quote", None),
            ):
                claimed.append(executor)
        return claimed

    def _sync_risk_state(self) -> None:
        """
        Synchronize realised PnL and cooldown information with the global risk manager.

        Memory cleanup moved to control_loop() for better frequency and comprehensive coverage.
        """
        now = self.market_data_provider.time()
        self._retry_pending_position_cleanups()

        # FIX-003: position/bucket/budget cleanup and realised PnL propagation
        # (FIX-002, below) share one collection call. Both concerns are "this
        # executor just closed, apply its one-time side effects", and both
        # failed identically before FIX-002: this loop iterated
        # self.executors_info filtered on TERMINATED, which effectively never
        # matched once closed_executors_buffer = 0 removed the executor from
        # active_executors within the same tick that published the snapshot.
        # FIX-002 fixed the PnL half by introducing an explicit hand-over
        # (_collect_realised_candidates); this cleanup half was left scanning
        # the same dead executors_info snapshot.
        #
        # Observed in production: Kraken USD bucket ILLIQUID stuck at 44.7%
        # for 7 days straight (2026-10-07 to 2026-10-14) with 0 active
        # executors, blocking every new entry. Affects every bot derived from
        # this controller (Kraken EUR/USD, Bitget spot/futures, OKX spot), all
        # of which share this one method.
        #
        # Gating both concerns on the same durable ledger claim is deliberate:
        # if we cannot confirm an executor's closure has been recorded, we
        # should not release its exposure either. Treating "unconfirmed" as
        # "still occupied" is the safe direction - a missed trading
        # opportunity, not an over-exposure.
        realised_candidates = self._collect_realised_candidates()
        release_current_allocation: Dict[str, bool] = {}

        # 🔧 CLEANUP: Remove terminated/failed executors from active_coins
        # This prevents "ghost actives" where bot thinks coin is active but it's not
        for executor in realised_candidates:
            status_name = getattr(getattr(executor, "status", None), "name", str(getattr(executor, "status", "")))
            if position_tracking_cleanup_allowed(status_name, executor.is_active):
                trading_pair = getattr(getattr(executor, "config", None), "trading_pair", None)
                current_owner = self.active_coins.get(trading_pair)
                if (
                    current_owner is None
                    and self.active_coin == trading_pair
                    and self.active_executor_id
                ):
                    current_owner = self.active_executor_id
                release_current_allocation[executor.id] = (
                    current_owner is None or current_owner == executor.id
                )
                cleanup_complete = self._clear_position_tracking_after_confirmed_close(
                    trading_pair=trading_pair,
                    executor_id=executor.id,
                    reason="executor_terminated",
                )
                release_current_allocation[executor.id] = (
                    release_current_allocation.get(executor.id, False)
                    and cleanup_complete
                )

        # FIX-002: Track realised PnL for closed executors exactly once.
        #
        # Reuses realised_candidates collected above for cleanup (FIX-003) -
        # _collect_realised_candidates() pops the pending hand-over queue and
        # consults the durable ledger, so it must only be called once per tick.
        # Candidates come from an explicit hand-over by the strategy, with the
        # old snapshot scan kept as a fallback. The durable ledger makes the
        # whole thing exactly-once regardless of which path delivered it.
        for executor in realised_candidates:
            if executor is not None:
                if executor.id not in self._realised_executors_tracked:
                    realised_pnl = Decimal(str(executor.net_pnl_quote))
                    trading_pair = getattr(getattr(executor, "config", None), "trading_pair", self.active_coin)

                    # ==============================================================
                    # PHANTOM_LOSS_FIX: When a grid executor closes as FAILED and
                    # the market-sell fill data was lost (Kraken timeout → amounts=0),
                    # net_pnl_quote = -(buy_total + fees) — a phantom -100% loss.
                    # The coins WERE sold (balance=0) but the fill wasn't recorded.
                    # Correct: only count recorded fees as the loss.
                    # ==============================================================
                    try:
                        from hummingbot.strategy_v2.models.executors import CloseType as _CT
                        if executor.close_type == _CT.FAILED:
                            ci = getattr(executor, "custom_info", {}) or {}
                            exec_buy = Decimal(str(ci.get("realized_buy_size_quote", 0)))
                            exec_sell = Decimal(str(ci.get("realized_sell_size_quote", 0)))
                            if exec_buy > 0 and exec_sell < exec_buy:
                                exec_fees = Decimal(str(ci.get("realized_fees_quote", 0)))
                                self.logger().warning(
                                    f"⚠️ PHANTOM_LOSS_FIX: {trading_pair} FAILED "
                                    f"buy={exec_buy:.2f} sell={exec_sell:.2f} "
                                    f"(reported={realised_pnl:.2f} → corrected={-exec_fees:.2f})"
                                )
                                realised_pnl = -exec_fees
                        try:
                            _exec_cfg = getattr(executor, "config", None)
                            _entry_price = float(getattr(_exec_cfg, "start_price", 0) or 0)
                            _exit_price = float(getattr(_exec_cfg, "end_price", 0) or 0)
                            _size_q = float(getattr(_exec_cfg, "total_amount_quote", 0) or 0)
                            if _entry_price > 0 and _exit_price > 0:
                                self.fill_monitor.record_fill(
                                    symbol=trading_pair,
                                    expected_price=_entry_price,
                                    actual_price=_exit_price,
                                    side="BUY",
                                    size_quote=_size_q,
                                    timestamp=time.time(),
                                )
                        except Exception as _e:
                            self.logger().warning(f"⚠️  Fill monitor record failed: {_e}")
                        # ─────────────────────────────────────────────────

                        # ==============================================================================
                        # STORY B2: WRITE EXECUTION AUDIT RECORD
                        # ==============================================================================
                        # Write audit trail for this completed execution
                        try:
                            # Determine close reason from close_type
                            from hummingbot.strategy_v2.models.executors import CloseType
                            close_type = executor.close_type

                            if close_type == CloseType.STOP_LOSS:
                                close_reason = "stop_loss"
                            elif close_type == CloseType.TAKE_PROFIT:
                                close_reason = "take_profit"
                            elif close_type == CloseType.NO_FILL_TIMEOUT:
                                close_reason = "no_fill_timeout"
                            elif close_type == CloseType.NO_PROGRESS_TIMEOUT:
                                close_reason = "no_progress_timeout"
                            elif close_type == CloseType.TIME_LIMIT:
                                close_reason = "time_limit"
                            elif hasattr(CloseType, 'HARD_CAP_TIME_LIMIT') and close_type == CloseType.HARD_CAP_TIME_LIMIT:
                                close_reason = "hard_cap_time_limit"
                            elif hasattr(CloseType, 'SWITCH') and close_type == CloseType.SWITCH:
                                close_reason = "switch"
                            else:
                                close_reason = str(close_type) if close_type else "manual"

                            # Determine exit type for cooldown routing (item 2)
                            from multi_coin_grid_pro.core.exit_types import ExitType as _ExitType
                            _timeout_types = {"no_fill_timeout", "no_progress_timeout", "time_limit", "hard_cap_time_limit", "switch"}
                            if close_reason == "stop_loss":
                                _determined_exit_type = _ExitType.STOP_LOSS
                            elif close_reason == "take_profit":
                                _determined_exit_type = _ExitType.TAKE_PROFIT
                            elif close_reason in _timeout_types and realised_pnl < 0:
                                _determined_exit_type = _ExitType.TREND_EXIT
                            elif realised_pnl < 0:
                                _r_unit = getattr(self.config, "r_unit_quote", 5.0)
                                _determined_exit_type = (
                                    _ExitType.STOP_LOSS
                                    if abs(float(realised_pnl)) >= _r_unit
                                    else _ExitType.SMALL_LOSS
                                )
                            elif realised_pnl >= 0:
                                _determined_exit_type = _ExitType.TAKE_PROFIT
                            else:
                                _determined_exit_type = _ExitType.UNKNOWN

                            # Create audit record from executor
                            audit = create_audit_from_executor(executor, close_reason)

                            # Write to JSONL file (audits/YYYY-MM-DD.jsonl)
                            writer = AuditWriter()
                            writer.write(audit)

                            # Throttled log to avoid spam (max 1 per 30s for "audit_written")
                            if should_log("audit_written", interval_sec=30):
                                slog = StructuredLogger(self.logger())
                                slog.info(
                                    "AUDIT_WRITTEN",
                                    symbol=audit.symbol,
                                    close_reason=close_reason,
                                    pnl_net=float(audit.net_pnl_quote),
                                    duration_sec=audit.duration_sec
                                )
                        except Exception as e:
                            self.logger().error(f"Story B2: Failed to write audit record for {trading_pair}: {e}")
                        # ==============================================================================

                        # US-005: Record trade in ProfessionalRiskManager for win rate tracking
                        if hasattr(self, 'professional_risk_manager'):
                            try:
                                pnl_pct = float(realised_pnl / Decimal(str(getattr(executor.config, "total_amount_quote", 50.0))))
                                self.professional_risk_manager.recent_trades.append({
                                    "symbol": trading_pair,
                                    "pnl_pct": pnl_pct,
                                    "pnl_quote": float(realised_pnl),
                                    "timestamp": now,
                                    "close_reason": close_reason,
                                })
                            except Exception as _e:
                                self.logger().warning(f"⚠️ PRM record failed: {_e}")

                        # ── Items 13+14: Record trade label for session/ranker ──
                        try:
                            from datetime import datetime

                            from multi_coin_grid_pro.persistence.trade_label_store import TradeLabel, session_from_utc
                            _now_ts = int(time.time())
                            _lbl = TradeLabel(
                                coin=trading_pair,
                                timestamp_open=_now_ts - 3600,
                                timestamp_close=_now_ts,
                                session=session_from_utc(datetime.utcnow()),
                                regime="",
                                volatility_state="normal",
                                spread_at_entry=float(self.pair_spreads.get(trading_pair, 0.0)),
                                depth_at_entry=0.0,
                                quality_score=int(self._quality_score),
                                entry_reason="grid",
                                exit_reason=close_reason,
                                exit_type=str(_determined_exit_type),
                                pnl_quote=float(realised_pnl),
                                mfe_pct=0.0,
                                mae_pct=0.0,
                                reentry=False,
                                cycle_number=1,
                                connector=self.config.connector_name,
                            )
                            self._trade_labels.append(_lbl)
                            # Cap in-memory buffer at 500 labels
                            if len(self._trade_labels) > 500:
                                self._trade_labels = self._trade_labels[-500:]
                        except Exception as _e:
                            self.logger().warning(f"⚠️  Trade label record failed: {_e}")
                        # ─────────────────────────────────────────────────

                        # Feed realized PnL to drawdown tracker so phantom drawdown
                        # detection can distinguish real losses from stale pricing.
                        self.drawdown_tracker.record_trade_pnl(realised_pnl, trading_pair)

                        # ==============================================================================
                        # T1-K1: WIRE KILL SWITCH — Feed realized PnL to pnl_tracker_v2
                        # ==============================================================================
                        # Without this, pnl_tracker_v2.daily_pnl_pct() always returns 0%,
                        # making RiskGuardV2.check_limits() unable to ever trigger.
                        try:
                            from multi_coin_grid_pro.core.models import TradeFill as PnlTradeFill
                            executor_config = getattr(executor, "config", None)
                            position_size = Decimal(str(
                                getattr(executor_config, "total_amount_quote", 50.0)
                            ))
                            entry_price_val = self.entry_prices.get(
                                trading_pair,
                                getattr(executor_config, "start_price", Decimal("0"))
                            )
                            if entry_price_val and entry_price_val > 0 and position_size > 0:
                                qty = position_size / entry_price_val
                                # Synthesize a buy fill (entry)
                                buy_fill = PnlTradeFill(
                                    symbol=trading_pair,
                                    side="buy",
                                    price=entry_price_val,
                                    size=qty,
                                    fee=Decimal("0"),  # realised_pnl already includes fees
                                    ts=int(getattr(executor_config, "timestamp", now)),
                                )
                                self.pnl_tracker_v2.on_trade_fill(buy_fill)

                                # Synthesize a sell fill (exit)
                                exit_price_val = entry_price_val
                                if position_size > 0:
                                    pnl_ratio = realised_pnl / position_size
                                    exit_price_val = entry_price_val * (Decimal("1") + pnl_ratio)
                                sell_fill = PnlTradeFill(
                                    symbol=trading_pair,
                                    side="sell",
                                    price=exit_price_val,
                                    size=qty,
                                    fee=Decimal("0"),  # realised_pnl already includes fees
                                    ts=int(now),
                                )
                                self.pnl_tracker_v2.on_trade_fill(sell_fill)

                                self.logger().info(
                                    f"💰 T1-K1: PnL tracker updated for {trading_pair}: "
                                    f"realized={realised_pnl:+.4f}, "
                                    f"daily_pnl={self.pnl_tracker_v2.daily_pnl_pct():.2f}%"
                                )
                        except Exception as e:
                            self.logger().error(f"T1-K1: Failed to update pnl_tracker_v2: {e}")
                        # ==============================================================================

                        # ===== FEATURE 1.3: RECORD TRADE FOR PERFORMANCE TRACKING =====
                        if self.performance_tracker:
                            try:
                                # Extract trade data from executor
                                executor_config = getattr(executor, "config", None)
                                custom_info = getattr(executor, "custom_info", {}) or {}

                                entry_price = custom_info.get("entry_price", Decimal("0"))
                                entry_time_ts = custom_info.get("entry_time", now - 3600)  # Fallback: 1h ago
                                position_size = Decimal(str(getattr(executor_config, "total_amount_quote", 50.0)))

                                # Calculate exit price from PnL (rough estimate)
                                # PnL = (exit_price - entry_price) * position_size / entry_price
                                # exit_price ≈ entry_price * (1 + PnL / position_size)
                                exit_price = entry_price
                                if entry_price > 0 and position_size > 0:
                                    pnl_pct = realised_pnl / position_size
                                    exit_price = entry_price * (Decimal("1") + pnl_pct)

                                # Estimate fees (Kraken: 0.16% maker, 0.26% taker - use 0.21% avg)
                                fees = position_size * Decimal("0.0021")

                                # Determine exit reason from close_type
                                close_type = str(executor.close_type) if executor.close_type else "unknown"
                                if "STOP_LOSS" in close_type:
                                    exit_reason = "stop_loss"
                                elif "TAKE_PROFIT" in close_type:
                                    exit_reason = "profit_target"
                                elif "SWITCH" in close_type:
                                    exit_reason = "switch"
                                else:
                                    exit_reason = "manual" if realised_pnl >= 0 else "stop_loss"

                                # Convert timestamps to datetime objects
                                from datetime import datetime
                                entry_dt = datetime.fromtimestamp(entry_time_ts)
                                exit_dt = datetime.fromtimestamp(now)

                                self.performance_tracker.record_trade(
                                    symbol=trading_pair,
                                    entry_time=entry_dt,
                                    exit_time=exit_dt,
                                    entry_price=float(entry_price),
                                    exit_price=float(exit_price),
                                    position_size_eur=float(position_size),
                                    realized_pnl_eur=float(realised_pnl),
                                    fees_eur=float(fees),
                                    exit_reason=exit_reason
                                )

                                self.logger().info(
                                    f"📊 Feature 1.3: Trade recorded - {trading_pair} "
                                    f"PnL: €{float(realised_pnl):.2f}, Reason: {exit_reason}"
                                )
                            except Exception as e:
                                self.logger().error(f"❌ Feature 1.3: Failed to record trade: {e}")

                        # ==============================================================================
                        # STORY A2: SESSION BLACKLIST ON TIMEOUT (Anti-Flipflop)
                        # ==============================================================================
                        # Check if this executor closed due to timeout - if so, blacklist the symbol
                        # Only process each executor once (idempotency)
                        if executor.id not in self._processed_timeout_executors:
                            self._processed_timeout_executors.add(executor.id)

                            # Import CloseType enum
                            from hummingbot.strategy_v2.models.executors import CloseType

                            # Check if close_type is a timeout-related reason
                            timeout_close_types = {
                                CloseType.NO_FILL_TIMEOUT,
                                CloseType.NO_PROGRESS_TIMEOUT,
                                CloseType.TIME_LIMIT,
                                CloseType.HARD_CAP_TIME_LIMIT,
                            }

                            # T1-K3: Also blacklist on STOP_LOSS (emergency exit cooldown)
                            emergency_close_types = {
                                CloseType.STOP_LOSS,
                            }

                            if executor.close_type in timeout_close_types:
                                # Timeout close - add to blacklist with close_cooldowns duration
                                reason = executor.close_type.name if executor.close_type else "TIMEOUT"
                                cooldown_sec = self._get_close_cooldown_sec(executor.close_type, trading_pair)
                                self._add_to_blacklist(trading_pair, reason, now, duration_override=cooldown_sec)
                            elif executor.close_type in emergency_close_types:
                                # T1-K3: Stop-loss close — blacklist to prevent re-entry
                                cooldown_sec = self._get_close_cooldown_sec(executor.close_type, trading_pair)
                                self._add_to_blacklist(
                                    trading_pair,
                                    f"T1-K3:{executor.close_type.name}",
                                    now,
                                    duration_override=cooldown_sec,
                                )
                            else:
                                close_type_name = (
                                    executor.close_type.name
                                    if executor.close_type
                                    else "UNKNOWN"
                                )
                                # TAKE_PROFIT: use configurable cooldown from close_cooldowns
                                if executor.close_type == CloseType.TAKE_PROFIT:
                                    cc = getattr(self.config, 'close_cooldowns', {}) or {}
                                    tp_cooldown = int(cc.get('take_profit_sec', 0))
                                    if tp_cooldown > 0:
                                        self._add_to_blacklist(
                                            trading_pair,
                                            f"TAKE_PROFIT_COOLDOWN:{close_type_name}",
                                            now,
                                            duration_override=tp_cooldown,
                                        )
                                        self.logger().info(
                                            f"⏳ {trading_pair} TAKE_PROFIT cooldown: "
                                            f"{tp_cooldown / 3600:.1f}h before re-entry allowed"
                                        )
                                    else:
                                        # No take_profit_sec configured: fall back to rotation cooldown
                                        rotation_cooldown = getattr(
                                            self.config, 'rotation_cooldown_after_close_sec', 300
                                        )
                                        if rotation_cooldown > 0:
                                            self._add_to_blacklist(
                                                trading_pair,
                                                f"T2-O8:ROTATION_COOLDOWN:{close_type_name}",
                                                now,
                                                duration_override=rotation_cooldown,
                                            )
                                else:
                                    # T2-O8: Short rotation cooldown after other normal closes
                                    rotation_cooldown = getattr(
                                        self.config, 'rotation_cooldown_after_close_sec', 300
                                    )
                                    if rotation_cooldown > 0:
                                        self._add_to_blacklist(
                                            trading_pair,
                                            f"T2-O8:ROTATION_COOLDOWN:{close_type_name}",
                                            now,
                                            duration_override=rotation_cooldown,
                                        )
                                    else:
                                        self.logger().debug(
                                            f"Story A2: {trading_pair} closed with "
                                            f"{close_type_name} - rotation cooldown disabled"
                                        )

                    except Exception as _phantom_e:
                        self.logger().debug(f"Close handler error: {_phantom_e}")

                    # Keep the global risk manager in sync independently from
                    # optional audit/metrics handlers above.  Those handlers are
                    # deliberately best-effort and must not prevent a close from
                    # being registered.
                    try:
                        from hummingbot.strategy_v2.models.executors import CloseType
                        from multi_coin_grid_pro.core.exit_types import ExitType

                        timeout_close_types = {
                            CloseType.NO_FILL_TIMEOUT,
                            CloseType.NO_PROGRESS_TIMEOUT,
                            CloseType.TIME_LIMIT,
                        }
                        if hasattr(CloseType, "HARD_CAP_TIME_LIMIT"):
                            timeout_close_types.add(CloseType.HARD_CAP_TIME_LIMIT)
                        if hasattr(CloseType, "SWITCH"):
                            timeout_close_types.add(CloseType.SWITCH)

                        if executor.close_type == CloseType.STOP_LOSS:
                            exit_type = ExitType.STOP_LOSS
                        elif executor.close_type == CloseType.TAKE_PROFIT:
                            exit_type = ExitType.TAKE_PROFIT
                        elif executor.close_type in timeout_close_types and realised_pnl < 0:
                            exit_type = ExitType.TREND_EXIT
                        elif realised_pnl < 0:
                            r_unit = float(getattr(self.config, "r_unit_quote", 5.0))
                            exit_type = (
                                ExitType.STOP_LOSS
                                if abs(float(realised_pnl)) >= r_unit
                                else ExitType.SMALL_LOSS
                            )
                        elif realised_pnl >= 0:
                            exit_type = ExitType.TAKE_PROFIT
                        else:
                            exit_type = ExitType.UNKNOWN

                        self.risk_manager.register_close_trade(
                            symbol=trading_pair,
                            realised_pnl_quote=realised_pnl,
                            now=now,
                            exit_type=exit_type,
                            release_open_allocation=release_current_allocation.get(
                                executor.id, True
                            ),
                        )
                    except Exception as risk_error:
                        self.logger().warning(
                            f"⚠️ Risk manager close registration failed for "
                            f"{trading_pair}: {risk_error}"
                        )

                    self._realised_executors_tracked[executor.id] = realised_pnl
                    self._realised_since_flat += realised_pnl

                    # Phase 1 fee-diagnostic: update per-symbol loss streak + log roundtrip summary
                    try:
                        _exec_fees = Decimal(str(executor.cum_fees_quote or 0))
                        _gross_pnl = realised_pnl + _exec_fees  # undo fee deduction to get gross
                        _close_name = str(executor.close_type) if executor.close_type else "?"
                        self.logger().info(
                            f"📊 ROUNDTRIP {trading_pair}: "
                            f"gross={float(_gross_pnl):+.4f} fees={float(_exec_fees):.4f} "
                            f"net={float(realised_pnl):+.4f} | "
                            f"fee_bps={float(_exec_fees / max(_exec_fees + abs(realised_pnl), Decimal('0.01')) * 10000):.0f}bps "
                            f"close={_close_name}"
                        )
                        if realised_pnl < 0:
                            self._loss_streaks[trading_pair] = self._loss_streaks.get(trading_pair, 0) + 1
                            streak = self._loss_streaks[trading_pair]
                            cc = getattr(self.config, 'close_cooldowns', {}) or {}
                            max_streak = int(cc.get('max_streak_before_blacklist', 3))
                            self.logger().warning(
                                f"⚠️  LOSS_STREAK {trading_pair}: {streak}/{max_streak} "
                                f"consecutive losses (net={float(realised_pnl):+.4f})"
                            )
                            if streak >= max_streak:
                                _now_ts = self.market_data_provider.time()
                                _streak_dur = float(cc.get(
                                    'loss_streak_blacklist_sec',
                                    getattr(self.config, 'blacklist_after_timeout_sec', 3600),
                                ))
                                self._add_to_blacklist(
                                    trading_pair,
                                    f"LOSS_STREAK:{streak}/{max_streak}",
                                    _now_ts,
                                    duration_override=_streak_dur,
                                )
                                self._loss_streaks[trading_pair] = 0  # reset after blacklist
                        else:
                            if trading_pair in self._loss_streaks:
                                self.logger().info(
                                    f"✅ STREAK_RESET {trading_pair}: "
                                    f"streak was {self._loss_streaks[trading_pair]}, reset to 0"
                                )
                            self._loss_streaks[trading_pair] = 0

                        # US16: capture last exit mid-price for re-entry price guard
                        try:
                            if self.connector:
                                _mid = self.connector.get_mid_price(trading_pair)
                                if _mid and float(_mid) > 0:
                                    self._last_exit_prices[trading_pair] = float(_mid)
                        except Exception:
                            pass  # best-effort
                    except Exception as _streak_e:
                        self.logger().debug(f"Loss streak tracking error: {_streak_e}")

        # US-005: Check ATR-based exit signals for active positions
        self._check_professional_exit_signals()

        # Update unrealised PnL snapshot for the active position (if any)
        if self.active_coin and self.active_executor_id:
            executor_info = next(
                (e for e in self.executors_info if e.id == self.active_executor_id),
                None
            )
            if executor_info:
                self.risk_manager.update_unrealised(
                    symbol=self.active_coin,
                    unrealised_quote=Decimal(str(executor_info.net_pnl_quote)),
                )

                # T1-K1: Update unrealized PnL in pnl_tracker_v2 for kill switch
                try:
                    prices: Dict[str, Decimal] = {}
                    for ex in self.executors_info:
                        if ex.is_active:
                            tp = getattr(getattr(ex, "config", None), "trading_pair", None)
                            sp = getattr(getattr(ex, "config", None), "start_price", None)
                            if tp and sp:
                                # Estimate current price from net_pnl + entry
                                entry = Decimal(str(sp))
                                total_q = Decimal(str(
                                    getattr(ex.config, "total_amount_quote", 50)
                                ))
                                if entry > 0 and total_q > 0:
                                    pnl_q = Decimal(str(ex.net_pnl_quote))
                                    pnl_ratio = pnl_q / total_q
                                    prices[tp] = entry * (Decimal("1") + pnl_ratio)
                    if prices:
                        self.pnl_tracker_v2.update_unrealized(prices)
                except Exception:
                    pass  # Non-critical: unrealized update is best-effort

    def _check_professional_exit_signals(self) -> List:
        """
        US-005: Check ATR-based exit signals for active positions.

        Uses ProfessionalRiskManager.should_exit_position() to determine
        if any active executor should be closed based on:
        - ATR-based stop loss
        - Time-based stop (stalled positions)
        - Profit tier locks

        Returns:
            List of StopExecutorAction for positions that should exit
        """
        actions = []

        if not hasattr(self, 'professional_risk_manager'):
            return actions

        now = self.market_data_provider.time()

        # Initialize stale executor tracking if not exists
        if not hasattr(self, '_stale_executor_counts'):
            self._stale_executor_counts = {}

        # Check each active executor
        for trading_pair, executor_id in list(self.active_coins.items()):
            try:
                # Find the executor
                executor = next(
                    (e for e in self.executors_info if e.id == executor_id and e.is_active),
                    None
                )
                if not executor:
                    # Track stale executor references - executor in active_coins but not in executors_info
                    stale_key = f"{trading_pair}_{executor_id}"
                    self._stale_executor_counts[stale_key] = self._stale_executor_counts.get(stale_key, 0) + 1

                    # Absence is not terminal evidence: retain all reservations and ownership
                    # until the executor returns or a proven close/reject path releases them.
                    if self._stale_executor_counts[stale_key] == 10:
                        self.logger().warning(
                            f"🧹 Stale executor reference: {trading_pair} "
                            f"(executor {executor_id[:8]}... not found after 10 checks; "
                            "ownership and reservations retained)"
                        )

                        # Send Telegram alert
                        if hasattr(self, 'telegram_alerter') and self.telegram_alerter.enabled:
                            self.telegram_alerter.warning(
                                f"<b>🧹 STALE EXECUTOR DETECTED</b>\n\n"
                                f"• Pair: <b>{trading_pair}</b>\n"
                                f"• Executor: {executor_id[:16]}...\n"
                                f"• Reason: Executor not found in orchestrator\n\n"
                                f"• Action: reservations retained; verify executor/order ownership\n"
                            )
                    continue

                # Reset stale counter if executor is found (it was temporarily not visible)
                stale_key = f"{trading_pair}_{executor_id}"
                if stale_key in self._stale_executor_counts:
                    del self._stale_executor_counts[stale_key]

                # Get executor config
                executor_config = getattr(executor, "config", None)
                if not executor_config:
                    continue

                custom_info = getattr(executor, "custom_info", None)
                if not isinstance(custom_info, dict) or "position_size_quote" not in custom_info:
                    if should_log(f"professional_exit_position_missing_{executor_id}", interval_sec=300):
                        self.logger().warning(
                            f"⚠️  US-005 skipped for {trading_pair}: executor position data is missing"
                        )
                    continue

                try:
                    position_size_quote = Decimal(str(custom_info["position_size_quote"]))
                except (ArithmeticError, TypeError, ValueError):
                    if should_log(f"professional_exit_position_invalid_{executor_id}", interval_sec=300):
                        self.logger().warning(
                            f"⚠️  US-005 skipped for {trading_pair}: invalid position_size_quote"
                        )
                    continue

                if not position_size_quote.is_finite() or position_size_quote < 0:
                    if should_log(f"professional_exit_position_invalid_{executor_id}", interval_sec=300):
                        self.logger().warning(
                            f"⚠️  US-005 skipped for {trading_pair}: invalid position_size_quote"
                        )
                    continue
                if position_size_quote == 0:
                    self.professional_risk_manager.position_high_water_marks.pop(trading_pair, None)
                    continue

                pnl_pct: Optional[float] = None
                if custom_info.get("price_reliable") is True and "position_pnl_quote" in custom_info:
                    try:
                        position_pnl_quote = Decimal(str(custom_info["position_pnl_quote"]))
                        if position_pnl_quote.is_finite():
                            pnl_pct = float(position_pnl_quote / position_size_quote)
                    except (ArithmeticError, TypeError, ValueError):
                        if should_log(f"professional_exit_pnl_invalid_{executor_id}", interval_sec=300):
                            self.logger().warning(
                                f"⚠️  US-005 invalid executor P&L for {trading_pair}"
                            )
                if pnl_pct is None and should_log(
                    f"professional_exit_pnl_missing_{executor_id}", interval_sec=300
                ):
                    self.logger().warning(
                        f"⚠️  US-005 P&L unavailable for {trading_pair}; "
                        "position-dependent exits will be skipped"
                    )

                entry_price: Optional[Decimal] = None
                if "break_even_price" in custom_info:
                    try:
                        parsed_entry_price = Decimal(str(custom_info["break_even_price"]))
                        if parsed_entry_price.is_finite() and parsed_entry_price > 0:
                            entry_price = parsed_entry_price
                    except (ArithmeticError, TypeError, ValueError):
                        if should_log(f"professional_exit_entry_invalid_{executor_id}", interval_sec=300):
                            self.logger().warning(
                                f"⚠️  US-005 invalid executor break-even for {trading_pair}"
                            )

                current_price: Optional[Decimal] = None
                atr_pct: Optional[float] = None
                trend = self.trend_calculator.get_trend(trading_pair) if self.trend_calculator else None
                if trend and trend.current_price:
                    try:
                        parsed_current_price = Decimal(str(trend.current_price))
                        if parsed_current_price.is_finite() and parsed_current_price > 0:
                            current_price = parsed_current_price
                    except (ArithmeticError, TypeError, ValueError):
                        if should_log(f"professional_exit_price_invalid_{executor_id}", interval_sec=300):
                            self.logger().warning(
                                f"⚠️  US-005 invalid current price for {trading_pair}"
                            )
                if current_price is not None:
                    try:
                        atr_value = getattr(trend, "atr_value", None)
                        if atr_value:
                            parsed_atr = Decimal(str(atr_value)) / current_price
                            if parsed_atr.is_finite() and parsed_atr >= 0:
                                atr_pct = float(parsed_atr)
                        elif getattr(trend, "atr_pct", None) is not None:
                            parsed_atr = float(trend.atr_pct)
                            if parsed_atr >= 0 and math.isfinite(parsed_atr):
                                atr_pct = parsed_atr
                    except (ArithmeticError, TypeError, ValueError):
                        if should_log(f"professional_exit_atr_invalid_{executor_id}", interval_sec=300):
                            self.logger().warning(
                                f"⚠️  US-005 invalid ATR data for {trading_pair}"
                            )
                if atr_pct is None and pnl_pct is not None and should_log(
                    f"professional_exit_atr_missing_{executor_id}", interval_sec=300
                ):
                    self.logger().warning(
                        f"⚠️  US-005 ATR unavailable for {trading_pair}; "
                        "ATR stop-loss will be skipped"
                    )

                # Calculate time held
                creation_time = self._executor_creation_timestamps.get(executor_id, now)
                time_held_minutes = int((now - creation_time) / 60)

                # Get ATR % (from trend or calculate)
                # Get max hold time from config
                max_hold_minutes = int(getattr(self.config, 'max_hold_time_seconds', 21600) / 60)  # Default 6h

                # Build PositionRisk object
                position_risk = PositionRisk(
                    symbol=trading_pair,
                    entry_price=entry_price,
                    current_price=current_price,
                    unrealized_pnl_pct=pnl_pct,
                    time_held_minutes=time_held_minutes,
                    atr_pct=atr_pct,
                    initial_stop_pct=float(self.config.stop_loss_pct or Decimal("0.05")),
                    current_stop_pct=float(self.config.stop_loss_pct or Decimal("0.05")),
                    trailing_stop_distance_pct=0.0,
                    max_hold_time_minutes=max_hold_minutes,
                    is_time_expired=time_held_minutes >= max_hold_minutes,
                    entry_confidence=0.7,
                )

                # Check for exit signal
                action, reason = self.professional_risk_manager.should_exit_position(position_risk)

                # PROFIT_LOCK grace period: don't fire within the first N seconds after
                # executor creation. Bug: market spike within seconds of opening sets a high
                # water mark, then normal pullback immediately triggers PROFIT_LOCK and the
                # executor enters a multi-hour stuck close cycle.
                profit_lock_grace_sec = float(
                    getattr(self.config, 'profit_lock_grace_period_sec', 600)  # 10 min default
                )
                time_held_sec = now - self._executor_creation_timestamps.get(executor_id, now)
                if action == "PROFIT_LOCK" and time_held_sec < profit_lock_grace_sec:
                    self.logger().debug(
                        f"⏸️  US-005 PROFIT_LOCK suppressed for {trading_pair}: "
                        f"executor too young ({time_held_sec / 60:.1f} min < {profit_lock_grace_sec / 60:.0f} min grace)"
                    )
                    action = "HOLD"

                if action in ("STOP_LOSS", "TIME_STOP", "PROFIT_LOCK"):
                    self.logger().warning(
                        f"🛡️  US-005 Exit Signal for {trading_pair}: {action} - {reason}"
                    )

                    # Create stop action. Exit telemetry is finalized only for the
                    # winning coalesced action, after all controller exit sources run.
                    from hummingbot.strategy_v2.models.executor_actions import StopExecutorAction
                    controller_id = self.config.id or getattr(
                        self.config, 'controller_name', 'multi_coin_grid'
                    )
                    stop_action = StopExecutorAction(
                        controller_id=controller_id,
                        executor_id=executor_id,
                        keep_position=False,
                        early_stop_reason=self._early_stop_reason_from_stop_reason(action),
                        stop_event={
                            "correlation_id": f"exit_{executor_id}_{int(time.time())}",
                            "symbol": trading_pair,
                            "stage": Stage.EXECUTION,
                            "reason_code": (
                                ReasonCode.TIME_STOP if action == "TIME_STOP"
                                else ReasonCode.STOP_LOSS if action == "STOP_LOSS"
                                else ReasonCode.PROFIT_LOCK
                            ),
                            "reason_msg": reason,
                            "metadata": {
                                "pnl_pct": pnl_pct,
                                "time_held_minutes": time_held_minutes,
                                "atr_pct": atr_pct,
                                "action": action,
                            },
                        },
                    )
                    actions.append(stop_action)

            except Exception as e:
                self.logger().debug(f"US-005: Error checking exit for {trading_pair}: {e}")

        return actions

    @staticmethod
    def _compute_trend_strength(trend) -> float:
        """
        Normalize composite trend metrics into a bounded strength value.

        Returns trend percentage as decimal (e.g., 2.5% → 0.025)
        Uses consensus_trend_pct (preferred) as it's the most reliable metric.
        """
        if not trend:
            return 0.0

        # ALWAYS use consensus_trend_pct if available (most reliable metric)
        consensus = getattr(trend, "consensus_trend_pct", None)

        # Fallback order: consensus → trend_pct → trend_score
        if consensus is None or (isinstance(consensus, (int, float, Decimal)) and float(consensus) == 0.0):
            consensus = getattr(trend, "trend_pct", None)
            if consensus is None or (isinstance(consensus, (int, float, Decimal)) and float(consensus) == 0.0):
                consensus = getattr(trend, "trend_score", 0)

        # Convert to float if Decimal
        if isinstance(consensus, Decimal):
            consensus = float(consensus)

        # Convert percentage to decimal (2.5% → 0.025)
        normalized = consensus / 100.0

        # Clamp to reasonable range [-1, 1] (equivalent to -100% to +100%)
        if normalized > 1.0:
            return 1.0
        if normalized < -1.0:
            return -1.0
        return normalized

    def _log_startup_inventory_classification(
        self,
        asset: str,
        amount: Decimal,
        value: Optional[Decimal],
        min_notional: Optional[Decimal],
        min_order_size: Optional[Decimal],
        reason: str,
        is_material: bool,
    ) -> None:
        """Log the rule evidence used to classify startup inventory without flooding the log."""
        if not should_log(f"startup_inventory_{asset}_{reason}", interval_sec=300):
            return
        message = (
            "Startup inventory classification asset=%s amount=%s value_quote=%s "
            "min_notional_size=%s min_order_size=%s material=%s reason=%s"
        )
        args = (
            asset,
            amount,
            value if value is not None else "unknown",
            min_notional if min_notional is not None else "unknown",
            min_order_size if min_order_size is not None else "unknown",
            is_material,
            reason,
        )
        if is_material:
            self.logger().warning(message, *args)
        else:
            self.logger().info(message, *args)

    def _asset_inventory_quote(self, asset: str) -> Optional[Decimal]:
        """
        Quote value of the wallet balance of `asset`: 0 only when exchange rules prove it is dust,
        and None when it cannot be classified safely (callers fail closed).
        """
        connector = self.connector
        amount = Decimal("0")
        value: Optional[Decimal] = None
        min_order_size: Optional[Decimal] = None
        min_notional: Optional[Decimal] = None
        try:
            amount = Decimal(str(connector.get_balance(asset)))
            if amount <= 0:
                return Decimal("0")
            pair = f"{asset}-{self.config.quote_asset}"
            rule = connector.trading_rules.get(pair)
            if rule is None:
                self._log_startup_inventory_classification(
                    asset, amount, value, min_notional, min_order_size,
                    reason="missing_trading_rule", is_material=True,
                )
                return None

            raw_min_order_size = getattr(rule, "min_order_size", None)
            if raw_min_order_size is None:
                self._log_startup_inventory_classification(
                    asset, amount, value, min_notional, min_order_size,
                    reason="missing_min_order_size", is_material=True,
                )
                return None
            min_order_size = Decimal(str(raw_min_order_size))
            if not min_order_size.is_finite() or min_order_size < 0:
                self._log_startup_inventory_classification(
                    asset, amount, value, min_notional, min_order_size,
                    reason="invalid_min_order_size", is_material=True,
                )
                return None
            raw_min_notional = getattr(rule, "min_notional_size", None)
            if raw_min_notional is None:
                self._log_startup_inventory_classification(
                    asset, amount, value, min_notional, min_order_size,
                    reason="missing_min_notional_size", is_material=True,
                )
                return None
            min_notional = Decimal(str(raw_min_notional))
            if not min_notional.is_finite() or min_notional <= 0:
                self._log_startup_inventory_classification(
                    asset, amount, value, min_notional, min_order_size,
                    reason="invalid_min_notional_size", is_material=True,
                )
                return None

            if amount < min_order_size:
                self._log_startup_inventory_classification(
                    asset, amount, value, min_notional, min_order_size,
                    reason="below_min_order_size", is_material=False,
                )
                return Decimal("0")

            try:
                mid = Decimal(str(connector.get_mid_price(pair)))
            except (KeyError, ValueError):
                mid = Decimal("NaN")
            if not mid.is_finite() or mid <= 0:
                calculator = self._startup_ticker_cache()
                cached = (
                    calculator._last_price_cache.get(pair)
                    if calculator is not None and getattr(rule, "trading_pair", None) == pair
                    else None
                )
                if calculator is not None and getattr(rule, "trading_pair", None) == pair:
                    if not hasattr(self, "_startup_price_pairs"):
                        self._startup_price_pairs = set()
                    self._startup_price_pairs.add(pair)
                if cached is not None:
                    price, fetched_at = cached
                    now = self.market_data_provider.time()
                    max_age = self.config.max_price_age_ms / 1000
                    if math.isfinite(fetched_at) and 0 <= now - fetched_at <= max_age:
                        mid = Decimal(str(price))
            if not mid.is_finite() or mid <= 0:
                self._log_startup_inventory_classification(
                    asset, amount, value, min_notional, min_order_size,
                    reason="invalid_mid_price", is_material=True,
                )
                return None
            value = amount * mid
            if value < min_notional:
                self._log_startup_inventory_classification(
                    asset, amount, value, min_notional, min_order_size,
                    reason="below_min_notional_size", is_material=False,
                )
                return Decimal("0")
            self._log_startup_inventory_classification(
                asset, amount, value, min_notional, min_order_size,
                reason="tradable_inventory", is_material=True,
            )
            return value
        except Exception as exc:
            self._log_startup_inventory_classification(
                asset, amount, value, min_notional, min_order_size,
                reason=f"classification_error_{type(exc).__name__}", is_material=True,
            )
            return None

    def _startup_ticker_cache(self):
        """Trend-calculator ticker cache, only when it is filled by this exact exchange connector."""
        calculator = getattr(self, "trend_calculator", None)
        connector = self.connector
        if (calculator is None or calculator.connector is not connector
                or (calculator.base_connector is not None and calculator.base_connector is not connector)):
            return None
        return calculator

    def _request_startup_inventory_prices(self) -> None:
        """Bitget only: schedule one all-tickers lookup for wallet assets without a usable price."""
        pairs = getattr(self, "_startup_price_pairs", set())
        if (not pairs or self.config.connector_name != "bitget"
                or getattr(self, "_startup_price_task", None) is not None):
            return
        self._startup_price_task = safe_ensure_future(self._refresh_startup_inventory_prices())

    async def _refresh_startup_inventory_prices(self) -> None:
        pairs: List[str] = []
        try:
            pairs = sorted(getattr(self, "_startup_price_pairs", set()))
            self._startup_price_pairs = set()
            calculator = self._startup_ticker_cache()
            if not pairs or calculator is None:
                return
            prices = await self.connector.get_last_traded_prices(pairs)
            calculator._cache_prices({pair: prices[pair] for pair in pairs if pair in (prices or {})})
            if any(pair in calculator._last_price_cache for pair in pairs):
                # Re-evaluate on the next tick while the fetched price is still fresh.
                self._last_startup_check_ts = float("-inf")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.logger().warning(f"[STARTUP_RECONCILE] ticker lookup failed for {pairs}: {exc}")
        finally:
            self._startup_price_task = None

    def _find_untracked_exposure(self) -> List[str]:
        """Reasons why the exchange account holds exposure that no executor of this run owns."""
        cfg = self.config
        ccy = self._balance_currency
        try:
            quote_total = Decimal(str(self.connector.get_balance(ccy)))
            if quote_total <= 0:
                return [f"{ccy} balance unavailable or zero"]
            locked = quote_total - Decimal(str(self.connector.get_available_balance(ccy)))
            balances = self.connector.get_all_balances()
        except Exception as e:
            return [f"balances unavailable ({e})"]

        reasons: List[str] = []
        tolerated = (Decimal(str(cfg.startup_reconcile_ack_locked_quote)) + self.budget_allocator.total_reserved
                     + Decimal(str(cfg.startup_reconcile_locked_tolerance_quote)))
        if locked > tolerated:
            reasons.append(f"{locked:.2f} {ccy} locked in open orders that no executor of this run owns")

        acked = {a.upper() for a in cfg.startup_reconcile_ack_assets}
        owned = {pair.split("-")[0].upper() for pair in self.active_coins}
        for asset in balances:
            if asset == ccy or asset.upper() in acked or asset.upper() in owned:
                continue
            value = self._asset_inventory_quote(asset)
            if value is None:
                reasons.append(f"{asset}: balance cannot be valued (no price/rules)")
            elif value > 0:
                reasons.append(f"{asset}: ~{value:.2f} {cfg.quote_asset} inventory not tracked by any executor")
        return reasons

    def _startup_exposure_gate(self) -> bool:
        """
        Restart safety: block new entries while the exchange account shows open orders or inventory
        that this run does not track. Nothing is cancelled or sold; the operator resolves it or
        acknowledges it in startup_reconcile_ack_assets / startup_reconcile_ack_locked_quote.
        Re-evaluated every 30 s until clean, then sticky for the session.
        """
        if not getattr(self.config, "startup_reconcile_enabled", True) or self._startup_reconciled:
            return True
        now = self.market_data_provider.time()
        if self._startup_block_reason and now - self._last_startup_check_ts < 30:
            return False
        self._last_startup_check_ts = now
        reasons = self._find_untracked_exposure()
        if reasons:
            self._request_startup_inventory_prices()
            self._startup_block_reason = "; ".join(reasons)
            if should_log("startup_reconcile_block", interval_sec=300):
                self.logger().critical(
                    f"🛑 RESTART SAFETY: new entries blocked - {self._startup_block_reason}. "
                    f"Resolve manually or acknowledge via startup_reconcile_ack_* (no orders are cancelled or sold)."
                )
            return False
        self._startup_block_reason = ""
        self._startup_reconciled = True
        self.logger().info("✅ Restart safety: no untracked exchange exposure - entries allowed")
        return True

    def _reconcile_stale_exposure(self) -> None:
        """
        Idempotently release tracked exposure of executors that are really gone.

        An executor counts as gone only when it has been absent from executors_info (any status
        except TERMINATED counts as present) for exposure_reconcile_grace_seconds. Exposure is held
        instead when the wallet still shows inventory for that base or it cannot be verified.
        """
        grace = float(self.config.exposure_reconcile_grace_seconds)
        now = self.market_data_provider.time()
        present = {ei.id for ei in (self.executors_info or [])
                   if getattr(ei, "status", None) != RunnableStatus.TERMINATED}
        for symbol in set(self.active_coins) | set(self.current_exposure_per_coin):
            executor_id = self.active_coins.get(symbol)
            if executor_id in present:
                self._exposure_absent_since.pop(symbol, None)
                continue
            if now - self._exposure_absent_since.setdefault(symbol, now) < grace:
                continue
            inventory = self._asset_inventory_quote(symbol.split("-")[0])
            if inventory is None or inventory > 0:
                if should_log(f"exposure_reconcile_hold_{symbol}", interval_sec=600):
                    self.logger().warning(
                        f"⚠️  Exposure of {symbol} kept: executor is gone but inventory is "
                        f"{'unverifiable' if inventory is None else f'~{inventory:.2f}'} - resolve manually"
                    )
                continue
            open_orders = self._open_orders_for_pair(symbol)
            if open_orders is None:
                if should_log(f"exposure_reconcile_orders_hold_{symbol}", interval_sec=600):
                    self.logger().warning(
                        "⚠️  Exposure of %s kept: connector order ownership is unverifiable",
                        symbol,
                    )
                continue
            if open_orders:
                if should_log(f"exposure_reconcile_open_orders_{symbol}", interval_sec=600):
                    self.logger().warning(
                        "⚠️  Exposure of %s kept: %s open order(s) still tracked",
                        symbol,
                        len(open_orders),
                    )
                continue
            self.logger().warning(f"🧹 Exposure reconcile: {symbol} executor absent ≥{grace:.0f}s, no inventory - releasing")
            if self._clear_position_tracking_after_confirmed_close(
                symbol,
                executor_id,
                reason="reconciled_executor_absent",
            ):
                self.risk_manager.release_allocation(symbol)
                self._exposure_absent_since.pop(symbol, None)

    def _open_orders_for_pair(self, symbol: str) -> Optional[List]:
        """Return open connector orders for one pair; None means state is not provable."""
        connector = getattr(self, "connector", None) or self.connectors.get(self.config.connector_name)
        if connector is None:
            return None
        fresh, _reason = self._balance_data_fresh()
        if not fresh:
            return None

        found_authoritative_map = False
        orders = []
        for attr in ("in_flight_orders", "_in_flight_orders"):
            mapping = getattr(connector, attr, None)
            if mapping is None:
                continue
            if not hasattr(mapping, "items"):
                return None
            found_authoritative_map = True
            orders.extend(mapping.values())
        if not found_authoritative_map:
            return None

        relevant = []
        for order in orders:
            if getattr(order, "trading_pair", None) != symbol:
                continue
            is_open = getattr(order, "is_open", None)
            if is_open is None:
                return None
            if callable(is_open):
                is_open = is_open()
            if is_open:
                relevant.append(order)
        return relevant

    def _balance_data_fresh(self) -> Tuple[bool, str]:
        """
        Whether exchange balance data may be trusted: the connector is ready and its last successful
        account poll is younger than ``balance_max_age_seconds``. Connectors without a poll
        timestamp (no signal) are accepted; unreadable balances still fail closed in the callers.
        """
        connector = getattr(self, "connector", None) or self.connectors.get(self.config.connector_name)
        if connector is None:
            return False, "no connector"
        if getattr(connector, "ready", True) is False:
            return False, "connector not ready"
        last_poll = getattr(connector, "_last_poll_timestamp", None)
        now = getattr(connector, "current_timestamp", None)
        if isinstance(last_poll, (int, float)) and isinstance(now, (int, float)):
            if last_poll <= 0:
                return False, "balances never refreshed"
            age = now - last_poll
            if age > float(self.config.balance_max_age_seconds):
                return False, f"balance data {age:.0f}s old (max {self.config.balance_max_age_seconds}s)"
        return True, "ok"

    def _apply_risk_reference(self, new_reference: Decimal) -> None:
        """Propagate a new capital base to every component that scales with it."""
        old = Decimal(str(self.config.risk_reference_balance))
        self.config.risk_reference_balance_quote = new_reference
        # total_amount_quote is the nominal per-grid capital request; in live mode it follows the equity
        self.config.total_amount_quote = new_reference
        self.risk_manager.set_reference_balance(new_reference)
        self.bucket_tracker.update_portfolio(float(new_reference))
        self.pnl_tracker_v2.rebase_reference(new_reference)
        self.logger().info(
            f"Risk reference {'resolved' if not self._live_risk_reference_resolved else 'updated'}: "
            f"{old:.2f} -> {new_reference:.2f} {self.config.quote_asset}"
        )
        self._live_risk_reference_resolved = True

    def _track_capital_flow(self, capital: Decimal, flat: bool) -> None:
        """
        Detect deposits/withdrawals. Only possible while no executor is active (equity is then
        exactly the quote balance): any change since the last flat snapshot that realised P&L does
        not explain is an external flow and shifts the drawdown baselines instead of counting as P&L.
        """
        if not flat:
            return
        snapshot = self._flat_capital_snapshot
        if snapshot is not None:
            flow = capital - snapshot - self._realised_since_flat
            tolerance = Decimal(str(self.config.min_order_amount_quote))
            if abs(flow) >= tolerance:
                self.drawdown_tracker.apply_external_flow(flow)
                self.logger().info(
                    f"Capital flow detected: {flow:+.2f} {self.config.quote_asset} "
                    f"(deposit/withdrawal, not booked as P&L)"
                )
        self._flat_capital_snapshot = capital
        self._realised_since_flat = Decimal("0")

    def _ensure_risk_reference(self) -> bool:
        """
        Capital-adaptive risk reference (opt-in per bot via risk_reference_use_live_balance, an
        explicit operator declaration that the quote balance of this account is bot capital).

        The reference follows the live equity (total quote incl. locked + mark-to-market of
        executor inventory, minus operator-acknowledged locked quote), optionally capped by
        ``risk_capital_cap_quote``. First resolution needs a clean startup gate and no active
        executors; later updates apply once equity moved by ``risk_reference_refresh_threshold_pct``.
        Returns False (entries blocked) whenever the equity cannot be established reliably.
        """
        if not getattr(self.config, "risk_reference_use_live_balance", False):
            return True
        if not self._startup_exposure_gate():
            return False
        active = any(getattr(ei, "status", None) != RunnableStatus.TERMINATED for ei in (self.executors_info or []))
        if active and not self._live_risk_reference_resolved:
            if should_log("risk_reference_active_executors", interval_sec=300):
                self.logger().warning("Risk reference: executors already active - cannot resolve, blocking entries")
            return False
        fresh, fresh_reason = self._balance_data_fresh()
        equity, reason = self._calculate_risk_equity() if fresh else (None, fresh_reason)
        capital = (equity or Decimal("0")) - Decimal(str(self.config.startup_reconcile_ack_locked_quote))
        if equity is None or capital <= 0:
            if should_log("risk_reference_unresolved", interval_sec=300):
                self.logger().warning(f"Risk reference: live equity unknown ({reason}) - blocking new entries")
            return False

        self._track_capital_flow(capital, flat=not active)
        cap = self._risk_capital_cap
        target = min(cap, capital) if cap is not None else capital
        current = Decimal(str(self.config.risk_reference_balance))
        threshold = Decimal(str(self.config.risk_reference_refresh_threshold_pct))
        if not self._live_risk_reference_resolved or (
            current > 0 and abs(target - current) / current * Decimal("100") >= threshold
        ):
            self._apply_risk_reference(target)
        return True

    def _limit_slot_to_risk_budget(self, symbol: str, size: Decimal) -> Tuple[Decimal, str]:
        """
        Shrink a slot size to what the risk limits still allow for this coin: per-coin limit,
        remaining total exposure and the headroom of its risk bucket (all relative to the current
        risk reference). Returns (allowed size >= 0, name of the binding limit or "").
        """
        self._retry_unrestored_bucket_reservations()
        if getattr(self, "_unrestored_bucket_reservations", None):
            pairs = sorted(self._unrestored_bucket_reservations)
            if should_log("bucket_restore_incomplete", interval_sec=300):
                self.logger().warning(
                    "Bucket capacity blocked: active exposure could not be restored for %s",
                    pairs,
                )
            return Decimal("0"), "bucket_restore_incomplete"

        reference = Decimal(str(self.config.risk_reference_balance))
        coin_exposure = self.current_exposure_per_coin.get(symbol, Decimal("0"))
        limits = {
            "max_exposure_per_coin": reference * exposure_pct_to_fraction(
                self.config.max_exposure_per_coin_pct) - coin_exposure,
            "max_total_exposure": reference * exposure_pct_to_fraction(
                self.config.max_total_exposure_pct) - (self.total_exposure - coin_exposure),
        }
        try:
            metrics = self._entry_market_metrics(symbol)
            limits["risk_bucket"] = Decimal(str(self.bucket_tracker.remaining_capacity(symbol, metrics)))
        except Exception as e:
            self.logger().warning(f"Bucket headroom unavailable for {symbol} ({e}) - entry blocked")
            return Decimal("0"), "risk_bucket_unavailable"
        name, headroom = min(limits.items(), key=lambda item: item[1])
        if headroom >= size:
            return size, ""
        return max(headroom, Decimal("0")), name

    def _slot_fits_risk_budget(self, symbol: str, size: Decimal) -> Tuple[bool, Decimal]:
        """
        Clamp *size* to the risk budget and check the result is still a viable slot
        (>= MIN_VIABLE_LEVELS x min order). Logs why when it is not.
        """
        limited, binding = self._limit_slot_to_risk_budget(symbol, size)
        minimum = Decimal(str(self.config.min_order_amount_quote)) * MIN_VIABLE_LEVELS
        if limited < minimum:
            if should_log(f"slot_below_minimum_{symbol}", interval_sec=300):
                self.logger().info(
                    f"CAPITAL SKIP {symbol}: slot {size:.2f} limited to {limited:.2f} by "
                    f"{binding or 'sizing'} < minimum viable {minimum:.2f} {self.config.quote_asset}"
                )
            return False, limited
        if binding:
            self.logger().info(
                f"CAPITAL CAP {symbol}: slot {size:.2f} -> {limited:.2f} {self.config.quote_asset} ({binding})"
            )
        return True, limited

    def _entry_market_metrics(self, symbol: str):
        """Return current quote-volume/spread evidence, or None when either metric is missing."""
        from multi_coin_grid_pro.core.risk_buckets import MarketMetrics

        volume = getattr(self, "pair_volumes", {}).get(symbol)
        spread = getattr(self, "pair_spreads", {}).get(symbol)
        if volume is None or spread is None:
            return None
        try:
            return MarketMetrics(float(volume), float(spread) * 100.0)
        except (TypeError, ValueError) as exc:
            self.logger().warning("[RISK_METRICS] %s invalid volume/spread data: %s", symbol, exc)
            return None

    def _retry_unrestored_bucket_reservations(self) -> None:
        """Restore unknown-asset exposure once fresh volume/spread evidence is available."""
        unrestored = getattr(self, "_unrestored_bucket_reservations", None)
        if not unrestored:
            return
        for symbol, notional in list(unrestored.items()):
            metrics = self._entry_market_metrics(symbol)
            if metrics is None:
                continue
            try:
                self.bucket_tracker.set_pending(symbol, float(notional), metrics=metrics)
            except Exception as exc:
                self.logger().warning(
                    "[BUCKET_RESTORE] %s still unclassified: %s", symbol, exc
                )
                continue
            del unrestored[symbol]
            self.logger().info(
                "[BUCKET_RESTORE] %s restored at %s after market metrics became available",
                symbol, notional,
            )

    def _register_grid_reservations(
        self,
        symbol: str,
        grid_action,
        now_ts: float,
        primary: bool = False,
    ) -> bool:
        """Commit controller reservations atomically before returning a create action."""
        executor_config = getattr(grid_action, "executor_config", None)
        executor_id = getattr(executor_config, "id", None)
        if not executor_id:
            self.logger().error("[RESERVATION] %s grid has no executor id", symbol)
            return False

        try:
            theoretical_notional = Decimal(str(executor_config.total_amount_quote))
            custom_info = getattr(executor_config, "custom_info", None)
            if not isinstance(custom_info, dict):
                raise ValueError("missing custom_info")
            entry_price = Decimal(str(custom_info["controller_entry_price"]))
            if self._spot_cap2_enabled() and (
                custom_info.get("cap_aware_reservation_enabled") is not True
                or getattr(executor_config, "trading_pair", None) != symbol
            ):
                raise ValueError("missing CAP 2 plan or pair mismatch")
            cap_enabled = bool(
                self._cap_aware_reservation_enabled()
                and custom_info.get("cap_aware_reservation_enabled") is True
            )
            theoretical_notional, notional, _minimum_grid = (
                self._reservation_for_executor_config(executor_config)
            )
        except (ArithmeticError, KeyError, TypeError, ValueError) as exc:
            self.logger().error(
                "[RESERVATION] %s invalid action metadata: %s", symbol, exc
            )
            return False
        if (
            not notional.is_finite()
            or notional <= 0
            or not entry_price.is_finite()
            or entry_price <= 0
        ):
            self.logger().error("[RESERVATION] %s has non-positive notional %s", symbol, notional)
            return False
        if symbol in self.active_coins:
            self.logger().error(
                "[RESERVATION] %s already owned by executor %s",
                symbol,
                self.active_coins[symbol],
            )
            return False

        metrics = self._entry_market_metrics(symbol)
        bucket_snapshot = self.bucket_tracker.bucket_snapshot(symbol, metrics)
        bucket_snapshot_before = dict(bucket_snapshot)
        fallback_reason = (
            "none"
            if cap_enabled and getattr(executor_config, "max_executed_open_orders", None) is not None
            else "cap_disabled_full_reservation"
            if cap_enabled
            else "none"
        )

        reserved = self.budget_allocator.reserve(
            executor_id=executor_id,
            symbol=symbol,
            amount=notional,
            grid_levels=self._dynamic_num_grids or self.config.num_grids,
            timestamp=now_ts,
        )
        if not reserved:
            self.logger().error(
                "[RESERVATION] %s executor %s could not reserve budget",
                symbol, executor_id,
            )
            return False
        theoretical = Decimal(str(executor_config.total_amount_quote))
        if cap_enabled and should_log(
            f"cap_aware_reservation_{executor_id}", interval_sec=60
        ):
            self.logger().info(
                "[CAP_AWARE_RESERVATION] symbol=%s executor_id=%s bucket=%s "
                "bucket_classification_reason=%s portfolio_reference=%s configured_buy_cap=%s "
                "effective_buy_cap=%s theoretical_grid_levels=%s executable_buy_levels=%s "
                "quote_per_level=%s theoretical_grid_budget=%s financial_reservation=%s "
                "reservation_difference=%s bucket_limit=%s bucket_headroom_before=%s "
                "bucket_headroom_after=%s fallback_reason=%s",
                symbol,
                executor_id,
                bucket_snapshot["bucket"],
                bucket_snapshot["reason"],
                self.config.risk_reference_balance,
                getattr(executor_config, "max_executed_open_orders", None),
                custom_info.get("executable_buy_levels")
                if cap_enabled else None,
                custom_info.get("planned_grid_levels"),
                custom_info.get("executable_buy_levels"),
                custom_info.get("quote_per_level"),
                theoretical,
                notional,
                theoretical - notional,
                bucket_snapshot["limit"],
                bucket_snapshot["remaining"],
                max(0.0, float(bucket_snapshot["remaining"]) - float(notional)),
                fallback_reason,
            )

        exposure_added = False
        active_added = False
        risk_attempted = False
        try:
            self.bucket_tracker.set_pending(
                symbol, float(notional), metrics=metrics
            )
            self._update_exposure_tracking(symbol, notional)
            exposure_added = True
            self.active_coins[symbol] = executor_id
            active_added = True
            risk_attempted = True
            self.risk_manager.register_open_trade(
                symbol=symbol,
                notional=notional,
                now=now_ts,
            )
            bucket_snapshot_after = self.bucket_tracker.bucket_snapshot(
                symbol, metrics
            )
            custom_info.update({
                "entry_risk_bucket": bucket_snapshot_after["bucket"],
                "entry_bucket_classification_reason": bucket_snapshot_after["reason"],
                "entry_bucket_volume_24h_quote": (
                    metrics.volume_24h_usd if metrics is not None else None
                ),
                "entry_bucket_spread_pct": (
                    metrics.spread_pct if metrics is not None else None
                ),
                "entry_bucket_limit_pct": bucket_snapshot_after["limit_pct"],
                "entry_bucket_limit_quote": bucket_snapshot_after["limit"],
                "entry_bucket_exposure_before": bucket_snapshot_before["used"],
                "entry_bucket_exposure_after": bucket_snapshot_after["used"],
                "entry_bucket_available_before": bucket_snapshot_before["remaining"],
                "entry_bucket_available_after": bucket_snapshot_after["remaining"],
                "entry_theoretical_grid_budget": str(theoretical_notional),
                "entry_financial_reservation": str(notional),
                "entry_effective_buy_cap": custom_info.get(
                    "effective_buy_cap",
                    getattr(executor_config, "max_executed_open_orders", None),
                ),
                "entry_portfolio_reference": float(
                    self.config.risk_reference_balance
                ),
                "entry_bucket_timestamp": float(now_ts),
            })
        except Exception as exc:
            self.logger().error("[RESERVATION] %s registration failed: %s", symbol, exc)
            if risk_attempted:
                self.risk_manager.release_allocation(symbol)
            if active_added:
                self.active_coins.pop(symbol, None)
            if exposure_added:
                self._update_exposure_tracking(symbol, -notional)
            self.bucket_tracker.clear_coin(symbol)
            self.budget_allocator.release(executor_id)
            return False

        high_water_marks = getattr(
            getattr(self, "professional_risk_manager", None),
            "position_high_water_marks",
            {},
        )
        entry_price_store_record = None
        entry_price_store = getattr(self, "entry_price_store", None)
        get_entry_record = getattr(entry_price_store, "get_record", None)
        if callable(get_entry_record):
            try:
                record = get_entry_record(symbol)
                if isinstance(record, dict):
                    entry_price_store_record = record
            except Exception as exc:
                self.logger().warning(
                    "[CREATE_ROLLBACK] pair=%s could not snapshot persisted "
                    "entry metadata: %s",
                    symbol,
                    exc,
                )
        rollback_state = {
            "active_coin": self.active_coin,
            "active_executor_id": self.active_executor_id,
            "active_executor_notional": self._active_executor_notional,
            "next_allocation_quote": self._next_allocation_quote,
            "last_switch_time": self.last_switch_time,
            "last_grid_creation_time": self.last_grid_creation_time,
            "last_grid_price_present": symbol in self.last_grid_price,
            "last_grid_price": self.last_grid_price.get(symbol),
            "coin_performance_present": symbol in self.coin_performance,
            "coin_performance": self.coin_performance.get(symbol),
            "high_water_mark_present": symbol in high_water_marks,
            "high_water_mark": high_water_marks.get(symbol),
            "entry_price_present": symbol in self.entry_prices,
            "entry_price": self.entry_prices.get(symbol),
            "entry_price_store_record": entry_price_store_record,
        }
        rollback_states = getattr(
            self, "_pending_create_rollback_states", None
        )
        if rollback_states is None:
            rollback_states = self._pending_create_rollback_states = {}
        rollback_states[executor_id] = rollback_state

        if primary:
            self.active_executor_id = executor_id
            self._active_executor_notional = notional
            self._next_allocation_quote = None
        if not hasattr(self, "_executor_creation_times"):
            self._executor_creation_times = {}
        self._executor_creation_times[executor_id] = now_ts
        if not hasattr(self, "_executor_creation_timestamps"):
            self._executor_creation_timestamps = {}
        self._executor_creation_timestamps[executor_id] = now_ts
        if hasattr(self, "professional_risk_manager"):
            self.professional_risk_manager.position_high_water_marks.pop(symbol, None)
        self.entry_prices[symbol] = entry_price
        if self.entry_price_store:
            try:
                self.entry_price_store.save(symbol, entry_price, executor_id=executor_id)
            except Exception as exc:
                self.logger().error("T1-K4: Failed to persist entry price for %s: %s", symbol, exc)
        self.last_grid_creation_time = now_ts
        self.last_grid_price[symbol] = entry_price
        self.logger().info("📌 Entry state committed for %s: €%.4f", symbol, float(entry_price))
        self.logger().info(
            "📊 Active coins: %s (%s/%s)",
            list(self.active_coins), len(self.active_coins), self._get_current_max_slots(),
        )
        return True

    def rollback_failed_create_action(self, action) -> bool:
        """Undo reservations when a created action was not started or persisted."""
        executor_config = getattr(action, "executor_config", None)
        symbol = getattr(executor_config, "trading_pair", None)
        executor_id = getattr(executor_config, "id", None)
        if (
            not symbol
            or not executor_id
            or self.active_coins.get(symbol) != executor_id
        ):
            return False
        cleared = self._clear_position_tracking_after_confirmed_close(
            symbol,
            executor_id,
            reason="create_persistence_failed",
        )
        if not cleared:
            return False
        self.risk_manager.release_allocation(symbol)
        rollback_states = getattr(
            self, "_pending_create_rollback_states", {}
        )
        rollback_state = rollback_states.pop(executor_id, None)
        if rollback_state is None:
            if self.active_executor_id == executor_id:
                self.active_executor_id = None
                self.active_coin = None
                self._active_executor_notional = Decimal("0")
        else:
            self.active_coin = rollback_state["active_coin"]
            self.active_executor_id = rollback_state["active_executor_id"]
            self._active_executor_notional = rollback_state[
                "active_executor_notional"
            ]
            self._next_allocation_quote = rollback_state[
                "next_allocation_quote"
            ]
            self.last_switch_time = rollback_state["last_switch_time"]
            self.last_grid_creation_time = rollback_state[
                "last_grid_creation_time"
            ]
            if rollback_state["last_grid_price_present"]:
                self.last_grid_price[symbol] = rollback_state[
                    "last_grid_price"
                ]
            else:
                self.last_grid_price.pop(symbol, None)
            if rollback_state["coin_performance_present"]:
                self.coin_performance[symbol] = rollback_state[
                    "coin_performance"
                ]
            else:
                self.coin_performance.pop(symbol, None)
            high_water_marks = getattr(
                self.professional_risk_manager,
                "position_high_water_marks",
                {},
            )
            if rollback_state["high_water_mark_present"]:
                high_water_marks[symbol] = rollback_state["high_water_mark"]
            else:
                high_water_marks.pop(symbol, None)
            if rollback_state["entry_price_present"]:
                self.entry_prices[symbol] = rollback_state["entry_price"]
            else:
                self.entry_prices.pop(symbol, None)
            entry_price_store = getattr(self, "entry_price_store", None)
            entry_price_record = rollback_state["entry_price_store_record"]
            if entry_price_store:
                try:
                    if entry_price_record is not None:
                        entry_price_store.save(
                            symbol,
                            entry_price_record["price"],
                            executor_id=entry_price_record["executor_id"],
                            timestamp=entry_price_record["timestamp"],
                        )
                    else:
                        entry_price_store.delete(symbol)
                except Exception as exc:
                    self.logger().error(
                        "[CREATE_ROLLBACK] pair=%s failed to restore entry "
                        "metadata: %s",
                        symbol,
                        exc,
                    )
        for timestamps in (
            getattr(self, "_executor_creation_times", None),
            getattr(self, "_executor_creation_timestamps", None),
        ):
            if isinstance(timestamps, dict):
                timestamps.pop(executor_id, None)
        self.logger().error(
            "[CREATE_ROLLBACK] pair=%s executor_id=%s "
            "reason=PERSISTENCE_FAILED",
            symbol,
            executor_id,
        )
        return True

    def commit_create_action(self, action) -> None:
        """Discard rollback metadata after the orchestrator has started the action."""
        executor_config = getattr(action, "executor_config", None)
        executor_id = getattr(executor_config, "id", None)
        states = getattr(self, "_pending_create_rollback_states", None)
        if executor_id and isinstance(states, dict):
            states.pop(executor_id, None)

    def _score_entry_quality(self, symbol: str) -> float:
        try:
            trend = self.trend_calculator.get_trend(symbol) if self.trend_calculator else None
            spread = float(getattr(self, "pair_spreads", {}).get(symbol, 0.005))
            volatility = float(trend.volatility) if trend and trend.volatility else 0.02
            result = self.quality_scorer.score(
                regime=self._last_detected_regime or "NEUTRAL",
                rsi=50.0,
                spread_pct=spread,
                depth_multiple=1.0,
                atr_pct=volatility,
                btc_1h_pct=0.0,
            )
            score = float(result.total)
            self.logger().info(
                "🎯 Quality score %s: %.0f/100 (regime=%s spread=%s vol=%s)",
                symbol, score, result.regime, result.spread, result.volatility,
            )
            return score
        except Exception as exc:
            self.logger().warning("⚠️  Quality scorer failed: %s", exc)
            return 50.0

    def _calculate_entry_notional(
        self,
        symbol: str,
        allocation,
        raw_available_balance: Decimal,
    ) -> Optional[Decimal]:
        """Apply every configured position-size adjustment once for all new-entry routes."""
        base_size = allocation.capital_per_coin

        regime_detection_cfg = getattr(self.config, "adaptive_regime_detection", {}) or {}
        if (
            self._last_detected_regime == "BEAR"
            and regime_detection_cfg.get("bear_auto_light_enabled", False)
        ):
            multiplier = Decimal(str(regime_detection_cfg.get("bear_size_multiplier", 0.5)))
            original = base_size
            base_size *= multiplier
            self.logger().info(
                "🐻✨ BEAR-LIGHT sizing: %.2f × %s = %.2f %s",
                float(original), multiplier, float(base_size), self.config.quote_asset,
            )

        if self.time_based_filter:
            decision = self.time_based_filter.check_trading_permission()
            before_time = base_size
            base_size = Decimal(str(
                self.time_based_filter.get_position_size_adjustment(float(base_size))
            ))
            if decision.risk_multiplier != 1.0:
                self.logger().info(
                    "⏰ Feature 1.2: Position size adjusted by %sx (%.2f → %.2f)",
                    decision.risk_multiplier, float(before_time), float(base_size),
                )

        adjusted_size = self._calculate_volatility_adjusted_position_size(symbol, base_size)
        if self.liquidity_aware_sizer and base_size > 0:
            adjusted_size = self.liquidity_aware_sizer.apply_sizing_cap(
                base_size=base_size,
                calculated_multiplier=float(adjusted_size / base_size),
                coin_symbol=symbol,
            )

        if adjusted_size > base_size:
            self.logger().warning(
                "⚠️  Adjusted size (%.2f) exceeds sized base (%.2f) before final caps",
                float(adjusted_size), float(base_size),
            )

        if getattr(self.config, "daily_kill_switch_enabled", True):
            if self.risk_manager.is_coin_disabled_today(symbol):
                self.logger().warning(
                    "🚫 COIN_DISABLED_TODAY %s: daily_pnl=%.2f < -2R — skipping",
                    symbol, self.risk_manager.get_coin_daily_pnl(symbol),
                )
                return None
            if self.risk_manager.is_coin_halved_today(symbol):
                self.logger().info(
                    "📉 HALF_SIZE_TODAY %s: daily_pnl=%.2f < -1R — applying 0.5x once",
                    symbol, self.risk_manager.get_coin_daily_pnl(symbol),
                )
                adjusted_size *= Decimal("0.5")

        self._quality_score = self._score_entry_quality(symbol)
        quality_multiplier = Decimal(str(quality_size_multiplier(
            int(self._quality_score),
            halved=False,
        )))
        if quality_multiplier != Decimal("1"):
            before_quality = adjusted_size
            adjusted_size *= quality_multiplier
            self.logger().info(
                "📊 Quality sizing %s: score=%.0f → %sx (%.2f→%.2f)",
                symbol, self._quality_score, quality_multiplier,
                float(before_quality), float(adjusted_size),
            )

        parallel_slots = min(self.max_simultaneous_coins, max(1, allocation.num_coins))
        final_cap = raw_available_balance
        if parallel_slots > 1:
            final_cap = min(
                final_cap,
                raw_available_balance * Decimal("0.90") / Decimal(str(parallel_slots)),
            )
        else:
            final_cap = min(final_cap, allocation.available_capital)
        if adjusted_size > final_cap:
            self.logger().info(
                "📊 FINAL SLOT CAP %s: %.2f → %.2f (after all size multipliers)",
                symbol, float(adjusted_size), float(final_cap),
            )
            adjusted_size = final_cap

        return max(Decimal("0"), adjusted_size)

    def _finalize_entry_notional(
        self,
        symbol: str,
        size: Decimal,
        raw_available_balance: Decimal,
        grid_action=None,
    ) -> Optional[Decimal]:
        """Apply final fail-closed risk, bucket and balance checks to the exact proposed size."""
        if not self._professional_risk_allows(symbol):
            return None

        try:
            from multi_coin_grid_pro.persistence.trade_label_store import session_from_utc

            session = session_from_utc(self.market_data_provider.time())
            if self.session_edge_detector.should_avoid_session(
                session=session,
                labels=self._trade_labels,
                coin=symbol,
            ):
                self.logger().info("⏰ Session edge: avoiding %s in %s", symbol, session)
                return None
        except Exception as exc:
            self.logger().warning("⚠️  Session edge check failed: %s", exc)
            return None

        final_risk_size = size
        if grid_action is not None and self._cap_aware_reservation_enabled():
            try:
                theoretical, reservation, minimum_grid = self._reservation_for_grid_action(
                    grid_action
                )
            except ValueError as exc:
                self.logger().warning(
                    "[CAP_AWARE_REJECTED] symbol=%s binding_limit=PLAN "
                    "reason=INVALID_RESERVATION detail=%s",
                    symbol,
                    exc,
                )
                return None
            if theoretical < minimum_grid:
                self.logger().info(
                    "[CAP_AWARE_REJECTED] symbol=%s binding_limit=MINIMUM_GRID "
                    "required_grid_budget=%s available_grid_budget=%s "
                    "rejection_reason=INSUFFICIENT_THEORETICAL_GRID",
                    symbol,
                    minimum_grid,
                    theoretical,
                )
                return None
            limited, binding = self._limit_slot_to_risk_budget(symbol, reservation)
            if limited < reservation:
                self._emit_risk_budget_denial(symbol, limited, reservation, binding)
                self.logger().info(
                    "[CAP_AWARE_REJECTED] symbol=%s binding_limit=%s "
                    "required_grid_budget=%s required_financial_reservation=%s "
                    "available_headroom=%s rejection_reason=INSUFFICIENT_RISK_BUDGET",
                    symbol,
                    binding or "risk",
                    theoretical,
                    reservation,
                    limited,
                )
                self._release_capital_skipped_monitoring(symbol)
                return None
            final_risk_size = reservation
        else:
            fits, limited = self._slot_fits_risk_budget(symbol, size)
            if not fits:
                self._release_capital_skipped_monitoring(symbol)
                return None
            final_risk_size = limited

        try:
            decision = self.entry_gateway.can_enter(
                symbol=symbol,
                requested_notional=final_risk_size,
                now=self.market_data_provider.time(),
                quality_score=int(self._quality_score),
            )
            if not decision.allowed:
                self.logger().info("🚪 Entry gateway blocked %s: %s", symbol, decision.reason)
                return None
        except Exception as exc:
            self.logger().warning("⚠️  Entry gateway failed for %s: %s", symbol, exc)
            return None

        metrics = self._entry_market_metrics(symbol)
        try:
            bucket_ok, bucket_reason = self.bucket_tracker.can_add(
                symbol, float(final_risk_size), metrics=metrics
            )
            if not bucket_ok:
                self.logger().info("🪣 Bucket cap %s: %s", symbol, bucket_reason)
                return None
        except Exception as exc:
            self.logger().warning("⚠️  Bucket tracker failed for %s: %s", symbol, exc)
            return None

        budget_check = self.budget_allocator.check_budget(
            total_balance=raw_available_balance,
            required_quote=final_risk_size,
            symbol=symbol,
        )
        if not budget_check.is_allowed:
            self.logger().warning("🚫 Budget check failed for %s: %s", symbol, budget_check.reason)
            return None

        return (
            size
            if grid_action is not None and self._cap_aware_reservation_enabled()
            else final_risk_size
        )

    def _risk_budget_admits_slot(self, symbol: str) -> bool:
        """
        Selection-time precheck with the same limits as _slot_fits_risk_budget: the final slot can
        never exceed the risk headroom, so a coin whose headroom is below the minimum viable slot
        is unfundable regardless of sizing and must not be selected.
        """
        preview = self._minimum_cap_aware_reservation(symbol)
        if preview is None:
            self._emit_risk_budget_denial(
                symbol, Decimal("0"), Decimal("0"), "unverifiable_grid_plan"
            )
            return False
        minimum_grid, minimum_reservation = preview
        headroom, binding = self._limit_slot_to_risk_budget(symbol, minimum_reservation)
        if headroom >= minimum_reservation:
            return True
        if self._cap_aware_reservation_enabled() and should_log(
            f"cap_aware_rejected_{symbol}", interval_sec=60
        ):
            self.logger().info(
                "[CAP_AWARE_REJECTED] symbol=%s bucket=%s binding_limit=%s "
                "required_grid_budget=%s required_financial_reservation=%s "
                "available_headroom=%s rejection_reason=INSUFFICIENT_RISK_BUDGET",
                symbol,
                self.bucket_tracker.profile_for(
                    symbol,
                    self._entry_market_metrics(symbol),
                ).bucket.value,
                binding or "risk",
                minimum_grid,
                minimum_reservation,
                headroom,
            )
        self._emit_risk_budget_denial(symbol, headroom, minimum_reservation, binding)
        if should_log(f"capital_precheck_{symbol}", interval_sec=300):
            self.logger().info(
                f"CAPITAL PRECHECK {symbol}: {binding or 'risk'} headroom {headroom:.2f} "
                f"< minimum commitment {minimum_reservation:.2f} {self.config.quote_asset} "
                f"(minimum grid {minimum_grid:.2f}) - trying next candidate"
            )
        return False

    def _note_schedule_pause(self, reason: Optional[str]) -> None:
        """Emit one schedule_pause event per pause window (reason change); not a trade intent."""
        previous = getattr(self, "_schedule_pause_reason", None)
        self._schedule_pause_reason = reason
        if reason is None or reason == previous:
            return
        event_logger = getattr(self, "event_logger", None)
        if not event_logger:
            return
        try:
            event_logger.emit_schedule_pause(reason=reason, connector=self.config.connector_name)
        except Exception as e:
            self.logger().debug(f"Failed to emit schedule pause: {e}")

    def _emit_risk_budget_denial(self, symbol: str, headroom: Decimal, minimum: Decimal, binding: str) -> None:
        """
        Count every precheck rejection for WHY-NO-TRADE (only the text log is throttled), but at most
        once per symbol per decision tick: primary pick, fallbacks and multi-slot may re-check a coin.
        """
        event_logger = getattr(self, "event_logger", None)
        if not event_logger:
            return
        tick = getattr(self, "_entry_gate_tick", 0)
        emitted = getattr(self, "_risk_budget_denial_ticks", None)
        if emitted is None:
            emitted = self._risk_budget_denial_ticks = {}
        if emitted.get(symbol) == tick:
            return
        emitted[symbol] = tick
        try:
            event_logger.emit_gate_denied(
                correlation_id=f"risk_budget_{symbol}_{tick}",
                symbol=symbol,
                stage=Stage.RISK,
                reason_code=ReasonCode.INSUFFICIENT_RISK_BUDGET,
                reason_msg=(
                    f"{binding or 'risk'} headroom {headroom:.2f} < minimum viable {minimum:.2f} "
                    f"{self.config.quote_asset}"
                ),
                metadata={
                    "headroom_quote": float(headroom),
                    "minimum_viable_quote": float(minimum),
                    "binding_limit": binding or "risk",
                },
                connector=self.config.connector_name,
            )
        except Exception as e:
            self.logger().debug(f"Failed to emit risk budget denial for {symbol}: {e}")

    def _bitget_spot_entry_pool_guard_enabled(self) -> bool:
        connector = str(getattr(self.config, "connector_name", "")).removesuffix("_paper_trade")
        return connector == "bitget" and str(getattr(self.config, "quote_asset", "")).upper() == "USDT"

    def _reject_not_in_monitored_pool(self, symbol: str) -> None:
        tick = getattr(self, "_entry_gate_tick", 0)
        emitted = getattr(self, "_not_in_monitored_pool_ticks", None)
        if emitted is None:
            emitted = self._not_in_monitored_pool_ticks = {}
        if emitted.get(symbol) == tick:
            return
        emitted[symbol] = tick

        pool_size = len(getattr(self, "monitored_coins", []) or [])
        self.logger().warning(
            "[ENTRY_REJECTED] pair=%s reason_code=NOT_IN_MONITORED_POOL monitored_pool_size=%s",
            symbol, pool_size,
        )
        event_logger = getattr(self, "event_logger", None)
        if event_logger:
            try:
                event_logger.emit_gate_denied(
                    correlation_id=f"not_in_monitored_pool_{symbol}_{tick}",
                    symbol=symbol,
                    stage=Stage.EXECUTION,
                    reason_code=ReasonCode.NOT_IN_MONITORED_POOL,
                    reason_msg="Candidate is not in the current monitored coin pool",
                    metadata={"monitored_pool_size": pool_size},
                    connector=self.config.connector_name,
                )
            except Exception as e:
                self.logger().debug(f"Failed to emit monitored-pool denial for {symbol}: {e}")

    def _new_entry_pool_available(self) -> bool:
        if not self._bitget_spot_entry_pool_guard_enabled():
            return True
        if getattr(self, "monitored_coins", None):
            return True
        self._reject_not_in_monitored_pool("N/A")
        return False

    def _entry_pool_allows(self, symbol: str) -> bool:
        if not self._bitget_spot_entry_pool_guard_enabled():
            return True
        if symbol in (getattr(self, "monitored_coins", None) or []):
            return True
        self._reject_not_in_monitored_pool(symbol)
        self._last_entry_gate_rejection = "NOT_IN_MONITORED_POOL"
        return False

    def _entry_pool_exclusions(self) -> set:
        if not self._bitget_spot_entry_pool_guard_enabled():
            return set()
        monitored = set(getattr(self, "monitored_coins", None) or [])
        trends = getattr(getattr(self, "trend_calculator", None), "trends", {}) or {}
        stale_candidates = set(trends) - monitored
        for symbol in sorted(stale_candidates):
            self._reject_not_in_monitored_pool(symbol)
        return stale_candidates

    def _entry_candidate_allowed(self, symbol: str) -> bool:
        """Selection gate: fundable within the risk budget, then the (unchanged) SmartEntry filter."""
        if not self._entry_pool_allows(symbol):
            return False
        if not self._risk_budget_admits_slot(symbol):
            self._last_entry_gate_rejection = "risk_budget"
            return False
        if not self._check_smart_entry_filter(symbol):
            self._last_entry_gate_rejection = "smart_entry"
            return False
        self._last_entry_gate_rejection = None
        return True

    def _select_entry_fallback(self, excluded_coins: set, use_multi_timeframe: bool,
                               candidate_rejections: list) -> Optional[str]:
        """First top-10 fallback (rank #2 onward) passing risk_budget, SmartEntry (incl. ATR fee edge),
        MTF protection and, if enabled, the MTF buy conditions (Downtrend Gate)."""
        if not hasattr(self.trend_calculator, '_debug_info'):
            return None
        top_10 = self.trend_calculator._debug_info.get('top_10', [])
        for i, (fallback_coin, fallback_trend) in enumerate(top_10[1:], start=2):
            if not self._entry_pool_allows(fallback_coin):
                continue
            if fallback_coin in self.active_coins:
                self.logger().debug(f"   {i}. {fallback_coin}: SKIPPED (already active)")
                continue
            if fallback_coin in excluded_coins:
                self.logger().debug(f"   {i}. {fallback_coin}: SKIPPED (blacklist)")
                continue
            if not self._entry_candidate_allowed(fallback_coin):
                gate = self._record_entry_rejection(candidate_rejections, fallback_coin)
                self.logger().debug(f"   {i}. {fallback_coin}: REJECTED ({gate})")
                continue
            if not self._check_multi_timeframe_buy(fallback_coin):
                self.logger().warning(f"⏱️  {fallback_coin}: Blocked by multi-timeframe protection")
                self._record_entry_rejection(candidate_rejections, fallback_coin, "multi_timeframe")
                continue
            if use_multi_timeframe and not self._check_multi_timeframe_buy_conditions(fallback_coin):
                self.logger().debug(f"   {i}. {fallback_coin}: REJECTED (multi-timeframe)")
                self._record_entry_rejection(candidate_rejections, fallback_coin, "multi_timeframe")
                continue
            self.logger().info(
                f"✅ Fallback: {fallback_coin} (#{i}) passes ALL filters! "
                f"Trend: {fallback_trend:+.2f}%"
            )
            return fallback_coin
        return None

    def _record_entry_rejection(self, candidate_rejections: list, symbol: str, filter_name: Optional[str] = None) -> str:
        """Append a funnel rejection; defaults to the gate that rejected the last _entry_candidate_allowed call."""
        filter_name = filter_name or getattr(self, "_last_entry_gate_rejection", None) or "smart_entry"
        candidate_rejections.append({"symbol": symbol, "filter": filter_name})
        return filter_name

    @staticmethod
    def _entry_rejection_reason(candidate_rejections: list) -> str:
        """Selection-funnel reason that names the gate(s) that actually rejected the top coins."""
        counts: Dict[str, int] = {}
        for rej in candidate_rejections:
            counts[rej.get("filter", "unknown")] = counts.get(rej.get("filter", "unknown"), 0) + 1
        if set(counts) == {"risk_budget"}:
            return "All top coins rejected by risk budget (INSUFFICIENT_RISK_BUDGET)"
        if set(counts) == {"smart_entry"}:
            return "All top coins rejected by SmartEntry filters"
        if not counts:
            return "No eligible coin in top 10 (all skipped: active or blacklisted)"
        detail = ", ".join(f"{name}={count}" for name, count in sorted(counts.items()))
        return f"All top coins rejected by entry filters ({detail})"

    def _release_capital_skipped_monitoring(self, symbol: str) -> None:
        """A coin skipped only for insufficient capital must not run into MONITORING_TIMEOUT/blacklist."""
        if self.monitoring_coin == symbol:
            self.monitoring_coin = None
            self.monitoring_start_time = 0

    def _check_position_limits(self, symbol: str, requested_allocation: Optional[Decimal] = None) -> bool:
        """
        Phase 1.4: Check if position limits allow creating executor for this coin

        Phase 2: Integrated with RiskGuard v2.0 + EventLogger for observability.
        Emits gate_denied events with stage=RISK when limits exceeded.

        Limits are fractions of the risk reference balance and apply to every position,
        including the first one. Any error blocks the entry (fail-closed).

        Args:
            symbol: Trading pair symbol
            requested_allocation: Sized notional of the new grid; falls back to the
                nominal per-coin request when not supplied

        Returns:
            True if position limits allow, False otherwise
        """
        try:
            import uuid

            # Generate correlation ID for this Risk stage check
            correlation_id = str(uuid.uuid4())

            # Calculate new exposure
            if requested_allocation is None:
                requested_allocation = self._next_allocation_quote if self._next_allocation_quote else Decimal(
                    str(self.config.total_amount_quote))
            new_exposure = requested_allocation
            current_coin_exposure = self.current_exposure_per_coin.get(symbol, Decimal("0"))

            total_capital = Decimal(str(self.config.risk_reference_balance))
            if total_capital <= 0:
                self.logger().error("Position limits: risk reference balance must be positive - blocking entry")
                return False

            # Phase 2: Use RiskGuard v2.0 for exposure checks + event emission
            allowed, reason = self.risk_guard_v2.can_open_position(
                symbol=symbol,
                size_eur=new_exposure,
                correlation_id=correlation_id
            )

            if not allowed:
                self.logger().warning(f"⚠️  RiskGuard denied position: {reason}")
                return False

            # Emit gate_passed event for successful risk check
            if self.event_logger and self.event_logger.enabled:
                self.event_logger.emit_gate_passed(
                    correlation_id=correlation_id,
                    symbol=symbol,
                    stage=Stage.RISK,
                    metadata={
                        "exchange": self.config.connector_name,
                        "strategy": "spot_grid",
                        "final_reason": "risk limits passed",
                        "position_size_eur": float(new_exposure),
                        "current_coin_exposure": float(current_coin_exposure),
                        "total_capital": float(total_capital)
                    }
                )

            # Legacy code below (kept for backward compatibility, but RiskGuard already checked this)

            max_per_coin_frac = exposure_pct_to_fraction(self.config.max_exposure_per_coin_pct)
            max_total_frac = exposure_pct_to_fraction(self.config.max_total_exposure_pct)

            # 1. Per-coin limit applies to every new position, not only to an already active coin
            max_per_coin = total_capital * max_per_coin_frac
            if current_coin_exposure + new_exposure > max_per_coin:
                self.logger().warning(
                    f"⚠️  Max exposure per coin exceeded for {symbol}:\n"
                    f"   Current: €{current_coin_exposure:.2f}\n"
                    f"   New: €{new_exposure:.2f}\n"
                    f"   Limit: €{max_per_coin:.2f} ({max_per_coin_frac * 100}%)"
                )
                return False

            # 2. Total limit applies to the first position as well
            new_total_exposure = self.total_exposure - current_coin_exposure + new_exposure
            max_total = total_capital * max_total_frac
            if new_total_exposure > max_total:
                self.logger().warning(
                    f"⚠️  Max total exposure exceeded:\n"
                    f"   Current total: €{self.total_exposure:.2f}\n"
                    f"   New total: €{new_total_exposure:.2f}\n"
                    f"   Limit: €{max_total:.2f} ({max_total_frac * 100}%)"
                )
                return False

            return True

        except Exception as e:
            self.logger().error(f"❌ Error checking position limits - blocking entry (fail-closed): {e}")
            import traceback
            self.logger().error(traceback.format_exc())
            return False

    def _emit_execution_denial(
        self,
        symbol: str,
        reason_code: ReasonCode,
        reason_msg: str,
        correlation_id: str,
        metadata: Dict[str, Any]
    ) -> None:
        """
        Phase 3: Emit execution stage denial event.

        Args:
            symbol: Trading pair symbol
            reason_code: Execution denial reason code
            reason_msg: Human-readable reason
            correlation_id: UUID for event correlation
            metadata: Additional context
        """
        if not hasattr(self, 'event_logger') or not self.event_logger or not self.event_logger.enabled:
            return

        self.event_logger.emit_gate_denied(
            correlation_id=correlation_id,
            symbol=symbol,
            stage=Stage.EXECUTION,
            reason_code=reason_code,
            reason_msg=reason_msg,
            metadata=metadata
        )

    def _emit_regime_denial(
        self,
        symbol: str,
        reason_code: ReasonCode,
        reason_msg: str,
        correlation_id: str,
        metadata: Dict[str, Any]
    ) -> None:
        """
        Phase 3: Emit regime stage denial event.

        Args:
            symbol: Trading pair symbol
            reason_code: Regime denial reason code
            reason_msg: Human-readable reason
            correlation_id: UUID for event correlation
            metadata: Additional context
        """
        if not hasattr(self, 'event_logger') or not self.event_logger or not self.event_logger.enabled:
            return

        self.event_logger.emit_gate_denied(
            correlation_id=correlation_id,
            symbol=symbol,
            stage=Stage.REGIME,
            reason_code=reason_code,
            reason_msg=reason_msg,
            metadata=metadata
        )

    def _build_portfolio_risk(self) -> Optional[PortfolioRisk]:
        """
        US-005: Build PortfolioRisk object for ProfessionalRiskManager; None means "unknown".

        Daily-loss definitions (intentionally different, all vs the same 3% setting):
        - GlobalRiskManager: GROSS realised losses (wins not netted) / risk reference, percent.
        - ProfessionalRiskManager (this method): NET realised P&L today (UTC) / risk equity, fraction.
        - RiskGuardV2: equity drawdown incl. unrealised P&L vs the daily start equity, percent.
        - DrawdownTracker: working-capital drawdown (quote + active positions), percent.
        """
        try:
            # Equity = total quote + valued bot positions (see _calculate_risk_equity); the
            # daily figure is NET realised P&L of today (UTC) over that equity, as a fraction.
            total_equity, equity_reason = self._calculate_risk_equity()
            if total_equity is None:
                self.logger().error(f"Risk equity unavailable - blocking entries: {equity_reason}")
                return None

            # Calculate daily PnL
            daily_pnl = Decimal("0")
            daily_pnl_pct = 0.0
            if hasattr(self, 'risk_manager') and self.risk_manager:
                daily_pnl = self.risk_manager.daily_realised_pnl
                daily_pnl_pct = float(daily_pnl / total_equity)

            # Count recent wins/losses from professional risk manager
            recent_trades = self.professional_risk_manager.recent_trades
            recent_wins = sum(1 for t in recent_trades[-20:] if t.get("pnl_pct", 0) > 0)
            recent_losses = sum(1 for t in recent_trades[-20:] if t.get("pnl_pct", 0) <= 0)
            win_rate = recent_wins / max(1, recent_wins + recent_losses)

            return PortfolioRisk(
                total_equity=total_equity,
                daily_pnl=daily_pnl,
                daily_pnl_pct=daily_pnl_pct,
                max_daily_loss_pct=self.professional_risk_manager.max_daily_loss_pct,
                open_positions=len(self.active_coins),
                max_positions=self.professional_risk_manager.max_positions,
                recent_wins=recent_wins,
                recent_losses=recent_losses,
                win_rate=win_rate,
                highly_correlated_positions=[],  # TODO: implement correlation tracking
                correlation_risk_score=0.0,
            )
        except Exception as e:
            self.logger().error(f"Error building portfolio risk - blocking entries: {e}")
            return None

    def _professional_risk_allows(self, symbol: str) -> bool:
        """US-005 entry check; blocks when equity is unknown or the risk manager refuses."""
        portfolio_risk = self._build_portfolio_risk()
        if portfolio_risk is None:
            self.logger().warning(f"🛡️  Risk Manager blocked {symbol}: equity data unavailable")
            return False
        can_open, risk_reason = self.professional_risk_manager.can_open_new_position(
            symbol=symbol,
            confidence=0.7,  # Default confidence for grid entries
            portfolio_risk=portfolio_risk
        )
        if not can_open:
            self.logger().warning(f"🛡️  Risk Manager blocked {symbol}: {risk_reason}")
        return can_open

    def _calculate_risk_equity(self) -> Tuple[Optional[Decimal], str]:
        """
        Equity for risk percentages: total quote (free + locked in orders) plus the mark-to-market
        of inventory held by RUNNING/NOT_STARTED executors. Returns (None, reason) when the
        inputs are missing so callers fail closed.

        Deliberately a safe LOWER bound: executors that are SHUTTING_DOWN, inventory outside
        executors and partially filled open orders are not counted (they only make a loss look
        larger), while partial fills of take-profit orders are subtracted so proceeds already in
        the quote balance are not counted twice.
        """
        fresh, fresh_reason = self._balance_data_fresh()
        if not fresh:
            return None, fresh_reason
        try:
            quote_total = Decimal(str(self.connector.get_balance(self._balance_currency)))
            if quote_total <= 0:
                return None, f"{self._balance_currency} balance unavailable or zero"
            in_flight = getattr(self.connector, "in_flight_orders", {}) or {}
            equity = quote_total
            for ei in self.executors_info or []:
                if getattr(ei, "status", None) not in (RunnableStatus.RUNNING, RunnableStatus.NOT_STARTED):
                    continue
                ci = ei.custom_info or {}
                size = Decimal(str(ci.get('position_size_quote', 0)))
                value = size + Decimal(str(ci.get('position_pnl_quote', 0))) + Decimal(
                    str(ci.get('position_fees_quote', 0)))
                if value <= 0:
                    continue
                break_even = Decimal(str(ci.get('break_even_price', 0)))
                if size > 0 and break_even > 0:
                    mark = value / (size / break_even)
                    for lvl in (ci.get('levels_by_state') or {}).get('CLOSE_ORDER_PLACED', []):
                        close_id = lvl.get('active_close_order')
                        if not close_id:
                            continue
                        order = in_flight.get(close_id)
                        if order is None:
                            return None, f"close order {close_id} of {ei.config.trading_pair} not tracked"
                        value -= Decimal(str(order.executed_amount_base)) * mark
                equity += max(value, Decimal("0"))
            return equity, "ok"
        except Exception as e:
            return None, f"equity calculation failed: {e}"

    async def _run_dynamic_pair_scan(self) -> None:
        """
        US-007: Run dynamic pair manager scan.

        Scans all available pairs and updates the active pair pool
        based on volume, spread, and trend scores.
        """
        if not self.dynamic_pair_manager:
            return

        try:
            self.logger().info("🔍 US-007: Starting dynamic pair scan...")
            scan_started = time.time()
            scanned_count = await self.dynamic_pair_manager.full_scan()

            if scanned_count > 0:
                # Get top pairs
                active_pairs = self.dynamic_pair_manager._select_best_pairs(
                    self.config.max_coins_to_monitor
                )

                expected_monitored = list(self.monitored_coins)
                ranked_pairs = sorted(
                    active_pairs,
                    key=lambda pair: (
                        -getattr(self.dynamic_pair_manager.all_pairs.get(pair), 'score', 0), pair
                    ),
                )
                now = self.market_data_provider.time()
                cooldown = getattr(self.config, 'pool_membership_cooldown_seconds', 0)
                join_times = getattr(self, '_pool_join_time', {})
                cooling_pairs = [
                    pair for pair in self.monitored_coins
                    if cooldown > 0 and now - join_times.get(pair, now) < cooldown
                ]
                self._monitoring_candidates = ranked_pairs + list(
                    getattr(self.dynamic_pair_manager, 'candidate_pairs', None) or []
                )
                pool_candidates = cooling_pairs + ranked_pairs + self.monitored_coins + self._monitoring_candidates
                await self._prepare_monitoring_candidates(pool_candidates)
                new_monitored = self._bounded_monitored_coins(pool_candidates)
                new_pairs = set(new_monitored) - set(expected_monitored)
                dropped_pairs = set(expected_monitored) - set(new_monitored)

                if new_pairs or dropped_pairs:
                    self.logger().info(
                        f"📊 US-007: Pair rotation - "
                        f"New: {list(new_pairs)[:5]}, "
                        f"Dropped: {list(dropped_pairs)[:5]}"
                    )

                if not self._apply_monitored_pool(expected_monitored, new_monitored, now):
                    return
                self._log_monitoring_selection(
                    method="dynamic_pair_manager",
                    available=len(self.dynamic_pair_manager.all_pairs),
                    threshold_qualified=self.dynamic_pair_manager.last_threshold_qualified,
                    blacklist_excluded=self.dynamic_pair_manager.last_blacklist_excluded,
                    candidates=self._monitoring_candidates,
                )

            # Propagate volume/spread from DPM scan into pair_volumes/pair_spreads
            # so the bucket-tracker can build MarketMetrics for any scanned coin.
            # PairMetrics.spread_pct is in %; pair_spreads stores fractions (÷100).
            if self.dynamic_pair_manager.all_pairs:
                is_bitget = 'bitget' in self.config.connector_name.lower()
                for sym, pm in self.dynamic_pair_manager.all_pairs.items():
                    if not is_bitget:
                        if pm.volume_24h > 0:
                            self.pair_volumes[sym] = pm.volume_24h
                        if pm.bid > 0 and pm.ask > 0:
                            self.pair_spreads[sym] = (pm.ask - pm.bid) / pm.bid
                        continue
                    if scanned_count <= 0:
                        continue
                    pair = normalize_bitget_pair(sym)
                    try:
                        values = (float(pm.volume_24h), float(pm.bid), float(pm.ask))
                        if pm.last_scanned < scan_started or not all(math.isfinite(v) for v in values):
                            continue
                        volume, bid, ask = values
                        if volume > 0 and bid > 0 and ask >= bid:
                            self.pair_volumes[pair] = volume
                            self.pair_spreads[pair] = (ask - bid) / bid
                    except (AttributeError, TypeError, ValueError):
                        continue
                self.logger().debug(
                    f"[US-007] pair_volumes updated: {len(self.pair_volumes)} pairs, "
                    f"pair_spreads: {len(self.pair_spreads)} pairs"
                )

            self.logger().info(f"✅ US-007: Scanned {scanned_count} pairs")

        except Exception as e:
            self.logger().warning(f"⚠️  US-007: Dynamic pair scan failed: {e}")

    def _update_exposure_tracking(self, symbol: str, amount: Decimal) -> None:
        """
        Phase 1.4: Update exposure tracking when executor is created/stopped

        Args:
            symbol: Trading pair symbol
            amount: Amount to add (positive) or remove (negative)
        """
        current = self.current_exposure_per_coin.get(symbol, Decimal("0"))
        new_exposure = current + amount
        new_total = self.total_exposure - current + max(new_exposure, Decimal("0"))

        if new_exposure <= 0:
            if symbol in self.current_exposure_per_coin:
                del self.current_exposure_per_coin[symbol]
        else:
            self.current_exposure_per_coin[symbol] = new_exposure
        self.total_exposure = new_total

        self.logger().debug(
            f"📊 Exposure updated: {symbol} = €{new_exposure:.2f}, "
            f"Total = €{self.total_exposure:.2f}"
        )

    def _check_entry_trend_filter(self, trading_pair: str) -> bool:
        """Return whether a pair meets the configured minimum trend score.

        Missing or invalid market data is treated as unavailable and therefore
        fails open; this filter must not halt trading because a data feed is
        temporarily incomplete.
        """
        config = getattr(self.config, "entry_trend_filter", None) or {}
        if not config.get("enabled", False):
            return True

        try:
            minimum_score = float(config.get("min_entry_trend_score", 0.0))
        except (TypeError, ValueError):
            minimum_score = 0.0
        if minimum_score <= 0:
            return True

        try:
            trend = self.trend_calculator.get_trend(trading_pair) if self.trend_calculator else None
            score = getattr(trend, "trend_score", None) if trend is not None else None
            score_value = float(score) if score is not None else None
        except (TypeError, ValueError, AttributeError):
            score_value = None

        if score_value is None or not math.isfinite(score_value):
            self.logger().info(
                f"ENTRY_FILTER_BYPASS symbol={trading_pair} "
                f"reason=ENTRY_TREND_SCORE_UNAVAILABLE score={score_value}"
            )
            return True

        if score_value < minimum_score:
            self.logger().info(
                f"ENTRY_BLOCKED symbol={trading_pair} "
                f"reason=ENTRY_TREND_SCORE_BELOW_MIN "
                f"score={score_value:.4f} min_score={minimum_score:.4f}"
            )
            return False
        return True

    def _should_create_new_grid(self, best_coin: str) -> bool:
        """
        Determine if we should create a new grid

        Phase 3: Enhanced switch logic with smart thresholds and cost calculation

        MULTI-COIN SUPPORT:
        - When max_simultaneous_coins > 1, allows multiple active coins
        - Creates new executor if room available (len(active_coins) < max)
        - Only switches if all slots are full

        Args:
            best_coin: Symbol of best trending coin

        Returns:
            True if should create new grid
        """
        self._next_allocation_quote = None
        now_val = self.market_data_provider.time()

        # MULTI-COIN: Check if best_coin is already trading
        if best_coin in self.active_coins:
            self.logger().info(f"✅ {best_coin} already has active executor - keep running")

            # Phase 3: Emit ALREADY_TRADING event
            correlation_id = str(uuid.uuid4())
            self._emit_execution_denial(
                symbol=best_coin,
                reason_code=ReasonCode.ALREADY_TRADING,
                reason_msg=f"{best_coin} already has active executor",
                correlation_id=correlation_id,
                metadata={
                    "active_coins": list(self.active_coins.keys()),
                    "slot_count": len(self.active_coins),
                    "max_slots": self.max_simultaneous_coins,
                    "timestamp": self.market_data_provider.time()
                }
            )

            return False

        # MULTI-COIN: Check if we have room for more coins
        max_slots_for_capital = self._get_current_max_slots()
        if max_slots_for_capital > 1:
            current_count = len(self.active_coins)
            if current_count < max_slots_for_capital:
                # ── Budget pre-check: avoid grid restart spam ──
                try:
                    avail = self.connector.get_available_balance(self._balance_currency)
                except Exception:
                    avail = Decimal(str(self.config.total_amount_quote))
                effective = avail - self.budget_allocator.total_reserved
                min_grid_capital = (
                    Decimal(str(self.config.num_grids))
                    * Decimal(str(self.config.min_order_amount_quote))
                )
                if effective < min_grid_capital:
                    if should_log("budget_precheck_blocked", interval_sec=300):
                        self.logger().info(
                            f"💰 Budget pre-check: insufficient capital for {best_coin} "
                            f"(effective={effective:.2f}, need={min_grid_capital:.2f})"
                        )
                    return False

                # Room available - create executor for best_coin (if meets other criteria)
                self.logger().info(
                    f"📊 Multi-coin mode: {current_count}/{self.max_simultaneous_coins} slots used - "
                    f"adding {best_coin}"
                )
                # 🔧 FIX: In multi-coin ADD mode, skip hold time check (only applies to SWITCHING)
                # Check risk manager and return True immediately to add the coin
                # Calculate per-coin capital allocation
                per_coin_capital = Decimal(str(self.config.total_amount_quote)) / \
                    Decimal(str(max(1, self.max_simultaneous_coins)))
                requested_notional = per_coin_capital
                allowed = self.risk_manager.can_open_trade(
                    symbol=best_coin,
                    requested_notional=requested_notional,
                    now=now_val,
                    logger=self.logger()
                )
                if allowed is None:
                    self.logger().warning(
                        f"🛑 Risk manager blocked adding {best_coin} (see details above)"
                    )
                    return False
                self._next_allocation_quote = allowed
                return True  # ✅ ADD new coin - no hold time required
            else:
                # All slots full - but don't block here!
                # The multi-coin loop in determine_executor_actions() will handle this
                # by NOT creating an action for this coin (first coin in top_coins is handled separately)
                # Just log that we're at capacity
                self.logger().debug(
                    f"📊 Multi-coin mode: All {self.max_simultaneous_coins} slots filled "
                    f"({list(self.active_coins.keys())})"
                )
                # 🔧 FIX: Don't return False - let startup delay check below proceed
                # This allows the multi-coin loop to evaluate other coins properly

        # No active coin - check startup delay first
        if not self.active_coin and len(self.active_coins) == 0:
            # Check if minimum startup wait time has passed
            min_startup_wait = getattr(self.config, 'min_startup_wait_seconds', 3600)
            time_since_start = time.time() - self.bot_start_time

            if time_since_start < min_startup_wait:
                remaining = min_startup_wait - time_since_start
                self.logger().info(
                    f"⏰ Startup delay active - waiting {remaining / 60:.1f} more minutes "
                    f"({remaining:.0f} seconds) before first trade"
                )

                # Phase 3: Emit STARTUP_DELAY event
                correlation_id = str(uuid.uuid4())
                self._emit_execution_denial(
                    symbol=best_coin,
                    reason_code=ReasonCode.STARTUP_DELAY,
                    reason_msg=f"Startup delay active - {remaining / 60:.1f} min remaining",
                    correlation_id=correlation_id,
                    metadata={
                        "time_since_start_sec": time_since_start,
                        "min_startup_wait_sec": min_startup_wait,
                        "remaining_sec": remaining,
                        "timestamp": time.time()
                    }
                )

                return False

            # Startup delay passed - allow first trade
            self.logger().info(
                f"✅ Startup delay passed ({time_since_start / 60:.1f} minutes) - "
                f"ready to create first grid for {best_coin}"
            )

            # 🧠 SmartEntry Filter Check (if enabled)
            if not self._check_smart_entry_filter(best_coin):
                return False

            # Calculate per-coin capital for multi-coin mode
            per_coin_capital = Decimal(str(self.config.total_amount_quote)) / \
                Decimal(str(max(1, self.max_simultaneous_coins)))
            requested_notional = per_coin_capital
            allowed = self.risk_manager.can_open_trade(
                symbol=best_coin,
                requested_notional=requested_notional,
                now=now_val,
                logger=self.logger()
            )
            if allowed is None:
                self.logger().warning(
                    f"🛑 Risk manager blocked initial entry for {best_coin} (see details above)"
                )
                return False
            self._next_allocation_quote = allowed
            return True

        # Validate executor is actually active
        if not self._is_executor_actually_active():
            # Executor doesn't exist - create new one
            self.logger().info(f"🔄 No active executor found - creating new grid for {best_coin}")

            # 🧠 SmartEntry Filter Check (if enabled)
            if not self._check_smart_entry_filter(best_coin):
                return False

            # ⏱️  Multi-timeframe buy protection check
            if not self._check_multi_timeframe_buy(best_coin):
                return False

            # Calculate per-coin capital for multi-coin mode
            per_coin_capital = Decimal(str(self.config.total_amount_quote)) / \
                Decimal(str(max(1, self.max_simultaneous_coins)))
            requested_notional = per_coin_capital
            allowed = self.risk_manager.can_open_trade(
                symbol=best_coin,
                requested_notional=requested_notional,
                now=now_val,
            )
            if allowed is None:
                self.logger().warning(
                    f"🛑 Risk manager prevented re-creating grid for {best_coin}"
                )
                return False
            self._next_allocation_quote = allowed
            return True

        # Same coin - don't switch
        if best_coin == self.active_coin:
            self.logger().info(f"✅ {best_coin} still best - keep current grid")
            return False

        # Get trend data first (needed for hold time exception check)
        active_trend = self.trend_calculator.get_trend(self.active_coin)
        best_trend = self.trend_calculator.get_trend(best_coin)

        if not active_trend or not best_trend:
            self.logger().warning("⚠️  Missing trend data - cannot evaluate switch")
            return False

        # Phase 3.3: Minimum Hold Time - Never switch <15 minutes (anti-whipsaw)
        # Exception: stop-loss breach (handled elsewhere)
        # Exception: Active coin has negative trend - allow early exit
        # Exception: Best coin is MUCH better (opportunity cost protection)
        time_since_switch = now_val - self.last_switch_time
        min_hold_time = float(self.risk_manager.min_hold_seconds)

        # Get trend values
        active_trend_value = active_trend.consensus_trend_pct if active_trend.consensus_trend_pct != 0.0 else active_trend.trend_pct  # noqa: E501
        best_trend_value = best_trend.consensus_trend_pct if best_trend.consensus_trend_pct != 0.0 else best_trend.trend_pct  # noqa: E501
        trend_difference = best_trend_value - active_trend_value

        active_strength = self._compute_trend_strength(active_trend)
        best_strength = self._compute_trend_strength(best_trend)

        # CRITICAL: If active coin is losing significantly, FORCE switch (panic protection)
        negative_trend_threshold = float(self.config.trend_min_exit_strength)
        is_panic_switch = active_strength < negative_trend_threshold

        if is_panic_switch:
            # Active coin is losing badly - FORCE switch regardless of other checks
            self.logger().warning(
                f"🚨 PANIC SWITCH: Active coin {self.active_coin} has negative trend ({active_trend_value:+.2f}%) "
                f"< {negative_trend_threshold}% - FORCING switch to {best_coin} ({best_trend_value:+.2f}%)"
            )
            # Only check liquidity - bypass switch threshold and cost checks
            if not self._check_liquidity_requirements(best_coin):
                self.logger().warning(
                    f"⚠️  {best_coin} doesn't meet liquidity requirements - but panic switch, allowing anyway"
                )
            # Force switch - return True immediately
            return True

        # NEW: If best coin is MUCH better (opportunity cost protection)
        # Allow switch if: best_trend > 2% AND difference > 2% AND best is at least 2x better
        opportunity_threshold = self.config.trend_min_entry_strength
        opportunity_difference = 0.5
        opportunity_multiplier = 1.5

        is_opportunity_switch = (
            best_strength > opportunity_threshold
            and (best_strength - active_strength) > opportunity_difference
            and best_strength >= active_strength * opportunity_multiplier
        )

        if is_opportunity_switch and time_since_switch < min_hold_time:
            # Best coin is MUCH better - allow switch even before hold time expires
            self.logger().warning(
                f"💎 OPPORTUNITY SWITCH: Best coin {best_coin} ({best_trend_value:+.2f}%) is MUCH better "
                f"than active {self.active_coin} ({active_trend_value:+.2f}%) - "
                f"difference: {trend_difference:+.2f}% - "
                f"allowing early switch (hold time: {time_since_switch / 60:.1f}/{min_hold_time / 60:.1f} min)"
            )
            # Continue to other checks but be more lenient
        elif active_trend_value < 0 and time_since_switch < min_hold_time:
            # Active coin is losing slightly - allow switch even before hold time expires
            self.logger().warning(
                f"⚠️  Active coin {self.active_coin} has negative trend ({active_trend_value:+.2f}%) - "
                f"allowing early exit to {best_coin} (hold time: {time_since_switch / 60:.1f}/{min_hold_time / 60:.1f} min)"  # noqa: E501
            )
            # Continue to other checks but be more lenient
        elif time_since_switch < min_hold_time:
            remaining = min_hold_time - time_since_switch
            self.logger().warning(
                f"⏰ Minimum hold time active - "
                f"wait {remaining / 60:.1f} more minutes (anti-whipsaw protection)"
            )
            # AI-F1: Log rejected rotation (hold time)
            self._log_rotation_decision(
                symbol=best_coin, accepted=False,
                from_coin=self.active_coin,
                rejected_by="min_hold_time",
                reason_msg=f"Hold time {time_since_switch / 60:.1f}/{min_hold_time / 60:.1f} min",
                hold_time_sec=time_since_switch,
                from_trend_pct=float(active_trend_value),
                to_trend_pct=float(best_trend_value),
            )
            return False

        # Phase 3.4: Volume/Liquidity Filter - Check volume and spread
        if not self._check_liquidity_requirements(best_coin):
            self.logger().warning(
                f"⚠️  {best_coin} doesn't meet liquidity requirements - skipping switch"
            )
            return False

        # Phase 3.1: Smart Switch Threshold - volatility-based threshold
        # IMPORTANT: For coins with strong long-term trends (>2%), be less sensitive to short-term volatility
        # This prevents switching away from coins with good 24h trends due to small temporary dips
        # 🔧 FIX: Use config threshold instead of hardcoded 2.0%
        strong_trend_threshold = float(getattr(self.config, 'switch_threshold_percent', 3.0))  # Default 3%
        active_has_strong_trend = active_trend_value > strong_trend_threshold
        best_has_strong_trend = best_trend_value > strong_trend_threshold

        # If active coin has strong trend, require larger difference to switch (prevent premature exits)
        if active_has_strong_trend and not best_has_strong_trend:
            # Active coin has strong trend, best coin doesn't - require even larger difference
            trend_difference = best_trend_value - active_trend_value
            # 🔧 FIX: Make hysteresis configurable instead of hardcoded 1.5%
            switch_hysteresis = float(getattr(self.config, 'switch_hysteresis_pct', 1.5))  # Default 1.5%
            if trend_difference < switch_hysteresis:
                self.logger().info(
                    f"📊 Active coin {self.active_coin} has strong trend ({active_trend_value:+.2f}%) - "
                    f"requiring larger difference ({trend_difference:+.2f}% < {switch_hysteresis}%) to switch"
                )
                return False

        # If active coin is negative, be more lenient with threshold
        if active_trend_value < 0:
            # Active coin is losing - use relaxed threshold (50% of normal)
            if not self._check_smart_switch_threshold_relaxed(active_trend, best_trend):
                return False
        else:
            # Normal threshold check
            if not self._check_smart_switch_threshold(active_trend, best_trend):
                return False

        # Phase 3.2: Switch Cost Calculator - only switch if profitable
        # If active coin is negative, be more lenient with cost check
        if active_trend_value < 0:
            # Active coin is losing - use relaxed cost check (only need to cover costs, not 2x)
            if not self._check_switch_cost_relaxed(best_coin, active_trend, best_trend):
                return False
        else:
            # Normal cost check
            if not self._check_switch_cost(best_coin, active_trend, best_trend):
                return False

        # NEW: Minimum Profit Check - don't switch if active coin is profitable and hasn't realized profit yet
        # This prevents switching away from profitable positions before they're closed
        executor_info = self._get_executor_info(self.active_executor_id)
        if executor_info and executor_info.is_active:
            custom_info = executor_info.custom_info
            # Check realized PnL from grid executor
            realized_pnl_quote = custom_info.get("realized_pnl_quote", Decimal("0"))
            if isinstance(realized_pnl_quote, (int, float)):
                realized_pnl_quote = Decimal(str(realized_pnl_quote))

            # If we have positive realized profit, allow switch (position is being closed profitably)
            # If we have negative realized profit but positive trend, wait a bit longer
            min_profit_threshold = Decimal("0.50")  # Minimum €0.50 profit before switching away
            if realized_pnl_quote < min_profit_threshold and active_trend_value > 0:
                # Active coin is profitable but hasn't realized enough profit yet
                # Only allow switch if best coin is MUCH better (opportunity cost)
                if not is_opportunity_switch:
                    self.logger().info(
                        f"💰 Active coin {self.active_coin} has unrealized profit (€{realized_pnl_quote:.2f}) "
                        f"< €{min_profit_threshold:.2f} - waiting to realize profit before switching"
                    )
                    return False

        # All checks passed - obtain risk allocation approval
        # Calculate per-coin capital for multi-coin mode
        per_coin_capital = Decimal(str(self.config.total_amount_quote)) / \
            Decimal(str(max(1, self.max_simultaneous_coins)))
        requested_notional = per_coin_capital
        allowed_notional = self.risk_manager.can_open_trade(
            symbol=best_coin,
            requested_notional=requested_notional,
            now=now_val,
        )
        if allowed_notional is None:
            self.logger().warning(
                f"🛑 Risk manager prevented switching into {best_coin} (limits exceeded)"
            )
            return False
        self._next_allocation_quote = allowed_notional

        # All checks passed - switch to new coin
        self.logger().info(
            f"🔄 SWITCH APPROVED: "
            f"{self.active_coin} ({active_trend.consensus_trend_pct if active_trend.consensus_trend_pct != 0.0 else active_trend.trend_pct:+.2f}%) → "  # noqa: E501
            f"{best_coin} ({best_trend.consensus_trend_pct if best_trend.consensus_trend_pct != 0.0 else best_trend.trend_pct:+.2f}%)"  # noqa: E501
        )

        # AI-F1: Log accepted rotation decision
        self._log_rotation_decision(
            symbol=best_coin, accepted=True,
            from_coin=self.active_coin,
            hold_time_sec=time_since_switch,
            from_trend_pct=float(active_trend_value),
            to_trend_pct=float(best_trend_value),
        )

        return True

    # Phase 3.1: Smart Switch Threshold (relaxed for negative trends)
    def _check_smart_switch_threshold_relaxed(self, active_trend, best_trend) -> bool:
        """
        Relaxed version of smart switch threshold for when active coin is losing

        Uses 50% of normal K multiplier to allow switching more easily
        """
        try:
            active_trend_value = active_trend.consensus_trend_pct if active_trend.consensus_trend_pct != 0.0 else active_trend.trend_pct  # noqa: E501
            best_trend_value = best_trend.consensus_trend_pct if best_trend.consensus_trend_pct != 0.0 else best_trend.trend_pct  # noqa: E501

            # Convert to float if Decimal
            if isinstance(active_trend_value, Decimal):
                active_trend_value = float(active_trend_value)
            if isinstance(best_trend_value, Decimal):
                best_trend_value = float(best_trend_value)

            volatility = active_trend.volatility if active_trend.volatility > 0 else 1.0
            if isinstance(volatility, Decimal):
                volatility = float(volatility)
            k_multiplier = getattr(self.config, 'smart_switch_k', 1.75) * 0.5  # 50% of normal

            threshold = active_trend_value + (k_multiplier * volatility)

            if best_trend_value <= threshold:
                self.logger().info(
                    f"📊 Relaxed switch threshold not met:\n"
                    f"   Current trend: {active_trend_value:+.2f}%\n"
                    f"   Best trend: {best_trend_value:+.2f}%\n"
                    f"   Relaxed threshold: {threshold:+.2f}% (50% of normal)\n"
                    f"   Need: {threshold - best_trend_value:+.2f}% more to switch"
                )
                return False

            self.logger().info(
                f"✅ Relaxed switch threshold met: "
                f"{best_trend_value:+.2f}% > {threshold:+.2f}% "
                f"(relaxed for negative trend)"
            )
            return True
        except Exception as e:
            self.logger().error(f"❌ Error checking relaxed switch threshold: {e}")
            return best_trend.trend_pct > active_trend.trend_pct

    # Phase 3.1: Smart Switch Threshold
    def _check_smart_switch_threshold(self, active_trend, best_trend) -> bool:
        """
        Phase 3.1: Check if switch meets volatility-based threshold

        Logic: new_trend > current_trend + (K * volatility)
        This creates a Sharpe-like ratio that prevents switching on noise.

        Args:
            active_trend: Current coin's trend data
            best_trend: Best coin's trend data

        Returns:
            True if switch threshold is met
        """
        try:
            # Use consensus trend if available, otherwise raw trend
            active_trend_value = active_trend.consensus_trend_pct if active_trend.consensus_trend_pct != 0.0 else active_trend.trend_pct  # noqa: E501
            best_trend_value = best_trend.consensus_trend_pct if best_trend.consensus_trend_pct != 0.0 else best_trend.trend_pct  # noqa: E501

            # Convert to float if Decimal
            if isinstance(active_trend_value, Decimal):
                active_trend_value = float(active_trend_value)
            if isinstance(best_trend_value, Decimal):
                best_trend_value = float(best_trend_value)

            # Get volatility (use active coin's volatility as baseline)
            volatility = active_trend.volatility if active_trend.volatility > 0 else 1.0
            if isinstance(volatility, Decimal):
                volatility = float(volatility)

            # Get K multiplier from config
            k_multiplier = getattr(self.config, 'smart_switch_k', 1.75)

            # Calculate threshold: current_trend + (K * volatility)
            threshold = active_trend_value + (k_multiplier * volatility)

            # Check if new trend exceeds threshold
            if best_trend_value <= threshold:
                self.logger().info(
                    f"📊 Smart switch threshold not met:\n"
                    f"   Current trend: {active_trend_value:+.2f}%\n"
                    f"   Best trend: {best_trend_value:+.2f}%\n"
                    f"   Threshold: {threshold:+.2f}% (current + {k_multiplier} * {volatility:.3f}% vol)\n"
                    f"   Need: {threshold - best_trend_value:+.2f}% more to switch"
                )
                return False

            self.logger().info(
                f"✅ Smart switch threshold met: "
                f"{best_trend_value:+.2f}% > {threshold:+.2f}% "
                f"(volatility-adjusted)"
            )
            return True
        except Exception as e:
            self.logger().error(f"❌ Error checking smart switch threshold: {e}")
            # Fallback: allow switch if basic trend check passes
            return best_trend.trend_pct > active_trend.trend_pct

    # Phase 3.2: Switch Cost Calculator (relaxed for negative trends)
    def _check_switch_cost_relaxed(self, best_coin: str, active_trend, best_trend) -> bool:
        """
        Relaxed version of switch cost check for when active coin is losing

        Only requires profit to cover costs (1x multiplier instead of 2x)
        """
        try:
            # Same cost calculation as normal
            try:
                from decimal import Decimal

                from hummingbot.core.data_type.common import OrderType, TradeType
                from hummingbot.core.utils.estimate_fee import build_trade_fee

                sample_fee = build_trade_fee(
                    exchange=self.connector.name,
                    is_maker=True,
                    order_type=OrderType.LIMIT_MAKER,
                    order_side=TradeType.BUY,
                    amount=Decimal("1"),
                    price=Decimal("1"),
                    base_currency=best_coin.split("-")[0],
                    quote_currency=best_coin.split("-")[1]
                )
                if hasattr(sample_fee, 'percent') and sample_fee.percent:
                    maker_fee_pct = float(sample_fee.percent)
                else:
                    maker_fee_pct = 0.0025
            except Exception:
                maker_fee_pct = 0.0025

            fee_cost = maker_fee_pct * 2
            spread_cost = 0.001
            slippage_cost = 0.0005
            total_switch_cost_pct = fee_cost + spread_cost + slippage_cost

            active_trend_value = active_trend.consensus_trend_pct if active_trend.consensus_trend_pct != 0.0 else active_trend.trend_pct  # noqa: E501
            best_trend_value = best_trend.consensus_trend_pct if best_trend.consensus_trend_pct != 0.0 else best_trend.trend_pct  # noqa: E501

            # Convert to float if Decimal
            if isinstance(active_trend_value, Decimal):
                active_trend_value = float(active_trend_value)
            if isinstance(best_trend_value, Decimal):
                best_trend_value = float(best_trend_value)

            expected_profit_pct = best_trend_value - active_trend_value

            # Relaxed: only need to cover costs (1x instead of 2x)
            required_profit = total_switch_cost_pct * 1.0  # 1x multiplier instead of 2x

            if expected_profit_pct <= required_profit:
                self.logger().info(
                    f"💰 Relaxed switch cost analysis:\n"
                    f"   Expected profit: {expected_profit_pct:+.3f}%\n"
                    f"   Switch cost: {total_switch_cost_pct:.3f}%\n"
                    f"   Required profit: {required_profit:.3f}% (cost * 1.0, relaxed)\n"
                    f"   ❌ Not profitable even with relaxed check"
                )
                return False

            self.logger().info(
                f"✅ Relaxed switch cost analysis passed:\n"
                f"   Expected profit: {expected_profit_pct:+.3f}%\n"
                f"   Switch cost: {total_switch_cost_pct:.3f}%\n"
                f"   Net profit: {expected_profit_pct - total_switch_cost_pct:+.3f}% (relaxed)"
            )
            return True
        except Exception as e:
            self.logger().error(f"❌ Error checking relaxed switch cost: {e}")
            return True

    # Phase 3.2: Switch Cost Calculator
    def _check_switch_cost(self, best_coin: str, active_trend, best_trend) -> bool:
        """
        Phase 3.2: Calculate switch cost and only switch if profitable

        Estimates: fees + spread + slippage
        Only switch if: expected_profit > switch_cost * multiplier

        Args:
            best_coin: Coin to switch to
            active_trend: Current coin's trend data
            best_trend: Best coin's trend data

        Returns:
            True if switch is profitable after costs
        """
        try:
            # Estimate switch costs
            # 1. Fees: Get actual maker fee from connector (or use default)
            try:
                # Try to get actual fee from connector
                from decimal import Decimal

                from hummingbot.core.data_type.common import OrderType, TradeType
                from hummingbot.core.utils.estimate_fee import build_trade_fee

                # Get fee for a sample order to determine maker fee rate
                sample_fee = build_trade_fee(
                    exchange=self.connector.name,
                    is_maker=True,
                    order_type=OrderType.LIMIT_MAKER,
                    order_side=TradeType.BUY,
                    amount=Decimal("1"),
                    price=Decimal("1"),
                    base_currency=best_coin.split("-")[0],
                    quote_currency=best_coin.split("-")[1]
                )
                # Extract fee percentage
                if hasattr(sample_fee, 'percent') and sample_fee.percent:
                    maker_fee_pct = float(sample_fee.percent)
                else:
                    # Fallback to Kraken default: 0.25% maker, but user might have volume discount
                    maker_fee_pct = 0.0025  # 0.25% default Kraken maker fee
                    self.logger().debug(f"Using default maker fee: {maker_fee_pct * 100:.2f}%")
            except Exception as fee_error:
                # Fallback to default if fee lookup fails
                self.logger().debug(f"Could not get fee from connector: {fee_error}, using default")
                maker_fee_pct = 0.0025  # 0.25% default Kraken maker fee

            # Switch requires: close current position (maker) + open new position (maker)
            fee_cost = maker_fee_pct * 2  # Total fees for switch

            # 2. Spread: estimate 0.1% average spread
            spread_cost = 0.001  # 0.1%

            # 3. Slippage: estimate 0.05% for small orders
            slippage_cost = 0.0005  # 0.05%

            # Total switch cost as percentage
            total_switch_cost_pct = fee_cost + spread_cost + slippage_cost

            # Calculate expected profit improvement
            active_trend_value = active_trend.consensus_trend_pct if active_trend.consensus_trend_pct != 0.0 else active_trend.trend_pct  # noqa: E501
            best_trend_value = best_trend.consensus_trend_pct if best_trend.consensus_trend_pct != 0.0 else best_trend.trend_pct  # noqa: E501

            # Convert to float if Decimal
            if isinstance(active_trend_value, Decimal):
                active_trend_value = float(active_trend_value)
            if isinstance(best_trend_value, Decimal):
                best_trend_value = float(best_trend_value)

            expected_profit_pct = best_trend_value - active_trend_value

            # Get multiplier from config
            cost_multiplier = getattr(self.config, 'switch_cost_multiplier', 2.0)
            required_profit = total_switch_cost_pct * cost_multiplier

            # Store switch cost for logging
            self.switch_costs[best_coin] = total_switch_cost_pct

            if expected_profit_pct <= required_profit:
                self.logger().info(
                    f"💰 Switch cost analysis:\n" f"   Expected profit: {
                        expected_profit_pct:+.3f}%\n" f"   Switch cost: {
                        total_switch_cost_pct:.3f}% (fees: {
                        fee_cost:.3f}%, spread: {
                        spread_cost:.3f}%, slippage: {
                        slippage_cost:.3f}%)\n" f"   Required profit: {
                            required_profit:.3f}% (cost * {cost_multiplier})\n" f"   ❌ Not profitable - skipping switch")  # noqa: E501
                return False

            self.logger().info(
                f"✅ Switch cost analysis passed:\n"
                f"   Expected profit: {expected_profit_pct:+.3f}%\n"
                f"   Switch cost: {total_switch_cost_pct:.3f}%\n"
                f"   Net profit: {expected_profit_pct - total_switch_cost_pct:+.3f}%"
            )
            return True
        except Exception as e:
            self.logger().error(f"❌ Error checking switch cost: {e}")
            # Fallback: allow switch
            return True

    # Phase 3.4: Volume/Liquidity Filter (enhanced)
    def _check_liquidity_requirements(self, coin: str) -> bool:
        """
        Phase 3.4: Check if coin meets volume and spread requirements

        Args:
            coin: Coin symbol to check

        Returns:
            True if coin meets liquidity requirements
        """
        try:
            # Check volume requirement (€100k minimum)
            min_volume = float(self._minimum_quote_volume())
            coin_volume = self.pair_volumes.get(coin, 0)

            if coin_volume < min_volume:
                self.logger().debug(
                    f"⚠️  {coin} volume too low: €{coin_volume:,.0f} < €{min_volume:,.0f}"
                )
                return False

            # Check spread requirement (<0.5%)
            max_spread = 0.005  # 0.5%
            coin_spread = self.pair_spreads.get(coin, 1.0)  # Default to high if unknown

            if coin_spread > max_spread:
                self.logger().debug(
                    f"⚠️  {coin} spread too high: {coin_spread * 100:.2f}% > {max_spread * 100:.2f}%"
                )
                return False

            return True
        except Exception as e:
            self.logger().error(f"❌ Error checking liquidity requirements: {e}")
            # Fallback: allow switch
            return True

    # Phase 4.1: ATR Calculation
    def _calculate_atr(self, symbol: str, trend) -> Optional[float]:
        """
        Phase 4.1: Calculate Average True Range (ATR) for a coin

        ATR measures volatility by calculating the average of true ranges over a period.
        True Range = max(high - low, abs(high - prev_close), abs(low - prev_close))

        Args:
            symbol: Trading pair symbol
            trend: CoinTrend object with price history

        Returns:
            ATR value as float, or None if insufficient data
        """
        try:
            if not trend or len(trend.price_history) < 14:  # Need at least 14 periods for ATR(14)
                return None

            # Calculate True Ranges
            true_ranges = []
            price_history = trend.price_history

            for i in range(1, len(price_history)):
                current = price_history[i]
                previous = price_history[i - 1]

                high = float(current.get('high', current.get('price', 0)))
                low = float(current.get('low', current.get('price', 0)))
                prev_close = float(previous.get('price', 0))

                if high > 0 and low > 0 and prev_close > 0:
                    tr1 = high - low
                    tr2 = abs(high - prev_close)
                    tr3 = abs(low - prev_close)
                    true_range = max(tr1, tr2, tr3)
                    true_ranges.append(true_range)

            if len(true_ranges) < 14:
                return None

            # Calculate ATR(14) - simple moving average of true ranges
            # Use last 14 true ranges (or all if less than 14)
            atr_period = min(14, len(true_ranges))
            atr = sum(true_ranges[-atr_period:]) / atr_period

            return atr
        except Exception as e:
            self.logger().debug(f"⚠️  Error calculating ATR for {symbol}: {e}")
            return None

    # ===== MULTI-COIN: Duplicate Grid Prevention =====
    def pick_first_inactive(self, coins: List[str]) -> Optional[str]:
        """
        Select first coin from list that doesn't have an active grid and isn't blacklisted.

        Args:
            coins: List of candidate coins (ordered by preference)

        Returns:
            First coin without active grid and not blacklisted, or None if all are active/blacklisted
        """
        for coin in coins:
            # Skip if already has active grid
            if coin in self.active_coins:
                self.logger().debug(f"⏭️  {coin} already has active grid (executor_id={self.active_coins[coin][:8]}...) - skipping")
                continue
            # Skip if auto-blacklisted (NL-restrictions, error loops, etc.)
            if coin in self.auto_blacklisted_coins:
                self.logger().debug(f"🚫 {coin} is auto-blacklisted (NL-restriction/error-loop) - skipping")
                continue
            return coin
        return None

    # ===== HYBRID GRID: SmartEntry Filter Integration =====
    def _has_orderbook_subscription(self, symbol: str) -> bool:
        """Return True if symbol is already in the orderbook tracker's trading_pairs list."""
        try:
            tracker = getattr(self.connector, 'order_book_tracker', None)
            if tracker is None:
                return False
            if symbol not in getattr(tracker, '_trading_pairs', []):
                return False
            # Bitget: a listed pair whose initial snapshot failed is not usable; let the
            # caller re-enter _subscribe_to_orderbook so the throttled init retry runs.
            if self._orderbook_init_retryable(tracker):
                return symbol in getattr(tracker, '_order_books', {})
            return True
        except Exception:
            return False

    def _check_smart_entry_filter(self, symbol: str) -> bool:
        """
        Check if SmartEntry filter allows entry for this symbol.

        Includes:
        - US-002 auto-quarantine check
        - US-008 staleness guard to reject entries on stale data

        Returns:
            True if entry allowed (or filter disabled), False if blocked
        """
        # Guard: if pair not yet subscribed to orderbook, trigger subscription and skip
        # this cycle silently (no denial event — data will be ready next cycle).
        if self.connector and not self._has_orderbook_subscription(symbol):
            self._subscribe_to_orderbook(symbol)
            self.logger().debug(
                f"[OB-GUARD] {symbol}: not subscribed → subscribing, skipping this cycle"
            )
            return False

        # US-002: Check if pair is quarantined FIRST
        if self.pair_health_monitor and self.pair_health_monitor.is_quarantined(symbol):
            info = self.pair_health_monitor.get_quarantine_info(symbol)
            remaining = (info.release_at - time.time()) / 60 if info else 0
            self.logger().debug(
                f"🚧 US-002 QUARANTINED: {symbol} - skipping ({remaining:.1f}min remaining)"
            )
            return False

        # US-008: Check staleness - reject stale data before other checks
        if self.staleness_guard:
            freshness = self.staleness_guard.is_data_fresh(
                symbol,
                require_price=True,
                require_orderbook=True
            )
            if not freshness.is_fresh:
                # US-002: Record failure for health monitoring
                if self.pair_health_monitor:
                    self.pair_health_monitor.record_failure(symbol, freshness.reason.value)

                # Emit event if observability enabled
                if self.event_logger:
                    try:
                        from multi_coin_grid_pro.core.reason_codes import ReasonCode, Stage
                        reason_code = (
                            ReasonCode.STALE_PRICE if freshness.reason.value == "STALE_PRICE"
                            else ReasonCode.STALE_ORDERBOOK if freshness.reason.value == "STALE_ORDERBOOK"
                            else ReasonCode.NO_PRICE_DATA if freshness.reason.value == "NO_PRICE_DATA"
                            else ReasonCode.NO_ORDERBOOK_DATA
                        )
                        self.event_logger.emit_gate_denied(
                            correlation_id=f"staleness_{symbol}_{time.time()}",
                            symbol=symbol,
                            stage=Stage.SMART_ENTRY,
                            reason_code=reason_code,
                            reason_msg=freshness.details,
                            metadata={
                                "price_age_ms": freshness.price_age_ms,
                                "orderbook_age_ms": freshness.orderbook_age_ms,
                                "max_price_age_ms": self.staleness_guard.max_price_age_ms,
                                "max_orderbook_age_ms": self.staleness_guard.max_orderbook_age_ms,
                            },
                            connector=self.config.connector_name
                        )
                    except Exception as e:
                        self.logger().debug(f"Failed to emit staleness event: {e}")

                self.logger().warning(
                    f"🕐 US-008 STALE DATA: {symbol} - {freshness.details}"
                )
                return False

        # US-002: Record success if we got here (data is fresh)
        if self.pair_health_monitor:
            self.pair_health_monitor.record_success(symbol)

        # US16: Re-entry price guard — block if price dropped too far since last exit
        if self._last_exit_prices.get(symbol) is not None:
            try:
                _mid = float(self.connector.get_mid_price(symbol)) if self.connector else None
                if _mid and _mid > 0:
                    rpg_ok, rpg_msg = self._check_reentry_price_guard(symbol, _mid)
                    if not rpg_ok:
                        self.logger().warning(rpg_msg)
                        return False
            except Exception as _rpg_e:
                self.logger().debug(f"[US16] re-entry guard error {symbol}: {_rpg_e}")

        # HYBRID GRID v2.0: Use SmartEntry v2 if available, fallback to legacy
        if self.smart_entry_v2:
            return self._check_smart_entry_v2(symbol)
        elif self.smart_entry_filter:
            return self._check_smart_entry_legacy(symbol)
        else:
            return True  # Both filters disabled - allow entry

    def _live_bitget_spot(self) -> bool:
        return (getattr(self.config, "connector_name", None) == "bitget"
                and getattr(self.config, "quote_asset", None) == "USDT"
                and getattr(self.config, "paper_trading", True) is False)

    def _bitget_live_depth(self) -> bool:
        cfg = getattr(self.config, "orderbook_liquidity", None)
        return bool(self._live_bitget_spot() and cfg and cfg.get("enabled") and cfg.get("mode") == "live")

    def _sync_bitget_freshness(self) -> None:
        # A partial response, cache read or historical candle must never reset either clock.
        try:
            batch = self.connector.spot_ticker_batch()
        except Exception as exc:
            self.logger().debug("[FRESHNESS] ticker batch unavailable: %s", exc)
            batch = {}
        for symbol in self.monitored_coins:
            self.staleness_guard.clear_pair(symbol)
            try:
                trend = self.trend_calculator.get_trend(symbol)
                last, ts = batch[symbol.replace("-", "")]
                value = float(last)
                if math.isfinite(value) and value > 0 and trend and float(trend.current_price) == value:
                    self.staleness_guard.update_price(symbol, value, source_ms=int(str(ts)))
            except (KeyError, TypeError, ValueError, OverflowError, AttributeError):
                self.logger().debug("[FRESHNESS] missing or invalid ticker for %s", symbol)
            try:
                book = self.connector.get_order_book(symbol)
                self.staleness_guard.update_orderbook(symbol, source_ms=book_time_ms(book))
            except Exception as exc:
                self.logger().debug("[FRESHNESS] %s missing book timestamp: %s", symbol, exc)

    def _book_allows_candidate(self, symbol: str, policy: dict) -> bool:
        # Discovery must still reach SmartEntry's subscription / initial-snapshot retry.
        if not self._has_orderbook_subscription(symbol):
            return True
        try:
            check_book(self.connector, symbol, policy, policy["order_size"])
            return True
        except Exception as exc:
            self.logger().debug("[DEPTH] %s deferred at ranking: %s", symbol, exc)
            return False

    def _approve_grid_book(self, grid_config: GridExecutorConfig) -> bool:
        if not self._bitget_live_depth():
            return True
        symbol = grid_config.trading_pair
        try:
            from hummingbot.strategy_v2.executors.grid_executor.grid_executor import GridExecutor

            if self.staleness_guard:
                freshness = self.staleness_guard.is_data_fresh(symbol, require_price=True, require_orderbook=False)
                if not freshness.is_fresh:
                    self._record_entry_reject(freshness.reason.value)
                    self.logger().debug("[ENTRY_REJECTED] %s %s", symbol, freshness.details)
                    return False
            cfg = self._build_orderbook_config()
            policy = {k: cfg[k] for k in ("depth_levels", "depth_pct_range", "min_depth_multiplier", "max_age_ms")}
            rules = self.connector.trading_rules[symbol]

            def planned_quote(mid):
                count, quote, _ = GridExecutor.level_sizing(grid_config, rules, mid)
                return capped_quote(count, quote, grid_config.max_executed_open_orders)

            check_book(self.connector, symbol, policy, planned_quote)
            grid_config.custom_info["bitget_live_depth"] = policy
            return True
        except Exception as exc:
            self._record_entry_reject("BITGET_BOOK_REJECTED")
            if should_log(f"bitget_book_reject_{symbol}", interval_sec=60):
                self.logger().warning("[ENTRY_REJECTED] pair=%s reason=BITGET_BOOK_REJECTED detail=%s", symbol, exc)
            return False

    def _build_orderbook_config(self) -> Optional[dict]:
        """
        Build orderbook depth config for TrendCalculator filtering.

        Phase 4: Regime-aware depth multipliers:
        - BULL market: 8.0x (looser - allows larger orders)
        - CHOP/Neutral: 5.0x (default moderate threshold)
        - BEAR market: 10.0x (strictest - safety first)

        Returns orderbook_liquidity config dict or None if disabled.
        """
        self.logger().debug("🔧 DEBUG: _build_orderbook_config() called")
        orderbook_config_dict = getattr(self.config, 'orderbook_liquidity', None)

        self.logger().debug(f"🔧 DEBUG: orderbook_config_dict = {orderbook_config_dict}")

        if not orderbook_config_dict or not orderbook_config_dict.get('enabled', False):
            self.logger().debug("🔧 DEBUG: Orderbook config disabled or missing, returning None")
            return None

        base_multiplier = orderbook_config_dict.get('min_depth_multiplier', 5.0)

        # Phase 4: Adjust multiplier based on market regime
        regime_aware = orderbook_config_dict.get('regime_aware', False)
        if regime_aware and self.market_regime_filter:
            regime_state = self.market_regime_filter.get_market_regime_state()
            if regime_state:
                # Determine regime type from BTC trends
                btc_4h = regime_state.btc_trend_4h
                btc_24h = regime_state.btc_trend_24h

                if btc_4h > 2.0 and btc_24h > 3.0:
                    # BULL: Strong uptrend - loosen requirements
                    multiplier = 8.0
                    regime_type = "BULL"
                elif btc_4h < -1.0 or btc_24h < -3.0:
                    # BEAR: Downtrend - tighten requirements (safety)
                    multiplier = 10.0
                    regime_type = "BEAR"
                else:
                    # CHOP: Sideways/mixed - default
                    multiplier = base_multiplier
                    regime_type = "CHOP"

                self.logger().debug(
                    f"🎯 Phase 4 Regime-Aware: {regime_type} → {multiplier}x depth "
                    f"(BTC 4h: {btc_4h:+.1f}%, 24h: {btc_24h:+.1f}%)"
                )
            else:
                multiplier = base_multiplier
        else:
            multiplier = base_multiplier

        # Build config with calculated multiplier
        config = {
            'enabled': True,
            'mode': orderbook_config_dict.get('mode', 'ranking'),  # 'shadow', 'ranking', or 'early'
            'depth_pct_range': orderbook_config_dict.get('depth_pct_range', 0.5),
            'depth_levels': orderbook_config_dict.get('depth_levels', 10),
            'min_depth_multiplier': multiplier,  # Phase 4: Regime-adjusted
            'order_size': self.config.total_amount_quote,  # Use position size as order size
        }

        if self._bitget_live_depth() is True:
            # Only a lower bound during ranking. The full sized check precedes all grid actions.
            config.update(order_size=self.config.min_order_amount_quote,
                          max_age_ms=self.config.max_orderbook_age_ms,
                          live_book_filter=self._book_allows_candidate)

        self.logger().info(f"🔧 DEBUG: Built orderbook config: mode={config['mode']}, order_size={config['order_size']}, multiplier={config['min_depth_multiplier']}")
        return config

    def _build_atr_selection_config(self) -> Optional[dict]:
        """
        Build ATR coin-selection config for TrendCalculator.get_top_n_coins().

        Combines atr_coin_selection (enabled/prefilter_ratio/use_as_ranking_signal)
        with atr_fee_gate + fee_aware_filter to derive required_atr_pct.

        Returns config dict for TrendCalculator, or None if disabled.
        """
        sel_cfg = getattr(self.config, 'atr_coin_selection', {}) or {}
        if not sel_cfg.get('enabled', False):
            return None

        # Need atr_fee_gate enabled to know what "required ATR" means
        fee_gate_cfg = getattr(self.config, 'atr_fee_gate', {}) or {}
        if not fee_gate_cfg.get('enabled', False):
            return None

        # Resolve fee config — same logic as _check_atr_fee_gate
        connector_key = f"{self.config.connector_name}_spot"
        conn_ovr = getattr(self.config, 'connector_overrides', {}) or {}
        fee_filter = (
            conn_ovr.get(connector_key, {}).get('fee_aware_filter', {})
            or getattr(self.config, 'fee_aware_filter', {})
            or {}
        )
        taker_fee = float(fee_filter.get('taker_fee_pct', 0.35)) / 100
        maker_fee = float(fee_filter.get('maker_fee_pct', 0.20)) / 100
        fee_model = str(fee_filter.get('fee_model', 'average')).lower()
        if fee_model == 'worst_case':
            roundtrip_fee_pct = (taker_fee * 2) * 100
        elif fee_model == 'best_case':
            roundtrip_fee_pct = (maker_fee * 2) * 100
        else:  # average
            roundtrip_fee_pct = (maker_fee + taker_fee) * 100

        multiplier = float(fee_gate_cfg.get('min_atr_fee_multiplier', 2.0))
        required_atr_pct = roundtrip_fee_pct * multiplier
        prefilter_ratio = float(sel_cfg.get('prefilter_ratio', 0.75))

        return {
            'enabled': True,
            'required_atr_pct': required_atr_pct,
            'prefilter_ratio': prefilter_ratio,
            'use_as_ranking_signal': bool(sel_cfg.get('use_as_ranking_signal', True)),
        }

    def _get_trade_direction_for_discovery(self) -> str:
        """
        Get trade direction for coin discovery.

        Checks if config has 'trade_direction' attribute (futures controller)
        and returns the appropriate direction string for trend filtering.

        Returns:
            "long", "short", or "auto" based on config
        """
        # Check for trade_direction in config (used by futures controller)
        if hasattr(self.config, 'trade_direction'):
            direction = getattr(self.config, 'trade_direction')
            # Handle enum or string value
            direction_str = str(direction).lower()
            # Extract just the direction part if it's an enum like "FuturesTradeDirection.SHORT"
            if '.' in direction_str:
                direction_str = direction_str.split('.')[-1]
            self.logger().debug(f"🎯 Trade direction for discovery: {direction_str}")
            return direction_str

        # Default to "long" for spot trading (base controller)
        return "long"

    def _regime_macro_pairs(self) -> List[str]:
        """Return macro pairs used for regime/momentum context, outside grid selection."""
        quote = getattr(self.config, "quote_asset", None)
        if not quote:
            return []
        return [f"BTC-{quote}", f"SOL-{quote}"]

    def _macro_pairs_excluded_from_grid(self) -> set:
        monitored = set(getattr(self, "monitored_coins", []) or [])
        return {pair for pair in self._regime_macro_pairs() if pair not in monitored}

    def _get_macro_trend(self, pair: str):
        trend_map = getattr(self.trend_calculator, "trends", {}) if self.trend_calculator else {}
        trend = trend_map.get(pair)
        if trend is not None:
            return trend
        return getattr(self, "_regime_macro_trends", {}).get(pair)

    async def _update_grid_and_macro_trend_prices(
        self,
        load_history: bool,
        orderbook_config: Optional[dict],
    ) -> None:
        """Use one Bitget ticker batch for grid and macro price updates."""
        if self._bitget_live_depth() is not True:
            await self.trend_calculator.update_all_trends_v2(
                self.monitored_coins,
                orderbook_config=orderbook_config,
            )
            await self._ensure_regime_macro_trends(
                load_history=load_history,
                update_prices=True,
            )
            return

        await self._ensure_regime_macro_trends(
            load_history=load_history,
            update_prices=False,
        )
        symbols = list(dict.fromkeys(
            list(self.monitored_coins) + sorted(self._regime_macro_pairs())
        ))
        await self.trend_calculator.update_all_trends_v2(
            symbols,
            orderbook_config=orderbook_config,
        )
        self._cache_regime_macro_trends(remove_from_grid_trends=True)

    def _cache_regime_macro_trends(self, remove_from_grid_trends: bool = True) -> None:
        if not self.trend_calculator:
            return

        trend_map = getattr(self.trend_calculator, "trends", {})
        cache = getattr(self, "_regime_macro_trends", {})
        excluded = self._macro_pairs_excluded_from_grid()
        for pair in self._regime_macro_pairs():
            trend = trend_map.get(pair)
            if trend is not None:
                cache[pair] = trend
                if remove_from_grid_trends and pair in excluded:
                    trend_map.pop(pair, None)
        self._regime_macro_trends = cache

    async def _ensure_regime_macro_trends(self, load_history: bool = False, update_prices: bool = True) -> None:
        """
        Keep BTC/SOL macro trends available without adding them to monitored_coins.

        TrendCalculator ranks every symbol in its trends map, so macro trends
        are temporarily inserted for loading/updating and then cached outside
        that map to avoid changing grid candidate selection.
        """
        if not self.trend_calculator:
            return

        pairs = self._regime_macro_pairs()
        if not pairs:
            return

        trend_map = getattr(self.trend_calculator, "trends", {})
        for pair, trend in getattr(self, "_regime_macro_trends", {}).items():
            if pair in pairs and pair not in trend_map:
                trend_map[pair] = trend

        previous_debug_info = getattr(self.trend_calculator, "_debug_info", None)
        previous_debug_copy = dict(previous_debug_info) if isinstance(previous_debug_info, dict) else previous_debug_info

        try:
            if load_history:
                missing_history = []
                for pair in pairs:
                    trend = trend_map.get(pair)
                    candles = getattr(trend, "candles", None) if trend else None
                    if not candles or len(candles) < 14:
                        missing_history.append(pair)
                if missing_history:
                    await self.trend_calculator.load_historical_data(missing_history)

            if update_prices:
                await self.trend_calculator.update_all_trends_v2(
                    pairs,
                    orderbook_config=None,
                )

            self._cache_regime_macro_trends(remove_from_grid_trends=True)
        except Exception as e:
            self.logger().warning(f"⚠️ Regime macro trend refresh skipped: {e}")
            self._cache_regime_macro_trends(remove_from_grid_trends=True)
        finally:
            if previous_debug_copy is not None:
                self.trend_calculator._debug_info = previous_debug_copy

    def _log_momentum_candidates_detect_only(self, top_candidates: List[str]) -> None:
        """
        Score and log momentum candidates.  Supports both detect_only and paper modes.

        No real orders are ever placed here; any error skips momentum logic
        while the normal grid cycle continues untouched.
        """
        scorer = getattr(self, "momentum_candidate_scorer", None)
        if not scorer or not self.trend_calculator:
            return

        try:
            momentum_cfg = getattr(self.config, "momentum_sleeve", {}) or {}
            mode = self._momentum_config_mode(momentum_cfg)
            if mode not in ("detect_only", "paper"):
                return

            symbols = self._momentum_candidate_symbols(top_candidates)
            if not symbols:
                return

            quote = self.config.quote_asset
            btc_trend_obj = self._get_macro_trend(f"BTC-{quote}")
            regime = getattr(self, "_last_detected_regime", None) or "CHOP"
            now = self.market_data_provider.time() if self.market_data_provider else time.time()

            for symbol in symbols:
                trend = self.trend_calculator.get_trend(symbol)
                if not trend:
                    continue

                indicators = self._calculate_smart_entry_indicators(symbol, trend)
                if not indicators:
                    continue

                spread_pct = self._momentum_spread_pct(symbol)
                wick_risk = self._wick_ratio_to_momentum_risk(indicators.wick_ratio)
                candidate = scorer.score(
                    symbol=symbol,
                    trend_obj=trend,
                    btc_trend_obj=btc_trend_obj,
                    spread=spread_pct,
                    rsi=indicators.rsi_14,
                    wick_risk=wick_risk,
                    regime=regime,
                )
                self._log_momentum_candidate(candidate)

                # Paper mode: try to open a paper position
                if mode == "paper" and self.momentum_sleeve_manager is not None:
                    mid_price = float(indicators.price)
                    self.momentum_sleeve_manager.maybe_enter(candidate, mid_price, now)

            # Paper mode: update open positions + log summary
            if mode == "paper" and self.momentum_sleeve_manager is not None:
                price_by_pair: Dict[str, float] = {
                    sym: float(
                        self._calculate_smart_entry_indicators(
                            sym, self.trend_calculator.get_trend(sym)
                        ).price
                    )
                    for sym in list(self.momentum_sleeve_manager.open_positions)
                    if self.trend_calculator.get_trend(sym)
                    and self._calculate_smart_entry_indicators(
                        sym, self.trend_calculator.get_trend(sym)
                    )
                }
                self.momentum_sleeve_manager.update_positions(price_by_pair, now)
                self.momentum_sleeve_manager.log_summary_if_due(now)

        except Exception as e:
            self.logger().warning(f"⚠️ Momentum scoring/paper update skipped: {e}")

    def _momentum_candidate_symbols(self, top_candidates: List[str]) -> List[str]:
        """Return up to 10 unique trend-ranked symbols for detect-only scoring."""
        symbols: List[str] = []
        excluded_macro_pairs = self._macro_pairs_excluded_from_grid()

        def add_symbol(value):
            if value and value not in excluded_macro_pairs and value not in symbols:
                symbols.append(value)

        if hasattr(self.trend_calculator, "_debug_info"):
            for item in self.trend_calculator._debug_info.get("top_10", [])[:10]:
                symbol = item[0] if isinstance(item, (tuple, list)) and item else item
                add_symbol(symbol)

        for symbol in top_candidates or []:
            add_symbol(symbol)

        return symbols[:10]

    def _log_momentum_candidate(self, candidate) -> None:
        if candidate.entry_allowed:
            self.logger().info(
                f"[MOMENTUM_CANDIDATE_ALLOWED]  {candidate.symbol} | "
                f"score={candidate.score:.1f} | "
                f"1h={candidate.trend_1h:+.1f}% | "
                f"4h={candidate.trend_4h:+.1f}% | "
                f"vol_exp={candidate.volume_expansion:.1f}x | "
                f"rs_vs_btc={candidate.relative_strength:+.1f}% | "
                f"rsi={candidate.rsi:.0f} | "
                f"spread={candidate.spread_pct:.2f}% | "
                f"regime={candidate.regime_at_score}"
            )
            return

        now = self.market_data_provider.time() if self.market_data_provider else time.time()
        momentum_cfg = getattr(self.config, "momentum_sleeve", {}) or {}
        throttle = float(self._momentum_config_value(
            momentum_cfg,
            "rejected_log_throttle_seconds",
            300,
        ))
        last_logged = self._momentum_rejected_log_ts.get(candidate.symbol, 0.0)
        if now - last_logged < throttle:
            return

        self._momentum_rejected_log_ts[candidate.symbol] = now
        all_reasons = ", ".join(candidate.all_rejection_reasons)
        self.logger().info(
            f"[MOMENTUM_CANDIDATE_REJECTED] {candidate.symbol} | "
            f"score={candidate.score:.1f} | "
            f"primary={candidate.primary_rejection_reason} | "
            f"all=[{all_reasons}] | "
            f"regime={candidate.regime_at_score}"
        )

    def _momentum_spread_pct(self, symbol: str) -> float:
        raw_spread = float(getattr(self, "pair_spreads", {}).get(symbol, 0.0) or 0.0)
        return raw_spread * 100.0 if raw_spread <= 1.0 else raw_spread

    @staticmethod
    def _momentum_config_value(momentum_cfg: Any, key: str, default=None):
        if isinstance(momentum_cfg, dict):
            return momentum_cfg.get(key, default)
        return getattr(momentum_cfg, key, default)

    @classmethod
    def _momentum_config_mode(cls, momentum_cfg: Any) -> str:
        mode = cls._momentum_config_value(momentum_cfg, "mode", "detect_only")
        mode_value = getattr(mode, "value", mode)
        return str(mode_value).lower()

    @staticmethod
    def _momentum_config_as_dict(momentum_cfg: Any) -> dict:
        if isinstance(momentum_cfg, dict):
            return momentum_cfg
        if not momentum_cfg:
            return {}

        for dump_method in ("model_dump", "dict"):
            if hasattr(momentum_cfg, dump_method):
                try:
                    dumped = getattr(momentum_cfg, dump_method)()
                except Exception:
                    continue
                if isinstance(dumped, dict):
                    return dumped

        try:
            return dict(vars(momentum_cfg))
        except TypeError:
            return {}

    @staticmethod
    def _wick_ratio_to_momentum_risk(wick_ratio: float) -> float:
        try:
            ratio = float(wick_ratio)
        except (TypeError, ValueError):
            ratio = 0.0
        return max(0.0, min(1.0, 1.0 - min(ratio, 1.0)))

    def _evaluate_smart_entry_v2(
        self,
        symbol: str,
        *,
        side_effect_free: bool = False,
        order_size_quote: Optional[float] = None,
    ) -> dict:
        """
        Evaluate SmartEntry v2.0 without requiring it to mutate live decision state.

        The normal entry path uses the default side_effect_free=False. Shadow-mode
        callers can reuse the exact filter while preserving caches, cooldowns and
        traces used by live entry decisions.
        """
        # Get trend data
        trend = self.trend_calculator.get_trend(symbol)
        if not trend or not trend.candles or len(trend.candles) < 14:
            reason = (
                f"🧠 {symbol}: Insufficient candle data for SmartEntry v2 "
                f"({len(trend.candles) if trend and trend.candles else 0} candles)"
            )
            if not side_effect_free:
                self.logger().warning(reason)
            return {
                "allowed": False,
                "reason_code": "DATA_INSUFFICIENT",
                "reason": reason,
                "trace": None,
                "indicators": None,
            }

        try:
            # Calculate indicators for v2.0 (uses core.models.CandleIndicators)
            from multi_coin_grid_pro.core.models import CandleIndicators as CandleIndicatorsV2

            indicators_legacy = self._calculate_smart_entry_indicators(symbol, trend)
            if not indicators_legacy:
                return {
                    "allowed": False,
                    "reason_code": "DATA_INSUFFICIENT",
                    "reason": f"🧠 {symbol}: SmartEntry indicators unavailable",
                    "trace": None,
                    "indicators": None,
                }

            # Convert to v2.0 format
            indicators_v2 = CandleIndicatorsV2(
                price=Decimal(str(indicators_legacy.price)),
                rsi_14=indicators_legacy.rsi_14,
                vwap=Decimal(str(indicators_legacy.vwap)),
                atr_pct=indicators_legacy.atr_pct,
                wick_ratio=indicators_legacy.wick_ratio,
                trend_1h_pct=indicators_legacy.trend_1h_pct,
                trend_4h_pct=indicators_legacy.trend_4h_pct,
                trend_24h_pct=indicators_legacy.trend_24h_pct,
                change_5m_pct=indicators_legacy.change_5m_pct,
            )

            # US13: ATR-fee gate — block entry when ATR < minimum fee multiple
            if indicators_v2.atr_pct is not None and indicators_v2.atr_pct > 0:
                atr_ok, atr_msg = self._check_atr_fee_gate(symbol, float(indicators_v2.atr_pct))
                if not atr_ok:
                    if not side_effect_free:
                        self.logger().warning(atr_msg)
                    return {
                        "allowed": False,
                        "reason_code": "RISK_ATR_FEE_EDGE",
                        "reason": atr_msg,
                        "trace": None,
                        "indicators": indicators_v2,
                    }

            # Story 6 Part 2: Calculate momentum metrics
            momentum_metrics = self.momentum_service.calculate_metrics(
                symbol=symbol,
                current_price=float(indicators_v2.price),
                current_vwap=float(indicators_v2.vwap) if indicators_v2.vwap else None,
                candles=trend.candles,
                side_effect_free=side_effect_free,
            )

            # Extract momentum parameters
            vwap_slope_15m_pct = momentum_metrics.vwap_slope_15m_pct if momentum_metrics.vwap_slope_15m_pct is not None else 0.0
            accel_5m_pct = momentum_metrics.accel_5m_pct if momentum_metrics.accel_5m_pct is not None else 0.0
            accel_15m_pct = momentum_metrics.accel_15m_pct if momentum_metrics.accel_15m_pct is not None else 0.0

            # Determine regime from cached value or default to CHOP
            regime = self._last_detected_regime if self._last_detected_regime else 'CHOP'

            # Check with v2.0 filter (with trace)
            order_size_eur = order_size_quote
            total_amount_quote = getattr(self.config, 'total_amount_quote', None)
            if order_size_eur is None and total_amount_quote:
                try:
                    per_coin_capital = Decimal(str(total_amount_quote)) / \
                        Decimal(str(max(1, self.max_simultaneous_coins)))
                    # Calculate actual order size per grid level
                    num_grids = self._calculate_volatility_based_grid_count(symbol, trend)
                    order_size_eur = float(per_coin_capital / Decimal(str(num_grids)))
                except Exception as e:
                    self.logger().debug(f"Failed to calculate order_size_eur for {symbol}: {e}")
                    order_size_eur = None

            # Story 6 Part 2: Pass momentum parameters to allows_entry
            allowed, reason, trace = self.smart_entry_v2.allows_entry(
                symbol, indicators_v2,
                exchange=self.config.connector_name,
                trace_enabled=self.debug_trace_enabled,
                order_size_eur=order_size_eur,
                vwap_slope_15m_pct=vwap_slope_15m_pct,
                accel_5m_pct=accel_5m_pct,
                accel_15m_pct=accel_15m_pct,
                regime=regime,
                side_effect_free=side_effect_free,
            )

            # Story 10: Check parabolic cooldown AFTER smart_entry (parabolic check happens inside)
            # If parabolic was detected, smart_entry will have added to session blacklist
            # We need to persist it if cooldown_persist is enabled
            if not side_effect_free and not allowed and "PARABOLIC" in reason and self.cooldown_store:
                self._handle_parabolic_cooldown(symbol, reason)

            if not side_effect_free:
                # AI-F1: Store indicators for decision logging
                self._last_entry_indicators[symbol] = {
                    "rsi": indicators_v2.rsi_14,
                    "atr_pct": indicators_v2.atr_pct,
                    "wick_ratio": indicators_v2.wick_ratio,
                    "change_5m_pct": indicators_v2.change_5m_pct,
                    "vwap_deviation_pct": (
                        float((indicators_v2.price - indicators_v2.vwap) / indicators_v2.vwap * 100)
                        if indicators_v2.vwap and indicators_v2.vwap != 0 else None
                    ),
                }

                # Fix #1: Store trace for correlation_id propagation to MTF
                self._last_smart_entry_trace = trace

                # Log decision trace
                self._log_decision_trace(trace)

                if allowed:
                    self.logger().info(reason)
                else:
                    self.logger().warning(reason)
                    logger.warning("[SMART_ENTRY_REJECT] %s", reason)
                    self._record_entry_reject("SMART_ENTRY_V2")

            return {
                "allowed": bool(allowed),
                "reason_code": getattr(trace, "reason_code", None),
                "reason": reason,
                "trace": trace,
                "indicators": indicators_v2,
                "grid_score": self._get_cached_grid_score(symbol),
            }

        except Exception as e:
            reason = f"🧠 Error in SmartEntry v2 for {symbol}: {e}"
            if not side_effect_free:
                self.logger().error(reason)
                import traceback
                self.logger().error(traceback.format_exc())
            return {
                "allowed": False,
                "reason_code": "EVALUATION_ERROR",
                "reason": reason,
                "trace": None,
                "indicators": None,
            }

    def _check_smart_entry_v2(self, symbol: str) -> bool:
        """Check SmartEntry v2.0 through the existing stateful live-entry path."""
        return bool(self._evaluate_smart_entry_v2(symbol)["allowed"])

    def _check_smart_entry_legacy(self, symbol: str) -> bool:
        """
        Check entry permission using legacy SmartEntry filter

        Returns:
            True if entry allowed, False if blocked
        """
        # Get trend data
        trend = self.trend_calculator.get_trend(symbol)
        if not trend or not trend.candles or len(trend.candles) < 14:
            self.logger().warning(
                f"🧠 {symbol}: Insufficient candle data for SmartEntry ({len(trend.candles) if trend and trend.candles else 0} candles)")  # noqa: E501
            return False  # No data - block entry

        # Calculate indicators from candles
        try:
            indicators = self._calculate_smart_entry_indicators(symbol, trend)
            if not indicators:
                return False

            # US13: ATR-fee gate — block entry when ATR < minimum fee multiple
            if indicators.atr_pct is not None and indicators.atr_pct > 0:
                atr_ok, atr_msg = self._check_atr_fee_gate(symbol, float(indicators.atr_pct))
                if not atr_ok:
                    self.logger().warning(atr_msg)
                    return False

            # Check entry permission (with trace)
            allowed, reason, trace = self.smart_entry_filter.allows_entry(
                symbol, indicators,
                exchange=self.config.connector_name,
                trace_enabled=self.debug_trace_enabled
            )

            # Fix #1: Store trace for correlation_id propagation to MTF
            self._last_smart_entry_trace = trace

            # Log decision trace
            self._log_decision_trace(trace)

            if allowed:
                self.logger().info(f"🧠 {reason}")
            else:
                self.logger().warning(f"🧠 {reason}")
                logger.warning("[SMART_ENTRY_REJECT] %s", reason)
                self._record_entry_reject("SMART_ENTRY_LEGACY")

            return allowed

        except Exception as e:
            self.logger().error(f"🧠 Error in SmartEntry filter for {symbol}: {e}")
            return False  # Error - block entry for safety

    def _calculate_smart_entry_indicators(self, symbol: str, trend) -> Optional[CandleIndicators]:
        """
        Calculate all indicators needed for SmartEntry filter.

        Returns:
            CandleIndicators object, or None if calculation fails
        """
        try:
            candles = trend.candles
            if len(candles) < 14:
                return None

            # Extract OHLCV data
            closes = [c.close for c in candles]
            highs = [c.high for c in candles]
            lows = [c.low for c in candles]
            opens = [c.open for c in candles]
            volumes = [c.volume for c in candles]

            # Calculate indicators
            rsi = self.candle_calc.calculate_rsi(closes, period=14)
            vwap = self.candle_calc.calculate_vwap(highs, lows, closes, volumes)
            atr_pct = self.candle_calc.calculate_atr_pct(highs, lows, closes, period=14)
            wick_ratio = self.candle_calc.calculate_wick_ratio(highs[-1], lows[-1], opens[-1], closes[-1])

            # Trend calculations (from 5m candles)
            # 1h = 12 candles, 4h = 48 candles, 24h = 288 candles
            trend_1h = self.candle_calc.calculate_trend_pct(closes, lookback_candles=12)
            trend_4h = self.candle_calc.calculate_trend_pct(closes, lookback_candles=48)
            trend_24h = self.candle_calc.calculate_trend_pct(closes, lookback_candles=288)

            # 5m change
            change_5m = self.candle_calc.calculate_change_5m_pct(opens[-1], closes[-1])

            return CandleIndicators(
                price=closes[-1],
                rsi_14=rsi,
                vwap=vwap,
                atr_pct=atr_pct,
                wick_ratio=wick_ratio,
                trend_1h_pct=trend_1h,
                trend_4h_pct=trend_4h,
                trend_24h_pct=trend_24h,
                change_5m_pct=change_5m
            )

        except Exception as e:
            self.logger().error(f"Error calculating SmartEntry indicators for {symbol}: {e}")
            return None

    def _check_multi_timeframe_buy(self, symbol: str) -> bool:
        """
        Check if coin passes multi-timeframe buy protection.

        Requires positive momentum on multiple timeframes to prevent buying
        crashing or illiquid coins (prevents KAS-EUR disaster scenarios).

        Returns:
            True if entry allowed (or feature disabled), False if blocked
        """
        # Check if feature is enabled
        if not getattr(self.config, 'use_multi_timeframe_buy', False):
            return True  # Feature disabled - allow entry

        # Get trend data with indicators
        trend = self.trend_calculator.get_trend(symbol)
        if not trend or not trend.candles or len(trend.candles) < 288:  # Need 24h of 5m candles
            self.logger().warning(f"⏱️  {symbol}: Insufficient candle data for multi-timeframe check")
            return False  # No data - block entry for safety

        try:
            # Calculate indicators to get trend percentages
            indicators = self._calculate_smart_entry_indicators(symbol, trend)
            if not indicators:
                return False

            trend_1h = indicators.trend_1h_pct
            trend_4h = indicators.trend_4h_pct
            trend_24h = indicators.trend_24h_pct

            # Get thresholds from config
            mtf_1h_min = self.config.mtf_1h_min_pct
            mtf_4h_min = self.config.mtf_4h_min_pct
            mtf_24h_min = self.config.mtf_24h_min_pct
            mtf_declining_1h_max = self.config.mtf_declining_1h_max
            mtf_declining_4h_max = self.config.mtf_declining_4h_max

            # Check 1: Minimum trend requirements
            if trend_1h < mtf_1h_min:
                self.logger().warning(
                    f"⏱️  {symbol}: 1h trend too weak ({trend_1h:.2f}% < {mtf_1h_min:.2f}%)"
                )
                return False

            if trend_4h < mtf_4h_min:
                self.logger().warning(
                    f"⏱️  {symbol}: 4h momentum missing ({trend_4h:.2f}% < {mtf_4h_min:.2f}%)"
                )
                return False

            if trend_24h < mtf_24h_min:
                self.logger().warning(
                    f"⏱️  {symbol}: 24h uptrend required ({trend_24h:.2f}% < {mtf_24h_min:.2f}%)"
                )
                return False

            # Check 2: Declining trend protection (crash detection)
            if trend_1h < mtf_declining_1h_max and trend_4h < mtf_declining_4h_max:
                self.logger().warning(
                    f"⏱️  {symbol}: Declining trend detected (crash protection) "
                    f"[1h: {trend_1h:.2f}% < {mtf_declining_1h_max:.2f}%, "
                    f"4h: {trend_4h:.2f}% < {mtf_declining_4h_max:.2f}%]"
                )
                return False

            # All checks passed
            self.logger().info(
                f"⏱️  {symbol}: Multi-timeframe check PASSED "
                f"[1h: {trend_1h:.2f}%, 4h: {trend_4h:.2f}%, 24h: {trend_24h:.2f}%]"
            )
            return True

        except Exception as e:
            self.logger().error(f"⏱️  Error in multi-timeframe check for {symbol}: {e}")
            return False  # Error - block entry for safety

    def _prefetch_orderbooks_shadow(self, top_candidates: List[str]) -> None:
        """
        Phase 1: Shadow mode - Observe orderbook cache status for top candidates.

        This is a LOG-ONLY implementation that observes which coins have cached
        orderbook data WITHOUT making any subscriptions. Used to analyze whether
        prefetch is actually needed before implementing live mode.

        Args:
            top_candidates: List of top-N candidate coins from ranking
        """
        try:
            # Read config - must handle both dict and None cases
            prefetch_config = getattr(self.config, 'orderbook_prefetch', None)

            # If config is None or empty, skip
            if not prefetch_config:
                self.logger().debug("[PREFETCH][SHADOW] Config not found or disabled")
                return

            # Check if enabled
            if not prefetch_config.get('enabled', False):
                self.logger().debug("[PREFETCH] Feature disabled in config")
                return

            # Get mode and top_n from config
            mode = prefetch_config.get('mode', 'shadow')
            top_n = prefetch_config.get('top_n', 3)

            # Log differently based on mode
            if mode == 'shadow':
                self.logger().info(f"[PREFETCH][SHADOW] Checking top {top_n} candidates (log-only)...")
            else:
                self.logger().info(f"[PREFETCH][LIVE] Prefetching top {top_n} candidates...")

            # Log cache status for top candidates
            for i, symbol in enumerate(top_candidates[:top_n], 1):
                # Check if orderbook is cached for this symbol
                cached = self._is_orderbook_cached(symbol)

                if mode == 'shadow':
                    # Shadow mode: only log
                    self.logger().info(
                        f"[PREFETCH][SHADOW] #{i} {symbol} orderbook_cached={cached}"
                    )
                else:
                    # Live mode: actually prefetch if not cached
                    if not cached:
                        self.logger().info(f"[PREFETCH][LIVE] #{i} {symbol} - prefetching orderbook...")
                        # Actually subscribe to orderbook
                        self._subscribe_to_orderbook(symbol)
                    else:
                        self.logger().debug(f"[PREFETCH][LIVE] #{i} {symbol} - already cached")

        except Exception as e:
            self.logger().error(f"[PREFETCH][SHADOW] Error: {e}")
            import traceback
            self.logger().error(traceback.format_exc())

    def _is_orderbook_cached(self, symbol: str) -> bool:
        """
        Check if orderbook data is available in cache for symbol.

        Args:
            symbol: Trading pair symbol

        Returns:
            True if orderbook cached, False otherwise
        """
        try:
            if not self.connector:
                return False

            # Get orderbook from connector cache
            order_book = self.connector.get_order_book(trading_pair=symbol)

            # Check if we got valid data
            if order_book and order_book.snapshot and len(order_book.snapshot[0]) > 0 and len(order_book.snapshot[1]) > 0:
                return True

            return False

        except Exception as e:
            self.logger().debug(f"[PREFETCH] Orderbook check failed for {symbol}: {e}")
            return False

    def _subscribe_to_orderbook(self, symbol: str) -> None:
        """
        Subscribe to orderbook updates for a trading pair.

        This ensures orderbook data is available for depth checks and spread validation.

        Args:
            symbol: Trading pair to subscribe to (e.g., 'HIPPO-USDT')
        """
        try:
            if not self.connector:
                self.logger().warning(f"[ORDERBOOK] Cannot subscribe to {symbol}: connector not available")
                return

            # Check if connector has order book tracker (use public property, not private attr)
            tracker = getattr(self.connector, 'order_book_tracker', None)
            if tracker is None:
                self.logger().debug(f"[ORDERBOOK] Connector has no order book tracker for {symbol}")
                return

            # Check if already subscribed (already in trading_pairs)
            if hasattr(tracker, '_trading_pairs') and symbol in tracker._trading_pairs:
                if self._orderbook_init_retryable(tracker) and symbol not in getattr(tracker, '_order_books', {}):
                    # Listed but the initial snapshot failed (e.g. shared REST backoff): retry, throttled.
                    self._schedule_orderbook_init(symbol, tracker)
                    return
                self.logger().debug(f"[ORDERBOOK] Already subscribed to {symbol}")
                return

            # Add to trading pairs list
            if hasattr(tracker, '_trading_pairs'):
                tracker._trading_pairs.append(symbol)
                self.logger().info(f"[ORDERBOOK] ✅ Subscribed to {symbol} orderbook")

                # Also add to data source if available
                if hasattr(tracker, '_data_source') and hasattr(tracker._data_source, '_trading_pairs'):
                    if symbol not in tracker._data_source._trading_pairs:
                        tracker._data_source._trading_pairs.append(symbol)

                # Trigger immediate snapshot fetch (don't wait for next cycle)
                if hasattr(tracker, '_order_books') and symbol not in tracker._order_books:
                    # Initialize order book for this pair
                    self._schedule_orderbook_init(symbol, tracker)
            else:
                self.logger().debug(f"[ORDERBOOK] Tracker has no _trading_pairs for {symbol}")

        except Exception as e:
            self.logger().error(f"[ORDERBOOK] Failed to subscribe to {symbol}: {e}")
            import traceback
            self.logger().debug(traceback.format_exc())

    # Snapshot-init retry for dynamic pairs (Bitget data sources only).
    _OB_INIT_RETRY_BASE_S = 10.0
    _OB_INIT_RETRY_MAX_S = 120.0
    _OB_INIT_RETRY_WINDOW_S = 10.0
    _OB_INIT_RETRIES_PER_WINDOW = 5

    @staticmethod
    def _orderbook_init_retryable(tracker) -> bool:
        data_source = getattr(tracker, '_data_source', None)
        return hasattr(type(data_source), 'subscribe_to_trading_pair') and hasattr(data_source, '_time')

    def _orderbook_init_state(self) -> dict:
        state = vars(self).get('_ob_init_state')
        if state is None:
            state = {'inflight': set(), 'failures': {}, 'retry_at': {}, 'recent_retries': []}
            vars(self)['_ob_init_state'] = state
        return state

    def _schedule_orderbook_init(self, symbol: str, tracker) -> bool:
        """Start one snapshot init per pair; retries wait for pair + shared backoff and are rate-capped."""
        state = self._orderbook_init_state()
        if symbol in state['inflight']:
            return False
        if self._orderbook_init_retryable(tracker):
            data_source = tracker._data_source
            now = data_source._time()
            if now < max(state['retry_at'].get(symbol, 0.0),
                         float(getattr(data_source, '_snapshot_rate_limit_until', 0.0) or 0.0),
                         float((getattr(data_source, '_snapshot_retry_at', None) or {}).get(symbol, 0.0))):
                return False
            recent = [t for t in state['recent_retries'] if now - t < self._OB_INIT_RETRY_WINDOW_S]
            if len(recent) >= self._OB_INIT_RETRIES_PER_WINDOW:
                state['recent_retries'] = recent
                return False
            recent.append(now)
            state['recent_retries'] = recent
            if symbol in state['failures']:
                self.logger().info(
                    f"[ORDERBOOK] INIT_RETRY pair={symbol} attempt={state['failures'][symbol] + 1}"
                )
        state['inflight'].add(symbol)
        safe_ensure_future(self._initialize_orderbook(symbol, tracker))
        return True

    def _record_orderbook_init_result(self, symbol: str, tracker, ok: bool, error: str = "") -> None:
        state = self._orderbook_init_state()
        if ok:
            attempts = state['failures'].pop(symbol, 0)
            state['retry_at'].pop(symbol, None)
            if attempts:
                self.logger().info(f"[ORDERBOOK] INIT_RECOVERED pair={symbol} after_failures={attempts}")
            return
        failures = state['failures'].get(symbol, 0) + 1
        state['failures'][symbol] = failures
        delay = min(self._OB_INIT_RETRY_BASE_S * 2 ** (failures - 1), self._OB_INIT_RETRY_MAX_S)
        state['retry_at'][symbol] = tracker._data_source._time() + delay
        self.logger().warning(
            f"[ORDERBOOK] INIT_FAILED pair={symbol} attempt={failures} retry_in={delay:.0f}s error={error} "
            f"(no live book/WS for this pair until retry succeeds; other pairs unaffected)"
        )

    async def _initialize_orderbook(self, symbol: str, tracker) -> None:
        """
        Initialize orderbook for a trading pair.

        Args:
            symbol: Trading pair
            tracker: Order book tracker instance
        """
        retryable = self._orderbook_init_retryable(tracker)
        try:
            await self._initialize_orderbook_once(symbol, tracker, retryable)
        finally:
            self._orderbook_init_state()['inflight'].discard(symbol)
        if symbol in self.monitored_coins and not self._monitoring_market_supported(symbol):
            await self._resync_monitoring_pool()

    async def _initialize_orderbook_once(self, symbol: str, tracker, retryable: bool) -> None:
        try:
            self.logger().debug(f"[ORDERBOOK] Initializing orderbook for {symbol}...")

            # Request initial snapshot
            try:
                if hasattr(type(tracker), 'initialize_order_book'):
                    order_book = await tracker.initialize_order_book(symbol)
                else:
                    order_book = await tracker._initial_order_book_for_trading_pair(symbol)
            except asyncio.CancelledError:
                raise
            except Exception as snap_e:
                if not retryable:
                    raise
                self._record_orderbook_init_result(symbol, tracker, False, str(snap_e))
                return

            if order_book and symbol not in getattr(tracker, '_trading_pairs', [symbol]):
                self.logger().info(f"[ORDERBOOK] {symbol} was unsubscribed during initialization; discarded")
                return
            if order_book:
                if not hasattr(type(tracker), 'initialize_order_book'):
                    tracker._order_books[symbol] = order_book
                self.logger().info(f"[ORDERBOOK] ✅ Initialized orderbook for {symbol}")
                if retryable:
                    self._record_orderbook_init_result(symbol, tracker, True)
            elif retryable:
                self._record_orderbook_init_result(symbol, tracker, False, "empty snapshot")
                return
            else:
                self.logger().warning(f"[ORDERBOOK] Failed to get initial snapshot for {symbol}")

            # Send live WS subscribe message so the pair receives real-time updates.
            # Without this, the orderbook goes stale immediately after the REST snapshot.
            data_source = getattr(tracker, '_data_source', None)
            if order_book and hasattr(type(data_source), 'subscribe_to_trading_pair'):
                # Bitget: the tracker must route WS messages for this pair before the
                # subscription is sent, otherwise live diffs/snapshots are never applied.
                self._ensure_book_tracking_task(symbol, tracker)
                if await data_source.subscribe_to_trading_pair(symbol):
                    self.logger().info(f"[ORDERBOOK] ✅ WS subscribed to {symbol} live updates")
                else:
                    self.logger().warning(
                        f"[ORDERBOOK] WS live subscription not active for {symbol} "
                        f"(snapshot + executor REST fallback only until next stream connect)"
                    )
            elif data_source is not None and hasattr(data_source, 'resubscribe_pair'):
                try:
                    await data_source.resubscribe_pair(symbol)
                    self.logger().info(f"[ORDERBOOK] ✅ WS subscribed to {symbol} live updates")
                except Exception as _ws_e:
                    self.logger().warning(
                        f"[ORDERBOOK] WS subscribe failed for {symbol}: {_ws_e} "
                        f"(snapshot still available)"
                    )

        except Exception as e:
            self.logger().error(f"[ORDERBOOK] Error initializing {symbol}: {e}")
            import traceback
            self.logger().debug(traceback.format_exc())

    def _ensure_book_tracking_task(self, symbol: str, tracker) -> None:
        """Register the tracker queue/task that applies live WS messages for a dynamic pair (idempotent)."""
        if hasattr(type(tracker), 'ensure_tracking_task'):
            tracker.ensure_tracking_task(symbol)
            return
        queues = getattr(tracker, '_tracking_message_queues', None)
        tasks = getattr(tracker, '_tracking_tasks', None)
        if queues is None or tasks is None or not hasattr(tracker, '_track_single_book'):
            return
        task = tasks.get(symbol)
        if symbol in queues and task is not None and not task.done():
            return
        if task is not None and not task.done():
            task.cancel()  # orphaned task from an earlier unsubscribe still holds the old queue
        saved = getattr(tracker, '_saved_message_queues', None)
        if saved is not None:
            saved.pop(symbol, None)  # never replay diffs queued before this snapshot
        queues[symbol] = asyncio.Queue(maxsize=5000)
        tasks[symbol] = safe_ensure_future(tracker._track_single_book(symbol))
        self.logger().info(f"[ORDERBOOK] Live book tracking registered for {symbol}")

    def _unsubscribe_from_orderbook(self, symbol: str) -> None:
        """Unsubscribe from orderbook updates for a trading pair."""
        try:
            if not getattr(self, 'connector', None):
                return
            tracker = getattr(self.connector, 'order_book_tracker', None)
            if tracker is None:
                return
            if hasattr(type(tracker), 'remove_trading_pair'):
                tracker.remove_trading_pair(symbol)
            if hasattr(tracker, '_trading_pairs') and symbol in tracker._trading_pairs:
                tracker._trading_pairs.remove(symbol)
            if hasattr(tracker, '_data_source') and hasattr(tracker._data_source, '_trading_pairs'):
                if symbol in tracker._data_source._trading_pairs:
                    tracker._data_source._trading_pairs.remove(symbol)
            if hasattr(tracker, '_order_books') and symbol in tracker._order_books:
                del tracker._order_books[symbol]
            if hasattr(tracker, '_tracking_message_queues') and symbol in tracker._tracking_message_queues:
                del tracker._tracking_message_queues[symbol]
            state = vars(self).get('_ob_init_state')
            if state is not None:
                state['failures'].pop(symbol, None)
                state['retry_at'].pop(symbol, None)
        except Exception as e:
            self.logger().error(f"[ORDERBOOK] Failed to unsubscribe from {symbol}: {e}")

    # Phase 4.2: Volatility-Based Grid Count
    def _calculate_volatility_based_grid_count(self, symbol: str, trend) -> int:
        """
        Phase 4.2: Calculate optimal grid count based on volatility

        High volatility → more grids (4-6)
        Low volatility → fewer grids (2-3)
        Formula: num_grids = min(6, max(2, int(volatility * 100)))

        Args:
            symbol: Trading pair symbol
            trend: CoinTrend object with volatility data

        Returns:
            Optimal number of grid levels
        """
        try:
            base_grids = self.config.num_grids

            # Check if dynamic grid sizer is disabled - return base_grids immediately
            if not getattr(self.config, 'use_dynamic_grid_sizer', True):
                self.logger().debug(f"📊 {symbol}: Dynamic grid sizing DISABLED, using config num_grids={base_grids}")
                return base_grids
            # HYBRID GRID v2.0: Use DynamicGridSizer v2 if available
            if self.grid_sizer_v2 and trend.candles and len(trend.candles) >= 20:
                try:
                    # Calculate indicators to get ATR%
                    indicators = self._calculate_smart_entry_indicators(symbol, trend)
                    if indicators:
                        optimal_grids = self.grid_sizer_v2.grid_count_for(indicators.atr_pct)
                        if optimal_grids != base_grids:
                            self.logger().info(
                                f"📊 DynamicGridSizer v2.0: {base_grids} → {optimal_grids} "
                                f"(ATR: {indicators.atr_pct:.2f}%)"
                            )
                        return optimal_grids
                except Exception as e:
                    self.logger().warning(f"⚠️  DynamicGridSizer v2 failed for {symbol}: {e}, using fallback")
            # Use legacy DynamicGridSizer if enabled
            elif self.dynamic_grid_sizer and trend.candles and len(trend.candles) >= 20:
                try:
                    # Calculate indicators to get ATR%
                    indicators = self._calculate_smart_entry_indicators(symbol, trend)
                    if indicators:
                        optimal_grids = self.dynamic_grid_sizer.grid_count_for(indicators.atr_pct, symbol)
                        if optimal_grids != base_grids:
                            self.logger().info(
                                f"📊 DynamicGrid (legacy): {base_grids} → {optimal_grids} "
                                f"(ATR: {indicators.atr_pct:.2f}%)"
                            )
                        return optimal_grids
                except Exception as e:
                    self.logger().warning(f"⚠️  DynamicGridSizer (legacy) failed for {symbol}: {e}, using fallback")

            # Fallback to legacy volatility-based calculation
            volatility = trend.volatility if trend.volatility > 0 else 0.01  # Default 1% if unknown

            # Calculate volatility-based grid count
            # Higher volatility = more grids
            volatility_multiplier = min(2.0, max(0.67, volatility * 100))  # Scale between 0.67x and 2.0x
            calculated_grids = int(base_grids * volatility_multiplier)

            # Clamp between 2 and 6 grids
            optimal_grids = min(6, max(2, calculated_grids))

            if optimal_grids != base_grids:
                self.logger().info(
                    f"📊 Volatility-based grid adjustment: {base_grids} → {optimal_grids} "
                    f"(volatility: {volatility * 100:.2f}%)"
                )

            return optimal_grids
        except Exception as e:
            self.logger().error(f"❌ Error calculating volatility-based grid count: {e}")
            # Fallback to base grid count
            return self.config.num_grids

    def _calculate_volatility_adjusted_position_size(self, symbol: str, base_size: Decimal) -> Decimal:
        """
        PHASE 1 FIX #4: Calculate position size adjusted for volatility

        Uses ATR to adjust position size:
        - High volatility (>5% ATR) → 67% of base size (smaller position)
        - Medium volatility (3-5% ATR) → 83% of base size
        - Normal volatility (1.5-3% ATR) → 100% of base size
        - Low volatility (<1.5% ATR) → 133% of base size (larger position)

        This is how professional traders size positions!

        Args:
            symbol: Trading pair symbol
            base_size: Base position size from config

        Returns:
            Volatility-adjusted position size
        """
        # Check if volatility position sizing is disabled
        if not getattr(self.config, 'use_volatility_position_sizing', True):
            self.logger().debug(f"💰 {symbol}: Volatility position sizing DISABLED, using base size €{base_size}")
            return base_size

        try:
            # Get ATR and current price using TrendCalculator
            trend = self.trend_calculator.get_trend(symbol)
            atr = self._calculate_atr(symbol, trend)
            current_price = self.connector.get_mid_price(symbol)

            if not atr or not current_price or atr <= 0 or current_price <= 0:
                self.logger().warning(f"⚠️  No ATR/price for {symbol}, using base size €{base_size}")
                return base_size

            # Calculate volatility percentage (convert both to Decimal for safety)
            volatility_pct = float(Decimal(str(atr)) / Decimal(str(current_price)) * 100)

            # Determine size multiplier based on volatility
            if volatility_pct > 5.0:  # Very high volatility
                multiplier = Decimal("0.67")  # 67% of base
                volatility_level = "HIGH"
            elif volatility_pct > 3.0:  # Medium-high volatility
                multiplier = Decimal("0.83")  # 83% of base
                volatility_level = "MEDIUM-HIGH"
            elif volatility_pct < 1.5:  # Very low volatility
                multiplier = Decimal("1.33")  # 133% of base
                volatility_level = "LOW"
            else:  # Normal volatility (1.5-3%)
                multiplier = Decimal("1.0")  # 100% of base
                volatility_level = "NORMAL"

            # Apply multiplier
            adjusted_size = base_size * multiplier

            # Ensure within reasonable bounds (50%-150% of base)
            min_size = base_size * Decimal("0.5")
            max_size = base_size * Decimal("1.5")
            final_size = max(min_size, min(adjusted_size, max_size))

            self.logger().info(
                f"💰 {symbol} position sizing: "
                f"Base: €{base_size} → Final: €{final_size:.2f} "
                f"(Volatility: {volatility_level} {volatility_pct:.1f}%, Multiplier: {multiplier})"
            )

            return final_size

        except Exception as e:
            self.logger().error(f"Error calculating volatility-adjusted size for {symbol}: {e}")
            import traceback
            self.logger().error(traceback.format_exc())
            # Fallback to base size on error
            return base_size

    def _is_trading_pair_tradeable(self, symbol: str) -> bool:
        """
        Check if a trading pair is actually tradeable on the connector.

        This performs multiple checks:
        1. The symbol is in the connector's trading_pairs
        2. An order book exists for the symbol
        3. The connector can actually trade this pair

        Args:
            symbol: Trading pair symbol (e.g., "XRP-EUR")

        Returns:
            True if the pair is tradeable, False otherwise
        """
        try:
            if not self.connector:
                self.logger().warning(f"⚠️ Connector not initialized - cannot verify {symbol}")
                return False

            # Check 1: Is the symbol in connector's trading_pairs?
            # DYNAMIC DISCOVERY: Skip this check if dynamic discovery is enabled
            use_dynamic = getattr(self.config, 'use_dynamic_pair_discovery', False)
            if not use_dynamic:
                connector_pairs = getattr(self.connector, '_trading_pairs', None)
                if connector_pairs is None:
                    # Try alternative attribute names
                    connector_pairs = getattr(self.connector, 'trading_pairs', [])

                if symbol not in connector_pairs:
                    self.logger().warning(
                        f"⚠️ {symbol} NOT in connector's trading_pairs - "
                        f"cannot trade (have: {len(connector_pairs)} pairs)"
                    )
                    # Auto-blacklist this coin to prevent repeated failures
                    self.auto_blacklisted_coins.add(symbol)
                    self.logger().info(f"🚫 Auto-blacklisted {symbol} (not in connector's trading pairs)")
                    return False
            else:
                self.logger().debug(f"✅ {symbol} - Dynamic discovery enabled, skipping trading_pairs check")

            # Check 2: Does an order book exist?
            # DYNAMIC DISCOVERY: Fail-open if order book doesn't exist yet
            try:
                order_book = self.connector.get_order_book(symbol)
                if order_book is None:
                    if use_dynamic:
                        self.logger().debug(f"⚠️ No order book for {symbol} - will be initialized on trade")
                        return True  # Dynamic discovery: Allow trading, order book will be created
                    else:
                        self.logger().warning(f"⚠️ No order book for {symbol} - cannot trade")
                        return False
            except (ValueError, KeyError) as e:
                if use_dynamic:
                    self.logger().debug(f"⚠️ Order book for {symbol} not yet initialized: {e}")
                    return True  # Dynamic discovery: Allow trading
                else:
                    self.logger().warning(f"⚠️ Cannot get order book for {symbol}: {e}")
                    return False

            # Check 3: Does the order book have data?
            # DYNAMIC DISCOVERY: Skip if order book is not yet populated
            try:
                if order_book and hasattr(order_book, 'snapshot') and order_book.snapshot:
                    bids, asks = order_book.snapshot
                    if bids is None or asks is None:
                        if use_dynamic:
                            self.logger().debug(f"⚠️ {symbol} order book has no bid/ask data yet")
                            return True  # Dynamic discovery: Allow, will populate later
                        else:
                            self.logger().warning(f"⚠️ {symbol} order book has no bid/ask data")
                            return False
                    # Check if empty
                    bids_empty = (
                        hasattr(
                            bids,
                            '__len__') and len(bids) == 0) or (
                        hasattr(
                            bids,
                            'empty') and bids.empty)
                    asks_empty = (
                        hasattr(
                            asks,
                            '__len__') and len(asks) == 0) or (
                        hasattr(
                            asks,
                            'empty') and asks.empty)
                    if bids_empty or asks_empty:
                        if use_dynamic:
                            self.logger().debug(f"⚠️ {symbol} order book is empty - will populate on trade")
                            return True  # Dynamic discovery: Allow
                        else:
                            self.logger().warning(f"⚠️ {symbol} order book is empty")
                            return False
                elif use_dynamic:
                    self.logger().debug(f"⚠️ {symbol} order book not yet populated (dynamic discovery)")
                    return True  # Dynamic discovery: Allow
            except Exception as e:
                if use_dynamic:
                    self.logger().debug(
                        f"⚠️ Error checking order book data for {symbol}: {e} - allowing for dynamic discovery")
                    return True  # Dynamic discovery: Fail-open
                else:
                    self.logger().warning(f"⚠️ Error checking order book data for {symbol}: {e}")
                    return False

            self.logger().debug(f"✅ {symbol} is tradeable")
            return True

        except Exception as e:
            self.logger().error(f"❌ Error checking if {symbol} is tradeable: {e}")
            return False

    def _check_spread_acceptable(self, symbol: str, max_spread_pct: Optional[float] = None) -> bool:
        """
        PHASE 1 FIX #1: Check if bid-ask spread is acceptable before entry

        Rejects entry if spread is too wide, preventing slippage losses.
        Professional bots check spread to avoid entering illiquid markets.

        Args:
            symbol: Trading pair symbol (e.g., "XRP-EUR")
            max_spread_pct: Maximum acceptable spread percentage (default from config)

        Returns:
            True if spread is acceptable, False if too wide
        """
        try:
            # DYNAMIC DISCOVERY: Skip spread check if order books don't exist yet
            use_dynamic = getattr(self.config, 'use_dynamic_pair_discovery', False)
            if use_dynamic:
                self.logger().debug(
                    f"✅ {symbol} - Dynamic discovery: skipping spread check (order books not pre-loaded)")
                return True  # Allow trading, spread will be checked when placing actual orders

            # First check if the pair is actually tradeable
            if not self._is_trading_pair_tradeable(symbol):
                return False

            # Get max spread from config or use default
            if max_spread_pct is None:
                max_spread_pct = getattr(self.config, 'max_entry_spread_pct', 0.5)  # Default 0.5%

            # Get order book (we already know it exists from _is_trading_pair_tradeable)
            try:
                order_book = self.connector.get_order_book(symbol)
                if not order_book or not order_book.snapshot:
                    self.logger().warning(f"⚠️  No order book snapshot for {symbol} - cannot check spread")
                    # Conservative: Reject if no order book data
                    return False

                # Get best bid and ask from snapshot
                # snapshot = (bids, asks) where each is [(price, amount), ...] or DataFrame
                bids, asks = order_book.snapshot

                # Handle both list and DataFrame types for bids/asks
                try:
                    # Check if bids/asks are empty (works for lists, DataFrames, arrays)
                    bids_empty = (
                        bids is None) or (
                        hasattr(
                            bids,
                            '__len__') and len(bids) == 0) or (
                        hasattr(
                            bids,
                            'empty') and bids.empty)
                    asks_empty = (
                        asks is None) or (
                        hasattr(
                            asks,
                            '__len__') and len(asks) == 0) or (
                        hasattr(
                            asks,
                            'empty') and asks.empty)

                    if bids_empty or asks_empty:
                        self.logger().warning(f"⚠️  Empty order book for {symbol} - rejecting")
                        return False
                except Exception as e:
                    self.logger().warning(f"⚠️  Error checking order book for {symbol}: {e}")
                    return False

                # Best bid (highest buy price) and best ask (lowest sell price)
                # Handle both list format [(price, amount), ...] and DataFrame format
                try:
                    if hasattr(bids, 'iloc'):  # DataFrame
                        best_bid = float(bids.iloc[0, 0])
                        best_ask = float(asks.iloc[0, 0])
                    else:  # List/tuple format
                        best_bid = float(bids[0][0])
                        best_ask = float(asks[0][0])
                except (IndexError, KeyError, TypeError) as e:
                    self.logger().warning(f"⚠️  Cannot extract bid/ask prices for {symbol}: {e}")
                    return False

                # Calculate mid price and spread
                mid_price = (best_bid + best_ask) / 2.0

                if mid_price <= 0:
                    self.logger().warning(f"⚠️  Invalid mid price for {symbol}: {mid_price}")
                    return False

                # Calculate spread percentage
                spread_pct = abs(best_ask - best_bid) / mid_price * 100.0

                # Check if spread is acceptable
                if spread_pct > max_spread_pct:
                    self.logger().warning(
                        f"🚫 {symbol} spread TOO WIDE: {spread_pct:.3f}% > {max_spread_pct}% "
                        f"(bid: €{best_bid:.4f}, ask: €{best_ask:.4f})"
                    )
                    return False

                # Spread is acceptable
                self.logger().info(
                    f"✅ {symbol} spread OK: {spread_pct:.3f}% < {max_spread_pct}% "
                    f"(bid: €{best_bid:.4f}, ask: €{best_ask:.4f})"
                )
                return True

            except (ValueError, KeyError, AttributeError) as e:
                self.logger().warning(f"⚠️  Cannot get order book for {symbol}: {e}")
                # Conservative: Reject if order book access fails
                return False

        except Exception as e:
            self.logger().error(f"❌ Error checking spread for {symbol}: {e}")
            import traceback
            self.logger().error(traceback.format_exc())
            # Conservative: Reject on error to prevent bad entries
            return False

    def _check_order_book_depth(self, symbol: str, order_size_eur: float) -> bool:
        """
        PHASE 2: Check if order book has sufficient depth for order.

        Validates that both BID and ASK sides have at least 3x the order size
        to prevent slippage on market orders.

        Args:
            symbol: Trading pair symbol (e.g., "SUI-EUR")
            order_size_eur: Order size in EUR

        Returns:
            True if depth is sufficient, False if thin book
        """
        if self._bitget_live_depth():
            # Before allocation we only know the minimum. Never size depth from equity.
            return self._book_allows_candidate(symbol, self._build_orderbook_config())
        try:
            # Get depth multiplier from config
            min_depth_multiplier = getattr(self.config, 'min_depth_multiplier', 3.0)
            depth_check_enabled = getattr(self.config, 'depth_check_enabled', True)

            if not depth_check_enabled:
                return True  # Check disabled

            required_depth_eur = order_size_eur * min_depth_multiplier

            # Get order book - DYNAMIC DISCOVERY: Fail-open if order book doesn't exist yet
            try:
                order_book = self.connector.get_order_book(symbol)
            except (ValueError, KeyError) as e:
                self.logger().debug(f"[DEPTH] {symbol} - Order book not yet initialized (dynamic discovery): {e}")
                return True  # Fail-open: Allow trading without depth check for new pairs

            if not order_book or not order_book.snapshot:
                self.logger().warning(f"[DEPTH] {symbol} - No order book data available")
                return True  # Allow entry if no data (fail-open)

            bids, asks = order_book.snapshot

            # Sum BID side depth (total EUR available to buy from us)
            bid_total_eur = 0.0
            try:
                if hasattr(bids, 'iloc'):  # DataFrame
                    for i in range(len(bids)):
                        price = float(bids.iloc[i, 0])
                        volume = float(bids.iloc[i, 1])
                        bid_total_eur += price * volume
                        if bid_total_eur >= required_depth_eur:
                            break
                else:  # List format
                    for price, volume in bids:
                        bid_total_eur += float(price) * float(volume)
                        if bid_total_eur >= required_depth_eur:
                            break
            except Exception as e:
                self.logger().warning(f"[DEPTH] {symbol} - Error summing bids: {e}")
                return True  # Fail-open on error

            # Sum ASK side depth (total EUR available to sell to us)
            ask_total_eur = 0.0
            try:
                if hasattr(asks, 'iloc'):  # DataFrame
                    for i in range(len(asks)):
                        price = float(asks.iloc[i, 0])
                        volume = float(asks.iloc[i, 1])
                        ask_total_eur += price * volume
                        if ask_total_eur >= required_depth_eur:
                            break
                else:  # List format
                    for price, volume in asks:
                        ask_total_eur += float(price) * float(volume)
                        if ask_total_eur >= required_depth_eur:
                            break
            except Exception as e:
                self.logger().warning(f"[DEPTH] {symbol} - Error summing asks: {e}")
                return True  # Fail-open on error

            # Check if both sides have sufficient depth
            has_bid_depth = bid_total_eur >= required_depth_eur
            has_ask_depth = ask_total_eur >= required_depth_eur

            if not has_bid_depth or not has_ask_depth:
                self.logger().warning(
                    f"🚫 [DEPTH] {symbol} insufficient liquidity: "
                    f"BID {bid_total_eur:.0f}/{required_depth_eur:.0f} EUR, "
                    f"ASK {ask_total_eur:.0f}/{required_depth_eur:.0f} EUR "
                    f"(need {min_depth_multiplier}x of €{order_size_eur:.0f})"
                )
                return False

            self.logger().info(
                f"✅ [DEPTH] {symbol} sufficient liquidity: "
                f"BID {bid_total_eur:.0f} EUR ≥ {required_depth_eur:.0f}, "
                f"ASK {ask_total_eur:.0f} EUR ≥ {required_depth_eur:.0f} "
                f"({min_depth_multiplier}x confirmed)"
            )
            return True

        except Exception as e:
            self.logger().error(f"❌ Error checking depth for {symbol}: {e}")
            return True  # Fail-open on error (don't block trading due to check failure)

    async def _ensure_order_book_exists(self, symbol: str) -> bool:
        """
        Ensure order book exists for the trading pair.
        If it doesn't exist, try to initialize it.

        Args:
            symbol: Trading pair symbol

        Returns:
            True if order book exists or was successfully initialized
        """
        if not self.connector:
            self.logger().error("❌ Connector not initialized")
            return False

        # Check if order book exists
        try:
            order_book = self.connector.get_order_book(symbol)
            if order_book is not None:
                self.logger().debug(f"✅ Order book exists for {symbol}")
                return True
        except (ValueError, KeyError):
            # Order book doesn't exist
            pass

        # Order book doesn't exist - try to initialize it
        self.logger().warning(f"⚠️ Order book not found for {symbol} - attempting to initialize...")

        try:
            # Check if connector has order_book_tracker
            if not hasattr(self.connector, 'order_book_tracker') or self.connector.order_book_tracker is None:
                self.logger().error("❌ Connector has no order_book_tracker")
                return False

            tracker = self.connector.order_book_tracker

            # Check if trading pair is already in tracker's trading pairs (use private attribute)
            if symbol not in tracker._trading_pairs:
                # Add trading pair to tracker
                self.logger().info(f"📥 Adding {symbol} to order book tracker...")
                tracker._trading_pairs.append(symbol)
                # Also add to data source if it has trading pairs
                if hasattr(tracker._data_source,
                           '_trading_pairs') and symbol not in tracker._data_source._trading_pairs:
                    tracker._data_source._trading_pairs.append(symbol)

            # Initialize order book for this pair (use private attributes)
            if symbol not in tracker._order_books:
                self.logger().info(f"📚 Initializing order book for {symbol}...")
                if hasattr(type(tracker), 'initialize_order_book'):
                    order_book = await tracker.initialize_order_book(symbol)
                    if order_book is None:
                        self.logger().warning(f"Order book initialization superseded for {symbol}")
                        return False
                else:
                    order_book = await tracker._initial_order_book_for_trading_pair(symbol)
                    tracker._order_books[symbol] = order_book
                    tracker._tracking_message_queues[symbol] = asyncio.Queue(maxsize=5000)
                    tracker._tracking_tasks[symbol] = safe_ensure_future(tracker._track_single_book(symbol))
                self.logger().info(f"✅ Order book initialized for {symbol}")
                data_source = getattr(tracker, '_data_source', None)
                if hasattr(type(data_source), 'subscribe_to_trading_pair'):
                    try:
                        await data_source.subscribe_to_trading_pair(symbol)
                    except Exception as ws_e:
                        self.logger().warning(f"[ORDERBOOK] WS live subscription failed for {symbol}: {ws_e}")

                # PAPER TRADING FIX: Also add to paper trading connector's _trading_pairs
                # This is needed because paper trading connector has its own _trading_pairs dict
                # that is separate from the tracker's _trading_pairs list
                if hasattr(self.connector, '_trading_pairs') and isinstance(self.connector._trading_pairs, dict):
                    # Paper trading connector uses dict, need to convert symbol format
                    try:
                        # Get exchange trading pair format (paper trading uses exchange format internally)
                        exchange_symbol = symbol
                        if hasattr(self.connector, '_target_market'):
                            # Convert to exchange format if needed
                            target_market_class = self.connector._target_market
                            if callable(target_market_class):
                                # Try to convert symbol format
                                try:
                                    exchange_symbol = target_market_class().convert_to_exchange_trading_pair(symbol)
                                except Exception:
                                    exchange_symbol = symbol

                        # Check if already in paper trading connector's trading pairs
                        hb_symbol = symbol  # Hummingbot format (e.g., "TNSR-EUR")
                        if hb_symbol not in self.connector._trading_pairs:
                            # Add to paper trading connector's _trading_pairs
                            from hummingbot.connector.exchange.paper_trade.trading_pair import TradingPair
                            base_asset, quote_asset = self.connector.split_trading_pair(exchange_symbol)
                            self.connector._trading_pairs[hb_symbol] = TradingPair(
                                exchange_symbol, base_asset, quote_asset
                            )
                            self.logger().info(f"✅ Added {hb_symbol} to paper trading connector's trading pairs")

                        # Add listener for order book trades (needed for order fills)
                        # This should happen after order book is initialized, regardless of whether trading pair was already added  # noqa: E501
                        # Note: tracker._order_books uses Hummingbot format, not exchange format
                        if symbol in tracker._order_books:
                            composite_order_book = tracker._order_books[symbol]
                            if hasattr(composite_order_book, 'c_add_listener'):
                                from hummingbot.core.event.events import OrderBookEvent
                                composite_order_book.c_add_listener(
                                    OrderBookEvent.TradeEvent.value,
                                    self.connector._order_book_trade_listener
                                )
                                self.logger().info(f"✅ Added trade listener for {symbol}")
                    except Exception as e:
                        self.logger().warning(f"⚠️ Could not add {symbol} to paper trading connector: {e}")
                        # Continue anyway - order book is initialized in tracker

            # Wait a moment for order book to populate
            await asyncio.sleep(2)

            # Verify order book is accessible
            try:
                order_book = self.connector.get_order_book(symbol)
                if order_book is not None:
                    self.logger().info(f"✅ Order book ready for {symbol}")
                    return True
            except (ValueError, KeyError):
                self.logger().warning(f"⚠️ Order book initialized but not yet accessible for {symbol}")
                return False

        except Exception as e:
            self.logger().error(f"❌ Failed to initialize order book for {symbol}: {e}")
            import traceback
            self.logger().error(traceback.format_exc())
            return False

        return False

    def _fees_in_base_token(self) -> bool:
        """Return True when the exchange deducts trading fees in the base (received) token.

        Bitget spot deducts fees from the received asset, so a BUY of 100 PEPE
        may only credit 99.9 PEPE.  When ``deduct_base_fees=True`` on the
        GridExecutorConfig the executor accounts for this, preventing
        "Insufficient balance" errors on the subsequent SELL.
        """
        connector_name = self.config.connector_name.lower()
        return "bitget" in connector_name

    def _get_close_cooldown_sec(self, close_type, symbol: str) -> int:
        """Return cooldown duration (seconds) from close_cooldowns config for this close type.

        Reads `close_cooldowns` block from config (previously defined but never consumed).
        Applies `loss_streak_multiplier` when the symbol has consecutive negative roundtrips.
        Falls back to `blacklist_after_timeout_sec` (default 1800s) if no mapping found.
        """
        from hummingbot.strategy_v2.models.executors import CloseType as _CT
        cc = getattr(self.config, 'close_cooldowns', {}) or {}
        if not cc:
            return int(getattr(self.config, 'blacklist_after_timeout_sec', 1800))

        ct_str = str(close_type).upper()
        if close_type in {_CT.NO_PROGRESS_TIMEOUT, _CT.NO_FILL_TIMEOUT,
                          _CT.TIME_LIMIT} or 'NO_PROGRESS' in ct_str or 'TIME_LIMIT' in ct_str:
            base_sec = int(cc.get('no_progress_sec', 3600))
        elif 'HARD_CAP' in ct_str:
            base_sec = int(cc.get('no_progress_sec', 3600))
        elif 'FAILED' in ct_str:
            base_sec = int(cc.get('failed_sec', 21600))
        elif 'STOP_LOSS' in ct_str:
            # US15: dedicated stop_loss_sec; fallback to early_stop_sec for older configs
            base_sec = int(cc.get('stop_loss_sec', cc.get('early_stop_sec', 10800)))
        elif 'EARLY_STOP' in ct_str:
            base_sec = int(cc.get('early_stop_sec', 10800))
        else:
            return int(getattr(self.config, 'blacklist_after_timeout_sec', 1800))

        # Apply streak multiplier
        streak = self._loss_streaks.get(symbol, 0)
        if streak > 0:
            multiplier = float(cc.get('loss_streak_multiplier', 1.0))
            max_streak = int(cc.get('max_streak_before_blacklist', 3))
            effective_streak = min(streak, max_streak)
            base_sec = int(base_sec * (multiplier ** effective_streak))
            self.logger().info(
                f"📈 close_cooldowns streak={streak} for {symbol}: "
                f"cooldown={base_sec / 3600:.1f}h (mult={multiplier}^{effective_streak})"
            )
        return base_sec

    def _get_regime_timeouts(self) -> tuple:
        """Return (no_fill_sec, no_progress_sec) from regime_timeouts config if available.

        Falls back to the scalar config values when regime_timeouts is empty or the
        current regime has no entry.  This lets CHOP get a longer no-progress window
        while BEAR gets a shorter one without changing the global scalar values.
        """
        rt = getattr(self.config, 'regime_timeouts', {}) or {}
        regime = (getattr(self, '_last_detected_regime', None) or 'CHOP').upper()

        regime_key_map = {
            'BULL': ('bull_no_fill_sec', 'bull_no_progress_sec'),
            'CHOP': ('chop_no_fill_sec', 'chop_no_progress_sec'),
            'BEAR': ('bear_no_fill_sec', 'bear_no_progress_sec'),
        }
        fill_key, progress_key = regime_key_map.get(regime, ('chop_no_fill_sec', 'chop_no_progress_sec'))

        no_fill_sec = rt.get(fill_key, self.config.no_fill_timeout_sec)
        no_progress_sec = rt.get(progress_key, self.config.no_progress_timeout_sec)
        return int(no_fill_sec), int(no_progress_sec)

    # ===========================================================================
    # US13: ATR-FEE GATE
    # ===========================================================================
    def _check_atr_fee_gate(self, symbol: str, atr_pct: float) -> Tuple[bool, str]:
        """US13: Block entry when ATR is too low to cover roundtrip fees.

        Returns (allowed, log_message).
        """
        cfg = getattr(self.config, 'atr_fee_gate', {}) or {}
        if not cfg.get('enabled', False):
            return True, ""

        # Resolve fee config: connector_overrides → global fee_aware_filter → hardcoded defaults
        connector_key = f"{self.config.connector_name}_spot"
        conn_ovr = getattr(self.config, 'connector_overrides', {}) or {}
        fee_cfg = (
            conn_ovr.get(connector_key, {}).get('fee_aware_filter', {})
            or getattr(self.config, 'fee_aware_filter', {})
            or {}
        )
        taker_fee = float(fee_cfg.get('taker_fee_pct', 0.35)) / 100
        maker_fee = float(fee_cfg.get('maker_fee_pct', 0.20)) / 100
        fee_model = str(fee_cfg.get('fee_model', 'average')).lower()
        if fee_model == 'worst_case':
            roundtrip_fee_pct = (taker_fee + taker_fee) * 100
        elif fee_model == 'best_case':
            roundtrip_fee_pct = (maker_fee + maker_fee) * 100
        else:  # average
            roundtrip_fee_pct = (maker_fee + taker_fee) * 100

        multiplier = float(cfg.get('min_atr_fee_multiplier', 2.0))
        required_atr_pct = roundtrip_fee_pct * multiplier

        if atr_pct < required_atr_pct:
            regime = getattr(self, '_last_detected_regime', None) or 'CHOP'
            self._record_entry_reject("ATR_BELOW_FEE_EDGE")
            return False, (
                f"[ENTRY_REJECTED] pair={symbol} reason=ATR_BELOW_FEE_EDGE "
                f"atr_pct={atr_pct:.3f} roundtrip_fee_pct={roundtrip_fee_pct:.3f} "
                f"min_atr_fee_multiplier={multiplier} required_atr_pct={required_atr_pct:.3f} "
                f"regime={regime}"
            )
        return True, ""

    # ===========================================================================
    # US16: RE-ENTRY PRICE GUARD
    # ===========================================================================
    def _check_reentry_price_guard(self, symbol: str, current_price: float) -> Tuple[bool, str]:
        """US16: Block re-entry when current price has dropped too far since last exit.

        Returns (allowed, log_message).
        """
        cfg = getattr(self.config, 'reentry_price_guard', {}) or {}
        if not cfg.get('enabled', False):
            return True, ""

        last_exit = self._last_exit_prices.get(symbol)
        if last_exit is None or last_exit <= 0:
            return True, ""  # no known exit price → allow

        max_drop_pct = float(cfg.get('max_drop_below_last_exit_pct', 0.50)) / 100
        min_allowed = last_exit * (1.0 - max_drop_pct)
        if current_price < min_allowed:
            self._record_entry_reject("REENTRY_PRICE_GUARD")
            return False, (
                f"[ENTRY_REJECTED] pair={symbol} reason=REENTRY_PRICE_GUARD "
                f"last_exit_price={last_exit:.6f} current_price={current_price:.6f} "
                f"min_allowed={min_allowed:.6f} "
                f"max_drop_below_last_exit_pct={cfg.get('max_drop_below_last_exit_pct', 0.50)}"
            )
        return True, ""

    # ===========================================================================
    # US14: DECISION LOGGING (hourly reject summary)
    # ===========================================================================
    def _record_entry_reject(self, reason: str) -> None:
        """US14: Increment reject counter for reason; emit hourly summary on hour rollover."""
        import datetime
        current_hour = datetime.datetime.utcnow().hour
        if current_hour != self._entry_reject_hour:
            if self._entry_reject_counts:
                logger.info(
                    "[HOURLY_REJECT_SUMMARY] %s", dict(self._entry_reject_counts)
                )
            self._entry_reject_counts = {}
            self._entry_reject_hour = current_hour
        self._entry_reject_counts[reason] = self._entry_reject_counts.get(reason, 0) + 1

    def _get_cached_grid_score(self, symbol: str):
        """Get cached grid suitability score for a symbol, or None."""
        if self.grid_suitability_scorer and hasattr(self.grid_suitability_scorer, 'last_scores'):
            gs = self.grid_suitability_scorer.last_scores.get(symbol)
            if gs:
                return {
                    "composite": round(gs.score, 4),
                    "range_eff": round(gs.range_efficiency, 4),
                    "mean_rev": round(gs.mean_reversion, 4),
                    "bounce": round(gs.bounce_rate, 4),
                    "atr_consist": round(gs.atr_consistency, 4),
                }
        return None

    @staticmethod
    def _completed_buy_orders(executor: ExecutorInfo) -> List[dict]:
        """Return distinct fully executed BUY orders, including live level state."""
        completed: Dict[str, dict] = {}
        custom_info = executor.custom_info

        for payload in (
            list(custom_info.get("filled_orders") or [])
            + list(custom_info.get("held_position_orders") or [])
            + list(custom_info.get("active_buy_orders") or [])
        ):
            if not isinstance(payload, dict):
                continue
            if str(payload.get("trade_type", "")).upper() != "BUY":
                continue
            order_id = str(payload.get("client_order_id") or "")
            if not order_id or order_id in completed:
                continue
            try:
                amount = Decimal(str(payload.get("amount") or 0))
                executed = Decimal(str(payload.get("executed_amount_base") or 0))
            except (TypeError, ValueError, ArithmeticError):
                continue
            if amount > 0 and executed >= amount:
                order = dict(payload)
                order_fills = list((payload.get("order_fills") or {}).values())
                fill_timestamps = [
                    int(fill["fill_timestamp"])
                    for fill in order_fills
                    if isinstance(fill, dict) and fill.get("fill_timestamp") is not None
                ]
                executed_quote = Decimal(str(payload.get("executed_amount_quote") or 0))
                order.update({
                    "first_fill_timestamp": min(fill_timestamps) if fill_timestamps else None,
                    "last_fill_timestamp": max(fill_timestamps) if fill_timestamps else None,
                    "measured_executed_quote": (
                        str(executed_quote) if executed_quote > 0 else None
                    ),
                    "fill_measurement_available": (
                        executed_quote > 0 and bool(fill_timestamps)
                    ),
                })
                completed[order_id] = order

        levels = custom_info.get("levels_by_state") or {}
        for state in ("OPEN_ORDER_FILLED", "CLOSE_ORDER_PLACED", "COMPLETE"):
            for level in levels.get(state) or []:
                if not isinstance(level, dict):
                    continue
                order_id = str(level.get("active_open_order") or "")
                if not order_id or order_id in completed:
                    continue
                completed[order_id] = {
                    "client_order_id": order_id,
                    "trade_type": "BUY",
                    "price": str(level.get("price") or 0),
                    "planned_amount_quote": str(level.get("amount_quote") or 0),
                    "measured_executed_quote": None,
                    "first_fill_timestamp": None,
                    "last_fill_timestamp": None,
                    "fill_measurement_available": False,
                    "source_state": state,
                    "level_id": level.get("id"),
                }
        return list(completed.values())

    def evaluate_adaptive_buy(self, request: Dict[str, Any]) -> Dict[str, Any]:
        """Side-effect-free, point-in-time decision for an additional BUY.

        The caller owns order sequencing and persistence. This method only combines
        already-loaded market, risk and executor state; it performs no network I/O.
        """
        symbol = str(request.get("trading_pair") or "")
        executor_id = str(request.get("executor_id") or "")
        connector = str(request.get("connector_name") or "")
        buy_number = int(request.get("buy_number") or 0)
        now = float(self.market_data_provider.time())
        details: Dict[str, Any] = {
            "timestamp": now,
            "executor_id": executor_id,
            "trading_pair": symbol,
            "buy_number": buy_number,
            "candidate_price": request.get("candidate_price"),
            "candidate_amount_quote": request.get("candidate_amount_quote"),
            "buy_1_fill_timestamp": request.get("first_buy_fill_timestamp"),
            "time_since_buy_1": None,
            "regime": getattr(self, "_last_detected_regime", None),
            "volume_24h_quote": getattr(self, "pair_volumes", {}).get(symbol),
            "spread_pct": None,
            "spread_definition": "(ask-bid)/ask×100",
            "risk_bucket": None,
            "mtf_protection": None,
            "mtf_conditions": None,
            "drawdown_pct": request.get("position_pnl_pct"),
            "effective_stop_loss_pct": request.get("effective_stop_loss_pct"),
            "distance_to_stop_pct": None,
            "reservation": request.get("financial_reservation"),
            "incremental_exposure": "0",
            "reattempt": 0,
        }

        def finish(decision: str, reason_code: str) -> Dict[str, Any]:
            details["decision"] = decision
            details["reason_code"] = reason_code
            return {"decision": decision, "reason_code": reason_code, **details}

        expected_connector = str(getattr(self.config, "connector_name", ""))
        owned = self.active_coins.get(symbol) == executor_id
        if not owned:
            matching = next((e for e in (self.executors_info or []) if e.id == executor_id), None)
            owned = bool(matching and matching.is_active and getattr(matching.config, "trading_pair", None) == symbol)
        if not owned or connector != expected_connector:
            return finish("BLOCK", "ADAPTIVE_BUY_OWNERSHIP_MISMATCH")
        cap = int(request.get("configured_cap") or 0)
        if cap <= 0 or buy_number > cap:
            return finish("BLOCK", "ADAPTIVE_BUY_HARD_CAP")

        try:
            amount = Decimal(str(request.get("candidate_amount_quote") or 0))
            price = Decimal(str(request.get("candidate_price") or 0))
            reservation = Decimal(str(request.get("financial_reservation") or 0))
            commitments = request.get("buy_level_commitments") or {}
            commitment = Decimal(str(commitments.get(str(request.get("level_id"))) or 0))
            executable = int(request.get("executable_buy_levels") or cap)
            executable_commitments = sum(
                (Decimal(str(commitments.get(f"L{i}") or 0)) for i in range(executable)),
                Decimal("0"),
            )
        except (ArithmeticError, TypeError, ValueError):
            return finish("BLOCK", "ADAPTIVE_BUY_INVALID_COMMITMENT")
        if amount <= 0 or price <= 0 or reservation <= 0 or commitment != amount:
            return finish("BLOCK", "ADAPTIVE_BUY_COMMITMENT_MISMATCH")
        if executable <= 0 or executable > cap or executable_commitments != reservation:
            return finish("BLOCK", "ADAPTIVE_BUY_RESERVATION_MISMATCH")
        details["reserved_cap_commitments"] = str(executable_commitments)
        details["bucket_limit_quote"] = request.get("entry_bucket_limit_quote")
        details["bucket_headroom_after_reservation"] = request.get("entry_bucket_available_after")

        first_fill = request.get("first_buy_fill_timestamp")
        if buy_number > 1 and first_fill is None:
            return finish("DEFER", "ADAPTIVE_BUY_FILL_TIME_UNAVAILABLE")
        if first_fill is not None:
            try:
                first_fill_ts = float(first_fill)
                details["buy_1_fill_timestamp"] = first_fill_ts
                details["time_since_buy_1"] = max(0.0, now - first_fill_ts)
            except (TypeError, ValueError):
                return finish("DEFER", "ADAPTIVE_BUY_FILL_TIME_UNAVAILABLE")

        if not getattr(self.risk_guard_v2, "trading_enabled", True):
            return finish("BLOCK", "KILL_SWITCH_ACTIVE")
        if (
            self.circuit_breaker_active
            or self.api_error_paused
            or self.drawdown_tracker.is_paused
            or getattr(self, "_risk_block_new_entries", False)
        ):
            return finish("BLOCK", "RISK_STATE_BLOCK")

        trend = self.trend_calculator.get_trend(symbol) if self.trend_calculator else None
        if trend is None:
            return finish("DEFER", "TREND_UNAVAILABLE")
        if not getattr(trend, "candles", None):
            return finish("DEFER", "CANDLES_UNAVAILABLE")
        trend_age = now - float(getattr(trend, "last_updated", 0) or 0)
        details["trend_age_sec"] = trend_age
        details["current_price"] = str(getattr(trend, "current_price", 0) or 0)
        if trend_age < 0 or trend_age > max(1.0, float(getattr(self.config, "price_update_interval", 30)) * 3):
            return finish("DEFER", "TREND_STALE")

        freshness = None
        if self.staleness_guard is None:
            return finish("DEFER", "FRESHNESS_GUARD_UNAVAILABLE")
        freshness = self.staleness_guard.is_data_fresh(symbol, require_price=True, require_orderbook=True)
        details["freshness"] = {
            "is_fresh": bool(freshness.is_fresh),
            "details": getattr(freshness, "details", None),
        }
        if not freshness.is_fresh:
            return finish("DEFER", "STALE_MARKET_DATA")

        metrics = self._entry_market_metrics(symbol)
        if metrics is None:
            return finish("DEFER", "RISK_METRICS_UNAVAILABLE")
        details["spread_pct"] = metrics.spread_pct
        profile = self.bucket_tracker.profile_for(symbol, metrics=metrics)
        details["risk_bucket"] = profile.bucket.value
        details["bucket_reason"] = profile.reason

        smart = self._evaluate_smart_entry_v2(
            symbol,
            side_effect_free=True,
            order_size_quote=float(amount),
        )
        details["smart_entry"] = {
            "allowed": bool(smart.get("allowed")),
            "reason_code": smart.get("reason_code"),
            "reason": smart.get("reason"),
        }
        indicators = smart.get("indicators")
        if indicators is not None:
            details["rsi"] = float(indicators.rsi_14)
            details["atr_pct"] = float(indicators.atr_pct)
            details["wick_ratio"] = float(indicators.wick_ratio)
            details["trend_1h_pct"] = float(indicators.trend_1h_pct)
            details["trend_4h_pct"] = float(indicators.trend_4h_pct)
            details["trend_24h_pct"] = float(indicators.trend_24h_pct)
            details["acceleration_pct"] = float(indicators.trend_1h_pct - indicators.trend_4h_pct)
        if not smart.get("allowed"):
            reason = str(smart.get("reason_code") or "SMART_ENTRY_BLOCK")
            data_reasons = {"DATA_INSUFFICIENT", "DATA_UNAVAILABLE", "EVALUATION_ERROR"}
            return finish("DEFER", reason if reason in data_reasons else f"SMART_ENTRY_{reason}")

        mtf_protection = self._check_multi_timeframe_buy(symbol)
        details["mtf_protection"] = bool(mtf_protection)
        if not mtf_protection:
            return finish("DEFER", "MTF_PROTECTION_BLOCK")
        mtf_conditions = self._check_multi_timeframe_buy_conditions(symbol, fail_open_on_error=False)
        details["mtf_conditions"] = bool(mtf_conditions)
        if not mtf_conditions:
            return finish("DEFER", "MTF_CONDITIONS_BLOCK")

        try:
            position_pnl = Decimal(str(request.get("position_pnl_pct") or 0))
            stop_pct = Decimal(str(request.get("effective_stop_loss_pct") or 0))
            distance = position_pnl + stop_pct
            details["distance_to_stop_pct"] = str(distance)
            if distance <= 0:
                return finish("BLOCK", "EFFECTIVE_STOP_BREACHED")
        except (ArithmeticError, TypeError, ValueError):
            return finish("DEFER", "POSITION_RISK_UNAVAILABLE")

        return finish("ALLOW", "ADAPTIVE_BUY_QUALITY_PASS")

    @staticmethod
    def _next_inactive_buy_level(
        executor: ExecutorInfo,
        current_price: Decimal,
        completed_buys: List[dict],
        preferred_level_id: Optional[str] = None,
    ) -> Optional[dict]:
        """Keep the next candidate level stable across price ticks."""
        levels = executor.custom_info.get("levels_by_state") or {}
        inactive = levels.get("NOT_ACTIVE") or []
        candidates: List[Tuple[Decimal, Decimal, str, dict]] = []
        for level in inactive:
            try:
                price = Decimal(str(level.get("price")))
                level_id = str(level.get("id") or "")
            except (TypeError, ValueError, ArithmeticError):
                continue
            if price <= 0:
                continue
            if preferred_level_id and level_id == preferred_level_id:
                return level
            candidates.append((abs(current_price - price), price, level_id, level))
        if not candidates:
            return None

        completed_prices = []
        for order in completed_buys:
            try:
                price = Decimal(str(order.get("price") or 0))
            except (TypeError, ValueError, ArithmeticError):
                continue
            if price > 0:
                completed_prices.append(price)
        if completed_prices:
            reference = min(completed_prices)
            lower = [candidate for candidate in candidates if candidate[1] < reference]
            if lower:
                # The next grid BUY is the closest lower level, even if current
                # price has already crossed below it since the prior controller tick.
                return max(lower, key=lambda item: item[1])[3]
        return min(candidates, key=lambda item: (item[0], item[1], item[2]))[3]

    def _record_adaptive_buy_shadow(
        self,
        executor: ExecutorInfo,
        symbol: str,
        trigger: str,
        completed_buys: List[dict],
        next_level: dict,
    ) -> None:
        """Evaluate one hypothetical BUY without producing executor actions."""
        trend = self.trend_calculator.get_trend(symbol) if self.trend_calculator else None
        now = self.market_data_provider.time()
        current_price = Decimal(str(getattr(trend, "current_price", 0) or 0))
        if current_price <= 0:
            current_price = Decimal(str(executor.custom_info.get("break_even_price") or 0))

        data_missing: List[str] = []
        if not trend:
            data_missing.append("TREND_UNAVAILABLE")
        elif not getattr(trend, "candles", None):
            data_missing.append("CANDLES_UNAVAILABLE")
        else:
            trend_last_updated = getattr(trend, "last_updated", None)
            price_update_interval = max(
                1.0, float(getattr(self.config, "price_update_interval", 30))
            )
            if trend_last_updated is None:
                data_missing.append("TREND_TIMESTAMP_UNAVAILABLE")
            elif now - float(trend_last_updated) > price_update_interval * 3:
                data_missing.append("TREND_STALE")

        freshness = None
        if self.staleness_guard is not None:
            freshness = self.staleness_guard.is_data_fresh(
                symbol,
                require_price=True,
                require_orderbook=True,
            )
            if not freshness.is_fresh:
                data_missing.append(f"STALE_{freshness.reason.value.upper()}")
        else:
            data_missing.append("FRESHNESS_GUARD_UNAVAILABLE")

        regime = getattr(self, "_last_detected_regime", None)
        if not regime:
            data_missing.append("REGIME_UNAVAILABLE")

        candles = list(getattr(trend, "candles", []) or [])
        current_grid_score = None
        if self.grid_suitability_scorer and candles:
            grid_score = self.grid_suitability_scorer.score_coin(symbol, candles)
            if grid_score is not None:
                current_grid_score = {
                    "composite": round(grid_score.score, 4),
                    "range_eff": round(grid_score.range_efficiency, 4),
                    "mean_rev": round(grid_score.mean_reversion, 4),
                    "bounce": round(grid_score.bounce_rate, 4),
                    "atr_consist": round(grid_score.atr_consistency, 4),
                    "minimum": float(self.grid_suitability_scorer.min_grid_score),
                }
            else:
                data_missing.append("GRID_SCORE_INSUFFICIENT_CANDLES")
        elif self.grid_suitability_scorer is None:
            data_missing.append("GRID_SCORE_UNAVAILABLE")

        next_level_notional = Decimal(str(next_level.get("amount_quote") or 0))
        smart_entry = {
            "allowed": False,
            "reason_code": "DATA_UNAVAILABLE",
            "reason": "SmartEntry not evaluated",
            "trace": None,
            "indicators": None,
        }
        mtf_protection = None
        mtf_conditions = None
        if not data_missing:
            smart_entry = self._evaluate_smart_entry_v2(
                symbol,
                side_effect_free=True,
                order_size_quote=float(next_level_notional),
            )
            if getattr(self.config, "use_multi_timeframe_buy", False):
                if len(candles) < 288:
                    data_missing.append("MTF_INSUFFICIENT_CANDLES")
                else:
                    mtf_protection = self._check_multi_timeframe_buy(symbol)
            if getattr(self.config, "use_multi_timeframe", False):
                mtf_conditions = self._check_multi_timeframe_buy_conditions(
                    symbol,
                    fail_open_on_error=False,
                )

        executed_quote = sum(
            (
                Decimal(str(order.get("measured_executed_quote") or 0))
                for order in completed_buys
                if order.get("fill_measurement_available")
            ),
            Decimal("0"),
        )
        measured_buy_count = sum(
            bool(order.get("fill_measurement_available")) for order in completed_buys
        )
        missing_fill_measurements = len(completed_buys) - measured_buy_count
        if missing_fill_measurements > 0:
            data_missing.append("BUY_FILL_MEASUREMENTS_INCOMPLETE")
        projected_quote = executed_quote + next_level_notional
        grid_cap_quote = Decimal(str(executor.config.total_amount_quote or 0))
        current_pair_exposure = self.current_exposure_per_coin.get(symbol, Decimal("0"))
        already_reserved_quote = max(grid_cap_quote - executed_quote, Decimal("0"))
        incremental_exposure = max(next_level_notional - already_reserved_quote, Decimal("0"))
        projected_pair_exposure = current_pair_exposure + incremental_exposure
        risk_reference = Decimal(str(getattr(self.config, "risk_reference_balance", 0) or 0))
        max_pair_exposure = (
            risk_reference * exposure_pct_to_fraction(self.config.max_exposure_per_coin_pct)
            if risk_reference > 0 else Decimal("0")
        )

        hard_risk_blocks: List[str] = []
        if not getattr(self.risk_guard_v2, "trading_enabled", True):
            hard_risk_blocks.append("KILL_SWITCH_ACTIVE")
        if grid_cap_quote > 0 and projected_quote > grid_cap_quote:
            hard_risk_blocks.append("GRID_EXPOSURE_EXCEEDED")
        if max_pair_exposure > 0 and projected_pair_exposure > max_pair_exposure:
            hard_risk_blocks.append("PAIR_EXPOSURE_EXCEEDED")
        smart_entry_data_error = smart_entry.get("reason_code") in {
            "DATA_INSUFFICIENT", "DATA_UNAVAILABLE", "EVALUATION_ERROR",
        } or smart_entry.get("indicators") is None
        if smart_entry_data_error:
            reason_code = str(smart_entry.get("reason_code") or "")
            data_missing.append(
                reason_code
                if reason_code in {"DATA_INSUFFICIENT", "DATA_UNAVAILABLE", "EVALUATION_ERROR"}
                else "SMART_ENTRY_DATA_UNAVAILABLE"
            )
        elif smart_entry["allowed"] is False:
            hard_risk_blocks.append("SMART_ENTRY_BLOCK")
        if current_grid_score is not None and current_grid_score["composite"] < current_grid_score["minimum"]:
            hard_risk_blocks.append("GRID_SCORE_BLOCK")
        if mtf_protection is False:
            hard_risk_blocks.append("MTF_PROTECTION_BLOCK")
        if mtf_conditions is False:
            hard_risk_blocks.append("MTF_CONDITIONS_BLOCK")

        if data_missing:
            outcome = "DATA_UNAVAILABLE"
            reason_code = data_missing[0]
        elif hard_risk_blocks:
            outcome = "HYPOTHETICAL_BLOCK"
            reason_code = hard_risk_blocks[0]
        else:
            outcome = "HYPOTHETICAL_ALLOW"
            reason_code = "ADAPTIVE_BUY_QUALITY_PASS"

        configured_cap = getattr(executor.config, "max_executed_open_orders", None)
        hard_cap_would_block = bool(
            isinstance(configured_cap, int)
            and len(completed_buys) >= configured_cap
        )
        snapshot_data = {
            "executor_id": executor.id,
            "trigger": trigger,
            "candidate_buy_number": len(completed_buys) + 1,
            "completed_buy_count": len(completed_buys),
            "completed_buy_timestamp": max(
                (
                    int(order["last_fill_timestamp"]) / 1000
                    for order in completed_buys
                    if order.get("last_fill_timestamp") is not None
                ),
                default=None,
            ),
            "shadow_evaluation_latency_sec": (
                now - max(
                    (
                        int(order["last_fill_timestamp"]) / 1000
                        for order in completed_buys
                        if order.get("last_fill_timestamp") is not None
                    ),
                    default=now,
                )
                if missing_fill_measurements == 0 else None
            ),
            "completed_buy_orders": [
                {
                    "order_id": order.get("client_order_id"),
                    "source_state": order.get("source_state"),
                    "first_fill_timestamp": order.get("first_fill_timestamp"),
                    "last_fill_timestamp": order.get("last_fill_timestamp"),
                    "executed_quote": order.get("measured_executed_quote"),
                    "planned_amount_quote": order.get("planned_amount_quote"),
                    "fill_measurement_available": bool(order.get("fill_measurement_available")),
                }
                for order in completed_buys
            ],
            "measured_buy_count": measured_buy_count,
            "missing_fill_measurements": missing_fill_measurements,
            "next_level_id": next_level.get("id"),
            "next_level_price": str(next_level.get("price")),
            "next_level_notional_quote": str(next_level_notional),
            "current_price": str(current_price),
            "next_level_reached": current_price <= Decimal(str(next_level.get("price") or 0)),
            "configured_buy_cap": configured_cap,
            "hard_cap_would_block": hard_cap_would_block,
            "hard_cap_reason_code": (
                f"HARD_BUY_CAP_{configured_cap}" if hard_cap_would_block else None
            ),
            "entry_scores": {
                "trend_score": executor.custom_info.get("entry_trend_score"),
                "grid_score": executor.custom_info.get("entry_grid_score"),
                "regime": executor.custom_info.get("entry_regime"),
            },
            "current_scores": {
                "trend_score": getattr(trend, "trend_score", None) if trend else None,
                "trend_1h": getattr(trend, "trend_60m", None) if trend else None,
                "trend_4h": getattr(trend, "trend_240m", None) if trend else None,
                "trend_24h": getattr(trend, "trend_1440m", None) if trend else None,
                "grid": current_grid_score,
                "regime": regime,
            },
            "freshness": {
                "is_fresh": bool(freshness.is_fresh) if freshness is not None else None,
                "details": getattr(freshness, "details", None) if freshness is not None else None,
                "trend_last_updated": getattr(trend, "last_updated", None) if trend else None,
                "candle_count": len(candles),
            },
            "smart_entry": {
                "allowed": bool(smart_entry.get("allowed")),
                "reason_code": smart_entry.get("reason_code"),
                "reason": smart_entry.get("reason"),
                "indicators": (
                    {
                        "rsi": float(smart_entry["indicators"].rsi_14),
                        "atr_pct": float(smart_entry["indicators"].atr_pct),
                        "wick_ratio": float(smart_entry["indicators"].wick_ratio),
                    }
                    if smart_entry.get("indicators") is not None else None
                ),
            },
            "mtf": {
                "protection": mtf_protection,
                "conditions": mtf_conditions,
            },
            "position": {
                "average_entry": executor.custom_info.get("break_even_price"),
                "drawdown_pct": executor.custom_info.get("position_pnl_pct"),
                "position_size_quote": executor.custom_info.get("position_size_quote"),
                "distance_to_stop_pct": (
                    float(executor.custom_info.get("position_pnl_pct") or 0)
                    + float(executor.config.triple_barrier_config.stop_loss or 0)
                ),
                "executed_quote": str(executed_quote),
                "executed_quote_is_complete": missing_fill_measurements == 0,
                "projected_executed_quote": str(projected_quote),
                "projected_executed_quote_is_complete": missing_fill_measurements == 0,
                "grid_cap_quote": str(grid_cap_quote),
                "current_pair_exposure": str(current_pair_exposure),
                "already_reserved_quote": str(already_reserved_quote),
                "incremental_exposure_quote": str(incremental_exposure),
                "projected_pair_exposure": str(projected_pair_exposure),
                "max_pair_exposure": str(max_pair_exposure),
            },
            "risk_blocks": hard_risk_blocks,
            "data_missing": data_missing,
        }

        decision = None
        if self.decision_logger and self.decision_logger.enabled:
            decision = self.decision_logger.create_snapshot(
                "adaptive_buy_shadow", symbol, self.config.connector_name
            )
            decision.timestamp = now
            decision.outcome = outcome
            decision.rejected_by = hard_risk_blocks[0] if hard_risk_blocks else (
                data_missing[0] if data_missing else None
            )
            decision.reason_code = reason_code
            decision.reason_msg = reason_code
            decision.market = build_market_features(symbol, self.trend_calculator)
            decision.strategy = snapshot_data
            decision.bot_state = build_bot_state(
                self.bot_start_time,
                self.circuit_breaker_active,
                self.api_error_paused,
                paper_trading=getattr(self.config, "paper_trading", False),
            )
            decision.risk = build_risk_context(self.risk_manager, self.drawdown_tracker)
            decision.filter_checks = build_filter_checks_from_trace(smart_entry.get("trace"))
            self.decision_logger.log(decision)

        self.logger().info(
            "[ADAPTIVE_BUY_SHADOW] executor=%s pair=%s candidate=%s outcome=%s reason=%s "
            "hard_cap_would_block=%s trigger=%s",
            executor.id[:8], symbol, len(completed_buys) + 1, outcome, reason_code,
            hard_cap_would_block, trigger,
        )

    def _run_adaptive_buy_shadow(self) -> None:
        """Observe hypothetical BUY 3/4 quality without changing the order flow."""
        if not bool(getattr(self.config, "adaptive_buy_shadow_mode", False)):
            return
        if getattr(self, "_adaptive_buy_shadow_states", None) is None:
            self._adaptive_buy_shadow_states = {}

        active_ids = {executor.id for executor in self.executors_info if executor.is_active}
        self._adaptive_buy_shadow_states = {
            executor_id: state
            for executor_id, state in self._adaptive_buy_shadow_states.items()
            if executor_id in active_ids
        }

        for executor in self.executors_info:
            if not executor.is_active or getattr(executor.config, "type", None) != "grid_executor":
                continue
            completed_buys = self._completed_buy_orders(executor)
            configured_cap = getattr(executor.config, "max_executed_open_orders", None)
            if len(completed_buys) == 2:
                candidate_buy = 3
            elif len(completed_buys) == 3 and configured_cap != 2:
                candidate_buy = 4
            else:
                continue

            trend = self.trend_calculator.get_trend(executor.config.trading_pair) if self.trend_calculator else None
            current_price = Decimal(str(getattr(trend, "current_price", 0) or 0))
            if current_price <= 0:
                continue
            prior_state = self._adaptive_buy_shadow_states.get(executor.id) or {}
            next_level = self._next_inactive_buy_level(
                executor,
                current_price,
                completed_buys,
                preferred_level_id=str((prior_state.get("key") or (None, None, None))[1] or "") or None,
            )
            if next_level is None:
                continue

            state_key = (candidate_buy, str(next_level.get("id")), str(next_level.get("price")))
            state = self._adaptive_buy_shadow_states.setdefault(
                executor.id,
                {"key": state_key, "initial": False, "touched": False, "previous_price": None},
            )
            if state["key"] != state_key:
                state.clear()
                state.update({
                    "key": state_key,
                    "initial": False,
                    "touched": False,
                    "previous_price": None,
                })

            level_price = Decimal(str(next_level.get("price") or 0))
            previous_price = state.get("previous_price")
            reached = current_price <= level_price
            crossed = (
                previous_price is not None
                and Decimal(str(previous_price)) > level_price >= current_price
            )
            if not state["initial"]:
                state["initial"] = True
                state["touched"] = reached
                self._record_adaptive_buy_shadow(
                    executor,
                    executor.config.trading_pair,
                    "POST_BUY_2" if candidate_buy == 3 else "POST_BUY_3",
                    completed_buys,
                    next_level,
                )
            elif crossed and not state["touched"]:
                state["touched"] = True
                self._record_adaptive_buy_shadow(
                    executor,
                    executor.config.trading_pair,
                    "NEXT_LEVEL_TOUCHED",
                    completed_buys,
                    next_level,
                )
            state["previous_price"] = str(current_price)

    def _executor_open_order_cap(self, timestamp: float):
        """Bitget keeps its own activation hook. Other markets require explicit opt-in."""
        return 2 if self._spot_cap2_enabled() else None

    def _decision_telemetry_config(self) -> dict:
        """Controller hook; no telemetry database for existing controllers."""
        return {}

    def _create_grid_action(self, symbol: str, total_amount_quote: Optional[Decimal] = None) -> CreateExecutorAction:
        """
        Create a CreateExecutorAction for GridExecutor

        Phase 4: Enhanced grid creation with ATR-based ranges, volatility-based grid count,
        and asymmetric grid adjustment.

        Args:
            symbol: Trading pair symbol

        Returns:
            CreateExecutorAction with GridExecutorConfig
        """
        # Exposure limits apply to the exact notional placed in the executor config; the amount
        # is never increased after this point (only the grid count is reduced further down).
        final_amount_quote = total_amount_quote if total_amount_quote is not None else Decimal(
            str(self.config.total_amount_quote))
        if not self._check_position_limits(symbol, requested_allocation=final_amount_quote):
            self.logger().warning(
                f"⚠️  Position limits exceeded for {symbol} ({final_amount_quote}) - skipping grid creation"
            )
            return None

        if not self._entry_pool_allows(symbol):
            return None

        # Phase 4.4: Smart Refill Logic - Check if we should rebuild grid
        if self.active_coin == symbol and symbol in self.last_grid_price:
            current_trend = self.trend_calculator.get_trend(symbol)
            if current_trend:
                current_price = Decimal(str(current_trend.current_price))
                last_price = self.last_grid_price[symbol]
                price_change_pct = abs(float((current_price - last_price) / last_price * 100))
                threshold = float(getattr(self.config, 'smart_refill_threshold_pct', Decimal("3.0")))

                if price_change_pct > threshold:
                    self.logger().info(
                        f"🔄 Smart refill: Price moved {price_change_pct:.2f}% since last grid "
                        f"(threshold: {threshold}%) - rebuilding grid"
                    )
                    # The old price is kept until the reservation commit succeeds.

        # Get current price
        trend = self.trend_calculator.get_trend(symbol)
        if not trend or not trend.current_price or trend.current_price <= 0:
            self.logger().error(
                f"❌ Cannot create grid for {symbol}: Invalid trend data or price (trend={trend}, "
                f"price={trend.current_price if trend else 'None'})"
            )
            return None

        current_price = Decimal(str(trend.current_price))  # Convert float to Decimal

        # Validate current_price is positive
        if current_price <= 0:
            self.logger().error(
                f"❌ Cannot create grid for {symbol}: Invalid current_price ({current_price})"
            )
            return None

        # Phase 4.1: ATR-Based Grid Ranges (or fallback to fixed percentages)
        use_atr = getattr(self.config, 'use_atr_grid_ranges', True)
        if use_atr:
            atr_value = self._calculate_atr(symbol, trend)
            if atr_value and atr_value > 0:
                atr_mult_down = getattr(self.config, 'atr_multiplier_down', 1.0)
                atr_mult_up = getattr(self.config, 'atr_multiplier_up', 1.5)
                start_price = current_price - (Decimal(str(atr_value)) * Decimal(str(atr_mult_down)))
                end_price = current_price + (Decimal(str(atr_value)) * Decimal(str(atr_mult_up)))
                grid_method = "ATR-based"
            else:
                # Fallback to fixed percentages if ATR not available
                start_price = current_price * (
                    Decimal("1") - self.config.grid_range_pct_down / Decimal("100")
                )
                end_price = current_price * (
                    Decimal("1") + self.config.grid_range_pct_up / Decimal("100")
                )
                grid_method = "Fixed % (ATR unavailable)"
        else:
            # Use fixed percentages
            start_price = current_price * (
                Decimal("1") - self.config.grid_range_pct_down / Decimal("100")
            )
            end_price = current_price * (
                Decimal("1") + self.config.grid_range_pct_up / Decimal("100")
            )
            grid_method = "Fixed %"

        # Phase 4.2: Volatility-Based Grid Count
        num_grids = self._calculate_volatility_based_grid_count(symbol, trend)

        # DYNAMIC ALLOCATION OVERRIDE: Use dynamically calculated grid count if set
        # This ensures we don't exceed the minimum order size constraint
        if hasattr(self, '_dynamic_num_grids') and self._dynamic_num_grids is not None:
            if num_grids > self._dynamic_num_grids:
                self.logger().info(
                    f"📊 Grid levels capped by capital constraint: {num_grids} → {self._dynamic_num_grids}"
                )
                num_grids = self._dynamic_num_grids

        # Validate num_grids is positive
        if num_grids <= 0:
            self.logger().error(
                f"❌ Cannot create grid for {symbol}: Invalid num_grids ({num_grids})"
            )
            return None

        # Phase 4.3: Asymmetric Grid Adjustment (if enabled)
        # Note: GridExecutorConfig doesn't directly support asymmetric grids,
        # but we can adjust the range to favor buy or sell side
        use_asymmetric = getattr(self.config, 'use_asymmetric_grids', True)
        if use_asymmetric and trend:
            trend_value = trend.consensus_trend_pct if trend.consensus_trend_pct != 0.0 else trend.trend_pct
            if trend_value > 1.0:  # Uptrend - favor sell side (wider upper range)
                expansion = (end_price - current_price) * Decimal("0.2")  # Expand upper by 20%
                end_price = end_price + expansion
                self.logger().info(f"📈 Uptrend detected ({trend_value:+.2f}%) - expanding sell side range")
            elif trend_value < -1.0:  # Downtrend - favor buy side (wider lower range)
                expansion = (current_price - start_price) * Decimal("0.2")  # Expand lower by 20%
                start_price = start_price - expansion
                self.logger().info(f"📉 Downtrend detected ({trend_value:+.2f}%) - expanding buy side range")

        # Validate start_price and end_price are positive and valid
        if start_price <= 0 or end_price <= 0:
            self.logger().error(
                f"❌ Cannot create grid for {symbol}: Invalid price range "
                f"(start={start_price}, end={end_price})"
            )
            return None

        if start_price >= end_price:
            self.logger().error(
                f"❌ Cannot create grid for {symbol}: start_price ({start_price}) >= end_price ({end_price})"
            )
            return None

        # Fee-aware minimum grid spread: ensure each level covers roundtrip fees
        fee_cfg = getattr(self.config, 'fee_aware_filter', {}) or {}
        taker_fee_pct = float(fee_cfg.get('taker_fee_pct', 0.26))
        maker_fee_pct = float(fee_cfg.get('maker_fee_pct', 0.16))
        min_net_profit_pct = float(fee_cfg.get('min_net_profit_pct', 0.30))
        roundtrip_fee_pct = taker_fee_pct + maker_fee_pct  # 0.42% for Kraken
        min_spread_per_level_pct = roundtrip_fee_pct + min_net_profit_pct  # 0.72%

        # Validate grid range is large enough (fee-aware minimum)
        grid_range_pct = float((end_price - start_price) / current_price * 100)
        # min_range must accommodate num_grids levels: spacing = range / (num_grids-1)
        # so min_range = min_spread × (num_grids - 1). Use max(1, num_grids-1) to avoid /0.
        fee_based_min_range = max(1, num_grids - 1) * min_spread_per_level_pct
        # Also enforce the config-level minimum spacing per level
        _cfg_min_spacing = float(getattr(self.config, 'min_grid_level_spacing_pct', 1.0))
        # US5: Per-connector override takes precedence over global config
        _conn_overrides = self.config.resolve_connector_config(self.config.connector_name)
        _cfg_min_spacing = float(_conn_overrides.get('min_grid_level_spacing_pct', _cfg_min_spacing))
        config_based_min_range = _cfg_min_spacing * max(1, num_grids - 1)
        min_range_pct = max(1.0, fee_based_min_range, config_based_min_range)  # At least 1% or largest floor
        if grid_range_pct < min_range_pct:
            self.logger().warning(
                f"⚠️  Grid range too small ({grid_range_pct:.2f}% < {min_range_pct}%) - expanding to minimum"
            )
            # Expand range symmetrically around current price
            half_range = current_price * Decimal(str(min_range_pct / 200))  # Half of min_range_pct
            start_price = current_price - half_range
            end_price = current_price + half_range
            grid_range_pct = min_range_pct
            self.logger().info(
                f"   Expanded range: €{start_price:.4f} - €{end_price:.4f} ({grid_range_pct:.2f}%)"
            )

        # Re-validate current price is still within range (check before creating grid)
        # If price moved outside range, adjust range to include current price
        if current_price < start_price:
            self.logger().warning(
                f"⚠️  Current price ({current_price:.4f}) below start_price ({start_price:.4f}) - adjusting range"
            )
            # Expand lower bound to include current price with some margin
            start_price = current_price * Decimal("0.995")  # 0.5% below current
            grid_range_pct = float((end_price - start_price) / current_price * 100)
            self.logger().info(f"   Adjusted start_price: €{start_price:.4f} (range: {grid_range_pct:.2f}%)")
        elif current_price > end_price:
            self.logger().warning(
                f"⚠️  Current price ({current_price:.4f}) above end_price ({end_price:.4f}) - adjusting range"
            )
            # Expand upper bound to include current price with some margin
            end_price = current_price * Decimal("1.005")  # 0.5% above current
            grid_range_pct = float((end_price - start_price) / current_price * 100)
            self.logger().info(f"   Adjusted end_price: €{end_price:.4f} (range: {grid_range_pct:.2f}%)")

        # Final validation
        if start_price >= end_price:
            self.logger().error(
                f"❌ Cannot create grid for {symbol}: After adjustments, start_price ({start_price}) >= end_price ({end_price})")  # noqa: E501
            return None

        # Use start_price as limit price (price-based circuit breaker)
        limit_price = start_price * Decimal("0.95")  # 5% below start as safety

        # Validate limit_price is positive
        if limit_price <= 0:
            self.logger().error(
                f"❌ Cannot create grid for {symbol}: Invalid limit_price ({limit_price})"
            )
            return None

        # 🔧 CRITICAL FIX: Calculate ATR-based stop-loss BEFORE creating grid
        dynamic_stop_loss_pct = self.config.stop_loss_pct  # Default fallback
        atr_info = ""
        volatility_pct = 0.0  # Captured for dynamic TP (Tier 3)

        # Use volatility-based stops if professional risk management is enabled
        use_atr_stops = getattr(self.config, 'use_professional_risk_mgmt', False)

        if use_atr_stops:
            try:
                # Get trend data (has volatility = rolling std dev)
                trend = self.trend_calculator.get_trend(symbol)

                if trend and trend.volatility and trend.volatility > 0:
                    volatility_pct = float(trend.volatility)
                    # Normalize only the Bitget Spot SL input; preserve TP and other connectors.
                    stop_volatility = (
                        volatility_pct / 100
                        if self.config.connector_name == "bitget"
                        else volatility_pct
                    )
                    multiplier = float(getattr(self.config, 'atr_stop_multiplier', 2.0))
                    min_stop = float(getattr(self.config, 'min_stop_pct', 0.02))
                    max_stop = float(getattr(self.config, 'max_stop_pct', 0.05))

                    # Calculate: clamp(volatility × multiplier, min, max)
                    calculated_stop = stop_volatility * multiplier
                    dynamic_stop = max(min_stop, min(calculated_stop, max_stop))

                    dynamic_stop_loss_pct = Decimal(str(dynamic_stop))
                    atr_info = f" (volatility: {stop_volatility * 100:.2f}% × {multiplier} = {calculated_stop * 100:.2f}%, clamped to {dynamic_stop * 100:.2f}%)"

                    self.logger().info(
                        f"✅ Dynamic stop for {symbol}: -{dynamic_stop_loss_pct * 100:.2f}%{atr_info}"
                    )

                    # ── Item 6: ATR Calibrator — record live ATR ──────────
                    try:
                        self.atr_calibrator.record(symbol, volatility_pct * 100)
                        _cnt = self._atr_record_counts.get(symbol, 0) + 1
                        self._atr_record_counts[symbol] = _cnt
                        if _cnt % 50 == 0:
                            _sug = self.atr_calibrator.suggest(symbol)
                            if _sug:
                                self.logger().debug(
                                    f"📐 ATR calibration {symbol}: "
                                    f"median={_sug.atr_pct_median:.2f}%"
                                    f" → mult_down={_sug.multiplier_down}"
                                    f" mult_up={_sug.multiplier_up}"
                                    f" [{_sug.note}]"
                                )
                    except Exception as _e:
                        self.logger().warning(f"⚠️  ATR calibrator failed: {_e}")
                    # ─────────────────────────────────────────────────────
                else:
                    if self.config.stop_loss_pct is not None:
                        self.logger().warning(
                            f"⚠️  No volatility data for {symbol} - using fixed stop {self.config.stop_loss_pct * 100:.0f}%"
                        )
                    else:
                        self.logger().warning(
                            f"⚠️  No volatility data for {symbol} - stop-loss disabled"
                        )
            except Exception as e:
                stop_info = f"{self.config.stop_loss_pct * 100:.0f}%" if self.config.stop_loss_pct else "disabled"
                self.logger().error(
                    f"❌ Failed to calculate dynamic stop for {symbol}: {e} - stop-loss {stop_info}"
                )
                import traceback
                self.logger().error(traceback.format_exc())

        # ── Item 7: Dynamic Take-Profit ─────────────────────────────────────
        dynamic_take_profit_pct = self.config.take_profit_pct
        tp_info = ""
        if getattr(self.config, 'use_dynamic_take_profit', False):
            try:
                trend = self.trend_calculator.get_trend(symbol)
                if trend:
                    trend_val = (
                        trend.consensus_trend_pct
                        if getattr(trend, 'consensus_trend_pct', 0.0) != 0.0
                        else getattr(trend, 'trend_pct', 0.0)
                    )
                    base_tp = float(self.config.take_profit_pct)
                    min_tp_cfg = getattr(self.config, 'min_take_profit_pct', None)
                    max_tp_cfg = getattr(self.config, 'max_take_profit_pct', None)
                    min_tp = float(min_tp_cfg) if min_tp_cfg is not None else base_tp * 0.7
                    max_tp = float(max_tp_cfg) if max_tp_cfg is not None else base_tp * 2.0

                    # Strong uptrend → widen TP (let profits run)
                    # Downtrend → tighten TP (take profits quickly before reversal)
                    if trend_val > 2.0:
                        adjusted = base_tp * 1.5
                    elif trend_val > 1.0:
                        adjusted = base_tp * 1.25
                    elif trend_val > 0.0:
                        adjusted = base_tp * 1.0
                    elif trend_val > -1.0:
                        adjusted = base_tp * 0.85
                    else:
                        adjusted = base_tp * 0.70

                    dynamic_take_profit_pct = Decimal(str(max(min_tp, min(adjusted, max_tp))))
                    tp_info = (
                        f" (trend={trend_val:+.2f}%"
                        f" base={base_tp * 100:.2f}%"
                        f" → {float(dynamic_take_profit_pct) * 100:.2f}%)"
                    )
                    self.logger().info(
                        f"📈 Dynamic TP {symbol}: {base_tp * 100:.2f}%"
                        f" → {float(dynamic_take_profit_pct) * 100:.2f}%"
                        f" (trend={trend_val:+.2f}%)"
                    )
            except Exception as e:
                self.logger().warning(
                    f"⚠️  Dynamic TP calc failed for {symbol}: {e} — using fixed TP"
                )
        # ────────────────────────────────────────────────────────────────────

        self.logger().info(
            f"\n📝 CREATING GRID for {symbol} (Phase 4 Enhanced):"
            f"\n   Current Price: €{current_price:.4f}"
            f"\n   Range: €{start_price:.4f} - €{end_price:.4f} ({grid_method})"
            f"\n   Grid Levels: {num_grids} (volatility-adjusted)"
            f"\n   Min Spread/Level: {min_spread_per_level_pct:.2f}% (fees {roundtrip_fee_pct:.2f}% + profit {min_net_profit_pct:.2f}%)"
            f"\n   Limit Price: €{limit_price:.4f} (circuit breaker)"
            f"\n   Capital: €{self.config.total_amount_quote}"
            f"\n   Stop Loss: -{dynamic_stop_loss_pct * 100:.2f}%{atr_info}"
            f"\n   Take Profit: +{dynamic_take_profit_pct * 100:.2f}%{tp_info}"
        )

        # Create grid config
        # CRITICAL SAFETY CHECK: Verify we're using the correct connector for paper trading
        paper_trading_config = getattr(self.config, 'paper_trading', False)
        if paper_trading_config:
            # Paper trading is enabled - auto-adjust connector name if needed
            if not self.config.connector_name.endswith('_paper_trade'):
                # Auto-fix: append _paper_trade to connector name
                original_connector_name = self.config.connector_name
                self.config.connector_name = f"{original_connector_name}_paper_trade"
                self.logger().info(
                    f"🔧 Paper trading enabled: Auto-adjusting connector name "
                    f"'{original_connector_name}' → '{self.config.connector_name}'"
                )
                # Also update self.connector if it exists
                if self.connector and original_connector_name in self.connectors:
                    # Try to get paper trading connector
                    if self.config.connector_name in self.connectors:
                        self.connector = self.connectors[self.config.connector_name]
                        self.logger().info(f"✅ Switched to paper trading connector: {self.config.connector_name}")
                    else:
                        self.logger().warning(
                            f"⚠️  Paper trading connector '{self.config.connector_name}' not found in connectors dict. "
                            f"Will be created when needed."
                        )

        # Get leverage from config (for futures) or use default 1 (for spot)
        leverage = getattr(self.config, "derivative_leverage", 1)

        from hummingbot.core.data_type.common import TradeType

        trade_amount_quote = total_amount_quote if total_amount_quote is not None else Decimal(
            str(self.config.total_amount_quote))
        executor_timestamp = self.market_data_provider.time()
        executor_open_order_cap = self._executor_open_order_cap(executor_timestamp)
        cap_aware_enabled = self._cap_aware_reservation_enabled()
        cap_plan = None

        # ============================================================
        # AUTO-ADJUST GRID LEVELS TO MEET MINIMUM ORDER SIZE
        # ============================================================
        min_order = Decimal(str(self.config.min_order_amount_quote))
        original_num_grids = num_grids
        if not cap_aware_enabled:
            per_level_amount = trade_amount_quote / Decimal(str(num_grids))
            if per_level_amount < min_order:
                max_feasible_grids = int(trade_amount_quote / min_order)
                if max_feasible_grids >= 1:
                    num_grids = max_feasible_grids
                    per_level_amount = trade_amount_quote / Decimal(str(num_grids))
                else:
                    self.logger().error(
                        f"❌ {symbol} LONG grid REJECTED: trade amount €{trade_amount_quote:.2f} "
                        f"< min_order_amount €{min_order}!"
                    )
                    return None
        if cap_aware_enabled:
            try:
                if self._spot_cap2_enabled() and (
                    executor_open_order_cap != 2 or not symbol.endswith(f"-{self.config.quote_asset}")
                ):
                    raise ValueError("CAP 2 market or order limit mismatch")
                rules = self.connector.trading_rules[symbol]
                cap_plan = calculate_grid_plan(
                    total_amount_quote=trade_amount_quote,
                    min_order_amount_quote=min_order,
                    min_notional_size=self._grid_rule_minimum(rules, current_price, end_price),
                    min_base_amount_increment=rules.min_base_amount_increment,
                    min_price_increment=rules.min_price_increment,
                    start_price=start_price,
                    end_price=end_price,
                    min_spread_between_orders=Decimal(str(min_spread_per_level_pct / 100)),
                    price=current_price,
                    planned_levels=num_grids,
                    buy_cap=executor_open_order_cap,
                )
            except Exception as exc:
                self.logger().warning(
                    "[CAP_AWARE_REJECTED] symbol=%s binding_limit=GRID_PLAN "
                    "reason=UNVERIFIABLE_QUANTIZATION detail=%s",
                    symbol,
                    exc,
                )
                return None

        if cap_aware_enabled:
            num_grids = cap_plan.level_count
            per_level_amount = cap_plan.quote_amount_per_level
        if cap_aware_enabled and num_grids < int(MIN_VIABLE_LEVELS):
            self.logger().info(
                "[CAP_AWARE_REJECTED] symbol=%s binding_limit=MINIMUM_GRID "
                "required_grid_budget=%s available_grid_budget=%s "
                "rejection_reason=INSUFFICIENT_QUANTIZED_LEVELS",
                symbol,
                cap_plan.minimum_grid_budget,
                trade_amount_quote,
            )
            return None
        if cap_aware_enabled and num_grids != original_num_grids:
            self.logger().warning(
                f"⚠️ {symbol}: Quantized grid levels {original_num_grids} → {num_grids} "
                f"(per-level: €{per_level_amount:.4f})"
            )

        # Resolve regime-specific timeouts (regime_timeouts config block)
        regime_fill_sec, regime_progress_sec = self._get_regime_timeouts()

        # Story D1: Calculate adaptive timeout based on market volatility
        adaptive_timeout_sec = regime_fill_sec  # Default fallback (regime-aware)
        try:
            # Fetch recent candle data for volatility calculation
            candle_df = self.market_data_provider.get_candles_df(
                connector_name=self.config.connector_name,
                trading_pair=symbol,
                interval="1m",  # 1-minute candles for responsiveness
                max_records=20  # 20 candles for ATR calculation (need 14+ for ATR-14)
            )

            if candle_df is not None and not candle_df.empty and len(candle_df) >= 14:
                # Extract OHLC data
                highs = [float(h) for h in candle_df['high'].tolist()]
                lows = [float(low) for low in candle_df['low'].tolist()]
                closes = [float(c) for c in candle_df['close'].tolist()]

                # Calculate adaptive timeout
                timeout_result = get_recommended_timeout(
                    symbol=symbol,
                    current_price=float(current_price),
                    high_prices=highs,
                    low_prices=lows,
                    close_prices=closes,
                    base_timeout_sec=regime_fill_sec
                )

                adaptive_timeout_sec = timeout_result.adjusted_timeout_sec

                # Log timeout adjustment with reasoning
                if timeout_result.adjustment_factor != 1.0:
                    self.logger().info(
                        f"⏱️  Adaptive timeout for {symbol}: "
                        f"{adaptive_timeout_sec}s (was {regime_fill_sec}s regime={getattr(self, '_last_detected_regime', 'CHOP')}, "
                        f"factor: {timeout_result.adjustment_factor:.2f}x) - "
                        f"{timeout_result.reasoning}"
                    )
            else:
                self.logger().debug(
                    f"⚠️  Insufficient candle data for adaptive timeout ({len(candle_df) if candle_df is not None else 0} candles) - "
                    f"using base timeout {adaptive_timeout_sec}s"
                )
        except Exception as e:
            self.logger().warning(
                f"⚠️  Failed to calculate adaptive timeout for {symbol}: {e} - "
                f"using base timeout {adaptive_timeout_sec}s"
            )

        # 🔧 CRITICAL FIX: Create triple_barrier_config with dynamic stop-loss

        # US-003: Pre-validate order parameters before creating GridExecutor
        if self.order_validator:
            # Validate a representative order (first grid level buy)
            validation_result = self.order_validator.validate_order(
                trading_pair=symbol,
                side="BUY",
                amount=per_level_amount / current_price,  # Convert quote to base
                price=start_price,
                check_balance=False  # Balance already checked at higher level
            )
            if not validation_result.is_valid:
                self.logger().warning(
                    f"⚠️  US-003 OrderValidator rejected {symbol}: "
                    f"{validation_result.skip_reason.value} - {validation_result.message}"
                )
                # Log but don't block - let GridExecutor handle it
                # (could return None here to fully block)

        # Use LIMIT_MAKER (post-only) on exchanges that support it (Kraken, OKX).
        # This guarantees maker fills and makes fee_model: best_case accurate.
        # Bitget does NOT support LIMIT_MAKER (missing from its ORDER_TYPES dict
        # — would raise KeyError), so it must use plain LIMIT.
        # Controlled by use_post_only_orders config flag (default True).
        order_type = (
            OrderType.LIMIT_MAKER
            if getattr(self.config, 'use_post_only_orders', True)
            else OrderType.LIMIT
        )

        # Build trailing stop if configured
        trailing_stop = None
        if self.config.trailing_stop_activation_pct and self.config.trailing_stop_delta_pct:
            trailing_stop = TrailingStop(
                activation_price=self.config.trailing_stop_activation_pct,
                trailing_delta=self.config.trailing_stop_delta_pct,
            )

        dynamic_triple_barrier = TripleBarrierConfig(
            stop_loss=dynamic_stop_loss_pct,  # ✅ USE DYNAMIC STOP!
            take_profit=dynamic_take_profit_pct,  # ✅ USE DYNAMIC TP (Item 7)!
            time_limit=None,
            trailing_stop=trailing_stop,
            open_order_type=order_type,
            take_profit_order_type=order_type,
            stop_loss_order_type=OrderType.LIMIT,  # LIMIT for lower fees (0.20% vs 0.35%)
            time_limit_order_type=OrderType.LIMIT   # LIMIT for lower fees (0.20% vs 0.35%)
        )

        decision_telemetry_config = self._decision_telemetry_config()
        grid_config = GridExecutorConfig(
            timestamp=executor_timestamp,
            connector_name=self.config.connector_name,
            trading_pair=symbol,
            side=TradeType.BUY,  # Buy-side grid
            start_price=start_price,
            end_price=end_price,
            limit_price=limit_price,
            total_amount_quote=trade_amount_quote,
            min_spread_between_orders=Decimal(str(min_spread_per_level_pct / 100)),  # Fee-aware: covers roundtrip fees + profit
            min_order_amount_quote=self.config.min_order_amount_quote,
            triple_barrier_config=dynamic_triple_barrier,  # ✅ USE DYNAMIC CONFIG!
            # Adjust max orders to grid count, ensure >= 1
            max_open_orders=max(1, min(self.config.max_open_orders, num_grids)),
            max_orders_per_batch=2,  # Can place 2 OPEN orders per batch
            max_executed_open_orders=executor_open_order_cap,
            order_frequency=self.config.order_frequency,
            # FIX: Use take_profit as activation_bounds so SELL orders are placed immediately after BUY fills
            # Previously 0.05 (5%) meant SELL orders only placed when price is within 5% of TP
            activation_bounds=dynamic_take_profit_pct,  # Match dynamic TP% so sells are placed immediately
            keep_position=False,  # Don't keep position on stop
            leverage=leverage,  # Use derivative_leverage from config (for futures) or 1 (for spot)
            deduct_base_fees=self._fees_in_base_token(),
            # Story A1: Pass timeout config to executor via custom_info
            # Story D1: Use adaptive timeout (volatility-adjusted)
            # Regime-aware: no_fill and no_progress come from regime_timeouts block
            custom_info={
                "cap_aware_reservation_enabled": cap_aware_enabled,
                "financial_reservation": str(
                    cap_plan.financial_reservation
                    if cap_plan is not None
                    else trade_amount_quote
                ),
                "minimum_grid_budget": str(
                    cap_plan.minimum_grid_budget
                    if cap_plan is not None
                    else min_order * MIN_VIABLE_LEVELS
                ),
                "theoretical_grid_budget": str(trade_amount_quote),
                "effective_buy_cap": cap_plan.executable_buy_levels
                if cap_plan is not None else executor_open_order_cap,
                "executable_buy_levels": (
                    cap_plan.executable_buy_levels
                    if cap_plan is not None
                    else num_grids
                ),
                "quote_per_level": str(
                    cap_plan.quote_amount_per_level
                    if cap_plan is not None
                    else per_level_amount
                ),
                "buy_level_commitments": {
                    f"L{index}": str(amount)
                    for index, amount in enumerate(
                        cap_plan.level_quote_amounts
                        if cap_plan is not None
                        else (per_level_amount for _ in range(num_grids))
                    )
                },
                "controller_entry_price": str(current_price),
                "planned_grid_levels": num_grids,
                "no_fill_timeout_sec": adaptive_timeout_sec,  # D1: Dynamic timeout (regime-aware base)
                "no_progress_timeout_sec": regime_progress_sec,  # Regime-aware
                "no_progress_min_loss_pct": self.config.no_progress_min_loss_pct,
                "no_progress_atr_multiplier": self.config.no_progress_atr_multiplier,
                "no_progress_max_extension_sec": regime_progress_sec * 2,  # Regime-aware extension
                "fee_aware_timeout_bypass_sec": self.config.fee_aware_timeout_bypass_sec,
                "max_hold_time_sec": self.config.max_hold_time_seconds,  # Reuse existing config
                "close_grace_sec": self.config.close_grace_sec,
                # Tier 3: Dynamic TP parameters
                "atr_pct": volatility_pct,
                "dynamic_tp_enabled": self.config.dynamic_tp_enabled,
                "dynamic_tp_atr_multiplier": float(self.config.dynamic_tp_atr_multiplier),
                "dynamic_tp_min_pct": float(self.config.dynamic_tp_min_pct),
                "dynamic_tp_max_pct": float(self.config.dynamic_tp_max_pct),
                "min_grid_profit_pct": float(getattr(self.config, "min_grid_profit_pct", 0.0)),
                "fee_aware_min_net_profit_pct": float(min_net_profit_pct),
                # Selection scoring — instrument for post-hoc analysis
                "entry_trend_pct": getattr(trend, 'consensus_trend_pct', None) or getattr(trend, 'trend_pct', None),
                "entry_trend_score": getattr(trend, 'trend_score', None),
                "entry_grid_score": self._get_cached_grid_score(symbol),
                # FASE 1A: Soft-risk shadow-mode - generic across all spot bots (Bitget/OKX/Kraken USD/EUR)
                "bot_instance_id": getattr(self.config, 'instance_id', None) or self.config.controller_name,
                "soft_risk_shadow_logging_enabled": bool(getattr(self.config, 'soft_risk_shadow_logging_enabled', True)),
                "soft_risk_state_enabled": bool(getattr(self.config, 'soft_risk_state_enabled', False)),
                "soft_risk_baseline_fills": int(getattr(self.config, 'soft_risk_baseline_fills', 4)),
                "regime_telemetry_max_age_sec": float(getattr(self.config, 'regime_telemetry_max_age_seconds', 300)),
                # FASE 1C: observational-only, independent from soft_risk_baseline_fills.
                "post_fill_sampling_start_fill": int(getattr(self.config, 'post_fill_sampling_start_fill', 3)),
                "adaptive_buy_enabled": bool(getattr(self.config, "adaptive_buy_enabled", False)),
                "adaptive_buy_start_number": int(getattr(self.config, "adaptive_buy_start_number", 2)),
                "adaptive_buy_recheck_interval_seconds": int(
                    getattr(self.config, "adaptive_buy_recheck_interval_seconds", 30)
                ),
                "adaptive_buy_max_defer_seconds": int(
                    getattr(self.config, "adaptive_buy_max_defer_seconds", 300)
                ),
                "adaptive_buy_open_recheck_seconds": int(
                    getattr(self.config, "adaptive_buy_open_recheck_seconds", 30)
                ),
                # Generic decision telemetry. Only explicitly opted-in controllers populate this.
                **decision_telemetry_config,
                "configured_buy_cap": executor_open_order_cap,
            }
        )

        # Primary, fallback and additional slots converge here before any creation side effects.
        if not self._approve_grid_book(grid_config):
            return None

        # Ensure controller_id is set (fallback to controller_name if id is None)
        controller_id = self.config.id
        if not controller_id:
            controller_id = getattr(self.config, 'controller_name', 'multi_coin_grid')
            self.logger().warning(
                f"⚠️  config.id is None, using controller_name '{controller_id}' as fallback"
            )

        # Create action
        try:
            action = CreateExecutorAction(
                controller_id=controller_id,
                executor_config=grid_config
            )
            return action
        except Exception as e:
            self.logger().error(f"❌ Failed to create grid action for {symbol}: {e}")
            import traceback
            self.logger().error(traceback.format_exc())
            return None

    def _create_stop_action(
        self,
        emergency: bool = False,
        stop_reason: Optional[str] = None,
    ) -> StopExecutorAction:
        """
        Create a StopExecutorAction for active executor

        Returns:
            StopExecutorAction
        """
        if not self.active_executor_id:
            self.logger().warning("⚠️  No executor ID to stop")
            return None

        # Validate executor exists before stopping
        executor_exists = any(
            e.id == self.active_executor_id for e in self.executors_info
        )

        if not executor_exists:
            self.logger().warning(
                f"⚠️  Executor {self.active_executor_id[:8]}... not found - "
                f"retaining ownership until reconciliation confirms closure or creation failure"
            )
            return None

        # Ensure controller_id is set (fallback to controller_name if id is None)
        controller_id = self.config.id
        if not controller_id:
            controller_id = getattr(self.config, 'controller_name', 'multi_coin_grid')
            self.logger().warning(
                f"⚠️  config.id is None, using controller_name '{controller_id}' as fallback"
            )

        self.logger().info(f"🛑 STOPPING executor for {self.active_coin}")

        # Check if executor has open position that needs to be closed
        executor_info = next(
            (e for e in self.executors_info if e.id == self.active_executor_id),
            None
        )

        has_open_position = False
        if executor_info:
            # Check custom_info for grid executor position
            custom_info = executor_info.custom_info or {}

            def _as_decimal(value, default: Decimal = Decimal("0")) -> Decimal:
                try:
                    return Decimal(str(value))
                except Exception:
                    return default

            position_size_quote = _as_decimal(custom_info.get("position_size_quote", Decimal("0")))
            position_size_base = _as_decimal(custom_info.get("position_size_base", Decimal("0")))
            filled_amount = _as_decimal(getattr(executor_info, "filled_amount_quote", Decimal("0")))

            # Also check filled_amount_quote as fallback
            if position_size_base > Decimal("0"):
                has_open_position = True
                self.logger().warning(
                    f"⚠️  Executor has open position: {position_size_base} base - "
                    f"position should be closed when executor stops"
                )
            elif position_size_quote > Decimal("0"):
                has_open_position = True
                self.logger().warning(
                    f"⚠️  Executor has open position: {position_size_quote} EUR - "
                    f"position should be closed when executor stops"
                )
            elif filled_amount > Decimal("0"):
                has_open_position = True
                self.logger().warning(
                    f"⚠️  Executor has open position: {filled_amount} EUR filled - "
                    f"position should be closed when executor stops"
                )

            if has_open_position:
                # Task 2.3: Pre-close validation before stopping executor.
                can_close, close_reason = self._can_safely_close_position(self.active_coin, executor_info)

                if not can_close:
                    self.logger().warning(
                        f"⚠️ PRE-CLOSE CHECK FAILED: {self.active_coin} cannot be closed safely\n"
                        f"   Reason: {close_reason}\n"
                        f"   Proposed reason: {stop_reason or 'unknown'}\n"
                        f"   Emergency: {emergency}\n"
                        f"   Action: {'Emergency bypass - attempting close' if emergency else 'Blocked - will not attempt close'}"
                    )
                    if not stop_allowed_after_preclose(can_close=False, emergency=emergency):
                        return None
                else:
                    self.logger().info(f"✅ Pre-close check passed: {self.active_coin} can be closed safely")

        if self.active_coin:
            self.logger().info(
                f"⏳ Keeping entry/exposure tracking for {self.active_coin} until close fill is confirmed "
                f"(executor_id={self.active_executor_id[:8]}..., reason={stop_reason or 'unknown'})"
            )

        try:
            # Explicitly set keep_position=False to ensure position is closed
            # GridExecutor should handle closing the position when keep_position=False
            stop_action = StopExecutorAction(
                controller_id=controller_id,
                executor_id=self.active_executor_id,
                keep_position=False,  # Explicitly close position when switching coins
                early_stop_reason=self._early_stop_reason_from_stop_reason(stop_reason, emergency),
            )

            if has_open_position:
                self.logger().warning(
                    f"⚠️  ⚠️  ⚠️  CRITICAL: Executor {self.active_executor_id[:8]}... "
                    f"has open position but will be stopped with keep_position=False. "
                    f"GridExecutor should close the position, but if it doesn't, "
                    f"you may need to manually sell {self.active_coin}!"
                )

            return stop_action
        except Exception as e:
            self.logger().error(f"❌ Failed to create stop action: {e}")
            import traceback
            self.logger().error(traceback.format_exc())
            return None

    def _monitored_coins_with_full_data(self) -> int:
        return sum(
            1 for pair in set(self.monitored_coins)
            if (trend := self.trend_calculator.trends.get(pair)) is not None
            and trend.has_sufficient_data
        )

    @staticmethod
    def _status_decimal(value: Any) -> Optional[Decimal]:
        if value is None:
            return None
        try:
            parsed = Decimal(str(value))
        except (ArithmeticError, TypeError, ValueError):
            return None
        return parsed if parsed.is_finite() else None

    def _executor_pnl_denominator_quote(self, executor_info) -> Optional[Decimal]:
        custom_info = getattr(executor_info, "custom_info", None)
        if not isinstance(custom_info, dict):
            return None
        denominator = self._status_decimal(
            custom_info.get("net_pnl_pct_denominator_quote")
        )
        if denominator is None:
            return None
        return denominator if denominator > 0 else None

    @staticmethod
    def _executor_has_no_status_exposure(executor_info) -> bool:
        custom_info = getattr(executor_info, "custom_info", None)
        if not isinstance(custom_info, dict):
            return False
        values = (
            custom_info.get("realized_buy_size_quote"),
            custom_info.get("position_size_quote"),
            custom_info.get("position_pnl_quote"),
            getattr(executor_info, "net_pnl_quote", None),
            getattr(executor_info, "filled_amount_quote", None),
        )
        return all(MultiCoinGridController._status_decimal(value) == 0 for value in values)

    def _executor_status_snapshot(self, executor_info) -> Dict[str, Optional[Decimal]]:
        custom_info = getattr(executor_info, "custom_info", None)
        if not isinstance(custom_info, dict):
            custom_info = {}
        config = getattr(executor_info, "config", None)
        barrier = getattr(config, "triple_barrier_config", None)

        entry_price = self._status_decimal(custom_info.get("break_even_price"))
        if entry_price is not None and entry_price <= 0:
            entry_price = None
        position_cost = self._status_decimal(custom_info.get("position_size_quote"))
        position_fees = self._status_decimal(custom_info.get("position_fees_quote"))
        position_pnl = self._status_decimal(custom_info.get("position_pnl_quote"))
        position_pct = self._status_decimal(custom_info.get("position_pnl_pct"))
        stop_pct = self._status_decimal(getattr(barrier, "stop_loss", None))
        current_price = self._status_decimal(custom_info.get("position_mid_price"))
        if current_price is not None and current_price <= 0:
            current_price = None

        position_value = None
        if position_cost is not None and position_pnl is not None and position_fees is not None:
            position_value = position_cost + position_pnl + position_fees

        stop_price = None
        if (
            entry_price is not None
            and stop_pct is not None
            and position_cost is not None
            and position_cost > 0
            and position_fees is not None
        ):
            fee_ratio = position_fees / position_cost
            stop_price = entry_price * (Decimal("1") - stop_pct + fee_ratio)

        executor_pnl = self._status_decimal(getattr(executor_info, "net_pnl_quote", None))
        executor_pct = self._status_decimal(getattr(executor_info, "net_pnl_pct", None))
        return {
            "entry_price": entry_price,
            "current_price": current_price,
            "stop_pct": stop_pct,
            "stop_price": stop_price,
            "executor_pnl": executor_pnl,
            "executor_pct": executor_pct,
            "position_value": position_value,
            "position_cost": position_cost,
            "position_pnl": position_pnl,
            "position_pct": position_pct,
        }

    def to_format_status(self) -> List[str]:
        """
        Format status for display in Hummingbot UI

        Returns:
            List of status strings
        """
        status = []
        # Currency symbol based on quote asset (€ for EUR, $ for USD/USDT)
        qs = {"EUR": "€", "USD": "$", "USDT": "$"}.get(
            getattr(self.config, 'quote_asset', 'EUR'), getattr(self.config, 'quote_asset', '$'))

        status.append("\n╔═══════════════════════════════════════════════════════════════╗")
        status.append("║          MULTI-COIN GRID TRADING STATUS                      ║")
        status.append("╠═══════════════════════════════════════════════════════════════╣")

        # Paper Trading Status
        connector_name = self.config.connector_name
        paper_trading_config = getattr(self.config, 'paper_trading', False)
        is_paper_trading = connector_name.endswith('_paper_trade') or paper_trading_config

        # Log paper trading status for debugging
        self.logger().debug(
            f"🔍 Paper Trading Check: connector_name={connector_name}, paper_trading_config={paper_trading_config}, is_paper_trading={is_paper_trading}")  # noqa: E501

        if is_paper_trading:
            status.append("║ 📝 MODE: PAPER TRADING (No real money - simulated orders)    ║")
            status.append(f"║ Connector: {connector_name:55} ║")
            # Also log it prominently
            self.logger().info("=" * 80)
            self.logger().info("📝 PAPER TRADING MODE ACTIVE - No real money will be used!")
            self.logger().info(f"   Connector: {connector_name}")
            self.logger().info("=" * 80)
        else:
            status.append("║ 💰 MODE: LIVE TRADING (Real money - be careful!)            ║")
            status.append(f"║ Connector: {connector_name:55} ║")
            # Warn if paper trading is enabled in config but connector name doesn't match
            if paper_trading_config and not connector_name.endswith('_paper_trade'):
                status.append("║ ⚠️  WARNING: paper_trading=True but connector not _paper_trade! ║")
                self.logger().warning("⚠️  Paper trading is enabled in config but connector name doesn't end with '_paper_trade'!")  # noqa: E501
                self.logger().warning(f"   Config says paper_trading=True, but connector={connector_name}")
                self.logger().warning("   Bot may be using LIVE trading instead of paper trading!")
                self.logger().warning("   Restart the bot to apply paper trading mode.")

        # Circuit Breaker Status
        breaker_status = self._breaker_status()
        if breaker_status != "clear":
            status.append(f"║ Breaker: {breaker_status} ║")
        if self.circuit_breaker_active:
            status.append("║ 🛑 CIRCUIT BREAKER: ACTIVE - Trading PAUSED                ║")
            if self.circuit_breaker_triggered_at:
                time_since = self.market_data_provider.time() - self.circuit_breaker_triggered_at
                status.append(f"║ Triggered: {time_since / 60:.1f} minutes ago                        ║")

        # Phase 1.3: API Error Status
        if self.api_error_paused:
            status.append("║ 🛑 API ERRORS: PAUSED - Trading PAUSED                     ║")
            if self.api_error_paused_at:
                time_since = self.market_data_provider.time() - self.api_error_paused_at
                status.append(f"║ Paused: {time_since / 60:.1f} min ago ({self.consecutive_api_errors} errors) ║")
        elif self.consecutive_api_errors > 0:
            status.append(
                f"║ ⚠️  API Errors: {self.consecutive_api_errors}/{self.api_error_threshold} consecutive    ║")

        # Phase 1.4: Position Limits Status
        if self.total_exposure > Decimal("0"):
            total_capital = self.config.total_amount_quote
            exposure_pct = float(self.total_exposure / total_capital * 100) if total_capital > 0 else 0
            status.append(f"║ 📊 Total Exposure: {qs}{self.total_exposure:.2f} ({exposure_pct:.1f}%)              ║")

        # Active coin
        if self.active_coin:
            trend = self.trend_calculator.get_trend(self.active_coin)
            if trend:
                status.append(f"║ Active Coin: {self.active_coin:12} | Trend: {trend.trend_pct:+6.2f}%          ║")
                status.append(f"║ Price: {qs}{trend.current_price:8.4f}                                     ║")

                if self.active_executor_id:
                    executor_info = next(
                        (e for e in self.executors_info if e.id == self.active_executor_id),
                        None
                    )
                    if executor_info:
                        snapshot = self._executor_status_snapshot(executor_info)

                        def display(value, places=4):
                            return f"{value:.{places}f}" if value is not None else "N/A"

                        entry_display = display(snapshot["entry_price"])
                        price_display = display(snapshot["current_price"])
                        stop_pct_display = (
                            f"{snapshot['stop_pct'] * 100:.2f}%"
                            if snapshot["stop_pct"] is not None else "N/A"
                        )
                        stop_price_display = display(snapshot["stop_price"])
                        pnl_quote = snapshot["executor_pnl"]
                        pnl_pct = snapshot["executor_pct"]
                        fees = executor_info.cum_fees_quote
                        filled = executor_info.filled_amount_quote

                        if pnl_quote is not None and pnl_quote > 0:
                            pnl_emoji = "💰"
                        elif pnl_quote is not None and pnl_quote < 0:
                            pnl_emoji = "📉"
                        else:
                            pnl_emoji = "➖"

                        status.append(
                            f"║ Avg Entry: {qs}{entry_display} | Connector Price: {qs}{price_display} ║"
                        )
                        status.append(
                            f"║ Grid SL: {stop_pct_display} | Indicative SL: {qs}{stop_price_display} ║"
                        )
                        status.append(
                            f"║ Controls: config SL {float(self.config.stop_loss_pct or 0) * 100:.2f}% | "
                            f"PRM ATR {self.config.atr_stop_multiplier:.1f}× ║"
                        )
                        pnl_quote_display = (
                            f"{qs}{pnl_quote:+.2f}" if pnl_quote is not None else "N/A"
                        )
                        pnl_pct_display = (
                            f"{pnl_pct * 100:+.2f}%" if pnl_pct is not None else "N/A"
                        )
                        position_display = display(snapshot["position_value"], 2)
                        status.append(
                            f"║ {pnl_emoji} Executor P&L: {pnl_quote_display} ({pnl_pct_display}) | "
                            f"Fees: {qs}{fees:.2f} ║"
                        )
                        pair_exposure = self.current_exposure_per_coin.get(
                            self.active_coin, Decimal("0")
                        )
                        grid_budget = Decimal(
                            str(getattr(executor_info.config, "total_amount_quote", 0) or 0)
                        )
                        status.append(
                            f"║ Open Position: {qs}{position_display} | Grid Budget: "
                            f"{qs}{grid_budget:.2f} | Reserved: {qs}{pair_exposure:.2f} ║"
                        )
                        if filled > 0:
                            status.append(f"║ 📊 Volume Traded: {qs}{filled:.2f}                              ║")

                        # MONITORING FIX: Log executor P&L to log file so collector can find it
                        if pnl_quote is not None and pnl_pct is not None:
                            self.logger().info(
                                f"📊 MONITORING: Executor P&L: {qs}{pnl_quote:+.2f} "
                                f"({pnl_pct * 100:+.2f}%) | Active Coin: "
                                f"{self.active_coin or 'None'}"
                            )
        else:
            status.append("║ Active Coin: None (waiting for opportunity)                  ║")

        # Show total P&L from all executors
        if self.executors_info:
            total_pnl_quote = sum(Decimal(str(e.net_pnl_quote)) for e in self.executors_info)
            total_fees = sum(Decimal(str(e.cum_fees_quote)) for e in self.executors_info)
            total_volume = sum(Decimal(str(e.filled_amount_quote)) for e in self.executors_info)
            denominators = []
            denominator_missing = False
            for executor in self.executors_info:
                denominator = self._executor_pnl_denominator_quote(executor)
                if denominator is not None:
                    denominators.append(denominator)
                elif not self._executor_has_no_status_exposure(executor):
                    denominator_missing = True
            total_pnl_pct = (
                total_pnl_quote / sum(denominators, Decimal("0")) * Decimal("100")
                if not denominator_missing
                and sum(denominators, Decimal("0")) > 0
                else None
            )

            if total_volume > 0:
                if total_pnl_quote > 0:
                    total_emoji = "💰"
                elif total_pnl_quote < 0:
                    total_emoji = "📉"
                else:
                    total_emoji = "➖"

                total_pct_display = (
                    f"{total_pnl_pct:+.2f}%" if total_pnl_pct is not None else "N/A"
                )
                status.append(
                    f"║ {total_emoji} Total P&L: {qs}{total_pnl_quote:+.2f} "
                    f"({total_pct_display}) | Fees: {qs}{total_fees:.2f} ║"
                )
                status.append(f"║ 📊 Total Volume: {qs}{total_volume:.2f} ({len(self.executors_info)} executor(s)) ║")

                # MONITORING FIX: Log P&L to log file so collector can find it
                if total_pnl_pct is not None:
                    self.logger().info(
                        f"📊 MONITORING: Total P&L: {qs}{total_pnl_quote:+.2f} "
                        f"({total_pnl_pct:+.2f}%) | Active Coin: "
                        f"{self.active_coin or 'None'} | Exposure: {qs}{self.total_exposure:.2f}"
                    )

        # Time since last switch
        if self.last_switch_time > 0:
            time_since = self.market_data_provider.time() - self.last_switch_time
            status.append(f"║ Time Since Switch: {time_since / 60:.1f} minutes                        ║")

        # Market Regime
        regime = getattr(self, '_last_detected_regime', None)
        if regime:
            regime_emoji = {"BULL": "🟢", "CHOP": "🟡", "BEAR": "🔴"}.get(regime, "⚪")
            selection_mode = ""
            if hasattr(self, 'regime_coin_selector') and self.regime_coin_selector:
                selection_mode = f" → {self.regime_coin_selector.get_selection_mode(regime)}"
            status.append(f"║ {regime_emoji} Market Regime: {regime}{selection_mode:40} ║")
        else:
            status.append("║ ⚪ Market Regime: UNKNOWN (warming up)                       ║")

        # Monitored coins summary
        if self.trend_calculator:
            coins_with_data = self._monitored_coins_with_full_data()
            status.append(
                f"║ Monitored Coins: {len(self.monitored_coins)} total, {coins_with_data} with full data    ║")

        # Memory usage tracking (Phase 6: Memory Leak Fix)
        num_price_histories = len(self.price_history_for_volatility)
        num_active_coins = len(self.active_coins)
        num_executors = len(self._executor_creation_times) if hasattr(self, '_executor_creation_times') else 0
        if num_price_histories > 0 or num_executors > 0:
            status.append("║ ─────────────────────────────────────────────────────────── ║")
            status.append(f"║ 🧠 Memory: {num_price_histories} price histories, {num_active_coins} active, {num_executors} tracked     ║")
            # Warn if price histories growing without bound
            if num_price_histories > num_active_coins + 5:
                status.append("║ ⚠️  WARNING: Too many price histories - possible memory leak! ║")

        status.append("╚═══════════════════════════════════════════════════════════════╝\n")

        return status

    # Phase 2.5: Multi-Timeframe Buy Conditions
    def _check_multi_timeframe_buy_conditions(
        self,
        coin: str,
        *,
        fail_open_on_error: bool = True,
    ) -> bool:
        """
        Phase 2.5: Check if coin meets multi-timeframe buy conditions

        Two-layer validation:
        1. Quick filter: validate_trend() checks 360 candles + MIN_TREND_THRESHOLD
        2. Detailed checks: staleness, consensus, multi-timeframe confirmation

        Buy conditions:
        - trend_1440m > +1% (24h trend positive)
        - trend_240m > +1% (4h trend positive)
        - trend_60m >= 0% (1h trend not negative)

        Args:
            coin: Coin symbol to check

        Returns:
            True if coin meets buy conditions
        """
        try:
            # ============================================================
            # PHASE 1: Quick validation with new framework
            # ============================================================
            validation = self.trend_calculator.validate_trend(coin)
            if not validation:
                self.logger().debug(f"⚠️  {coin}: No validation data available")
                return False

            # Reject if basic validation fails
            if not validation.passes:
                reason_map = {
                    TrendStatus.WARMUP: f"insufficient data ({validation.candle_count} candles < 360)",
                    TrendStatus.BEARISH: f"bearish trend ({validation.trend_score_pct:+.2f}% < -0.5%)",
                    TrendStatus.SIDEWAYS: f"sideways trend ({validation.trend_score_pct:+.2f}% < +0.5%)",
                }
                reason = reason_map.get(validation.status, "unknown reason")
                self.logger().info(
                    f"[DECISION] ❌ {coin} BUY REJECTED (Phase 1 - Quick Filter): {reason}"
                )
                return False

            self.logger().debug(
                f"✅ {coin} passed Phase 1 validation: {validation.status.value} "
                f"({validation.trend_score_pct:+.2f}%, {validation.candle_count} candles)"
            )

            # ============================================================
            # PHASE 2: Detailed checks (existing logic)
            # ============================================================
            trend = self.trend_calculator.get_trend(coin)
            if not trend:
                return False

            # Reject stale trend data (90s = 3x refresh interval = reasonable for real-time trading)
            staleness_threshold = getattr(self.config, "price_update_interval", 30) * 3  # 90s with 30s interval
            if self.market_data_provider.time() - trend.last_updated > staleness_threshold:
                self.logger().info(
                    f"[DECISION] ❌ {coin} BUY REJECTED (Phase 2 - Staleness): "
                    f"data {self.market_data_provider.time() - trend.last_updated:.1f}s old (max {staleness_threshold}s)"  # noqa: E501
                )
                return False

            trend_strength = self._compute_trend_strength(trend)

            # DEBUG: Log trend attributes
            self.logger().debug(
                f"🔍 {coin} trend_strength calculation: "
                f"consensus={getattr(trend, 'consensus_trend_pct', 'N/A')}, "
                f"score={getattr(trend, 'trend_score', 'N/A')}, "
                f"trend_pct={getattr(trend, 'trend_pct', 'N/A')}, "
                f"→ strength={trend_strength:.4f}"
            )

            # Use small epsilon for floating point comparison (avoid 0.10 < 0.10 false rejections)
            epsilon = 0.001  # 0.001 tolerance
            if trend_strength < (self.config.trend_min_entry_strength - epsilon):
                self.logger().info(
                    f"[DECISION] ❌ {coin} BUY REJECTED (Phase 2 - Strength): "
                    f"strength {trend_strength:+.2f} < {self.config.trend_min_entry_strength:+.2f}"
                )
                return False

            # Downtrend gate: block entries during short/mid/long downtrends
            downtrend_gate_enabled = getattr(self.config, "downtrend_gate_enabled", True)
            if downtrend_gate_enabled and hasattr(trend, "trend_60m"):
                downtrend_1h_min = getattr(self.config, "downtrend_gate_1h_min", -1.0)
                downtrend_4h_min = getattr(self.config, "downtrend_gate_4h_min", -0.75)
                downtrend_24h_min = getattr(self.config, "downtrend_gate_24h_min", -0.5)
                if (trend.trend_60m < downtrend_1h_min or
                        trend.trend_240m < downtrend_4h_min or
                        trend.trend_1440m < downtrend_24h_min):
                    self.logger().info(
                        f"[DECISION] ❌ {coin} BUY REJECTED (Downtrend Gate): "
                        f"1h {trend.trend_60m:+.2f}% < {downtrend_1h_min:+.2f}% or "
                        f"4h {trend.trend_240m:+.2f}% < {downtrend_4h_min:+.2f}% or "
                        f"24h {trend.trend_1440m:+.2f}% < {downtrend_24h_min:+.2f}%"
                    )
                    return False

            # Check if multi-timeframe data is available
            # Only allow if in warm-up mode (first 24h) - don't allow if trend_60m ==
            # 0.0 (that means 0% trend, not "no data")
            if not hasattr(trend, 'trend_60m'):
                # Multi-timeframe fields don't exist - fallback to old logic
                self.logger().debug(f"⚠️  Multi-timeframe fields not available for {coin} - allowing (fallback)")
                return True

            # Confirmation count across timeframes
            timeframe_values = [
                trend.trend_60m,
                trend.trend_240m,
                trend.trend_1440m,
            ]
            confirmations = sum(1 for value in timeframe_values if value > 0.0)

            # EXCEPTION: Strong consensus allows entry even with 0 confirming timeframes
            # This catches "buy the dip" opportunities on pullbacks
            strong_consensus_threshold = 0.02  # 2% consensus
            has_strong_consensus = trend_strength >= strong_consensus_threshold

            if confirmations < self.config.trend_confirmation_timeframes:
                if has_strong_consensus:
                    self.logger().info(
                        f"[DECISION] ✅ {coin} BUY APPROVED (Phase 2 - Strong Consensus Override): "
                        f"{confirmations} timeframes but consensus {trend_strength * 100:.2f}% >= {strong_consensus_threshold * 100:.0f}%"  # noqa: E501
                    )
                else:
                    self.logger().info(
                        f"[DECISION] ❌ {coin} BUY REJECTED (Phase 2 - Confirmation): " f"only {confirmations} confirming timeframes (requires {  # noqa: E501
                            self.config.trend_confirmation_timeframes}, or {
                            strong_consensus_threshold * 100:.0f}% consensus)")
                    return False

            # Check if in warm-up mode (first 24h after bot start)
            if hasattr(trend, 'long_trend_warmup') and trend.long_trend_warmup:
                # CRITICAL FIX: During warm-up, be MUCH more conservative
                # The 24h trend fallback (240m * 2) can be misleading if coin is crashing
                # We need STRONG positive trends in ALL timeframes to buy during warm-up

                # Stricter requirements during warm-up:
                # 1. 240m trend must be STRONGLY positive (> warmup_4h_strong_min)
                # 2. 60m trend must be neutral or positive (>= 0.0%)
                # 3. Both must be positive (reject if either is negative)

                # 🔧 FIX: Use same logic as normal MTF checks - warmup_4h_strong_min is the THRESHOLD
                # If warmup_4h_strong_min = -0.5, then -2.08% should be REJECTED (< -0.5)
                # If warmup_4h_strong_min = -2.5, then -2.08% should be ACCEPTED (> -2.5)
                warmup_4h_threshold = getattr(self.config, 'warmup_4h_strong_min', -0.5)
                warmup_1h_threshold = getattr(self.config, 'warmup_1h_min_if_4h_strong', -2.0)

                warmup_240m_ok = trend.trend_240m > warmup_4h_threshold
                warmup_60m_ok = trend.trend_60m >= warmup_1h_threshold  # 🔧 FIX: Use config, not hardcoded 0.0
                both_positive = trend.trend_240m > warmup_4h_threshold and trend.trend_60m > warmup_1h_threshold

                # NEW: Warmup Override - Allow 1H negative if 4H is VERY strong (pullback buying)
                override_active = False
                if self.config.warmup_override_enabled:
                    # Override already works correctly - warmup_240m_ok checks if 4h > threshold
                    if warmup_240m_ok:  # 4H is acceptable
                        if trend.trend_60m >= warmup_1h_threshold:  # 1H is acceptable (uses config threshold now)
                            warmup_60m_ok = True  # Override: accept 1h within configured limit
                            both_positive = True  # Override: ignore strict positive check
                            override_active = True

                if warmup_240m_ok and warmup_60m_ok and both_positive:
                    warmup_max_24h = getattr(self.config, 'warmup_max_trend_24h_pct', 10.0)
                    if trend.trend_1440m > warmup_max_24h:
                        self.logger().warning(
                            f"[DECISION] ❌ {coin} BUY REJECTED (warm-up mode - 24H EXTENDED): "
                            f"24h trend ({trend.trend_1440m:+.2f}%) > warmup_max_trend_24h_pct "
                            f"({warmup_max_24h:.1f}%)"
                        )
                        return False

                    # Check if we're using loaded historical data or calculated warm-up data
                    data_source = "historical data" if len(trend.price_history) > 1000 else "short-term avg"
                    override_msg = " (4H OVERRIDE: pullback buy)" if override_active else ""
                    self.logger().info(
                        f"[DECISION] ✅ {coin} BUY APPROVED (warm-up mode - CONSERVATIVE{override_msg}):\n"
                        f"   [TREND] 24h: {trend.trend_1440m:+.2f}% ({data_source}) | 4h: {trend.trend_240m:+.2f}% | 1h: {trend.trend_60m:+.2f}%\n"  # noqa: E501
                        f"   [SCORE] Composite: {trend.trend_score:+.2f}%\n"
                        f"   [NOTE] Warm-up mode: {'Strong 4H overrides weak 1H (professional pullback buy)' if override_active else 'Stricter criteria applied for safety'}"  # noqa: E501
                    )
                    return True
                else:
                    # Reject with detailed reason
                    reasons = []
                    if not warmup_240m_ok:
                        reasons.append(
                            f"4h trend ({trend.trend_240m:+.2f}%) <= {warmup_4h_threshold:+.2f}% (warm-up requires > {warmup_4h_threshold:+.2f}%)")  # noqa: E501
                    if not warmup_60m_ok:
                        override_status = f" (override needs 4H ≥ {warmup_4h_threshold:+.1f}%, 1H ≥ {warmup_1h_threshold:+.1f}%)" if self.config.warmup_override_enabled else ""  # noqa: E501
                        reasons.append(f"1h trend ({trend.trend_60m:+.2f}%) < {warmup_1h_threshold:+.2f}%{override_status}")
                    if not both_positive:
                        reasons.append(
                            f"One or both trends negative (4h: {trend.trend_240m:+.2f}%, 1h: {trend.trend_60m:+.2f}%)")
                    if not both_positive:
                        reasons.append(
                            f"One or both trends negative (4h: {trend.trend_240m:+.2f}%, 1h: {trend.trend_60m:+.2f}%)")

                    self.logger().warning(
                        f"[DECISION] ❌ {coin} BUY REJECTED (warm-up mode - TOO RISKY):\n"
                        f"   [TREND] 24h: {trend.trend_1440m:+.2f}% (warm-up fallback) | 4h: {trend.trend_240m:+.2f}% | 1h: {trend.trend_60m:+.2f}%\n"  # noqa: E501
                        f"   [REASON] {' | '.join(reasons)}\n"
                        f"   [NOTE] Warm-up mode requires STRONG positive trends to avoid buying crashing coins"
                    )
                    return False

            # Buy conditions (exit thresholds are only used in exit conditions, not here)
            # 🔧 FIX: Use config values instead of hardcoded thresholds!
            # This allows multi-coin trading in choppy/pullback conditions
            trend_1440m_threshold = getattr(self.config, 'mtf_24h_min_pct', -2.5)  # Default: -2.5% (allow pullbacks)
            trend_240m_threshold = getattr(self.config, 'mtf_4h_min_pct', -2.5)    # Default: -2.5% (allow pullbacks)
            trend_60m_threshold = getattr(self.config, 'mtf_1h_min_pct', -3.0)     # Default: -3.0% (allow pullbacks)

            trend_1440m_ok = trend.trend_1440m > trend_1440m_threshold
            trend_240m_ok = trend.trend_240m > trend_240m_threshold
            trend_60m_ok = trend.trend_60m >= trend_60m_threshold

            # CRITICAL: Additional check - reject if both short-term trends are negative
            # This prevents trading during declining trends even if 24h trend is positive
            # 🔧 FIX: Use mtf_declining thresholds from config (less conservative)
            declining_1h_threshold = getattr(self.config, 'mtf_declining_1h_max', -4.0)  # Default: -4%
            declining_4h_threshold = getattr(self.config, 'mtf_declining_4h_max', -2.0)  # Default: -2%

            declining_trend = trend.trend_60m < declining_1h_threshold and trend.trend_240m < declining_4h_threshold

            if declining_trend:
                self.logger().warning(
                    f"[DECISION] ❌ {coin} BUY REJECTED: Severe declining trend detected!\n"
                    f"   [TREND] 24h: {trend.trend_1440m:+.2f}% | 4h: {trend.trend_240m:+.2f}% | 1h: {trend.trend_60m:+.2f}%\n"  # noqa: E501
                    f"   [REASON] 1h trend ({trend.trend_60m:+.2f}%) < {declining_1h_threshold}% AND 4h trend ({trend.trend_240m:+.2f}%) < {declining_4h_threshold}%\n"  # noqa: E501
                    f"   [NOTE] Avoiding trade during severe crashes (uses mtf_declining thresholds)"
                )
                return False

            if not trend_1440m_ok:
                self.logger().info(
                    f"[DECISION] ❌ {coin} BUY REJECTED: 24h trend ({trend.trend_1440m:+.2f}%) <= {trend_1440m_threshold:+.2f}%"
                )
                return False

            if not trend_240m_ok:
                self.logger().info(
                    f"[DECISION] ❌ {coin} BUY REJECTED: 4h trend ({trend.trend_240m:+.2f}%) <= {trend_240m_threshold:+.2f}%"
                )
                return False

            if not trend_60m_ok:
                self.logger().info(
                    f"[DECISION] ❌ {coin} BUY REJECTED: 1h trend ({trend.trend_60m:+.2f}%) < {trend_60m_threshold:+.2f}%"
                )
                return False

            # All conditions met - both Phase 1 and Phase 2 passed!
            self.logger().info(
                f"[DECISION] ✅ {coin} BUY APPROVED (All Phases Passed):\n"
                f"   [PHASE 1] Validation: {validation.status.value} | Score: {validation.trend_score_pct:+.2f}% | Candles: {validation.candle_count}\n"  # noqa: E501
                f"   [PHASE 2] Timeframes - 24h: {trend.trend_1440m:+.2f}% | 4h: {trend.trend_240m:+.2f}% | 1h: {trend.trend_60m:+.2f}%\n"  # noqa: E501
                f"   [SCORE] Composite: {trend.trend_score:+.2f}% | Strength: {trend_strength * 100:+.2f}%"
            )
            return True

        except Exception as e:
            self.logger().error(f"❌ Error checking multi-timeframe buy conditions for {coin}: {e}")
            import traceback
            self.logger().error(traceback.format_exc())
            # Live entry keeps its legacy fail-open behaviour. Shadow evaluation
            # explicitly requests a closed failure path.
            return fail_open_on_error

    def _emergency_reference_price(self, coin: str, trend_price: Decimal) -> Optional[Decimal]:
        """
        Price for emergency/hard-stop checks. Kraken/OKX: the trend ticker price (unchanged).

        Bitget: only provably fresh prices (age <= max_price_age_ms) are used:
        - ticker (trend-calculator cache with fetch timestamp) and/or the executor's fresh executable bid;
        - both fresh -> the lower (conservative executable) price; one fresh -> that one;
        - none fresh -> None: CRITICAL EMERGENCY_PRICE_STALE and no emergency/hard-stop decision on stale data.
          The position stays tracked; the executor's own stop-loss remains and never closes without a fresh price.
        """
        if not str(self.config.connector_name).lower().startswith("bitget"):
            return trend_price
        now = self.market_data_provider.time()
        max_age = float(getattr(self.config, "max_price_age_ms", 35000)) / 1000

        def fresh(price: Any, ts: Any) -> Optional[Decimal]:
            try:
                value, age = Decimal(str(price)), now - float(ts)
            except Exception:
                return None
            if value.is_finite() and value > 0 and math.isfinite(age) and 0 <= age <= max_age:
                return value
            return None

        calculator = getattr(self, "trend_calculator", None)
        cache = getattr(calculator, "_last_price_cache", None) if calculator is not None else None
        cached = cache.get(coin) if isinstance(cache, dict) else None
        ticker = fresh(*cached) if isinstance(cached, tuple) and len(cached) == 2 else None

        executor_info = self._get_executor_info(self.active_executor_id) if self.active_executor_id else None
        custom_info = getattr(executor_info, "custom_info", None) or {}
        bid = fresh(custom_info.get("reliable_bid"), custom_info.get("reliable_bid_ts"))

        prices = [p for p in (ticker, bid) if p is not None]
        if prices:
            return min(prices)
        last_log = getattr(self, "_emergency_price_stale_log_ts", {})
        if now - last_log.get(coin, 0.0) >= 300:
            last_log[coin] = now
            self._emergency_price_stale_log_ts = last_log
            self.logger().critical(
                f"🚨 EMERGENCY_PRICE_STALE: {coin} no ticker or executor bid fresher than {max_age:.0f}s "
                f"(last known {trend_price}) — emergency/hard-stop skipped this cycle, no blind exit; "
                f"position stays tracked and executor stop-loss remains active"
            )
        return None

    def _grid_profit_exit_mode(self) -> str:
        mode = getattr(self.config, "grid_profit_exit_mode", None)
        if mode in ("legacy", "total_net"):
            return mode
        return "total_net" if str(self.config.connector_name).lower().startswith("bitget") else "legacy"

    def _total_net_grid_profit(self, custom_info: Dict) -> Optional[Dict[str, Any]]:
        """
        Grid PnL on deployed BUY capital. realized_pnl_quote (completed levels) and position_pnl_quote
        (open inventory) are already net of the fees paid, so only the estimated exit fee is subtracted.
        """
        def dec(key: str) -> Decimal:
            try:
                value = Decimal(str(custom_info.get(key) or 0))
            except Exception:
                return Decimal("0")
            return value if value.is_finite() else Decimal("0")

        position_size_quote = dec("position_size_quote")
        position_fees_quote = dec("position_fees_quote")
        deployed = dec("realized_buy_size_quote") + position_size_quote + position_fees_quote
        if deployed <= 0:
            return None
        fee_cfg = getattr(self.config, "fee_aware_filter", {}) or {}
        exit_fee_rate = Decimal(str(fee_cfg.get("taker_fee_pct", 0.35))) / Decimal("100")
        price_reliable = custom_info.get("price_reliable", True) is not False
        realized = dec("realized_pnl_quote")
        unrealized = dec("position_pnl_quote") if price_reliable else Decimal("0")
        # size_base × price = position_size_quote + position_pnl_quote + position_fees_quote
        exit_value = position_size_quote + position_fees_quote + unrealized
        exit_fee = max(exit_value, Decimal("0")) * exit_fee_rate
        total = realized + unrealized - exit_fee
        return {
            "deployed": deployed,
            "realized": realized,
            "unrealized": unrealized,
            "exit_fee": exit_fee,
            "remaining_net": unrealized - exit_fee,
            "total": total,
            "total_pct": float(total / deployed * 100),
            "realized_pct": float(realized / deployed * 100),
            "price_reliable": price_reliable,
            "has_position": position_size_quote > 0,
        }

    def _total_net_grid_profit_decision(
        self, coin: str, custom_info: Dict, min_grid_profit_pct: float, in_hard_grace_period: bool
    ) -> Optional[str]:
        """Returns "exit", "block" (protect grid profit from trend exits) or None."""
        block_pct = 0.3
        pnl = self._total_net_grid_profit(custom_info or {})
        if pnl is None:
            return None
        summary = (
            f"deployed={pnl['deployed']:.4f} realized_net={pnl['realized']:.4f} "
            f"unrealized_net={pnl['unrealized']:.4f} est_exit_fee={pnl['exit_fee']:.4f} "
            f"total_net={pnl['total']:.4f} ({pnl['total_pct']:.2f}%) remaining_net={pnl['remaining_net']:.4f}"
        )
        if not pnl["price_reliable"] and pnl["has_position"]:
            self.logger().warning(
                f"⏸️ {coin} GRID PROFIT EXIT SKIPPED: executor price unreliable (stale book, no fresh quote); "
                f"{summary}"
            )
            return "block" if pnl["realized_pct"] > block_pct else None
        if pnl["total_pct"] < min_grid_profit_pct:
            return "block" if pnl["total_pct"] > block_pct else None
        if in_hard_grace_period:
            self.logger().info(f"⏸️ {coin} GRID PROFIT EXIT HELD: hard grace period active; {summary}")
            return "block"
        if custom_info.get("trailing_active"):
            self.logger().info(
                f"⏸️ {coin} GRID PROFIT EXIT DEFERRED to trailing "
                f"(trigger={custom_info.get('trailing_stop_trigger_pct')}, "
                f"peak={custom_info.get('trailing_peak_pnl_pct')}); {summary}"
            )
            return "block"
        if (getattr(self.config, "grid_profit_exit_require_remaining_profitable", False)
                and pnl["has_position"] and pnl["remaining_net"] < 0):
            self.logger().info(f"⏸️ {coin} GRID PROFIT EXIT HELD: remaining inventory below break-even; {summary}")
            return "block"
        self.logger().info(
            f"[EXIT] 💰 {coin} GRID PROFIT EXIT TRIGGERED (total_net): {pnl['total_pct']:.2f}% "
            f"≥ {min_grid_profit_pct}%; {summary}"
        )
        return "exit"

    # PRO EXIT SYSTEM - 5-Layer Stack
    def should_exit_position(self, coin: str) -> Optional[str]:
        """
        PRO EXIT SYSTEM: Check if position should be exited using 5-layer stack.

        Layer 1: Minimum Hold Time (Anti-Whipsaw)
        Layer 2: Trend Exit (Macro Confirmation)
        Layer 3: Price-Based Exit (Emergency Protection) - PRIORITY #1
        Layer 4: Trailing Trend Exit (Not implemented yet)
        Layer 5: Grid Profit Exit (Guaranteed Profit)

        Args:
            coin: Coin symbol to check

        Returns:
            Exit reason string if exit should occur, None otherwise.
            Possible values:
            - "emergency_exit" (Layer 3)
            - "hard_stop_exit" (Layer 3)
            - "trend_exit" (Layer 2)
            - "grid_profit_exit" (Layer 5)
            - None (no exit)
        """
        try:
            # Get entry price
            entry_price = self.entry_prices.get(coin)
            if not entry_price:
                # No entry price tracked - can't check price-based exits
                return None

            # Get current price and trends
            trend = self.trend_calculator.get_trend(coin)
            if not trend:
                return None

            current_price = Decimal(str(trend.current_price))
            time_since_switch = self.market_data_provider.time() - self.last_switch_time
            self._compute_trend_strength(trend)

            # Calculate price change for logging
            price_change_pct = float((current_price - entry_price) / entry_price * 100)

            # ---------------------------------------
            # LAYER 1: HOLD TIME FILTER
            # ---------------------------------------
            min_hold_time = float(self.risk_manager.min_hold_seconds)
            max_hold_time = float(getattr(self.risk_manager, 'max_hold_seconds', 0))

            # CRITICAL FIX: Hard minimum hold time for trend exits (defaults to half the min hold, minimum 10 minutes)
            # Only emergency exits can bypass this
            hard_min_hold_time = float(max(600.0, min_hold_time))
            in_hard_grace_period = time_since_switch < hard_min_hold_time

            # NEW: Check max hold time (force rotation to better opportunities)
            if max_hold_time > 0 and time_since_switch >= max_hold_time:
                self.logger().warning(
                    f"[EXIT] ⏰ {coin} MAX HOLD TIME EXCEEDED:\n"
                    f"   Hold Time: {time_since_switch / 3600:.1f} hours (max: {max_hold_time / 3600:.1f}h)\n"
                    f"   Price Change: {price_change_pct:+.2f}%\n"
                    f"   [REASON] Position held too long - forcing rotation to find better opportunities\n"
                    f"   (Prevents 21h+ stuck positions like VSN-EUR case)"
                )
                executor_info = self._get_executor_info(self.active_executor_id) if self.active_executor_id else None
                if not self._fee_aware_non_emergency_exit_allowed(
                    coin,
                    executor_info,
                    current_price,
                    "max_hold_time_exit",
                ):
                    return None
                return "max_hold_time_exit"

            if in_hard_grace_period:
                # Still in hard grace period - only allow emergency exits
                remaining = hard_min_hold_time - time_since_switch
                self.logger().info(
                    f"⏰ {coin} exit check: still in HARD grace period ({remaining / 60:.1f} min remaining) - "
                    f"only emergency exits allowed (prevents premature exits)"
                )
                # Allow emergency exits even in grace period
                # Will be checked below

            if time_since_switch < min_hold_time:
                # Still in grace period - don't exit even if conditions are met (except emergency)
                remaining = min_hold_time - time_since_switch
                self.logger().debug(
                    f"⏰ {coin} exit check: still in grace period - "
                    f"wait {remaining / 60:.1f} more minutes (hold time protection)"
                )
                # Don't return None yet - check emergency exits first

            # Calculate price change percentage
            price_change_pct = float((current_price - entry_price) / entry_price * 100)

            # Account for round-trip fees (maker + taker ≈ 0.31%)
            estimated_fees_pct = 0.31
            net_price_change_pct = price_change_pct - estimated_fees_pct

            # Emergency/hard stop use the most conservative fresh price (frozen ticker must not hide a crash)
            emergency_price = self._emergency_reference_price(coin, current_price)
            emergency_change_pct = (
                float((emergency_price - entry_price) / entry_price * 100) if emergency_price is not None else None
            )

            # ---------------------------------------
            # LAYER 3: EMERGENCY EXIT (PRIORITY #1)
            # ---------------------------------------
            emergency_exit_pct = getattr(self.config, 'emergency_exit_pct', -12.0)  # Default: -12% (only flash crash)
            if emergency_change_pct is not None and emergency_change_pct <= emergency_exit_pct:
                current_price, price_change_pct = emergency_price, emergency_change_pct
                self.logger().critical(
                    f"[EXIT] 🚨 {coin} EMERGENCY EXIT TRIGGERED:\n" f"   Entry Price: €{
                        entry_price:.4f}\n" f"   Current Price: €{
                        current_price:.4f}\n" f"   Price Change: {
                        price_change_pct:.2f}% (threshold: {
                        emergency_exit_pct
                        * 100:.2f}%)\n" f"   [REASON] Price dropped {
                        abs(price_change_pct):.2f}% below entry - emergency exit to prevent further losses")
                return "emergency_exit"

            # ---------------------------------------
            # LAYER 3: HARD STOP (Fail-safe)
            # ---------------------------------------
            hard_stop_pct = getattr(self.config, 'hard_stop_pct', -15.0)  # Default: -15% (ultimate fail-safe)
            if emergency_change_pct is not None and emergency_change_pct <= hard_stop_pct:
                current_price, price_change_pct = emergency_price, emergency_change_pct
                self.logger().critical(
                    f"[EXIT] 🛑 {coin} HARD STOP TRIGGERED:\n" f"   Entry Price: €{
                        entry_price:.4f}\n" f"   Current Price: €{
                        current_price:.4f}\n" f"   Price Change: {
                        price_change_pct:.2f}% (threshold: {
                        hard_stop_pct
                        * 100:.2f}%)\n" f"   [REASON] Price dropped {
                        abs(price_change_pct):.2f}% below entry - hard stop fail-safe activated")
                return "hard_stop_exit"

            # ---------------------------------------
            # LAYER 5: GRID PROFIT EXIT (Check FIRST - Priority)
            # ---------------------------------------
            # Get executor info to check realized profit
            grid_profit_blocking_exit = False
            if self.active_executor_id:
                executor_info = next(
                    (e for e in self.executors_info if e.id == self.active_executor_id),
                    None
                )
                if executor_info:
                    custom_info = executor_info.custom_info
                    min_grid_profit_pct = getattr(self.config, 'min_grid_profit_pct', 0.6)  # Default: 0.6%
                    if self._grid_profit_exit_mode() == "total_net":
                        decision = self._total_net_grid_profit_decision(
                            coin, custom_info, min_grid_profit_pct, in_hard_grace_period
                        )
                        if decision == "exit":
                            return "grid_profit_exit"
                        grid_profit_blocking_exit = decision == "block"
                if executor_info and self._grid_profit_exit_mode() == "legacy":
                    # Check realized PnL from custom_info (more accurate for grid executor)
                    custom_info = executor_info.custom_info
                    realized_pnl_quote = custom_info.get("realized_pnl_quote", Decimal("0"))
                    if isinstance(realized_pnl_quote, (int, float)):
                        realized_pnl_quote = Decimal(str(realized_pnl_quote))

                    # Calculate realized PnL percentage
                    position_size_quote = custom_info.get("position_size_quote", Decimal("0"))
                    if isinstance(position_size_quote, (int, float)):
                        position_size_quote = Decimal(str(position_size_quote))

                    if position_size_quote > 0:
                        realized_pnl_pct = float((realized_pnl_quote / position_size_quote) * 100)
                    else:
                        # Fallback to net_pnl_pct if position_size not available
                        realized_pnl_pct = float(executor_info.net_pnl_pct) * 100

                    min_grid_profit_pct = getattr(self.config, 'min_grid_profit_pct', 0.6)  # Default: 0.6%

                    net_realized_pnl_pct = realized_pnl_pct - estimated_fees_pct
                    min_grid_profit_block_pct = 0.3  # Block exit if grid profit > 0.3%

                    if net_realized_pnl_pct >= min_grid_profit_pct:
                        self.logger().info(
                            f"[EXIT] 💰 {coin} GRID PROFIT EXIT TRIGGERED:\n"
                            f"   Grid Realized Profit (gross): {realized_pnl_pct:.2f}%\n"
                            f"   Grid Realized Profit (net): {net_realized_pnl_pct:.2f}% (threshold: {min_grid_profit_pct}%)\n"  # noqa: E501
                            f"   [REASON] Grid has achieved target profit - exiting to lock in gains"
                        )
                        return "grid_profit_exit"
                    elif net_realized_pnl_pct > min_grid_profit_block_pct:
                        # Grid has positive profit but below exit threshold - BLOCK other exits
                        grid_profit_blocking_exit = True
                        self.logger().info(
                            f"⏸️  {coin} EXIT BLOCKED: Grid has positive profit (net: {net_realized_pnl_pct:.2f}%) > {min_grid_profit_block_pct}%\n"  # noqa: E501
                            f"   Waiting for grid profit to reach {min_grid_profit_pct}% before allowing exit"
                        )

            # ---------------------------------------
            # LAYER 2: TREND EXIT (Macro Confirmation)
            # ---------------------------------------
            # CRITICAL FIX: Block trend exit if grid has positive profit
            if grid_profit_blocking_exit:
                self.logger().info(
                    f"⏸️  {coin} TREND EXIT BLOCKED: Grid profit protection active"
                )
                return None
            # Check if multi-timeframe data is available
            if hasattr(trend, 'trend_60m') and trend.trend_60m != 0.0:
                exit_short_threshold = getattr(self.config, 'exit_short_threshold', -4.0)  # Default: -4% (less sensitive)
                exit_mid_threshold = getattr(self.config, 'exit_mid_threshold', -3.0)  # Default: -3% (less sensitive)

                severe_short_trend = trend.trend_60m < exit_short_threshold
                mid_term_break_with_price = trend.trend_240m < exit_mid_threshold and price_change_pct < -1.0

                # NO-LOSS EXIT: Exit on trend weakness once net P&L covers fees
                no_loss_exit_enabled = getattr(self.config, "no_loss_exit_enabled", True)
                no_loss_exit_min_net_pct = getattr(self.config, "no_loss_exit_min_net_pct", 0.0)
                if no_loss_exit_enabled and net_price_change_pct >= no_loss_exit_min_net_pct:
                    if severe_short_trend or trend.trend_240m < exit_mid_threshold:
                        if in_hard_grace_period:
                            self.logger().info(
                                f"⏸️  {coin} NO-LOSS EXIT BLOCKED: Hard minimum hold time not met "
                                f"({time_since_switch / 60:.1f} min < {hard_min_hold_time / 60:.1f} min)"
                            )
                            return None
                        self.logger().info(
                            f"[EXIT] 🟢 {coin} NO-LOSS EXIT TRIGGERED:\n"
                            f"   Net Price Change: {net_price_change_pct:+.2f}% (fees est: {estimated_fees_pct:.2f}%)\n"
                            f"   [TREND] 1h: {trend.trend_60m:+.2f}% | 4h: {trend.trend_240m:+.2f}%\n"
                            f"   [REASON] Trend weakening while breakeven+fees achieved"
                        )
                        executor_info = self._get_executor_info(self.active_executor_id) if self.active_executor_id else None
                        if not self._fee_aware_non_emergency_exit_allowed(
                            coin,
                            executor_info,
                            current_price,
                            "no_loss_exit",
                        ):
                            return None
                        return "no_loss_exit"

                if severe_short_trend or mid_term_break_with_price:
                    if in_hard_grace_period:
                        self.logger().info(
                            f"⏸️  {coin} TREND EXIT BLOCKED: Hard minimum hold time not met "
                            f"({time_since_switch / 60:.1f} min < {hard_min_hold_time / 60:.1f} min)"
                        )
                        return None

                    reason_text = (
                        f"1h trend ({trend.trend_60m:+.2f}%) < {exit_short_threshold}%"
                        if severe_short_trend else
                        f"4h trend ({trend.trend_240m:+.2f}%) < {exit_mid_threshold}% and price down {price_change_pct:.2f}% (< -1.0%)"  # noqa: E501
                    )

                    self.logger().critical(
                        f"[EXIT] 🚨 {coin} TREND EXIT TRIGGERED (after {time_since_switch / 60:.1f} min hold time):\n"
                        f"   [TREND] 24h: {trend.trend_1440m:+.2f}% | 4h: {trend.trend_240m:+.2f}% | 1h: {trend.trend_60m:+.2f}%\n"  # noqa: E501
                        f"   [REASON] {reason_text}\n"
                        f"   [PRICE] Entry: €{entry_price:.4f} | Current: €{current_price:.4f} | Change: {price_change_pct:+.2f}%"  # noqa: E501
                    )
                    executor_info = self._get_executor_info(self.active_executor_id) if self.active_executor_id else None
                    if not self._fee_aware_non_emergency_exit_allowed(
                        coin,
                        executor_info,
                        current_price,
                        "trend_exit",
                    ):
                        return None
                    return "trend_exit"

            # ---------------------------------------
            # NO EXIT
            # ---------------------------------------
            return None

        except Exception as e:
            self.logger().error(f"❌ Error checking exit conditions for {coin}: {e}")
            import traceback
            self.logger().error(traceback.format_exc())
            # On error, don't exit (fail closed)
            return None

    async def _detect_current_regime(self):
        """
        Detect current market regime using multi-timeframe analysis.

        Returns:
            RegimeState or None if detection failed
        """
        if not self.regime_detector:
            return None

        try:
            trend_map = getattr(self.trend_calculator, "trends", {}) if self.trend_calculator else {}
            quote = self.config.quote_asset
            sample_pair = None
            sample_source = None
            sample_trend_obj = None

            # Prefer macro inputs directly from trend data. Do not add BTC/SOL to
            # monitored_coins; this is only a read-only regime sample selection.
            for coin, direct_source, cached_source in (
                ("BTC", "btc_direct", "btc_cached"),
                ("SOL", "sol_direct", "sol_cached"),
            ):
                test_pair = f"{coin}-{quote}"
                if test_pair in trend_map:
                    sample_pair = test_pair
                    sample_source = direct_source
                    sample_trend_obj = trend_map[test_pair]
                    break

                cached_trend = getattr(self, "_regime_macro_trends", {}).get(test_pair)
                if cached_trend is not None:
                    sample_pair = test_pair
                    sample_source = cached_source
                    sample_trend_obj = cached_trend
                    break

            if not sample_pair:
                sample_pairs = self.monitored_coins[:5] if self.monitored_coins else []
                if not sample_pairs:
                    return None

                # Fallback: use first monitored coin with trend data, preserving
                # the existing altcoin-based behavior when macro inputs are absent.
                for pair in sample_pairs:
                    if pair in trend_map:
                        sample_pair = pair
                        sample_source = "monitored_fallback"
                        sample_trend_obj = trend_map[pair]
                        break

            if not sample_pair or sample_trend_obj is None:
                return None

            self._last_regime_input_pair = sample_pair
            self._last_regime_input_source = sample_source
            self.logger().info(
                f"🌡️ REGIME input selected: source={sample_source} pair={sample_pair}"
            )

            trend_obj = sample_trend_obj

            # Map CoinTrend attributes to dict expected by RegimeDetector
            trend_data = {
                'trend_1h': trend_obj.trend_60m,      # 1h = 60min
                'trend_4h': trend_obj.trend_240m,     # 4h = 240min
                'trend_24h': trend_obj.trend_1440m,   # 24h = 1440min
                'consensus': trend_obj.consensus_trend_pct
            }

            # Get candle data if available
            candles_1h = []
            candles_4h = []
            if hasattr(trend_obj, 'candles') and len(trend_obj.candles) > 0:
                # Convert CandleData to dict format for RegimeDetector
                candles_1h = [
                    {
                        'timestamp': c.timestamp,
                        'open': float(c.open),
                        'high': float(c.high),
                        'low': float(c.low),
                        'close': float(c.close),
                        'volume': float(c.volume)
                    }
                    for c in trend_obj.candles
                ]
                # For 4h, use the same candles (RegimeDetector will aggregate as needed)
                candles_4h = candles_1h

            # Calculate metrics
            metrics = self.regime_detector.calculate_metrics(
                trend_data=trend_data,
                candles_1h=candles_1h,
                candles_4h=candles_4h
            )

            # Detect regime
            regime_state = self.regime_detector.detect_regime(metrics)

            return regime_state

        except Exception as e:
            self.logger().error(f"❌ Regime detection failed: {e}")
            import traceback
            self.logger().error(traceback.format_exc())
            return None

    def _apply_adaptive_filters(self, filters: Dict[str, any]) -> None:
        """
        Apply resolved adaptive filters to SmartEntry filter.

        Args:
            filters: Dict with resolved filter parameters from AdaptiveFilterResolver
                     Keys: rsi_buy_min, rsi_buy_max, vwap_max_deviation_pct, etc.
        """
        try:
            if not self.smart_entry_v2:
                self.logger().warning("⚠️  SmartEntry v2 not initialized - cannot apply adaptive filters")
                return

            # DEBUG: Log incoming filter keys
            self.logger().debug(f"🔍 Adaptive filters to apply: {list(filters.keys())}")

            # Map resolved filters to SmartEntry config format
            # AdaptiveFilterResolver returns: rsi_buy_min, rsi_buy_max, vwap_max_deviation_pct, etc.
            # SmartEntryBaseConfig expects: rsi_buy_max, rsi_extreme_low, vwap_max_deviation_pct, etc.
            filter_mapping = {
                # RSI filters
                'rsi_buy_max': 'rsi_buy_max',           # Direct match ✅
                'rsi_buy_min': 'rsi_extreme_low',       # Resolver:rsi_buy_min → Config:rsi_extreme_low
                'rsi_extreme_min': 'rsi_extreme_low',   # Fallback if config uses old key

                # VWAP and volatility
                'vwap_max_deviation_pct': 'vwap_max_deviation_pct',  # Direct match ✅

                # Acceleration filters
                'max_up_accel_pct': 'max_up_accel_pct',    # Direct match ✅
                'max_down_accel_pct': 'max_down_accel_pct',  # Direct match ✅

                # Trend filters — regime-aware: BULL loosens, BEAR tightens
                'max_trend_24h_pct': 'max_trend_24h_pct',  # Direct match ✅
                'max_trend_4h_pct': 'max_trend_4h_pct',    # Direct match ✅

                # ATR filters
                'atr_min_pct': 'min_atr_pct_for_grid',     # Resolver:atr_min_pct → Config:min_atr_pct_for_grid
                'atr_max_pct': 'max_atr_pct_for_grid',     # Resolver:atr_max_pct → Config:max_atr_pct_for_grid

                # Spike and structure filters
                'spike_5m_max_pct': 'max_5m_spike_pct',    # Direct match ✅
                'wick_ratio_min': 'min_wick_ratio',        # Direct match ✅

                # Note: grid_spacing_mult and max_active_grids are NOT SmartEntry params
                # They belong to DynamicGridSizer - don't map them here
            }

            # Update base config with resolved filters
            # RE-01: Clamp adaptive values so they never loosen YAML limits
            # For "max" thresholds: adaptive can tighten (lower) but not loosen (raise)
            # For "min" thresholds: adaptive can tighten (raise) but not loosen (lower)
            yaml_limits = getattr(self, '_yaml_smart_entry_limits', {})
            max_fields = {  # These are ceilings—adaptive can go LOWER but not HIGHER
                # NOTE: rsi_buy_max intentionally excluded — BULL regime must raise it above
                # the YAML baseline (e.g. baseline=72, BULL=76), so we allow free movement.
                # The per-regime YAML values already express the operator's intent.
                'vwap_max_deviation_pct', 'max_atr_pct_for_grid',
                'max_5m_spike_pct', 'max_up_accel_pct', 'max_trend_24h_pct',
                'max_trend_4h_pct',
            }
            min_fields = {  # These are floors—adaptive can go HIGHER but not LOWER
                # NOTE: min_atr_pct_for_grid is intentionally excluded here so that
                # the regime (BULL/CHOP/BEAR) can freely lower it below the YAML base.
                # BULL=0.05, CHOP=0.06, BEAR=0.08 are all valid regime overrides.
                'rsi_extreme_low', 'min_wick_ratio',
            }
            # max_down_accel_pct is a negative ceiling (e.g. -6.0): adaptive can go more
            # negative (stricter) but not less negative (looser)
            neg_ceiling_fields = {'max_down_accel_pct'}

            updated_fields = []
            skipped_fields = []

            for filter_key, config_key in filter_mapping.items():
                if filter_key in filters:
                    value = filters[filter_key]
                    if hasattr(self.smart_entry_v2.base_cfg, config_key):
                        old_value = getattr(self.smart_entry_v2.base_cfg, config_key)
                        # Clamp against YAML limits
                        if config_key in yaml_limits:
                            yaml_val = yaml_limits[config_key]
                            if config_key in max_fields:
                                value = min(value, yaml_val)
                            elif config_key in min_fields:
                                value = max(value, yaml_val)
                            elif config_key in neg_ceiling_fields:
                                value = min(value, yaml_val)  # more negative = stricter
                        setattr(self.smart_entry_v2.base_cfg, config_key, value)
                        updated_fields.append(f"{config_key}: {old_value:.1f}→{value:.1f}" if isinstance(value, (int, float)) else f"{config_key}={value}")
                    else:
                        skipped_fields.append(f"{config_key} (attr not found)")

            # Log unmapped filters (might be for DynamicGridSizer)
            controller_level_keys = {'grid_spacing_mult', 'max_active_grids', 'entry_confidence_min'}
            unmapped = [k for k in filters.keys() if k not in filter_mapping and k not in controller_level_keys]
            if unmapped:
                self.logger().debug(f"🔸 Unmapped filters (ignored): {unmapped}")

            # Apply non-SmartEntry filters to controller-level attributes
            if 'max_active_grids' in filters:
                self._regime_max_active_grids = filters['max_active_grids']
            if 'grid_spacing_mult' in filters:
                self._regime_grid_spacing_mult = filters['grid_spacing_mult']
            if 'entry_confidence_min' in filters:
                self._regime_entry_confidence_min = filters['entry_confidence_min']

            if updated_fields:
                self.logger().info("✅ Adaptive filters applied to SmartEntry:")
                for field in updated_fields:
                    self.logger().info(f"   {field}")
            else:
                self.logger().warning(f"⚠️  No SmartEntry fields updated! Available filters: {list(filters.keys())}")

            if skipped_fields:
                self.logger().warning(f"⚠️  Skipped (attr not found): {skipped_fields}")

        except Exception as e:
            self.logger().error(f"❌ Failed to apply adaptive filters: {e}")
            import traceback
            self.logger().error(traceback.format_exc())

    # Phase 2.5: Multi-Timeframe Exit Conditions (DEPRECATED - use should_exit_position instead)
    def _check_multi_timeframe_exit_conditions(self, coin: str) -> bool:
        """
        DEPRECATED: Use should_exit_position() instead.

        This method is kept for backward compatibility but now calls should_exit_position().
        """
        exit_reason = self.should_exit_position(coin)
        return exit_reason is not None
    # ===== PHASE 4 (US-E3): ON-DEMAND REPORTING METHODS =====

    def report_why_no_trade(self, hours: int = 1):
        """
        Generate on-demand "Why No Trade?" report.

        US-E3: Shows rejection reasons breakdown for last N hours.

        Args:
            hours: Number of hours to analyze (default: 1)
        """
        if not self._console_reporter:
            self.logger().warning("⚠️  ConsoleReporter not initialized. Enable observability.structured_events_enabled in config.")
            return

        try:
            self.logger().info("\n" + "=" * 80)
            self.logger().info(f"📊 WHY NO TRADE REPORT (Last {hours}h)")
            self.logger().info("=" * 80)
            self._console_reporter.report_summary(hours=hours, breaker_status=self._breaker_status())
        except Exception as e:
            self.logger().error(f"❌ Failed to generate report: {e}")

    def report_by_stage(self, hours: int = 6):
        """
        Generate rejection breakdown by pipeline stage.

        US-E3: Shows which stage (SMART_ENTRY, MTF, RISK, EXECUTION) blocks most.

        Args:
            hours: Number of hours to analyze (default: 6)
        """
        if not self._console_reporter:
            self.logger().warning("⚠️  ConsoleReporter not initialized. Enable observability in config.")
            return

        try:
            self._console_reporter.report_by_stage(hours=hours)
        except Exception as e:
            self.logger().error(f"❌ Failed to generate stage report: {e}")

    def report_by_symbol(self, hours: int = 6, top_n: int = 10):
        """
        Generate top rejected symbols report.

        US-E3: Shows which coins get rejected most often.

        Args:
            hours: Number of hours to analyze (default: 6)
            top_n: Number of top symbols to show (default: 10)
        """
        if not self._console_reporter:
            self.logger().warning("⚠️  ConsoleReporter not initialized. Enable observability in config.")
            return

        try:
            self._console_reporter.report_by_symbol(hours=hours, top_n=top_n)
        except Exception as e:
            self.logger().error(f"❌ Failed to generate symbol report: {e}")

    def report_full_dashboard(self, hours: int = 24):
        """
        Generate comprehensive observability dashboard.

        US-E3: Shows all reports (summary, by_stage, by_symbol).

        Args:
            hours: Number of hours to analyze (default: 24)
        """
        if not self._console_reporter:
            self.logger().warning("⚠️  ConsoleReporter not initialized. Enable observability in config.")
            return

        try:
            self._console_reporter.report_full_dashboard(hours=hours)
        except Exception as e:
            self.logger().error(f"❌ Failed to generate dashboard: {e}")
