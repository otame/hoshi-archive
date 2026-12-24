"""The plan a user confirmed for an order that is written only after a preview.

Large files are prepared after the confirmation, so the plan is made again before each file
gets its place. The confirmation covers what was on the screen and nothing else: as soon as
something still to be written differs, it no longer counts and a new preview is needed.
"""

import json

from .core import token
from .replace import season_of
from .subtitles import database


def _open_groups(plan):
    """The files of the plan by item, for every item that is not in the library yet."""
    groups = {}
    for f in plan["files"]:
        groups.setdefault(str(f["key"]), []).append(f)
    return {
        key: files
        for key, files in groups.items()
        if any(
            f.get("mode") != "existing"
            or f.get("replaces") or f.get("replace_owned") or f.get("supersedes")
            for f in files
        )
    }


def _written(files):
    return sorted(
        token([f["source"], f["destination"], f["stamp"], f["kind"], f.get("audio")])
        for f in files
    )


def _removed(files):
    """What publishing these files takes away: old versions, own subtitles, a prior video."""
    taken = set()
    for f in files:
        if f.get("replace_owned"):
            taken.add(token(["owned", f["destination"]]))
        taken.update(token(["owned", o["path"]]) for o in f.get("supersedes") or ())
        if f.get("prior_video"):
            taken.add(token(["prior", f["prior_video"]]))
        for old in f.get("replaces") or ():
            identities = old.get("identities") or {}
            taken.update(token([old["version"], p, identities.get(p)]) for p in old["files"])
    return taken


def _swaps(plan):
    return {
        str(s["key"]): token(
            [s.get("from_version"), s["source"], s["destination"], s["stamp"], s.get("new_revision")]
        )
        for s in plan.get("swaps") or ()
    }


def _cleanup(plan):
    releases = {token(list(r)) for r in plan.get("extra_cleanup") or ()}
    files = {p for e in plan.get("outside_extras") or () for p in e["files"]}
    return releases, files


def _content(plan):
    releases, outside = _cleanup(plan)
    # Extras of an old release go once its last episode is replaced, which the plan only
    # lists after that has happened.
    releases |= {
        token([old["collection"], old["transfer_id"], season_of(old["target"])])
        for f in plan["files"]
        for old in f.get("replaces") or ()
        if old.get("collection") and old.get("transfer_id")
    }
    return {
        "settings": plan["settings_stamp"],
        "decisions": plan["decision_stamp"],
        "groups": {
            key: {"written": _written(files), "removed": sorted(_removed(files))}
            for key, files in _open_groups(plan).items()
        },
        "swaps": _swaps(plan),
        "releases": sorted(releases),
        "outside": sorted(outside),
        "outside_stamps": _outside_stamps(plan),
    }


def _outside_stamps(plan):
    return {p: s for e in plan.get("outside_extras") or () for p, s in e.get("stamps", {}).items()}


def _covers(content, plan):
    """Whether everything the plan still does was confirmed, and nothing confirmed is gone."""
    if [content["settings"], content["decisions"]] != [plan["settings_stamp"], plan["decision_stamp"]]:
        return False
    present = {str(f["key"]) for f in plan["files"]}
    if set(content["groups"]) - present:
        return False
    for key, files in _open_groups(plan).items():
        known = content["groups"].get(key)
        if (
            known is None
            or known["written"] != _written(files)
            or not _removed(files) <= set(known["removed"])
        ):
            return False
    if any(content["swaps"].get(key) != swap for key, swap in _swaps(plan).items()):
        return False
    known = content.get("outside_stamps") or {}
    if any(known.get(p, s) != s for p, s in _outside_stamps(plan).items()):
        return False
    releases, outside = _cleanup(plan)
    return releases <= set(content["releases"]) and outside <= set(content["outside"])


def finished(plan):
    return not (
        _open_groups(plan)
        or plan.get("swaps")
        or plan.get("extra_cleanup")
        or plan.get("outside_extras")
    )


def confirm(data_dir, cid, plan):
    with database(data_dir) as db:
        db.execute(
            "INSERT OR REPLACE INTO approvals(collection,content) VALUES(?,?)",
            (str(cid), json.dumps(_content(plan))),
        )


def withdraw(data_dir, cid):
    with database(data_dir) as db:
        if db.execute("SELECT 1 FROM approvals WHERE collection=?", (str(cid),)).fetchone():
            db.execute("DELETE FROM approvals WHERE collection=?", (str(cid),))


def active(data_dir):
    """Orders with a confirmed plan that is still being written."""
    with database(data_dir) as db:
        return {
            r["collection"]
            for r in db.execute("SELECT collection FROM approvals WHERE state='active'")
        }


def check(data_dir, cid, plan):
    """`active` when this plan may be written, `stale` when it changed after the user
    confirmed it, None without a confirmation."""
    with database(data_dir) as db:
        row = db.execute(
            "SELECT content,state FROM approvals WHERE collection=?", (str(cid),)
        ).fetchone()
        if row is None:
            return None
        if row["state"] == "active" and not _covers(json.loads(row["content"]), plan):
            # Stays out of force even if the old plan should come back.
            db.execute("UPDATE approvals SET state='stale' WHERE collection=?", (str(cid),))
            return "stale"
        return row["state"]
