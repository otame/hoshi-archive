"""片单的文件在媒体库里的位置：搬到另一个库目录、电影跟着原来或人工移动的文件夹走、改文件名。"""

import logging
from pathlib import Path

from .. import uncounted
from ..storage import compute_collection_identity, compute_owner_key, json_dict

log = logging.getLogger(__package__)  # 日志来源保持「backend.library」


class Folders:
    def relocate(self, cid, new_root):
        """Move a single-season collection's files into another library folder.

        Used when a finished subscription leaves 追番目录 for the TV library. Raises
        MediaError (codes in media.relocation.BUSY_CODES pass by themselves). Returns
        what media.relocation.relocate did.
        """
        from ..media import MediaError, relocation

        with self.work:
            c = self.collection(cid)
            config = self.config()
            if relocation.pending(self.folder, cid) is None:
                new = Path(new_root).resolve()
                owner = compute_owner_key(new, c["work"], c["order"], uncounted.whole(c))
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
        from ..media import relocation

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
        from .. import plex
        from ..media import MediaError, relocation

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
        from ..media import relocation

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
        from .. import plex
        from ..media import MediaError, relocation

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
            other = json_dict(row["work"])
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
            owner = compute_owner_key(text, c["work"], c["order"], uncounted.whole(c))
            if run(
                "SELECT 1 FROM collections WHERE owner_key=? AND id<>? AND state<>'deleted'",
                (owner, cid),
            ).first():
                owner = None
            identity = compute_collection_identity(
                text, c["work"], c["order"], uncounted.whole(c), c["policy"]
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
