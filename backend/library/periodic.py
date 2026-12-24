"""季度完结检查、占位集核对和过期数据清理互不等待，也不占用入库队列。"""

from ..background import BackgroundService


class SeasonEnd(BackgroundService):
    thread_name = "season-end"
    failure_message = "季度完结检查失败"
    join_timeout = 30

    def __init__(self, library):
        super().__init__()
        self.library = library

    def _step(self):
        if self.library._season_end():
            return 0
        return max(0, self.library.season_checked - self.library.clock.monotonic())


class Placeholders(BackgroundService):
    """移出元数据站在季终后面多列的占位集（见 uncounted）。集表有 6 小时缓存，每小时看一次。"""

    thread_name = "placeholders"
    failure_message = "核对占位集失败"

    def __init__(self, library):
        super().__init__()
        self.library = library

    def _step(self):
        from .. import uncounted

        uncounted.sweep(self.library, self.stopped)
        return 3600


class Maintenance(BackgroundService):
    thread_name = "maintenance"
    failure_message = "清理过期缓存失败"

    def __init__(self, library):
        super().__init__()
        self.library = library

    def _step(self):
        from ..maintenance import prune

        lib = self.library
        prune(lib.folder, lib.store, lib.default["mode"])
        return 24 * 3600
