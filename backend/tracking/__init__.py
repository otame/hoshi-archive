"""ANI-RSS style anime tracking package (Mikan/DMHY/Nyaa/Custom RSS, rule engine, poller)."""

from .poller import RssPoller
from .routes import router

__all__ = ["RssPoller", "router"]
