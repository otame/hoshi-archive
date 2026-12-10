"""自动洗版：WEB 换成 BD，BD 换成指定压制组。"""

from .routes import router
from .scanner import UpgradeScanner

__all__ = ["UpgradeScanner", "router"]
