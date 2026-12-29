"""Validated download state machine for INFOJOY."""

from __future__ import annotations

from enum import Enum

from download_engine.errors import DownloadEngineError, DownloadErrorCode


class DownloadState(str, Enum):
    """Canonical lifecycle states for a download job."""

    QUEUED = "queued"
    RESOLVING = "resolving"
    VALIDATING = "validating"
    DOWNLOADING = "downloading"
    PAUSED = "paused"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    FAILED = "failed"


class InvalidStateTransitionError(DownloadEngineError):
    """Raised when an illegal state transition is attempted."""

    def __init__(self, current: DownloadState, target: DownloadState) -> None:
        super().__init__(
            DownloadErrorCode.INVALID_STATE_TRANSITION,
            f"Cannot transition from '{current.value}' to '{target.value}'.",
            http_status=409,
            details={"from": current.value, "to": target.value},
        )


_ALLOWED_TRANSITIONS: dict[DownloadState, frozenset[DownloadState]] = {
    DownloadState.QUEUED: frozenset({
        DownloadState.RESOLVING,
        DownloadState.VALIDATING,
        DownloadState.DOWNLOADING,
        DownloadState.CANCELLED,
        DownloadState.FAILED,
    }),
    DownloadState.RESOLVING: frozenset({
        DownloadState.VALIDATING,
        DownloadState.CANCELLED,
        DownloadState.FAILED,
    }),
    DownloadState.VALIDATING: frozenset({
        DownloadState.DOWNLOADING,
        DownloadState.CANCELLED,
        DownloadState.FAILED,
    }),
    DownloadState.DOWNLOADING: frozenset({
        DownloadState.PAUSED,
        DownloadState.COMPLETED,
        DownloadState.CANCELLED,
        DownloadState.FAILED,
    }),
    DownloadState.PAUSED: frozenset({
        DownloadState.DOWNLOADING,
        DownloadState.VALIDATING,
        DownloadState.CANCELLED,
        DownloadState.FAILED,
    }),
    DownloadState.COMPLETED: frozenset(),
    DownloadState.CANCELLED: frozenset({DownloadState.QUEUED}),
    DownloadState.FAILED: frozenset({DownloadState.QUEUED}),
}


class DownloadStateMachine:
    """Enforces valid state transitions for a single download job."""

    def __init__(self, initial_state: DownloadState = DownloadState.QUEUED) -> None:
        self._state = initial_state

    @property
    def state(self) -> DownloadState:
        return self._state

    @property
    def is_terminal(self) -> bool:
        return self._state in {
            DownloadState.COMPLETED,
            DownloadState.CANCELLED,
            DownloadState.FAILED,
        }

    @property
    def is_active(self) -> bool:
        return self._state in {
            DownloadState.QUEUED,
            DownloadState.RESOLVING,
            DownloadState.VALIDATING,
            DownloadState.DOWNLOADING,
        }

    def can_transition(self, target: DownloadState) -> bool:
        return target in _ALLOWED_TRANSITIONS.get(self._state, frozenset())

    def transition(self, target: DownloadState) -> DownloadState:
        if target == self._state:
            return self._state
        if not self.can_transition(target):
            raise InvalidStateTransitionError(self._state, target)
        self._state = target
        return self._state
