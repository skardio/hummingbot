"""
Pydantic schema for the Bitget SPOT grid controller.
Based on the base MultiCoinGridConfig with Bitget-specific spot settings.
"""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Optional

from pydantic import Field, field_validator, model_validator

from multi_coin_grid_pro.controllers.multi_coin_grid_config import MultiCoinGridConfig


class SpotGridBitgetConfig(MultiCoinGridConfig):
    """
    Bitget SPOT Grid Configuration

    Extends MultiCoinGridConfig with Bitget-specific fields.
    Uses Decimal format for percentages (0.35 = 35%).
    """

    # Core Bitget identifiers
    connector_name: str = Field(
        default="bitget",
        description="Connector name for Bitget SPOT"
    )

    quote_asset: str = Field(
        default="USDT",
        description="Quote currency (USDT)"
    )

    # Bitget-specific volume and fee settings
    min_24h_volume_usdt: Optional[Decimal] = Field(
        default=None,
        description="Minimum 24h volume in USDT for pair selection"
    )

    bitget_maker_fee_pct: Decimal = Field(
        default=Decimal("0.001"),
        description="Bitget SPOT maker fee (0.1% = 0.001)"
    )

    bitget_taker_fee_pct: Decimal = Field(
        default=Decimal("0.001"),
        description="Bitget SPOT taker fee (0.1% = 0.001)"
    )

    # Bitget rate limiting
    rate_limit_buffer: Decimal = Field(
        default=Decimal("0.8"),
        description="Use 80% of rate limits for safety"
    )

    order_refresh_time: int = Field(
        default=30,
        ge=10,
        le=300,
        description="Seconds between order refreshes"
    )

    # Prepared safety experiment. A missing activation timestamp is deliberately
    # inactive, even though the configured cap is present.
    max_executed_buy_orders_per_executor: int = Field(default=4, ge=1, le=100)
    buy_cap_activation_timestamp_utc: Optional[str] = Field(default=None)
    buy_cap_config_version: str = Field(default="bitget-buy-cap-v1", max_length=64)
    cap_aware_reservation_enabled: bool = Field(default=False)
    adaptive_buy_shadow_mode: bool = Field(default=False)
    isolated_breaker_enabled: bool = Field(default=False)
    decision_telemetry_enabled: bool = Field(default=True)
    decision_telemetry_queue_size: int = Field(default=1000, ge=10, le=100000)
    decision_telemetry_retention_days: int = Field(default=90, ge=1, le=3650)

    @model_validator(mode="after")
    def synchronize_quote_volume_threshold(self):
        """Bitget has one quote-volume policy, regardless of legacy field name."""
        fields = self.model_fields_set
        base_was_set = bool({"min_24h_volume_eur", "min_24h_volume_quote"} & fields)
        usdt_was_set = "min_24h_volume_usdt" in fields
        if not base_was_set and not usdt_was_set:
            self.min_24h_volume_eur = Decimal("2000000")
            self.min_24h_volume_usdt = Decimal("2000000")
        elif usdt_was_set and not base_was_set:
            self.min_24h_volume_eur = self.min_24h_volume_usdt
        elif base_was_set and not usdt_was_set:
            self.min_24h_volume_usdt = self.min_24h_volume_eur
        elif self.min_24h_volume_usdt != self.min_24h_volume_eur:
            raise ValueError(
                "min_24h_volume_usdt must equal min_24h_volume_quote/min_24h_volume_eur"
            )
        return self

    @field_validator("buy_cap_activation_timestamp_utc")
    @classmethod
    def validate_buy_cap_activation_timestamp(cls, value: Optional[str]) -> Optional[str]:
        if not value:
            return value
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None or parsed.utcoffset() != timedelta(0):
            raise ValueError("buy_cap_activation_timestamp_utc must include a UTC offset")
        return value

    def buy_cap_is_active(self, timestamp: float) -> bool:
        """True only at/after an explicitly configured, timezone-aware UTC time."""
        raw = self.buy_cap_activation_timestamp_utc
        if not raw:
            return False
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return timestamp >= parsed.astimezone(timezone.utc).timestamp()

    @property
    def triple_barrier_config(self):
        """Override to use LIMIT instead of LIMIT_MAKER for Bitget

        Bitget does NOT support OrderType.LIMIT_MAKER even for SPOT.
        Must use OrderType.LIMIT for all order types.
        """
        from hummingbot.core.data_type.common import OrderType
        from hummingbot.strategy_v2.executors.position_executor.data_types import TrailingStop, TripleBarrierConfig

        trailing_stop = None
        if self.trailing_stop_activation_pct and self.trailing_stop_delta_pct:
            trailing_stop = TrailingStop(
                activation_price=self.trailing_stop_activation_pct,
                trailing_delta=self.trailing_stop_delta_pct,
            )

        return TripleBarrierConfig(
            stop_loss=self.stop_loss_pct,
            take_profit=self.take_profit_pct,
            time_limit=None,
            trailing_stop=trailing_stop,
            open_order_type=OrderType.LIMIT,  # Bitget: Use LIMIT, not LIMIT_MAKER
            take_profit_order_type=OrderType.LIMIT,  # Bitget: Use LIMIT, not LIMIT_MAKER
            stop_loss_order_type=OrderType.MARKET,
            time_limit_order_type=OrderType.MARKET
        )
