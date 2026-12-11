"""Injectable clock abstraction for scheduling, retention, and deterministic tests.

Timestamps are stored in UTC, but every calendar question the app answers for people
("today", the broadcast weekday, this season) uses the host's local timezone: the
machine's own setting, or the ``TZ`` environment variable inside Docker. Ask
``local_time`` / ``local_today`` instead of calling ``date.today()`` or turning an
epoch into a UTC date, so the wall, the tracking schedule and the RSS poller agree on
what day it is.
"""

import time
from datetime import UTC, date, datetime


class SystemClock:
    def now(self) -> float:
        return time.time()

    def monotonic(self) -> float:
        return time.monotonic()

    def utcnow(self) -> str:
        return datetime.fromtimestamp(self.now(), UTC).isoformat(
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
        return datetime.fromtimestamp(self._now, UTC).isoformat(
            timespec="seconds"
        )


class AdjustableClock:
    """Real-time clock with an adjustable offset (used in demo mode for time simulation)."""

    def __init__(self, offset: float = 0.0):
        self._offset = float(offset)

    def advance(self, seconds: float) -> float:
        self._offset += float(seconds)
        return self.now()

    def reset(self) -> float:
        self._offset = 0.0
        return self.now()

    def now(self) -> float:
        return time.time() + self._offset

    def monotonic(self) -> float:
        return time.monotonic() + self._offset

    def utcnow(self) -> str:
        return datetime.fromtimestamp(self.now(), UTC).isoformat(
            timespec="seconds"
        )


SYSTEM_CLOCK = SystemClock()


def local_time(epoch: float) -> datetime:
    """The moment ``epoch`` as an aware datetime in the host's local timezone."""
    return datetime.fromtimestamp(float(epoch)).astimezone()


def local_today(clock=None) -> date:
    """Today's date in the host's local timezone, as seen by ``clock`` (default: system).

    Pass the library's clock so demo mode's adjustable clock moves "today" too.
    """
    return local_time((clock or SYSTEM_CLOCK).now()).date()
