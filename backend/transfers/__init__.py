"""Release discovery, persistent submission intents and downloader reconciliation.

接口在 ``routes``；``poll_assets``、``test_connection`` 是别处读下载进度、测试下载器连接的入口。
"""

from .routes import router
from .service import poll_assets, test_connection
from .torrents import TransferError

__all__ = ["router", "poll_assets", "test_connection", "TransferError"]
