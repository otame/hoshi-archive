"""Process-wide per-domain token-bucket rate limiter shared by all outbound HTTP layers."""

from dataclasses import dataclass
from datetime import timezone
from email.utils import parsedate_to_datetime
import ipaddress
import threading
import time
from urllib.parse import urlsplit

from .clock import SYSTEM_CLOCK


def _raise_rate_limited(host: str):
    from .transfers.torrents import TransferError

    raise TransferError(
        "RATE_LIMITED",
        f"目标站点 {host} 请求过于频繁，请稍后重试",
        503,
    )

# Default per-domain (rate_per_second, burst) budgets.
DEFAULT_DOMAIN_LIMITS: dict[str, tuple[float, float]] = {
    "mikanani.me": (1.0, 3.0),
    "mikanime.tv": (1.0, 3.0),
    "anibt.net": (1.0, 3.0),
    "api.animes.garden": (1.0, 3.0),
    "nyaa.si": (0.5, 2.0),
    "www.nyaa.si": (0.5, 2.0),
    "share.dmhy.org": (0.5, 2.0),
    "www.dmhy.org": (0.5, 2.0),
    "dmhy.org": (0.5, 2.0),
    "bbs.acgrip.com": (0.5, 2.0),
}
FALLBACK_LIMIT: tuple[float, float] = (1.0, 3.0)


@dataclass
class _Bucket:
    rate: float
    burst: float
    tokens: float
    updated: float
    cooldown_until: float = 0.0


def parse_retry_after(value, default: float = 60.0, *, clock=None) -> float:
    """Parse an HTTP Retry-After header (seconds or HTTP-date) into bounded seconds."""
    if value is None:
        return float(default)
    text = str(value).strip()
    if not text:
        return float(default)
    try:
        return max(1.0, min(3600.0, float(text)))
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        now_epoch = (clock or SYSTEM_CLOCK).now()
        delta = dt.timestamp() - now_epoch
        return max(1.0, min(3600.0, delta))
    except (TypeError, ValueError, OverflowError):
        return float(default)


def _normalize_host(url_or_host: str) -> str:
    raw = str(url_or_host or "").strip()
    if not raw:
        return ""
    if "://" in raw:
        try:
            host = urlsplit(raw).hostname or ""
        except ValueError:
            return ""
    else:
        host = raw.split("/", 1)[0].split(":", 1)[0]
    return host.strip().rstrip(".").lower()


def is_local_host(host: str) -> bool:
    """Exempt loopback, private/link-local IPs, and single-label LAN/Docker services."""
    if not host:
        return True
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        return True
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        # Single-label hostnames (e.g. `qbittorrent`, `prowlarr`, `plex`) are local services.
        return "." not in host
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return bool(
        addr.is_loopback
        or addr.is_private
        or addr.is_link_local
        or addr.is_unspecified
    )


class DomainRateLimiter:
    """Thread-safe per-domain token bucket with 429 cooldown and injectable clock."""

    def __init__(
        self,
        clock=None,
        defaults: dict[str, tuple[float, float]] | None = None,
        fallback: tuple[float, float] = FALLBACK_LIMIT,
        sleeper=None,
        auto_advance: bool = False,
    ):
        self._clock = clock or SYSTEM_CLOCK
        self._defaults = {
            k.lower(): (float(v[0]), float(v[1]))
            for k, v in (defaults if defaults is not None else DEFAULT_DOMAIN_LIMITS).items()
        }
        self._fallback = (float(fallback[0]), float(fallback[1]))
        self._sleeper = sleeper
        self._auto_advance = bool(auto_advance)
        self._lock = threading.Lock()
        self._buckets: dict[str, _Bucket] = {}

    def is_exempt(self, url: str) -> bool:
        return is_local_host(_normalize_host(url))

    def _bucket_for(self, host: str, now: float) -> _Bucket:
        bucket = self._buckets.get(host)
        if bucket is None:
            rate, burst = self._defaults.get(host, self._fallback)
            bucket = _Bucket(rate=rate, burst=burst, tokens=burst, updated=now)
            self._buckets[host] = bucket
        return bucket

    def _refill(self, bucket: _Bucket, now: float) -> None:
        if now > bucket.updated:
            elapsed = now - bucket.updated
            bucket.tokens = min(bucket.burst, bucket.tokens + elapsed * bucket.rate)
            bucket.updated = now

    def acquire(self, url: str, timeout: float = 15.0) -> None:
        host = _normalize_host(url)
        if is_local_host(host):
            return
        deadline = self._clock.monotonic() + max(0.0, float(timeout))
        while True:
            with self._lock:
                now = self._clock.monotonic()
                bucket = self._bucket_for(host, now)
                self._refill(bucket, now)
                if now < bucket.cooldown_until:
                    wait = bucket.cooldown_until - now
                elif bucket.tokens >= 1.0:
                    bucket.tokens -= 1.0
                    return
                else:
                    need = 1.0 - bucket.tokens
                    wait = need / bucket.rate if bucket.rate > 0 else float("inf")
            if wait <= 0:
                continue
            if now + wait > deadline:
                _raise_rate_limited(host)
            before = now
            if self._sleeper is not None:
                self._sleeper(wait)
            elif self._auto_advance and hasattr(self._clock, "advance"):
                self._clock.advance(wait)
            else:
                time.sleep(wait)
            if self._clock.monotonic() <= before:
                _raise_rate_limited(host)

    def note_retry_after(self, url: str, seconds: float) -> None:
        host = _normalize_host(url)
        if is_local_host(host):
            return
        delay = max(0.0, min(3600.0, float(seconds)))
        with self._lock:
            now = self._clock.monotonic()
            bucket = self._bucket_for(host, now)
            bucket.tokens = 0.0
            bucket.updated = now
            bucket.cooldown_until = max(bucket.cooldown_until, now + delay)

    def reset(self, *, clock=None) -> None:
        with self._lock:
            self._buckets.clear()
            if clock is not None:
                self._clock = clock


DOMAIN_LIMITER = DomainRateLimiter()


def reset_domain_limiter(clock=None) -> DomainRateLimiter:
    """Reset the process-wide limiter state (primarily for deterministic tests)."""
    DOMAIN_LIMITER.reset(clock=clock or SYSTEM_CLOCK)
    return DOMAIN_LIMITER
