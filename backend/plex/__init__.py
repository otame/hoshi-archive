"""Plex 媒体库：把服务器上的电影和剧集读成一份本地快照，记下观看进度，入库后请它扫描新文件。

各子模块各管一件事：

- ``client``：和 Plex 服务器说话——会话、读取、分页、连接测试；
- ``rows``：Plex 返回的条目里的外部编号、还在的文件、观看字段；
- ``paths``：路径的规范写法与比较；
- ``mounts``：Plex 与本机的路径对照；
- ``tiers``：片源分级，按文件名、音轨、字幕和容器判断 BD / WEB；
- ``reading``：读取媒体库里的电影、剧集和分集；
- ``store``：本地索引库 plex.sqlite3 的表结构、迁移和连接；
- ``watch``：观看记录索引；
- ``links``：打开 Plex 条目的链接；
- ``sync``：后台同步与快照；
- ``scan``：请 Plex 扫描刚入库的目录；
- ``routes``：接口与 webhook。

其他模块和测试用到的名字从这里转出，写作 ``plex.xxx``。函数只在自己所在的子模块里找名字：
测试要替换 ``_batch``、``_scan_debounce`` 这类只在包内使用的名字，得到定义它的子模块去换
（``plex.client``、``plex.scan`` 等），这里特意不转出它们，换错地方会直接报错；在这里替换
``plex.snapshot``、``plex.watch_index``、``plex._read``，只对写 ``plex.xxx`` 的其他模块生效，
包内的调用不受影响。
"""

from .client import PlexError, _read, _server_id, _session, test_connection
from .links import machine, open_url, web_base
from .mounts import _work_file, library_mounts, local_file
from .paths import _relative_parts, canonical_path, path_under_prefix
from .reading import _read_library_full, _season_folder_mentions_season, read_library
from .routes import router, webhook_allowed, webhook_secret
from .rows import _accessible_media_parts
from .scan import request_scan, scan_folders, scan_targets
from .store import _db, _meta_get, _meta_set
from .sync import _apply_group_orders, snapshot
from .tiers import (
    _REASON_PRIORITY,
    _classify_audio_codec,
    _classify_part_streams,
    _item_classify,
    _valid_streams,
)
from .watch import item_durations, watch_generation, watch_index

__all__ = [
    "PlexError",
    "_REASON_PRIORITY",
    "_accessible_media_parts",
    "_apply_group_orders",
    "_classify_audio_codec",
    "_classify_part_streams",
    "_db",
    "_item_classify",
    "_meta_get",
    "_meta_set",
    "_read",
    "_read_library_full",
    "_relative_parts",
    "_season_folder_mentions_season",
    "_server_id",
    "_session",
    "_valid_streams",
    "_work_file",
    "canonical_path",
    "item_durations",
    "library_mounts",
    "local_file",
    "machine",
    "open_url",
    "path_under_prefix",
    "read_library",
    "request_scan",
    "router",
    "scan_folders",
    "scan_targets",
    "snapshot",
    "test_connection",
    "watch_generation",
    "watch_index",
    "web_base",
    "webhook_allowed",
    "webhook_secret",
]
