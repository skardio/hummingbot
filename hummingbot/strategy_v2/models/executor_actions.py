from typing import Any, Dict, Optional, TypeVar

from pydantic import BaseModel

from hummingbot.strategy_v2.executors.data_types import ExecutorConfigBase
from hummingbot.strategy_v2.models.executors import EarlyStopReason

ExecutorConfigType = TypeVar("ExecutorConfigType", bound=ExecutorConfigBase)


class ExecutorAction(BaseModel):
    """
    Base class for bot actions.
    """
    controller_id: Optional[str] = "main"


class CreateExecutorAction(ExecutorAction):
    """
    Action to create an executor.
    """
    executor_config: ExecutorConfigType


class StopExecutorAction(ExecutorAction):
    """
    Action to stop an executor.
    US-006: Added early_stop_reason for detailed tracking.
    """
    executor_id: str
    keep_position: Optional[bool] = False
    early_stop_reason: Optional[EarlyStopReason] = None  # US-006: Reason for early stop
    stop_event: Optional[Dict[str, Any]] = None


_STOP_REASON_PRIORITY = {
    EarlyStopReason.EMERGENCY_EXIT: 100,
    EarlyStopReason.HARD_STOP_EXIT: 95,
    EarlyStopReason.STOP_LOSS: 90,
    EarlyStopReason.RISK_GUARD: 80,
    EarlyStopReason.INSUFFICIENT_BALANCE: 70,
    EarlyStopReason.INSUFFICIENT_BUDGET: 70,
    EarlyStopReason.TIME_STOP: 65,
    EarlyStopReason.NO_PROGRESS_TIMEOUT: 60,
    EarlyStopReason.NO_FILL_TIMEOUT: 55,
    EarlyStopReason.PROFIT_LOCK: 50,
    EarlyStopReason.STRATEGY_SWITCH: 45,
    EarlyStopReason.CONTROLLER_SHUTDOWN: 40,
    EarlyStopReason.MANUAL_STOP: 40,
    EarlyStopReason.PAIR_QUARANTINED: 35,
    EarlyStopReason.SLOT_FULL: 30,
    EarlyStopReason.ORDER_REJECTED: 20,
    EarlyStopReason.ORDER_CREATE_SKIPPED: 20,
    EarlyStopReason.MIN_NOTIONAL: 20,
    EarlyStopReason.QTY_TOO_SMALL: 20,
    EarlyStopReason.DATA_MISSING: 10,
    EarlyStopReason.STALE_DATA: 10,
    EarlyStopReason.UNKNOWN: 0,
}


def stop_action_priority(action: StopExecutorAction) -> int:
    """Return the controller-level close priority for a stop action."""
    return _STOP_REASON_PRIORITY.get(action.early_stop_reason, 0)


def early_stop_reason_priority(reason: Optional[EarlyStopReason]) -> int:
    """Return the controller-level priority for an early-stop reason."""
    return _STOP_REASON_PRIORITY.get(reason, 0)


class CoalescedExecutorActions(list):
    """Action list that retains only the highest-priority stop per executor."""

    def __init__(self, actions=(), finalizer=None):
        super().__init__()
        self._finalizer = finalizer
        self._finalized = False
        self.extend(actions)

    @staticmethod
    def _stop_key(action: StopExecutorAction) -> tuple:
        return action.controller_id, action.executor_id

    def append(self, action):
        if not isinstance(action, StopExecutorAction):
            super().append(action)
            return

        key = self._stop_key(action)
        for index, existing in enumerate(self):
            if isinstance(existing, StopExecutorAction) and self._stop_key(existing) == key:
                if stop_action_priority(action) > stop_action_priority(existing):
                    super().__setitem__(index, action)
                return
        super().append(action)

    def extend(self, actions):
        for action in actions:
            self.append(action)

    def has_at_least_priority(
        self,
        controller_id: str,
        executor_id: str,
        reason: EarlyStopReason,
    ) -> bool:
        required = early_stop_reason_priority(reason)
        for action in self:
            if (
                isinstance(action, StopExecutorAction)
                and (action.controller_id, action.executor_id) == (controller_id, executor_id)
                and stop_action_priority(action) >= required
            ):
                return True
        return False

    def finalize(self):
        if not self._finalized:
            self._finalized = True
            if self._finalizer:
                self._finalizer(list(self))


class StoreExecutorAction(ExecutorAction):
    """
    Action to store an executor.
    """
    executor_id: str
