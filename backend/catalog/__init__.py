"""作品目录：Bangumi 海报墙、TMDB / TVDB 元数据、条目与作品的对照、海报和主视觉。

接口在 ``routes``。这里只留其他包直接用的几个名字：``catalog.get_work``、
``catalog.get_episodes`` 是别处查作品和集表的入口（测试也在这里替换它们）。
"""

from .common import CatalogError
from .metadata import get_episodes, get_work
from .routes import router

__all__ = ["CatalogError", "get_episodes", "get_work", "router"]
