"""
Multi-Coin Grid Trading Strategy V2

Entry point script for running the multi-coin grid trading strategy using
Hummingbot's Strategy V2 architecture.
"""

import os
from pathlib import Path
from typing import Dict, List, Set

from hummingbot.connector.connector_base import ConnectorBase
from hummingbot.data_feed.candles_feed.data_types import CandlesConfig

# Import from symlinked modules in hummingbot package
from hummingbot.multi_coin_grid_controllers.multi_coin_grid_config import MultiCoinGridConfig
from hummingbot.multi_coin_grid_controllers.multi_coin_grid_controller import MultiCoinGridController
from hummingbot.strategy.strategy_v2_base import StrategyV2Base, StrategyV2ConfigBase
from multi_coin_grid_pro.utils.log_archiver import archive_bot_logs


class MultiCoinGridStrategyConfig(StrategyV2ConfigBase):
    """
    Strategy V2 configuration for Multi-Coin Grid Bot
    """
    script_file_name: str = os.path.basename(__file__)
    candles_config: List[CandlesConfig] = []
    markets: Dict[str, Set[str]] = {}


class MultiCoinGridStrategyV2(StrategyV2Base):
    """
    Multi-Coin Grid Trading Strategy V2

    This strategy automatically:
    1. Discovers tradeable coins on the exchange
    2. Monitors their price trends
    3. Creates grid trading setups on the best trending coin
    4. Switches to different coins as trends change

    Built on Hummingbot's Strategy V2 architecture with:
    - GridExecutor for order management
    - Stop-loss protection
    - Event-driven async architecture
    - Automatic risk management
    """

    # ST-06b: Write executors to DB immediately on close (crash-safe).
    # Buffer=0 means every closed executor is persisted within one tick.
    # Framework default=100; set to 0 so crash never loses executor records.
    closed_executors_buffer: int = 0

    # Strategy configuration - markets will be set dynamically by controllers
    CONFIG_NAME: str = "spot_grid_kraken_eur"  # Kraken EUR spot grid config
    CONFIG_MANAGER_CLASS = None
    CONTROLLER_CLASS = MultiCoinGridController
    CONTROLLER_CONFIG_CLASS = MultiCoinGridConfig
    CONFIG_FALLBACK_DIR = Path(__file__).parent.parent / "config"
    CONFIG_FALLBACK_EXT = ".yml"
    markets: Dict[str, Set[str]] = {}

    @classmethod
    def _get_config_manager_instance(cls):
        manager_cls = getattr(cls, "CONFIG_MANAGER_CLASS", None)
        if manager_cls is not None:
            return manager_cls()
        from multi_coin_grid_pro.config.config_manager import ConfigManager
        return ConfigManager()

    @classmethod
    def _config_file_path(cls) -> Path:
        return cls.CONFIG_FALLBACK_DIR / f"{cls.CONFIG_NAME}{cls.CONFIG_FALLBACK_EXT}"

    @classmethod
    def _load_config_from_file(cls):
        import yaml

        config_path = cls._config_file_path()
        with open(config_path) as f:
            config_data = yaml.safe_load(f)
        return config_data, config_path

    def __init__(self, connectors: Dict[str, ConnectorBase], config: MultiCoinGridStrategyConfig = None):
        """
        Initialize the strategy

        Args:
            connectors: Dictionary of exchange connectors
            config: Strategy configuration (optional, will create default if None)
        """
        if config is None:
            config = MultiCoinGridStrategyConfig()
        super().__init__(connectors, config)
        self.config = config

        self._archive_owned_logs_if_live()

        # Configure logging levels
        import logging

        # Reduce SQLAlchemy logging verbosity
        sqlalchemy_logger = logging.getLogger('sqlalchemy')
        sqlalchemy_logger.setLevel(logging.WARNING)
        sqlalchemy_engine_logger = logging.getLogger('sqlalchemy.engine')
        sqlalchemy_engine_logger.setLevel(logging.WARNING)

        # Configure strategy-specific loggers
        # Options: DEBUG, INFO, WARNING, ERROR, CRITICAL
        # Set to DEBUG for detailed debugging, INFO for normal operation
        # Priority: 1) Environment variable, 2) YAML config, 3) Default INFO
        strategy_log_level = os.getenv('MULTI_COIN_GRID_LOG_LEVEL', None)

        # Load YAML config to check for log_level setting
        try:
            config_manager = self._get_config_manager_instance()
            yaml_config = config_manager.load_config(self.CONFIG_NAME)
            if strategy_log_level is None and 'log_level' in yaml_config:
                strategy_log_level = str(yaml_config['log_level']).upper()
        except Exception:
            try:
                yaml_config, _ = self._load_config_from_file()
                if strategy_log_level is None and 'log_level' in yaml_config:
                    strategy_log_level = str(yaml_config['log_level']).upper()
            except Exception:
                pass  # Use default if YAML read fails

        if strategy_log_level is None:
            strategy_log_level = 'INFO'
        else:
            strategy_log_level = strategy_log_level.upper()

        # Set root logger level (affects all loggers)
        root_logger = logging.getLogger()
        if strategy_log_level == 'DEBUG':
            root_logger.setLevel(logging.DEBUG)
        elif strategy_log_level == 'INFO':
            root_logger.setLevel(logging.INFO)
        elif strategy_log_level == 'WARNING':
            root_logger.setLevel(logging.WARNING)
        else:
            root_logger.setLevel(logging.INFO)

        # Set specific loggers for multi-coin grid components
        multi_coin_logger = logging.getLogger('hummingbot.multi_coin_grid_controllers')
        multi_coin_logger.setLevel(getattr(logging, strategy_log_level, logging.INFO))

        multi_coin_utils_logger = logging.getLogger('hummingbot.multi_coin_grid_utils')
        multi_coin_utils_logger.setLevel(getattr(logging, strategy_log_level, logging.INFO))

        self.logger().info(f"✅ Logging configured - Level: {strategy_log_level}")
        self.logger().info("✅ SQLAlchemy logging set to WARNING level")

        # Load controller config using ConfigManager
        try:
            config_manager = self._get_config_manager_instance()
            config_data = config_manager.load_config(self.CONFIG_NAME)
            config_path = config_manager.get_config_path(self.CONFIG_NAME)
            self.logger().info(f"✅ Loaded config from {config_path}")
        except Exception as e:
            self.logger().warning(f"⚠️  ConfigManager failed, using fallback: {e}")
            config_data, config_path = self._load_config_from_file()
            self.logger().info(f"✅ Loaded config from {config_path} (fallback)")

        self.logger().info("=" * 70)
        self.logger().info("  MULTI-COIN GRID STRATEGY V2.0 INITIALIZED")
        self.logger().info("=" * 70)

    def _archive_owned_logs_if_live(self) -> None:
        """Archive only this base strategy's live logs, never a derived bot's."""
        if self.CONFIG_NAME != MultiCoinGridStrategyV2.CONFIG_NAME:
            return
        try:
            config_manager = self._get_config_manager_instance()
            config_data = config_manager.load_config(self.CONFIG_NAME)
            if not config_data.get("paper_trading", False):
                archive_bot_logs("kraken_eur")
        except Exception:
            pass  # Missing/invalid config must not trigger log mutation.

    def initialize_controllers(self):
        """
        Initialize controllers - called by StrategyV2Base
        """
        # Load controller config using ConfigManager
        try:
            config_manager = self._get_config_manager_instance()
            config_data = config_manager.load_config(self.CONFIG_NAME)
            config_path = config_manager.get_config_path(self.CONFIG_NAME)
            self.logger().info(f"✅ Loaded controller config from {config_path}")
        except Exception as e:
            self.logger().warning(f"⚠️  ConfigManager failed, using fallback: {e}")
            config_data, config_path = self._load_config_from_file()
            self.logger().info(f"✅ Loaded controller config from {config_path} (fallback)")

        # Check if paper trading is enabled
        paper_trading = config_data.get('paper_trading', False)
        connector_name = config_data.get('connector_name', 'kraken')
        original_connector_name = connector_name

        # Adjust connector name for paper trading
        if paper_trading:
            if not connector_name.endswith('_paper_trade'):
                connector_name = f"{connector_name}_paper_trade"
                self.logger().info("=" * 80)
                self.logger().info("📝 PAPER TRADING MODE ENABLED - No real money will be used!")
                self.logger().info(f"   Connector adjusted: {original_connector_name} → {connector_name}")
                self.logger().info("=" * 80)
            else:
                self.logger().info("=" * 80)
                self.logger().info("📝 PAPER TRADING MODE ENABLED - No real money will be used!")
                self.logger().info(f"   Connector: {connector_name}")
                self.logger().info("=" * 80)
        else:
            self.logger().info("=" * 80)
            self.logger().info("💰 LIVE TRADING MODE - Real money will be used!")
            self.logger().info(f"   Connector: {connector_name}")
            self.logger().info("=" * 80)

        # Update config_data with adjusted connector name
        config_data['connector_name'] = connector_name

        # Ensure controller_name is present exactly once
        controller_name = config_data.get("controller_name", "multi_coin_grid")
        config_data["controller_name"] = controller_name

        # Log available connectors for debugging
        self.logger().info(
            f"🔍 Strategy connectors available: {
                list(
                    self.connectors.keys()) if self.connectors else 'NONE'}")
        self.logger().info(f"🔍 Strategy connectors dict type: {type(self.connectors)}, empty: {not self.connectors}")
        self.logger().info(f"🔍 Expected connector name: '{connector_name}'")

        if not self.connectors:
            self.logger().error("❌ WARNING: No connectors available in strategy! Make sure to connect the exchange first:")  # noqa: E501
            self.logger().error(f"   1. In Hummingbot CLI, run: connect {connector_name}")
            self.logger().error("   2. Enter your API keys when prompted")
            self.logger().error("   3. Verify with: list connectors")
            self.logger().error("   4. Then run: start --script futures_grid_bitget.py")
        elif connector_name not in self.connectors:
            self.logger().error(f"❌ WARNING: Connector '{connector_name}' not found in available connectors!")
            self.logger().error(f"   Available connectors: {list(self.connectors.keys())}")
            self.logger().error(f"   To fix: connect {connector_name} in Hummingbot CLI")

        controller_config = self.CONTROLLER_CONFIG_CLASS(**config_data)

        self.controllers[controller_name] = self.CONTROLLER_CLASS(
            config=controller_config,
            market_data_provider=self.market_data_provider,
            actions_queue=self.actions_queue,
            connectors=self.connectors,
            update_interval=10.0
        )

        mode_str = "📝 PAPER TRADING" if paper_trading else "💰 LIVE TRADING"
        self.logger().info(
            f"✅ Controller '{controller_name}' initialized: "
            f"{controller_config.connector_name} ({mode_str})"
        )
        self.logger().info(f"💰 Capital: €{controller_config.total_amount_quote}")
        if controller_config.stop_loss_pct is not None:
            self.logger().info(f"⚠️  Stop Loss: {controller_config.stop_loss_pct * 100}%")
        else:
            self.logger().info("⚠️  Stop Loss: DISABLED")

    @classmethod
    def init_markets(cls, config: MultiCoinGridConfig = None):
        """
        Initialize markets for the strategy

        This is called by Hummingbot to determine which markets to connect to.
        """
        # Try to load config to check for paper trading
        connector_name = "kraken"
        quote_asset = "EUR"
        paper_trading = False

        try:
            config_manager = cls._get_config_manager_instance()
            yaml_config = config_manager.load_config(cls.CONFIG_NAME)
            connector_name = yaml_config.get('connector_name', connector_name)
            quote_asset = yaml_config.get('quote_asset', quote_asset)
            paper_trading = yaml_config.get('paper_trading', paper_trading)
        except Exception:
            try:
                yaml_config, _ = cls._load_config_from_file()
                connector_name = yaml_config.get('connector_name', connector_name)
                quote_asset = yaml_config.get('quote_asset', quote_asset)
                paper_trading = yaml_config.get('paper_trading', paper_trading)
            except Exception:
                pass  # Use defaults

        # Adjust connector name for paper trading
        if paper_trading and not connector_name.endswith('_paper_trade'):
            connector_name = f"{connector_name}_paper_trade"

        if config is not None:
            # Use config values if provided
            connector_name = config.connector_name
            quote_asset = config.quote_asset

        # For paper trading: pass common trading pairs so order books are initialized
        # This ensures paper trading connector has order books for coins we'll likely trade
        if paper_trading:
            # Common EUR trading pairs that are likely to be discovered
            common_eur_pairs = {
                "BTC-EUR", "ETH-EUR", "SOL-EUR", "XRP-EUR", "ADA-EUR",
                "DOT-EUR", "AVAX-EUR", "LINK-EUR", "MATIC-EUR", "UNI-EUR",
                "ATOM-EUR", "LTC-EUR", "BCH-EUR", "NEAR-EUR", "APT-EUR",
                "ARB-EUR", "OP-EUR", "SUI-EUR", "ALGO-EUR", "FIL-EUR",
                "FET-EUR", "BAT-EUR", "DASH-EUR", "STRK-EUR", "TNSR-EUR",
                "WLFI-EUR", "TRUST-EUR", "SAPIEN-EUR", "CCD-EUR", "GIGA-EUR"
            }
            cls.markets = {connector_name: common_eur_pairs}
            # Log for debugging
            import logging
            logger = logging.getLogger(__name__)
            logger.info(f"📝 Paper trading: Initializing {len(common_eur_pairs)} trading pairs for order books")
        else:
            # Live trading: only pass quote asset (connector will discover pairs dynamically)
            cls.markets = {connector_name: {quote_asset}}

    def on_tick(self):
        """
        Called on every tick (regular interval)

        The actual trading logic is handled by the controller.
        """
        super().on_tick()

    def create_actions_proposal(self) -> List:
        """
        Create action proposals - required by StrategyV2Base

        Returns empty list because actions come from controllers.
        """
        return []

    def stop_actions_proposal(self) -> List:
        """
        Stop action proposals - required by StrategyV2Base

        Returns empty list because actions come from controllers.
        """
        return []

    def store_actions_proposal(self) -> List:
        """Hand closed executors to their controller before they are dropped.

        FIX-002. ``closed_executors_buffer = 0`` means the orchestrator removes
        a closed executor from ``active_executors`` inside the very tick that
        publishes the snapshot, so the controller's async loop effectively never
        observes it in TERMINATED state. The kill switch, the drawdown tracker
        and the phantom-loss correction were all dead as a result.

        This is the one deterministic moment where the executor is both final
        and still reachable. Delivery is idempotent: the controller's durable
        ledger decides whether it is actually processed.
        """
        actions = super().store_actions_proposal()
        if not actions:
            return actions

        executors_by_id = {
            getattr(info, "id", None): info for info in self.get_all_executors()
        }
        for action in actions:
            try:
                controller = self.controllers.get(getattr(action, "controller_id", None))
                info = executors_by_id.get(getattr(action, "executor_id", None))
                if controller is not None and info is not None:
                    handover = getattr(controller, "enqueue_realised_executor", None)
                    if callable(handover):
                        handover(info)
            except Exception as e:
                # Never let bookkeeping block executor persistence.
                self.logger().warning(f"FIX-002 handover failed for {action}: {e}")
        return actions

    def format_status(self) -> str:
        """
        Format strategy status for display - UNIFIED VERSION

        Shows:
        1. Balances (only non-zero)
        2. Controller status (MULTI-COIN GRID TRADING STATUS)
        3. Active executors with corrected P&L display

        Returns:
            Formatted status string
        """
        if not self.ready_to_trade:
            return "Market connectors are not ready."

        lines = []

        # Show balances - ONLY non-zero
        balance_df = self.get_balance_df()
        # Filter to only show assets with Total Balance > 0
        balance_df = balance_df[balance_df["Total Balance"] > 0]
        if not balance_df.empty:
            lines.extend(["", "  Balances:"] + ["    " + line for line in balance_df.to_string(index=False).split("\n")])
        else:
            lines.append("\n  No balances available.")

        # Show orders
        try:
            df = self.active_orders_df()
            lines.extend(["", "  Orders:"] + ["    " + line for line in df.to_string(index=False).split("\n")])
        except ValueError:
            lines.extend(["", "  No active maker orders."])

        # Add separator
        lines.append("\n" + "=" * 60)

        # Get controller status
        for controller_id, controller in self.controllers.items():
            lines.append(f"Controller: {controller_id}")
            lines.append("=" * 60)

            if hasattr(controller, 'to_format_status') and callable(getattr(controller, 'to_format_status')):
                try:
                    status_lines = controller.to_format_status()
                    lines.extend(status_lines)
                except Exception as e:
                    self.logger().error(f"Error getting status from controller: {e}")

        # Add executor status - simplified and with P&L sanity check
        if self.executor_orchestrator:
            executors_report = self.executor_orchestrator.get_executors_report()
            active_executors = []
            closed_executors = []
            for controller_id, executors_list in executors_report.items():
                for e in executors_list:
                    if e.is_active:
                        active_executors.append(e)
                    else:
                        closed_executors.append(e)

            if active_executors:
                lines.append("\n╔═══════════════════════════════════════════════════════════════╗")
                lines.append("║                    ACTIVE EXECUTORS                           ║")
                lines.append("╠═══════════════════════════════════════════════════════════════╣")

                for executor in active_executors:
                    # Sanity check for P&L percentage (prevent -92.44% / -99.15% display bug)
                    pnl_pct = float(executor.net_pnl_pct) * 100
                    if abs(pnl_pct) > 50:  # Cap at ±50% - grid strategies don't have >50% swings
                        pnl_display = "calculating..."
                    else:
                        pnl_display = f"{pnl_pct:+.2f}%"

                    lines.append(
                        f"║ ID: {executor.id[:10]}... | "
                        f"Status: {executor.status.name:8} | "
                        f"P&L: {pnl_display:>14} ║"
                    )

                lines.append("╚═══════════════════════════════════════════════════════════════╝")

            # Show recent closed executors (last 6, sorted by timestamp)
            recent_closed = sorted(closed_executors, key=lambda x: x.timestamp, reverse=True)[:6]
            if recent_closed:
                lines.append("\n╔═══════════════════════════════════════════════════════════════╗")
                lines.append("║             RECENT EXECUTORS (Last 6 closed)                 ║")
                lines.append("╠═══════════════════════════════════════════════════════════════╣")
                for executor in recent_closed:
                    pnl_pct = float(executor.net_pnl_pct) * 100
                    pnl_display = f"{pnl_pct:+.2f}%" if abs(pnl_pct) <= 50 else "N/A"
                    close_type = (
                        executor.close_type.name if executor.close_type else "RUNNING"
                    )
                    pair = getattr(executor, 'trading_pair', '?')
                    pnl_q = float(executor.net_pnl_quote)
                    lines.append(
                        f"║ {pair:12} | P&L: {pnl_display:>8} ({pnl_q:>+7.2f}) | {close_type:>16} ║"
                    )
                lines.append("╚═══════════════════════════════════════════════════════════════╝")

        return "\n".join(lines)


# For running directly via Hummingbot CLI
def create_strategy(connectors: Dict[str, ConnectorBase]) -> MultiCoinGridStrategyV2:
    """
    Factory function to create strategy instance

    This is called by Hummingbot's trading core when loading the strategy.

    Args:
        connectors: Dictionary of exchange connectors

    Returns:
        Strategy instance
    """
    config = MultiCoinGridStrategyConfig()
    return MultiCoinGridStrategyV2(connectors, config)
# Force reload: Sat Nov 15 20:43:00 CET 2025
