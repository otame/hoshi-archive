"""Release discovery, persistent submission intents and downloader reconciliation.

接口在 ``routes``。入库和预览调用 ``load_assets`` 读取本地快照。
"""

from .routes import router
from .service import load_assets, test_connection
from .torrents import TransferError

__all__ = ["router", "load_assets", "test_connection", "TransferError"]
