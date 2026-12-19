import hashlib
import json
import logging
import threading
import uuid
from contextlib import contextmanager
from pathlib import Path

from fastapi import HTTPException

from .activity import log_changes
from .background import BackgroundService
from .clock import SystemClock
from .settings import defaults, known_media_roots, library_root_for, validated
from .storage import Storage, compute_owner_key

log = logging.getLogger(__name__)
BUSY_TIMEOUT = 20
# The next run of an order that has nothing to do until it is woken (see `wake`).
UNTIL_WOKEN = 1e15
# How often a complete collection with no downloads is looked at again.
SETTLED_REFRESH = 6 * 3600
# How often finished subscriptions are checked for 季度完结处理 (see tracking.season_end).
SEASON_END_INTERVAL = 600
# A pass that changes nothing waits twice as long as the one before, up to these (see `_pace`).
QUIET_REFRESH = 1800
QUIET_DOWNLOAD = 60  # While a download is on its way: its progress comes from these passes.
# Transfer states that change only when the user or this app acts (or, while retiring,
# when seeding ends). Any other state is a download on its way.
_SETTLED_TRANSFERS = {
    "ready",
    "retiring",
    "retired",
    "conflict",
    "rejected",
    "blocked",
    "demo_manual",
    "pack_review",
    "pack_incomplete",
}


def waits_for_rss(report, needs_search=False):
    """A subscription with nothing in motion: every episode that has a file is in the
    library and every download is finished and cleaned up. Only the RSS poller (which
    wakes the order when it submits the next episode), the user or a restart brings
    anything new, so it is not checked on a timer."""
    return (
        not needs_search
        and all(row.get("published") for row in report["rows"] if row.get("source"))
        and all(t.get("status") == "retired" for t in report.get("transfers") or ())
    )


class Interrupted(Exception):
    """The order was paused, deleted or stopped while its files were being processed."""


def dump(value):
    return json.dumps(
        value, ensure_ascii=False, separators=(",", ":"), sort_keys=True, default=str
    )


def fingerprint(value):
    return hashlib.sha256(dump(value).encode()).hexdigest()


def _json_dict(raw):
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    return value if isinstance(value, dict) else {}


def _json_optional(raw, default=None):
    if not raw:
        return default
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return default


def progress(total):
    return dict(total=total, downloaded=0, subtitled=0, published=0, waived=0)


class Library(BackgroundService):
    # 后台 worker：逐张处理到期的片单。忙的时候连续处理，空闲时等 0.6 秒或被
    # changed 唤醒；出错后的退避只有 close() 能打断。
    thread_name = "archive-worker"
    join_timeout = 30
    failure_message = "后台处理暂时失败，将自动重试"
    # 不能写成 `logger = log`：类体里查名字先查类自己的命名空间，本类下面定义了
    # log() 方法，一旦它挪到这行之前，logger 就会变成那个方法。
    logger = logging.getLogger(__name__)
    clear_wake_before_step = False
    wake_interrupts_backoff = False

    def __init__(self, folder, mode, clock=None):
        self.folder = Path(folder).resolve()
        self.clock = clock or SystemClock()
        self.store = Storage(self.folder)
        self.default = defaults(self.folder, mode)
        if mode == "demo":
            for k in ("download_root", "tv_root", "movie_root"):
                Path(self.default[k]).mkdir(parents=True, exist_ok=True)
        self.changed = threading.Event()
        BackgroundService.__init__(self, wake=self.changed)
        # `guard` protects order state and is only held briefly. `work` is held while
        # files are hashed, copied or muxed, which can take an hour. Always take `work`
        # first, and never wait for it while holding `guard`.
        self.guard = threading.RLock()
        self.work = threading.RLock()
        self.maintained = 0.0
        # 见 _season_end()：下一次检查追番季度完结处理的时刻（monotonic）。
        self.season_checked = 0.0
        # 见 listed()：片单 id → (这一行的原始内容, 解析结果)。
        self._parsed = {}
        # 见 _fill_from_plex()：片单 id → (看过的 Plex 快照, 缺的集, 上次说明的原因)。
        self._plex_filled = {}
        # 见 _pace()：片单 id → 上一次没有变化的处理之后等了几秒。
        self._quiet = {}

    def now(self):
        return self.clock.now()

    def utcnow(self):
        return self.clock.utcnow()

    @contextmanager
    def working(self):
        if not self.work.acquire(timeout=BUSY_TIMEOUT):
            raise HTTPException(409, "后台正在整理其他文件，请稍后再试")
        try:
            yield
        finally:
            self.work.release()

    def config(self):
        row = self.store.one("SELECT value FROM settings WHERE id=1")
        saved = json.loads(row["value"]) if row else {}
        if not isinstance(saved, dict):
            saved = {}
        allowed = self.default.keys() - {"mode", "ffprobe"}
        saved = {k: v for k, v in saved.items() if k in allowed}
        if "plex_section_tiers" in saved and not isinstance(
            saved["plex_section_tiers"], dict
        ):
            saved.pop("plex_section_tiers", None)
        merged = {**self.default, **saved}
        merged["plex_section_tiers"] = dict(merged.get("plex_section_tiers") or {})
        return merged

    def configure(self, patch):
        result = validated(self.config(), patch)
        with self.store.tx() as run:
            run(
                "INSERT OR REPLACE INTO settings VALUES (1,?)",
                (dump({k: result[k] for k in result if k not in {"mode", "ffprobe"}}),),
            )
            run("UPDATE collections SET next_run=0 WHERE cancelled=0")
            self.log(run, None, "settings", "已保存片库配置")
        self.season_checked = 0.0  # 刚打开季度完结处理时马上看一次。
        self.changed.set()
        return result

    def collection(self, cid):
        row = self.store.one("SELECT * FROM collections WHERE id=?", (cid,))
        if not row or row["state"] == "deleted":
            raise HTTPException(404, "找不到片单")
        return self.from_row(row)

    def listed(self, order="created"):
        """所有没删除的片单，新的在前，给只读不改的列表视图用（片库、订阅页、导航角标）。

        这些页面每隔几秒就把所有片单读一遍。片单有几百张时，把每一行的 JSON 重新解析一遍
        是其中最慢的一步，而两次读取之间绝大多数片单一个字都没变。所以这里按片单记住
        上次的解析结果，这一行的内容和上次完全一样就直接用。

        返回的每一项是新的 dict，可以往上加字段；里面的 work、targets、report 等对象
        在多次调用之间共用，只能读，不能改。要改片单请用 collection() 或 from_row()。
        """
        if order not in ("created", "updated"):
            raise ValueError(order)
        rows = self.store.all(
            f"SELECT * FROM collections WHERE state<>'deleted' ORDER BY {order} DESC"
        )
        known = self._parsed
        fresh = {}
        found = []
        for row in rows:
            stamp = tuple(row.values())
            kept = known.get(row["id"])
            if kept is None or kept[0] != stamp:
                kept = (stamp, self.from_row(row))
            fresh[row["id"]] = kept
            found.append(dict(kept[1]))
        # 整个换掉：删掉的片单不留在内存里，同时在读的其他请求也不会看到改了一半的表。
        self._parsed = fresh
        return found

    @staticmethod
    def from_row(row):
        base = {
            k: row[k]
            for k in (
                "id",
                "created",
                "updated",
                "library_root",
                "failure",
                "state",
                "control_note",
            )
        }
        base["work"] = _json_dict(row["work"])
        raw_targets = _json_optional(row["targets"], [])
        base["targets"] = raw_targets if isinstance(raw_targets, list) else []
        base["policy"] = _json_dict(row["policy"])
        base["decisions"] = _json_dict(row["decisions"])
        report = _json_dict(row["report"])
        row_keys = row.keys()
        raw_progress = report.get("progress")
        return {
            **base,
            "order": row["ordering"],
            "link_source": _json_optional(row["link_source"], None),
            "cancelled": bool(row["cancelled"]),
            "kind": row["kind"] if "kind" in row_keys else "archive",
            "lifecycle": row["lifecycle"] if "lifecycle" in row_keys else "collecting",
            "target_mode": row["target_mode"] if "target_mode" in row_keys else "frozen",
            "owner_key": row["owner_key"] if "owner_key" in row_keys else None,
            "report": report,
            "source_tier": report.get("source_tier"),
            "progress": (
                raw_progress
                if isinstance(raw_progress, dict)
                else progress(len(base["targets"]))
            ),
        }

    def _collection_identity(self, work, order, targets, policy, root=None):
        if root is None:
            config = self.config()
            root = config["movie_root" if work["kind"] == "movie" else "tv_root"]
        ref = [work["provider"], work["kind"], str(work["source_id"])]
        keys = sorted({t["key"] for t in targets})
        preferences = {
            key: value for key, value in policy.items() if key != "season_pack"
        }
        identity = fingerprint(
            [str(Path(root).resolve()), ref, order, keys, preferences]
        )
        return identity, root

    def _owner_key(self, work, order, targets, root=None):
        if root is None:
            config = self.config()
            root = config["movie_root" if work["kind"] == "movie" else "tv_root"]
        return compute_owner_key(root, work, order, targets)

    def find_equivalent(self, work, order, targets, policy, link_source=None):
        identity, _ = self._collection_identity(work, order, targets, policy)
        row = self.store.one("SELECT id FROM collections WHERE identity=?", (identity,))
        return self.collection(row["id"]) if row else None

    def find_by_owner(self, work, order, targets):
        owner_key = self._owner_key(work, order, targets)
        row = self.store.one(
            "SELECT id FROM collections WHERE owner_key=? AND state<>'deleted'",
            (owner_key,),
        )
        return self.collection(row["id"]) if row else None

    def create(
        self,
        work,
        order,
        targets,
        policy,
        link_source=None,
        *,
        kind="archive",
        lifecycle=None,
        target_mode="frozen",
        reuse_owner=False,
        root=None,
    ):
        if root is None:
            root = library_root_for(self.config(), work["kind"], tracking=kind == "tracking")
        identity, root = self._collection_identity(work, order, targets, policy, root)
        owner_key = compute_owner_key(root, work, order, targets)
        resolved_lifecycle = lifecycle or (
            "tracking" if kind == "tracking" else "collecting"
        )
        cid, stamp = uuid.uuid4().hex, self.utcnow()
        with self.store.tx() as run:
            if reuse_owner:
                existing_owner = run(
                    "SELECT id FROM collections WHERE owner_key=? AND state<>'deleted'",
                    (owner_key,),
                ).scalar()
                if existing_owner:
                    self.changed.set()
                    return self.collection(existing_owner)
            owner_taken = run(
                "SELECT id FROM collections WHERE owner_key=? AND state<>'deleted'",
                (owner_key,),
            ).scalar()
            insert_owner_key = None if owner_taken else owner_key
            result = run(
                """INSERT INTO collections(
                       id, identity, work, ordering, targets, policy, library_root,
                       link_source, created, updated, kind, lifecycle, target_mode,
                       owner_key
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(identity) DO NOTHING""",
                (
                    cid,
                    identity,
                    dump(work),
                    order,
                    dump(targets),
                    dump(policy),
                    root,
                    dump(link_source),
                    stamp,
                    stamp,
                    kind,
                    resolved_lifecycle,
                    target_mode,
                    insert_owner_key,
                ),
            )
            if result.rowcount == 0:
                cid = run(
                    "SELECT id FROM collections WHERE identity=?", (identity,)
                ).scalar_one()
            else:
                self.log(run, cid, "created", "已保存目标和集序", now=stamp)
        self.changed.set()
        return self.collection(cid)

    def log(self, run, cid, action, detail, *, now=None):
        run(
            "INSERT INTO audit(collection_id,time,action,detail) VALUES(?,?,?,?)",
            (cid, now or self.utcnow(), action, detail),
        )

    def record_activity(self, action, detail, cid=None):
        with self.store.tx() as run:
            self.log(run, cid, action, detail)

    def wake(self, cid, audit=None):
        with self.store.tx() as run:
            run("UPDATE collections SET next_run=0, failure=NULL WHERE id=?", (cid,))
            if audit:
                self.log(run, cid, *audit)
        self.changed.set()

    def set_web_subtitles(self, cid, assumption):
        """整季 WEB 的字幕决定跟随片单，不参与片单去重或 BD 洗版匹配。"""
        with self.guard, self.store.tx() as run:
            decisions = _json_dict(run("SELECT decisions FROM collections WHERE id=?", (cid,)).scalar_one())
            decisions["web_subtitle_assumption"] = assumption
            run("UPDATE collections SET decisions=?,updated=? WHERE id=?", (dump(decisions), self.utcnow(), cid))

    def decide(self, cid, action, data):
        from .media.decisions import (
            MAX_SEQUENCE,
            clear_mappings,
            record_hardsub,
            record_mappings,
            record_sequence,
            record_subtitle,
            record_waive,
            sequence_from,
        )
        from .media.ledger import legacy_version_id

        with self.guard:
            c = self.collection(cid)
            if c["cancelled"]:
                raise HTTPException(409, "片单已停止跟踪")
            d = c["decisions"]
            keys = {t["key"] for t in c["targets"]}
            key = data.get("key")
            if action in ("waive", "hard_sub", "subtitle") and key not in keys:
                raise HTTPException(422, "请指定该单内的目标集")
            row = (
                next((r for r in c["report"].get("rows", []) if r["key"] == key), {})
                if key
                else {}
            )
            version_id = (
                row.get("version_id") or (legacy_version_id(cid, key) if key else None)
            )
            if (
                action in ("waive", "hard_sub", "subtitle")
                and "version_id" in data
                and data.get("version_id") != version_id
            ):
                raise HTTPException(409, "版本状态已变化，请刷新后重新操作")
            if action == "waive":
                record_waive(d, key, version_id=version_id)
            elif action == "hard_sub":
                identity = row.get("source_identity")
                if not identity or identity != data.get("source_identity"):
                    raise HTTPException(409, "视频或任务状态已变化，请重新查看并确认")
                record_hardsub(d, key, identity, version_id=version_id)
            elif (
                action == "subtitle"
                and isinstance(data.get("candidate_id"), str)
                and data["candidate_id"]
            ):
                from .media.subtitles import can_assign

                if not can_assign(self.folder, c, data["candidate_id"], key):
                    raise HTTPException(422, "该字幕候选不属于所选目标集，请核对集号")
                record_subtitle(d, key, data["candidate_id"], version_id=version_id)
            elif (
                action == "map"
                and isinstance(data.get("relative"), str)
                and data["relative"]
                and isinstance(data.get("keys"), list)
                and all(isinstance(k, str) for k in data["keys"])
                and set(data["keys"]) <= keys
            ):
                d.setdefault("mappings", {})[data["relative"]] = data["keys"]
            elif (
                action == "resequence"
                and isinstance(data.get("mappings"), dict)
                and 0 < len(data["mappings"]) <= MAX_SEQUENCE
                and all(
                    isinstance(ks, list) and all(isinstance(k, str) for k in ks)
                    for ks in data["mappings"].values()
                )
            ):
                chosen = data["mappings"]
                extras = data.get("extras") or []
                listed = {v["asset_id"] for v in c["report"].get("videos") or []}
                if not (
                    isinstance(extras, list)
                    and all(isinstance(f, str) for f in extras)
                    and all(chosen.get(f) == [] for f in extras)
                ):
                    raise HTTPException(422, "作为花絮的文件不能同时指定集")
                if not set(chosen) <= listed:
                    raise HTTPException(409, "下载文件已变化，请刷新后重新选择")
                wanted = [k for ks in chosen.values() for k in ks]
                if not set(wanted) <= keys:
                    raise HTTPException(422, "请指定该单内的目标集")
                if len(set(wanted)) != len(wanted):
                    raise HTTPException(422, "有两个文件指定了同一集，请重新核对")
                record_mappings(d, chosen, extras)
            elif (
                action == "resequence"
                and isinstance(data.get("files"), list)
                and 0 < len(data["files"]) <= MAX_SEQUENCE
                and all(isinstance(f, str) and f for f in data["files"])
                and len(set(data["files"])) == len(data["files"])
                and (data.get("start") is None or isinstance(data["start"], str))
            ):
                # 文件用报告里的 asset_id 指名；报告之后变了（任务删了、文件换了）就让页面重读。
                listed = {
                    v["asset_id"]: v["relative"]
                    for v in c["report"].get("videos") or []
                }
                files = data["files"]
                if any(f not in listed for f in files):
                    raise HTTPException(409, "下载文件已变化，请刷新后重新选择")
                if data.get("start") is None:
                    clear_mappings(d, [*files, *(listed[f] for f in files)])
                else:
                    sequence = sequence_from(c["targets"], data["start"])
                    if sequence is None:
                        raise HTTPException(422, "请指定该单内的目标集")
                    if len(files) > len(sequence):
                        raise HTTPException(
                            422,
                            f"从这一集往后只有 {len(sequence)} 集，"
                            f"选了 {len(files)} 个文件",
                        )
                    record_sequence(d, files, sequence)
            else:
                raise HTTPException(422, "不支持的处理动作或目标")
            stamp = self.utcnow()
            with self.store.tx() as run:
                run(
                    "UPDATE collections SET decisions=?,next_run=0,updated=? WHERE id=?",
                    (dump(d), stamp, cid),
                )
                self.log(
                    run,
                    cid,
                    "map" if action == "resequence" else action,
                    str(key or data.get("relative", "")),
                    now=stamp,
                )
            self.changed.set()
        return self.collection(cid)

    def _config_for(self, c):
        config = self.config()
        config["movie_root" if c["work"]["kind"] == "movie" else "tv_root"] = c[
            "library_root"
        ]
        return config

    def relocate(self, cid, new_root):
        """Move a single-season collection's files into another library folder.

        Used when a finished subscription leaves 追番目录 for the TV library. Raises
        MediaError (codes in media.relocation.BUSY_CODES pass by themselves). Returns
        what media.relocation.relocate did.
        """
        from .media import MediaError, relocation

        with self.work:
            c = self.collection(cid)
            config = self.config()
            if relocation.pending(self.folder, cid) is None:
                new = Path(new_root).resolve()
                owner = compute_owner_key(new, c["work"], c["order"], c["targets"])
                if self.store.one(
                    "SELECT 1 FROM collections WHERE owner_key=? AND id<>? AND state<>'deleted'",
                    (owner, cid),
                ):
                    raise MediaError("RELOCATE_CONFLICT", f"{new} 里已有这一季的片单")
            result = relocation.relocate(
                self.folder,
                config,
                c,
                new_root,
                siblings=self._shares_folder(c),
                demo=config["mode"] == "demo",
            )
            self._repoint(cid, result["new_root"])
            relocation.clear(self.folder, cid)
        return result

    def _resume_relocation(self, c):
        """Finish a move that a restart interrupted, before anything reads the files."""
        from .media import relocation

        if relocation.pending(self.folder, c["id"]) is None:
            return False
        config = self.config()
        result = relocation.resume(self.folder, config, c, demo=config["mode"] == "demo")
        self._repoint(c["id"], result["new_root"])
        relocation.clear(self.folder, c["id"])
        return True

    def _reunite_film(self, c, config):
        """Bring a movie back to the folder its old version was in (see
        `relocation.former_folder`): a second folder would split it in Plex."""
        from . import plex
        from .media import MediaError, relocation

        home = relocation.former_folder(self.folder, c)
        if home is None:
            return
        try:
            left = relocation.refolder(
                self.folder, config, c, home, demo=config["mode"] == "demo"
            )
        except MediaError as exc:
            # The film plays where it is; a half finished move is resumed on the next pass.
            log.warning("未能把电影搬回原来的文件夹：%s", exc.message)
            return
        self.record_activity("relocated", f"已搬回原来的文件夹「{home.name}」", c["id"])
        plex.request_scan(
            self.folder, self.config(), [str(home), str(left)], self.record_activity
        )

    def _follow_film(self, c, config):
        """Take note of a movie somebody moved to another folder by hand."""
        from .media import relocation

        if c["work"].get("kind") != "movie":
            return
        home = relocation.follow(
            self.folder,
            config,
            {**c, "plex_files": self._plex_files(c)},
            demo=config["mode"] == "demo",
        )
        if home is not None:
            self.record_activity("relocated", f"文件已被移到「{home.name}」，片单跟着更新", c["id"])

    def _rename_film(self, c, config):
        """Drop the file name a movie's BD took over from the version it replaced."""
        from . import plex
        from .media import MediaError, relocation

        found = relocation.inherited_name(self.folder, config, c)
        if found is None:
            return
        try:
            film = relocation.rename_film(
                self.folder, config, c, *found, demo=config["mode"] == "demo"
            )
        except MediaError as exc:
            log.warning("未能给电影换上新文件名：%s", exc.message)
            return
        self.record_activity("relocated", f"已改用新文件名「{film.name}」", c["id"])
        plex.request_scan(
            self.folder, self.config(), [str(film.parent)], self.record_activity
        )

    def _shares_folder(self, c):
        """Whether another collection of the same work uses the same library folder."""
        work = c["work"]
        ref = (work.get("provider"), work.get("kind"), str(work.get("source_id")))
        root = Path(c["library_root"]).resolve()
        roots = {}
        for row in self.store.all(
            "SELECT work, library_root FROM collections WHERE id<>? AND state<>'deleted'",
            (c["id"],),
        ):
            other = _json_dict(row["work"])
            if (other.get("provider"), other.get("kind"), str(other.get("source_id"))) != ref:
                continue
            raw = row["library_root"]
            if raw not in roots:
                roots[raw] = Path(raw).resolve()
            if roots[raw] == root:
                return True
        return False

    def _repoint(self, cid, new_root):
        """Point the collection at `new_root`: its folder, owner key and identity."""
        new = Path(new_root).resolve()
        config = self.config()
        # Keep the folder as the settings spell it: other code compares the text.
        text = next(
            (
                config[name]
                for name in ("tv_root", "tracking_root", "movie_root")
                if config.get(name) and Path(config[name]).resolve() == new
            ),
            str(new),
        )
        with self.guard, self.store.tx() as run:
            c = self.from_row(run("SELECT * FROM collections WHERE id=?", (cid,)).mappings().one())
            if c["library_root"] == text:
                return
            owner = compute_owner_key(text, c["work"], c["order"], c["targets"])
            if run(
                "SELECT 1 FROM collections WHERE owner_key=? AND id<>? AND state<>'deleted'",
                (owner, cid),
            ).first():
                owner = None
            identity, _ = self._collection_identity(
                c["work"], c["order"], c["targets"], c["policy"], text
            )
            if run("SELECT 1 FROM collections WHERE identity=? AND id<>?", (identity, cid)).first():
                identity = run("SELECT identity FROM collections WHERE id=?", (cid,)).scalar()
            run(
                """UPDATE collections SET library_root=?, owner_key=?, identity=?, next_run=0,
                   updated=? WHERE id=?""",
                (text, owner, identity, self.utcnow(), cid),
            )
            run("DELETE FROM plans WHERE collection_id=?", (cid,))
        self.changed.set()

    def _order_conflict(self, c):
        if c["work"]["kind"] != "tv":
            return False
        own = c["work"]
        own_root = Path(c["library_root"]).resolve()
        rows = self.store.all(
            "SELECT work, ordering, report, state, library_root FROM collections WHERE id<>?",
            (c["id"],),
        )
        for r in rows:
            if Path(r["library_root"]).resolve() != own_root:
                continue
            other = json.loads(r["work"])
            same = (own["provider"], str(own["source_id"])) == (
                other["provider"],
                str(other["source_id"]),
            )
            same_name = (own["title"], own["year"]) == (other["title"], other["year"])
            incompatible = (c["order"], own["provider"]) != (
                r["ordering"],
                other["provider"],
            )
            if not incompatible or not (same or same_name):
                continue
            report = _json_dict(r["report"])
            if r["state"] == "deleted" and not any(
                row.get("destination") and Path(row["destination"]).exists()
                for row in report.get("rows", [])
                if isinstance(row, dict)
            ):
                continue  # Nothing of the deleted order is left in this library.
            raw_prog = report.get("progress")
            if isinstance(raw_prog, dict) and raw_prog.get("published", 0):
                return True
        return False

    def runnable(self, cid):
        row = self.store.one(
            "SELECT state,cancelled FROM collections WHERE id=?", (cid,)
        )
        return bool(row) and row["state"] == "active" and not row["cancelled"]

    def _film_neighbours(self, c):
        """Other movie collections using this one's downloads, by transfer: a pack with
        two films is shared by both, and each takes its own."""
        from .transfers.service import sharing

        found = {}
        for tid, others in sharing(self.folder, self.config()["mode"], c["id"]).items():
            for cid in others:
                row = self.store.one(
                    """SELECT id,work,decisions FROM collections WHERE id=?
                       AND cancelled=0 AND state NOT IN ('deleting','deleted')""",
                    (cid,),
                )
                work = _json_dict(row["work"]) if row else {}
                if work.get("kind") == "movie":
                    mappings = _json_dict(row["decisions"]).get("mappings") or {}
                    found.setdefault(tid, []).append({"work": work, "mappings": mappings})
        return found

    def _plex_files(self, c):
        from .plex_import import work_files

        try:
            return work_files(self, c)
        except Exception:  # Only a hint where the work already is.
            log.exception("未能从 Plex 查找这部作品现有的文件")
            return []

    def _with_subscription_meta(self, c):
        from .tracking.service import transfer_roles

        if c["work"].get("kind") == "movie":
            c = {
                **c,
                "film_neighbours": self._film_neighbours(c),
                "plex_files": self._plex_files(c),
            }
        elif not any(r.get("published") for r in c["report"].get("rows") or ()):
            # Where the show is in Plex decides the folder of its first files here.
            c = {**c, "plex_files": self._plex_files(c)}
        row = self.store.one(
            "SELECT id, subtitle_assumption, allow_v2_replace FROM subscriptions WHERE collection_id=?",
            (c["id"],),
        )
        if not row:
            return c
        return {
            **c,
            "subtitle_assumption": row["subtitle_assumption"] or "hardsub_zh_hans",
            "allow_v2_replace": bool(row["allow_v2_replace"]),
            # 追番下过的每个下载是不是备用字幕组的：主字幕组的版本下好后替换备用版。
            "transfer_roles": transfer_roles(self, row["id"]),
        }

    def compute(self, c):
        from . import archive_scope
        from .media import build_plan
        from .transfers import poll_assets

        config = self._config_for(c)
        transfer_config = config
        if config["mode"] == "live":
            transfer_config = {
                **config,
                "stop_completed": not self.store.one(
                    "SELECT 1 FROM retained_downloads WHERE collection=?", (c["id"],)
                ),
            }
        with self.guard:
            # Polling may start or stop torrents, so it must not overlap a user command.
            if not self.runnable(c["id"]):
                raise Interrupted
            batch = poll_assets(self.folder, transfer_config, c)
        archive_scope.prepare(c, batch)
        assets = batch.get("assets", [])
        enriched = self._with_subscription_meta(c)
        plan = build_plan(self.folder, config, enriched, assets, c["decisions"])
        issues = list(batch.get("issues", []))
        if self._order_conflict(c):
            issues.append(
                {
                    "code": "ORDER_CONFLICT",
                    "message": "该 Plex 库中的同一剧已使用其他集序，请选择独立媒体库或保留既有顺序",
                }
            )
        return config, batch, plan, issues

    def _later_episodes(self, c, batch, rows):
        """Targets of later parts of the season that nothing has been downloaded for yet
        (see `release_seasons.uncollected`); they do not hold the collection open. Any
        download still on its way may be such a part, so nothing is set aside then."""
        from .release_seasons import uncollected

        if c.get("kind", "archive") != "archive" or any(
            t.get("status") not in {"ready", "retiring", "retired"}
            for t in batch.get("transfers") or ()
        ):
            return set()
        numbers = {t["key"]: t.get("episode") for t in c["targets"] if t.get("season")}
        held = {
            numbers.get(row["key"])
            for row in rows
            if row.get("published") or row.get("downloaded") or row.get("covering_transfers")
        }
        later = uncollected(c, held - {None})
        return {key for key, number in numbers.items() if number in later}

    def _record(self, c, batch, plan, issues):
        issues = [*issues, *plan.get("issues", [])]
        for row in plan["rows"]:
            for item in row.get("issues", []):
                issues.append({**item, "key": row["key"]})
        unique = {}
        for i in issues:
            issue = (
                dict(i)
                if isinstance(i, dict)
                else {"code": "REVIEW", "message": str(i)}
            )
            issue["id"] = c["id"] + "." + fingerprint(issue)[:16]
            unique[issue["id"]] = issue
        report = dict(
            progress=plan["progress"],
            rows=plan["rows"],
            extras=plan.get("extras", []),
            videos=plan.get("videos", []),
            issues=list(unique.values()),
            transfers=batch.get("transfers", []),
            plan_version=plan["plan_version"],
        )
        for transfer in report["transfers"]:
            transfer["verified_keys"] = [
                row["key"]
                for row in plan["rows"]
                if transfer["id"] in row.get("covering_transfers", [])
            ]
        report["subtitles_pending"] = [
            row["key"]
            for row in plan["rows"]
            if not (row["subtitle_satisfied"] or row["waived"])
        ]
        if batch.get("scope_candidates"):
            report["scope_candidates"] = batch["scope_candidates"]
        later = self._later_episodes(c, batch, plan["rows"])
        if later:
            report["later"] = sorted(later)
        report["complete"] = (
            not report.get("scope_candidates")
            and bool(plan["rows"])
            and all(row["published"] or row["key"] in later for row in plan["rows"])
            and all(f.get("mode") == "existing" for f in plan["files"])
            and not plan.get("swaps")
            and not plan.get("extra_cleanup")
            and not plan.get("outside_extras")
            and not any(f.get("replaces") for f in plan["files"])
            and not any(
                i.get("code")
                not in {
                    "SUBTITLE_REQUIRED",
                    "SUBTITLE_AUTH",
                    "SUBTITLE_QUOTA",
                    "SUBTITLE_RATE_LIMIT",
                }
                for i in unique.values()
            )
        )
        from .media.ledger import collection_source_tiers

        cfg = self.config()
        known_roots = known_media_roots(cfg)
        report["source_tier"] = collection_source_tiers(
            self.folder, [{**c, "report": report}], roots=known_roots
        ).get(c["id"])
        return report, report["complete"]

    def _manual_plan(self, c):
        from .media.layout_migration import migrate_layout
        from .media.library_roots import ensure_root

        config = self._config_for(c)
        ensure_root(
            self.folder,
            c["library_root"],
            demo=config["mode"] == "demo",
            register=False,
        )
        layout = migrate_layout(self.folder, config, c)
        if layout["count"]:
            # Present old and new paths before changing the names in a preview-only order.
            return (
                config,
                {
                    "layout_changes": layout["files"],
                    "files": [],
                    "issues": [],
                    "plan_version": fingerprint(
                        ["tv-layout", c["library_root"], layout["files"]]
                    ),
                },
                [],
            )
        config, _, plan, issues = self.compute(c)
        return config, plan, issues

    def preview(self, cid):
        with self.working():
            c = self.collection(cid)
            if c["state"] != "active" or c["cancelled"]:
                raise HTTPException(409, "请先恢复片单")
            try:
                _, plan, issues = self._manual_plan(c)
            except Interrupted:
                raise HTTPException(409, "片单状态已变化，请重新预览") from None
            pid = fingerprint([cid, plan["plan_version"], c["decisions"], c["policy"]])
            with self.store.tx() as run:
                run("DELETE FROM plans WHERE collection_id=? AND id<>?", (cid, pid))
                run(
                    "INSERT OR REPLACE INTO plans VALUES(?,?,?,?)",
                    (pid, cid, plan["plan_version"], dump(plan)),
                )
            return {**plan, "id": pid, "issues": [*plan.get("issues", []), *issues]}

    def apply(self, pid, version):
        from .media import apply_plan

        with self.working():
            record = self.store.one("SELECT * FROM plans WHERE id=?", (pid,))
            if not record:
                raise HTTPException(404, "计划不存在")
            c = self.collection(record["collection_id"])
            if c["cancelled"] or c["state"] != "active":
                raise HTTPException(409, "片单已停止跟踪")
            try:
                config, plan, issues = self._manual_plan(c)
            except Interrupted:
                raise HTTPException(409, "片单状态已变化，请重新预览") from None
            current_id = fingerprint(
                [c["id"], plan["plan_version"], c["decisions"], c["policy"]]
            )
            if (
                version != plan["plan_version"]
                or pid != current_id
                or any(i.get("code") == "ORDER_CONFLICT" for i in issues)
            ):
                raise HTTPException(409, "计划或集序已变化，请重新预览")
            if plan.get("layout_changes"):
                from .media.layout_migration import migrate_layout

                layout = migrate_layout(self.folder, config, c, apply=True)
                result = {
                    "renamed": layout["count"],
                    "published": [],
                    "ancillary": [],
                    "issues": [],
                }
            else:
                result = apply_plan(
                    self.folder,
                    config,
                    c,
                    plan,
                    lambda: self.runnable(c["id"]),
                    clock=self.clock,
                )
                self._note_replaced(c, result)
                self._rename_film(c, config)
            self.wake(c["id"])
            return result

    def _note_replaced(self, c, result):
        """Log BD replacements and refresh the collections that lost episodes.

        A WEB release replacing a WEB one is the primary subgroup taking the place of
        another subgroup's episode (a backup one, or the primary before it changed),
        logged on its own."""
        done = result.get("replaced") or []
        if not done:
            return
        swapped = [
            r for r in done if r["key"] != "extras" and r.get("tier") == "web"
        ]
        if swapped:
            files = sum(len(r["removed"]) for r in swapped)
            self.record_activity(
                "group_swapped",
                f"{len(swapped)} 集换成了主字幕组的版本"
                + (f"，删除 {files} 个其他字幕组的旧文件" if files else ""),
                c["id"],
            )
            done = [r for r in done if r not in swapped]
            if not done:
                return
        episodes = [r for r in done if r["key"] != "extras"]
        files = sum(len(r["removed"]) for r in done)
        tiers = sorted({t for r in episodes for t in r.get("from", ())})
        names = {
            "web": "WEB",
            "tv": "TV",
            "bdrip": "BD",
            "remux": "BD Remux",
            "outside": "外部放入的",
        }
        old = "、".join(dict.fromkeys(names.get(t, "旧") for t in tiers)) or "旧"
        parts = []
        if episodes:
            count = "" if c["work"].get("kind") == "movie" else f" {len(episodes)} 集"
            parts.append(f"已用 BD 版替换{count}{old}版本")
        if files:
            parts.append(f"删除 {files} 个旧文件")
        if any(r["key"] == "extras" for r in done):
            parts.append("清理旧版特典")
        self.record_activity("replaced", "，".join(parts), c["id"])
        for other in sorted({x for r in done for x in r.get("collections", ())}):
            if other != c["id"] and self.store.one(
                "SELECT 1 FROM collections WHERE id=?", (other,)
            ):
                self.wake(other)

    def stop_collection(self, cid):
        stamp = self.utcnow()
        with self.guard, self.store.tx() as run:
            if (
                run(
                    "UPDATE collections SET cancelled=1,lease=NULL,lease_until=0,updated=? WHERE id=?",
                    (stamp, cid),
                ).rowcount
                != 1
            ):
                raise HTTPException(404, "片单不存在")
            self.log(run, cid, "cancelled", "已停止应用跟踪", now=stamp)

    def control_download(self, cid, action):
        transitions = {
            "pause": ("pausing", "paused"),
            "resume": ("resuming", "active"),
            "delete": ("deleting", "deleted"),
        }
        pending, final = transitions[action]
        with self.guard:
            row = self.store.one(
                "SELECT state,cancelled,control_note FROM collections WHERE id=?",
                (cid,),
            )
            if not row or (row["state"] == "deleted" and action != "delete"):
                raise HTTPException(404, "找不到片单")
            if action == "resume" and row["cancelled"] and row["state"] != "deleting":
                stamp = self.utcnow()
                with self.store.tx() as run:
                    run(
                        "UPDATE collections SET cancelled=0,failure=NULL,next_run=0,lease=NULL,lease_until=0,updated=? WHERE id=?",
                        (stamp, cid),
                    )
                    self.log(run, cid, "active", "已恢复跟踪", now=stamp)
                self.changed.set()
                row = {**row, "cancelled": 0}
            if row["state"] == final:
                return {"id": cid, "state": final, "note": row["control_note"]}
            if action in {"delete", "pause"}:
                from .transfers.cloud_jobs import LOCKED
                from .transfers.service import list_transfers

                linked = list_transfers(self.folder, self.config(), cid)
                if any(t.get("cloud_phase") in LOCKED for t in linked):
                    raise HTTPException(409, "正在交接文件或等待 qB 校验，请稍后重试")
                if any(
                    t["status"] == "retiring"
                    for t in linked
                ):
                    raise HTTPException(409, "片库正在清理下载源文件，请稍后重试")
            if (
                row["state"] == "deleting"
                and action != "delete"
                or row["cancelled"]
                and action != "delete"
            ):
                raise HTTPException(409, "当前片单不能执行此操作")
            with self.store.tx() as run:
                run(
                    "UPDATE collections SET state=?,control_note='',lease=NULL,lease_until=0,failure=NULL,next_run=0 WHERE id=?",
                    (pending, cid),
                )
            note = self._finish_control(cid, pending)
            return {"id": cid, "state": final, "note": note}

    def _finish_control(self, cid, pending):
        from .transfers import controls
        from .transfers.torrents import TransferError

        try:
            note = controls.apply(self, cid, pending)
        except TransferError as exc:
            with self.store.tx() as run:
                run(
                    "UPDATE collections SET failure=?,next_run=?,lease=NULL,lease_until=0 WHERE id=?",
                    (exc.message, self.now() + 20, cid),
                )
            if exc.field:
                raise
            raise HTTPException(exc.status, exc.message) from None
        state, detail = {
            "pausing": ("paused", "已暂停片单"),
            "resuming": ("active", "已继续片单"),
            "deleting": ("deleted", "已删除下载任务，保留磁盘上的文件"),
        }[pending]
        stamp = self.utcnow()
        with self.store.tx() as run:
            run(
                """UPDATE collections SET state=?,control_note=?,updated=?,next_run=0,lease=NULL,lease_until=0,
                   failure=NULL,
                   identity=CASE WHEN ?='deleted' THEN 'deleted:'||id ELSE identity END,
                   owner_key=CASE WHEN ?='deleted' THEN NULL ELSE owner_key END
                   WHERE id=?""",
                (state, note, stamp, state, state, cid),
            )
            self.log(run, cid, state, "。".join(s for s in (detail, note) if s), now=stamp)
        self.changed.set()
        return note

    def _publish_ready(self, c, config, batch, plan, issues):
        from .media import apply_plan, build_plan

        cid = c["id"]
        preview_only = bool(c["policy"].get("preview"))
        order_conflict = any(i.get("code") == "ORDER_CONFLICT" for i in issues)
        if not preview_only and not order_conflict:
            result = apply_plan(
                self.folder,
                config,
                c,
                plan,
                lambda: self.runnable(cid),
                clock=self.clock,
            )
            if not self.runnable(cid):
                raise Interrupted
            issues.extend(result.get("issues", []))
            self._note_replaced(c, result)
            self._rename_film(c, config)
            self._ask_plex_to_scan(c, config, plan, result)
            if (
                result.get("published")
                or result.get("ancillary")
                or result.get("swapped")
                or result.get("replaced")
            ):
                enriched = self._with_subscription_meta(c)
                plan = build_plan(
                    self.folder, config, enriched, batch.get("assets", []), c["decisions"]
                )
        report, done = self._record(c, batch, plan, issues)
        if config["mode"] == "live":
            from .media.fonts import collect
            from .media.retirement import process, restore_report

            assets = batch.get("assets", [])
            restore_report(self.folder, cid, report)
            fonts = None
            if not order_conflict and (report["complete"] or not preview_only):
                fonts = collect(self.folder, config, c, assets)
                if fonts["covered"] or fonts["problems"]:
                    report["fonts"] = {
                        "files": len(fonts["outputs"]),
                        "problems": fonts["problems"],
                    }
                if fonts["added"]:
                    self.record_activity(
                        "fonts", f"已收集 {fonts['added']} 个字体到字体目录", cid
                    )
            with self.guard:
                # Removing sources must not overlap pausing, deleting or a new download.
                if not self.runnable(cid):
                    raise Interrupted
                cleanup = process(self, config, c, assets, plan, report, fonts)
            if cleanup:
                report["source_cleanup"] = cleanup
            done = report["complete"]
        return report, done

    def _fill_from_plex(self, c, batch, report):
        """Register in place the episodes Plex already has and this order has no file for
        (see `plex_import.fill`). Returns whether any were registered."""
        try:
            return self._plex_fill(c, batch, report)
        except Exception:  # A hint from Plex must never undo a finished publish.
            log.exception("未能登记 Plex 里已有的集")
            return False

    def _plex_fill(self, c, batch, report):
        from . import plex
        from .media import MediaError
        from .plex_import import _span, fill

        cid = c["id"]
        missing = sorted(
            row["key"]
            for row in report["rows"]
            if not (row.get("published") or row.get("downloaded") or row.get("covering_transfers"))
        )
        # A download still running may bring these episodes itself; a preview order
        # writes nothing until the user confirms.
        if (
            not missing
            or c["policy"].get("preview")
            or any(
                t.get("status") not in {"ready", "retiring", "retired"}
                for t in batch.get("transfers") or ()
            )
        ):
            self._plex_filled.pop(cid, None)
            return False
        config = self.config()
        if not config.get("plex_url"):
            return False
        status, _ = plex.snapshot(self.folder, config, activity=self.record_activity)
        if status.get("state") != "ready":
            return False
        # Each Plex snapshot is read once per set of missing episodes: an order whose
        # last episodes never come is planned again every few seconds.
        seen = (status.get("updated"), tuple(missing))
        last = self._plex_filled.get(cid)
        if last and last[:2] == seen:
            return False
        with self.guard:
            if not self.runnable(cid):
                return False
            try:
                added, reason = fill(self, c, missing)
            except MediaError as exc:
                added, reason = [], exc.message
        told = last[2] if last else ""
        self._plex_filled[cid] = (*seen, reason)
        if added:
            detail = f"Plex 里已有 {_span(added)}，原样登记进片单，文件保持原样"
            if reason:
                detail += f"；{reason}"
            self.record_activity("adopted", detail, cid)
        elif reason and reason != told:
            self.record_activity("adopted", f"Plex 里已有的集没有登记：{reason}", cid)
        return bool(added)

    def _ask_plex_to_scan(self, c, config, plan, result):
        """Hand the work folders this publish wrote to or deleted from to Plex."""
        try:
            self._plex_scan_folders(c, config, plan, result)
        except Exception:  # A hint to Plex must never undo a finished publish.
            log.exception("未能安排 Plex 扫描")

    def _plex_scan_folders(self, c, config, plan, result):
        from . import plex
        from .media.publish import library_root

        # Each pass applies the plan again; files that were already in place are no news
        # to Plex. Asking anyway would scan the library every few seconds while a season
        # downloads, and every scan is followed by a full read of the library.
        written = set(result.get("written") or ())
        swapped = set(result.get("swapped") or ())
        paths = [f["destination"] for f in plan.get("files") or () if f["key"] in written]
        paths += [
            s["destination"] for s in plan.get("swaps") or () if s.get("key") in swapped
        ]
        for entry in result.get("replaced") or ():
            paths.extend(entry.get("removed") or ())
        if not paths:
            return
        settings = self.config()
        roots = {library_root(config, c)}
        for name in ("tv_root", "movie_root", "tracking_root"):
            if settings.get(name):
                roots.add(Path(settings[name]).resolve())
        folders = set()
        for raw in paths:
            path = Path(raw)
            for root in sorted(roots, key=lambda r: len(r.parts), reverse=True):
                if path.is_relative_to(root):
                    rel = path.relative_to(root)
                    # The work's own folder: the season, its extras and any deleted
                    # old versions all sit under it.
                    folders.add(str(root / rel.parts[0]) if len(rel.parts) > 1 else str(root))
                    break
        plex.request_scan(self.folder, settings, sorted(folders), self.record_activity)

    def refresh(self, cid, token):
        try:
            self._refresh(cid, token)
        except Interrupted:
            pass  # The command that changed the state has already released the lease.

    def _refresh(self, cid, token):
        from .media import MediaError, search_online
        from .media.layout_migration import migrate_layout
        from .media.library_roots import ensure_root

        with self.work:
            with self.guard:
                c = self.collection(cid)
                previous_report = c["report"]
                if c["state"] in {"pausing", "resuming", "deleting"}:
                    self._finish_control(cid, c["state"])
                    return
                if c["cancelled"] or c["state"] != "active":
                    return
            try:
                if self._resume_relocation(c):
                    # Finished an interrupted move to another library folder (see relocate).
                    c = self.collection(cid)
                preview_only = bool(c["policy"].get("preview"))
                config = self._config_for(c)
                # Check the volume first: on an unmounted library every published file
                # looks missing, and the last verified report must not be overwritten.
                ensure_root(
                    self.folder,
                    c["library_root"],
                    demo=config["mode"] == "demo",
                    register=False,
                )
                self._follow_film(c, config)
                if not preview_only:
                    self._reunite_film(c, config)
                    self._rename_film(c, config)
                layout = migrate_layout(self.folder, config, c, apply=not preview_only)
                if layout.get("resumed_previous") and not preview_only:
                    # Finish an interrupted earlier upgrade before planning the season extras.
                    layout = migrate_layout(self.folder, config, c, apply=True)
                if layout["count"] and preview_only:
                    raise MediaError(
                        "LAYOUT_PREVIEW",
                        f"有 {layout['count']} 个已入库文件可更新命名，请在入库预览中确认。",
                    )
            except MediaError as exc:
                # Keep the last verified rows visible and withhold new writes until the
                # existing files can be reconciled without a collision.
                issue = exc.issue(
                    stage="storage" if exc.code == "LIBRARY_UNMOUNTED" else "layout"
                )
                issue["id"] = cid + "." + fingerprint(issue)[:16]
                other = [
                    i
                    for i in previous_report.get("issues", [])
                    if i.get("stage") not in {"layout", "storage"}
                ]
                report = {
                    **previous_report,
                    "complete": False,
                    "issues": [*other, issue],
                }
                with self.store.tx() as run:
                    updated = run(
                        "UPDATE collections SET report=?,updated=?,failure=NULL,next_run=?,lease=NULL,lease_until=0 WHERE id=? AND lease=?",
                        (dump(report), self.utcnow(), self.now() + 60, cid, token),
                    )
                    if updated.rowcount and issue not in previous_report.get(
                        "issues", []
                    ):
                        self.log(run, cid, "issue", exc.message, now=self.utcnow())
                return
            config, batch, plan, issues = self.compute(c)
            report, done = self._publish_ready(c, config, batch, plan, issues)
            is_tracking = c.get("kind") == "tracking"
            needs_search = any(
                r.get("source")
                and not (is_tracking and r.get("tier") == "web")
                and not (r["subtitle_satisfied"] or r["waived"])
                for r in report["rows"]
            )
            needs_search = needs_search and (
                config["mode"] == "demo" or bool(config.get("opensubtitles_key"))
            )
            if needs_search and dump(report) != dump(previous_report):
                # Publish playable episodes and expose progress before contacting subtitle providers.
                with self.store.tx() as run:
                    run(
                        "UPDATE collections SET report=?,updated=? WHERE id=? AND lease=?",
                        (dump(report), self.utcnow(), cid, token),
                    )
        if needs_search:
            from .media.network import online_routes

            with online_routes(config):
                found = search_online(
                    self.folder,
                    config,
                    c,
                    [a for a in batch.get("assets", []) if Path(a["path"]).is_file()],
                    c["decisions"],
                )
        with self.work:
            if needs_search:
                row = self.store.one("SELECT * FROM collections WHERE id=?", (cid,))
                if not row or row["state"] != "active" or row["cancelled"]:
                    return
                c = self.from_row(row)
                try:
                    ensure_root(
                        self.folder,
                        c["library_root"],
                        demo=self._config_for(c)["mode"] == "demo",
                        register=False,
                    )
                except MediaError as exc:
                    issue = exc.issue(stage="storage")
                    issue["id"] = cid + "." + fingerprint(issue)[:16]
                    other = [
                        i
                        for i in previous_report.get("issues", [])
                        if i.get("stage") != "storage"
                    ]
                    preserved = {
                        **previous_report,
                        "complete": False,
                        "issues": [*other, issue],
                    }
                    with self.store.tx() as run:
                        run(
                            "UPDATE collections SET report=?,updated=?,failure=NULL,next_run=?,lease=NULL,lease_until=0 WHERE id=? AND lease=?",
                            (dump(preserved), self.utcnow(), self.now() + 60, cid, token),
                        )
                    return
                config, batch, plan, issues = self.compute(c)
                issues.extend(found.get("issues", []))
                report, done = self._publish_ready(c, config, batch, plan, issues)
            filled = self._fill_from_plex(c, batch, report)
            next_run = None
            if filled:
                next_run = self.now()  # Plan again at once with the episodes just registered.
            elif c.get("kind") == "tracking" and waits_for_rss(report, needs_search):
                # Counting finished downloads and unaired episodes, the rules below
                # took a mid-season subscription for a running download and checked
                # it every 5 seconds until the season ended.
                next_run = UNTIL_WOKEN
            else:
                if done and (report.get("source_cleanup") or {}).get("status") in {
                    "completed",
                    "legacy",
                }:
                    delay = 1800  # Only watches for library files that disappear later.
                elif done and not batch.get("transfers"):
                    # Complete with nothing downloading, as adopted Plex seasons are from
                    # the start. A library of several thousand such episodes re-probed
                    # every five minutes would never let the disks rest.
                    delay = SETTLED_REFRESH
                elif done or not batch.get("transfers"):
                    delay = 300
                elif report["progress"]["downloaded"] == report["progress"]["total"]:
                    delay = 60
                else:
                    delay = 5 if config["mode"] == "live" else 2
            next_lifecycle = c.get("lifecycle", "collecting")
            if c.get("kind", "archive") == "archive" and next_lifecycle in {
                "collecting",
                "archived",
            }:
                next_lifecycle = "archived" if done else "collecting"
            quiet = (
                not filled
                and next_lifecycle == c.get("lifecycle")
                and dump(report) == dump(previous_report)
            )
            if next_run is None:
                moving = any(
                    t.get("status") not in _SETTLED_TRANSFERS for t in batch.get("transfers") or ()
                )
                next_run = self.now() + self._pace(cid, delay, quiet, moving)
            else:
                self._quiet.pop(cid, None)
            with self.store.tx() as run:
                if quiet:
                    # Nothing to show: leave the report, and the time it last changed, alone.
                    run(
                        """UPDATE collections SET failure=NULL,
                           next_run=CASE WHEN next_run=0 THEN 0 ELSE ? END,lease=NULL,
                           lease_until=0 WHERE id=? AND lease=?""",
                        (next_run, cid, token),
                    )
                    return
                updated = run(
                    """UPDATE collections SET report=?,lifecycle=?,updated=?,failure=NULL,
                       next_run=CASE WHEN next_run=0 THEN 0 ELSE ? END,lease=NULL,
                       lease_until=0 WHERE id=? AND lease=?""",
                    (
                        dump(report),
                        next_lifecycle,
                        self.utcnow(),
                        next_run,
                        cid,
                        token,
                    ),
                )
                if updated.rowcount:
                    log_changes(self.log, run, cid, previous_report, report)

    def _pace(self, cid, delay, quiet, moving):
        """Seconds until the next pass of an order. A pass that changed nothing waits twice as
        long as the one before, up to half an hour; a running download is still looked at
        every minute, since its progress comes from these passes. Any change, or the user
        waking the order, starts again from `delay`.

        An order that is not complete and has nothing on its way (the last episodes of a
        season pack nobody is downloading, a season pack waiting to be confirmed) used to be
        planned again every five seconds: the downloader asked, every file looked at and the
        whole report written back, around the clock, with nothing ever changing.
        """
        cap = QUIET_DOWNLOAD if moving else QUIET_REFRESH
        if not quiet or delay >= cap:
            self._quiet.pop(cid, None)
            return delay
        delay = min(cap, max(delay, 2 * self._quiet.get(cid, 0)))
        self._quiet[cid] = delay
        return delay

    def _claim(self, token):
        now = self.now()
        with self.store.tx() as run:
            due = run(
                """SELECT id,next_run FROM collections WHERE ((NOT cancelled AND state='active')
                OR state IN ('pausing','resuming','deleting')) AND next_run<=? AND lease_until<?
                ORDER BY next_run LIMIT 1""",
                (now, now),
            ).first()
            if due is None:
                return None
            run(
                "UPDATE collections SET lease=?,lease_until=?,next_run=-1 WHERE id=?",
                (token, now + 120, due[0]),
            )
        if due[1] <= 0:
            self._quiet.pop(due[0], None)  # Woken (see `wake`): start again from the shortest wait.
        return due[0]

    def _work_once(self):
        """Process one due order. Returns whether there was anything to do."""
        token = uuid.uuid4().hex
        cid = self._claim(token)
        if not cid:
            return False
        try:
            self.refresh(cid, token)
        except Exception as exc:
            # Only domain codes and exception types are safe to persist; network exceptions can contain tokens.
            reason = getattr(exc, "code", None) or type(exc).__name__
            with self.store.tx() as run:
                previous_failure = run(
                    "SELECT failure FROM collections WHERE id=? AND lease=?",
                    (cid, token),
                ).scalar()
                updated = run(
                    "UPDATE collections SET failure=?,next_run=?,lease=NULL,lease_until=0 WHERE id=? AND lease=?",
                    (str(reason), self.now() + 20, cid, token),
                )
                if updated.rowcount and previous_failure != str(reason):
                    self.log(
                        run,
                        cid,
                        "worker_error",
                        "后台处理未完成，稍后会重试",
                        now=self.utcnow(),
                    )
        return True

    def _maintain(self):
        if self.clock.monotonic() < self.maintained:
            return
        from .maintenance import prune

        prune(self.folder, self.store, self.default["mode"])
        self.maintained = self.clock.monotonic() + 24 * 3600

    def _season_end(self):
        """Hand one finished subscription to 季度完结处理 when it is due (at most every 10 minutes)."""
        if self.clock.monotonic() < self.season_checked:
            return False
        from .tracking import season_end

        try:
            done = season_end.step(self)
        except Exception as exc:
            log.error("季度完结处理检查失败：%s", type(exc).__name__)
            done = False
        if not done:
            self.season_checked = self.clock.monotonic() + SEASON_END_INTERVAL
        return done

    def _step(self):
        busy = self._work_once() or self._season_end()
        if not busy:
            self._maintain()
        return 0 if busy else 0.6

    def _failure_delay(self, failures):
        # A locked or full database must not end the only worker thread. The
        # order stays leased for at most two minutes and is then retried.
        return min(30, 2 * failures)

    def _before_start(self):
        try:
            from .media.supersede import recover_pending_swaps

            recover_pending_swaps(self.folder, clock=self.clock)
        except Exception as exc:
            log.error("启动恢复未完成洗集事务失败：%s", type(exc).__name__)
        try:
            self.record_activity("startup", "片库已启动，开始检查下载任务")
        except Exception as exc:
            log.error("无法写入启动记录：%s", type(exc).__name__)

    def close(self, timeout=None):
        # 线程真的停了才释放数据库连接；还在处理文件时交给进程退出收尾。
        if super().close(timeout):
            self.store.engine.dispose()
