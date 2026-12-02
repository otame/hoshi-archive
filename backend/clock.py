"""Injectable clock abstraction for scheduling, retention, and deterministic tests."""

from datetime import datetime, timezone
import time


class SystemClock:
    def now(self) -> float:
        return time.time()

    def monotonic(self) -> float:
        return time.monotonic()

    def utcnow(self) -> str:
        return datetime.fromtimestamp(self.now(), timezone.utc).isoformat(
            timespec="seconds"
        )


class ManualClock:
    """Deterministic clock for unit tests and demo time-advancement."""

    def __init__(self, epoch: float = 1767225600.0, monotonic_start: float = 0.0):
        self._now = float(epoch)
        self._mono = float(monotonic_start)

    def advance(self, seconds: float) -> float:
        delta = float(seconds)
        self._now += delta
        self._mono += delta
        return self._now

    def set(self, epoch: float) -> None:
        delta = float(epoch) - self._now
        self._now = float(epoch)
        if delta > 0:
            self._mono += delta

    def now(self) -> float:
        return self._now

    def monotonic(self) -> float:
        return self._mono

    def utcnow(self) -> str:
        return datetime.fromtimestamp(self._now, timezone.utc).isoformat(
            timespec="seconds"
        )


SYSTEM_CLOCK = SystemClock()
