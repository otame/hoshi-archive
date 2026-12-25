import json
import re
from pathlib import Path

from ..db import add_column_if_missing, transaction, transfer_path

_TRANSFER_BASE_SCHEMA = """
    CREATE TABLE IF NOT EXISTS searches(id TEXT PRIMARY KEY, collection TEXT, queries TEXT, created REAL);
    CREATE INDEX IF NOT EXISTS idx_search_collection ON searches(collection);
    CREATE TABLE IF NOT EXISTS work_search_scopes(id TEXT PRIMARY KEY,selection TEXT,created REAL);
    CREATE TABLE IF NOT EXISTS results(search_id TEXT,source TEXT,items TEXT,status TEXT,message TEXT,page INTEGER,has_more INTEGER,busy INTEGER,
                                       PRIMARY KEY(search_id,source));
    CREATE TABLE IF NOT EXISTS transfers(id TEXT PRIMARY KEY,title TEXT,source TEXT,scope TEXT,client TEXT,hashes TEXT,tag TEXT,
        status TEXT,message TEXT,progress REAL,raw BLOB,magnet TEXT,recipe TEXT,remote_hash TEXT);
    CREATE TABLE IF NOT EXISTS identities(client TEXT,hash TEXT,transfer_id TEXT,PRIMARY KEY(client,hash));
    CREATE TABLE IF NOT EXISTS links(collection TEXT,transfer_id TEXT,PRIMARY KEY(collection,transfer_id));
    CREATE TABLE IF NOT EXISTS intents(collection TEXT,key TEXT,signature TEXT,transfer_id TEXT,PRIMARY KEY(collection,key));
    CREATE TABLE IF NOT EXISTS transfer_stats(transfer_id TEXT PRIMARY KEY, completed INTEGER, total INTEGER);
    CREATE TABLE IF NOT EXISTS controlled_stops(transfer_id TEXT PRIMARY KEY);
    CREATE TABLE IF NOT EXISTS season_pack_links(collection TEXT, transfer_id TEXT, selection TEXT NOT NULL,
        confirmed INTEGER NOT NULL, PRIMARY KEY(collection,transfer_id));
    CREATE TABLE IF NOT EXISTS season_metadata_holds(transfer_id TEXT PRIMARY KEY);
"""


def _migrate_transfer_v5(conn):
    add_column_if_missing(conn, "transfers", "tier", "TEXT NOT NULL DEFAULT 'unknown'")
    add_column_if_missing(
        conn, "transfers", "retention_mode", "TEXT NOT NULL DEFAULT 'retire_on_publish'"
    )
    add_column_if_missing(conn, "transfers", "seed_ratio", "REAL NOT NULL DEFAULT 0")
    add_column_if_missing(conn, "transfers", "seed_hours", "INTEGER NOT NULL DEFAULT 0")
    add_column_if_missing(conn, "transfers", "qb_category", "TEXT NOT NULL DEFAULT ''")
    add_column_if_missing(conn, "links", "role", "TEXT NOT NULL DEFAULT 'pack'")
    add_column_if_missing(conn, "links", "target_keys", "TEXT NOT NULL DEFAULT '[]'")


def _migrate_transfer_v6(conn):
    add_column_if_missing(conn, "transfers", "revision", "INTEGER NOT NULL DEFAULT 1")
    add_column_if_missing(conn, "transfers", "release_group", "TEXT NOT NULL DEFAULT ''")
    add_column_if_missing(conn, "links", "episode_offset", "INTEGER NOT NULL DEFAULT 0")


def _migrate_transfer_v7(conn):
    """Retire legacy per-collection role='upgrade' links without harming valid pack/episode links."""
    cols = {
        row[1]
        for row in conn.execute("PRAGMA table_info(links)").fetchall()
    }
    if "role" not in cols:
        return
    upgrade_links = conn.execute(
        "SELECT collection, transfer_id FROM links WHERE role='upgrade'"
    ).fetchall()
    if not upgrade_links:
        return
    affected_tids: set[str] = set()
    for row in upgrade_links:
        cid, tid = row["collection"], row["transfer_id"]
        affected_tids.add(tid)
        conn.execute(
            "DELETE FROM links WHERE collection=? AND transfer_id=? AND role='upgrade'",
            (cid, tid),
        )
        conn.execute(
            "DELETE FROM season_pack_links WHERE collection=? AND transfer_id=?",
            (cid, tid),
        )
        conn.execute(
            "DELETE FROM intents WHERE collection=? AND transfer_id=?",
            (cid, tid),
        )
    for tid in affected_tids:
        remaining = conn.execute(
            "SELECT COUNT(*) FROM links WHERE transfer_id=?", (tid,)
        ).fetchone()[0]
        if remaining == 0:
            conn.execute(
                """UPDATE transfers
                   SET status='retired', message='已停用旧自动 BD 洗版任务'
                   WHERE id=? AND status<>'retired'""",
                (tid,),
            )
            for table in ("identities", "season_metadata_holds", "controlled_stops"):
                conn.execute(f"DELETE FROM {table} WHERE transfer_id=?", (tid,))


def _migrate_transfer_v8(conn):
    """When a torrent was handed to the downloader, which lists it only a moment later."""
    add_column_if_missing(conn, "transfers", "submitted", "REAL NOT NULL DEFAULT 0")


def _migrate_transfer_v9(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS cloud_jobs(
        transfer_id TEXT PRIMARY KEY, kind TEXT NOT NULL, account TEXT NOT NULL,
        folder TEXT NOT NULL, root TEXT NOT NULL, btih TEXT NOT NULL,
        phase TEXT NOT NULL DEFAULT 'queued', message TEXT NOT NULL DEFAULT '',
        cloud_progress REAL NOT NULL DEFAULT 0, done INTEGER NOT NULL DEFAULT 0,
        total INTEGER NOT NULL DEFAULT 0, manifest TEXT NOT NULL DEFAULT '[]',
        journal TEXT NOT NULL DEFAULT '[]', submitted REAL NOT NULL DEFAULT 0,
        due REAL NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0)""")


def _migrate_transfer_v10(conn):
    """OpenList task ID. account holds the id of the OpenList connection, not a 115 account."""
    add_column_if_missing(conn, "cloud_jobs", "remote_id", "TEXT NOT NULL DEFAULT ''")


def _migrate_transfer_v11(conn):
    """一份下载器观测，按关联保存核对结论。通知与产生它的写入共用事务。"""
    conn.execute("CREATE INDEX IF NOT EXISTS links_by_task ON links(transfer_id)")
    conn.execute("""CREATE TABLE transfer_observations(
        transfer_id TEXT PRIMARY KEY, observed REAL, info TEXT NOT NULL DEFAULT '{}',
        sync_error TEXT, manifest TEXT NOT NULL DEFAULT '[]', version TEXT,
        review_due REAL NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0,
        requested REAL, action TEXT)""")
    conn.execute("""CREATE TABLE transfer_reviews(
        collection TEXT, transfer_id TEXT, fingerprint TEXT NOT NULL, issue TEXT,
        specials INTEGER NOT NULL, PRIMARY KEY(collection,transfer_id))""")
    conn.execute("""CREATE TABLE transfer_events(
        seq INTEGER PRIMARY KEY AUTOINCREMENT, collection TEXT NOT NULL, transfer_id TEXT NOT NULL,
        kind TEXT NOT NULL, status TEXT, message TEXT, media INTEGER NOT NULL DEFAULT 0,
        created REAL NOT NULL DEFAULT ((julianday('now')-2440587.5)*86400))""")
    conn.execute("""CREATE TRIGGER transfer_status AFTER UPDATE OF status ON transfers
        WHEN NEW.status IS NOT OLD.status BEGIN
            INSERT INTO transfer_events(collection,transfer_id,kind,status,message,media)
            SELECT collection,NEW.id,'status',NEW.status,NEW.message,
                   OLD.status='ready' OR NEW.status IN ('retired','retiring')
            FROM links WHERE transfer_id=NEW.id;
        END""")
    # 删除最后一条关联也必须唤醒原片单。更换关联或确认整季立即使旧核对失效。
    for name, change, ref, condition in (
        ("linked", "INSERT ON links", "NEW", ""),
        ("unlinked", "DELETE ON links", "OLD", ""),
        ("selection", "UPDATE ON links", "NEW", ""),
        ("pack_added", "INSERT ON season_pack_links", "NEW", ""),
        ("pack_changed", "UPDATE ON season_pack_links", "NEW",
         "WHEN NEW.confirmed<>OLD.confirmed OR NEW.selection<>OLD.selection"),
    ):
        conn.execute(f"""CREATE TRIGGER {name} AFTER {change} {condition} BEGIN
            DELETE FROM transfer_reviews WHERE transfer_id={ref}.transfer_id
                AND collection={ref}.collection;
            UPDATE transfer_observations SET review_due=0,action=NULL
                WHERE transfer_id={ref}.transfer_id;
            INSERT INTO transfer_events(collection,transfer_id,kind,media)
                VALUES({ref}.collection,{ref}.transfer_id,'input',1);
        END""")
    for name, change in (
        ("forgotten", "DELETE ON transfers"),
        ("reassigned", "UPDATE OF client ON transfers WHEN OLD.client<>NEW.client"),
    ):
        conn.execute(f"""CREATE TRIGGER {name} AFTER {change} BEGIN
            DELETE FROM transfer_observations WHERE transfer_id=OLD.id;
            DELETE FROM transfer_reviews WHERE transfer_id=OLD.id;
        END""")


def _migrate_transfer_v12(conn):
    """恢复旧队列漏发的入库请求，保留原有关联、暂扣和主动暂停。"""
    conn.execute("CREATE TABLE pending_removals(transfer_id TEXT PRIMARY KEY)")
    add_column_if_missing(conn, "cloud_jobs", "verify_local", "INTEGER NOT NULL DEFAULT 0")
    add_column_if_missing(conn, "transfer_observations", "stop_due", "REAL NOT NULL DEFAULT 0")
    add_column_if_missing(conn, "transfer_observations", "stop_attempts", "INTEGER NOT NULL DEFAULT 0")
    conn.execute("DROP TRIGGER transfer_status")
    conn.execute("""CREATE TRIGGER transfer_status AFTER UPDATE OF status ON transfers
        WHEN NEW.status IS NOT OLD.status BEGIN
            INSERT INTO transfer_events(collection,transfer_id,kind,status,message,media)
            SELECT collection,NEW.id,'status',NEW.status,NEW.message,
                   OLD.status IN ('ready','blocked','conflict','rejected','uncertain')
                   OR NEW.status IN ('retired','retiring','blocked','conflict','rejected','uncertain')
            FROM links WHERE transfer_id=NEW.id;
        END""")
    # v11 进入校验时未撤销 ready 的核对结果，重新就绪时可能没有第二次通知。
    conn.execute("""DELETE FROM transfer_reviews WHERE transfer_id IN
                    (SELECT id FROM transfers WHERE status='checking')""")
    conn.execute("""INSERT INTO transfer_events(collection,transfer_id,kind,media)
        SELECT l.collection,t.id,'input',1 FROM transfers t JOIN links l ON l.transfer_id=t.id
        WHERE t.status IN ('ready','checking','blocked','conflict','rejected','uncertain')""")


def _migrate_transfer_v13(conn):
    """115 任务失败在哪一步、收发了多少字节，以及被 qB 校验否定过的文件清单。"""
    add_column_if_missing(conn, "cloud_jobs", "failure", "TEXT NOT NULL DEFAULT ''")
    add_column_if_missing(conn, "cloud_jobs", "rejected", "TEXT NOT NULL DEFAULT ''")


def _migrate_transfer_v14(conn):
    """为下载轮询、核对、归属校验和云下载队列补充热路径索引。"""
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_transfers_active ON transfers(status, client) "
        "WHERE status NOT IN ('retired','retiring')"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_obs_action ON transfer_observations(action) "
        "WHERE action IS NOT NULL"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_obs_review_due ON transfer_observations(review_due)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_reviews_task ON transfer_reviews(transfer_id)"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS ix_identities_hash ON identities(hash)")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_identities_task ON identities(transfer_id)")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_cloud_jobs_active ON cloud_jobs(due, phase) "
        "WHERE phase NOT IN ('failed','ready','cancelled','review')"
    )


def pending_events(root, mode, limit=256):
    with db(root, mode) as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM transfer_events ORDER BY seq LIMIT ?", (limit,)
        )]


def ack_events(root, mode, seq):
    """单一接收者按序提交后确认，不能吞掉投递期间追加的事件。"""
    with db(root, mode) as conn:
        conn.execute("DELETE FROM transfer_events WHERE seq<=?", (seq,))


def db(data_dir, mode="demo"):
    """下载库上的一次事务（见 backend.db.transaction）。"""
    folder = Path(data_dir)
    folder.mkdir(parents=True, exist_ok=True)
    return transaction(
        transfer_path(folder, mode),
        _TRANSFER_BASE_SCHEMA,
        {
            5: _migrate_transfer_v5,
            6: _migrate_transfer_v6,
            7: _migrate_transfer_v7,
            8: _migrate_transfer_v8,
            9: _migrate_transfer_v9,
            10: _migrate_transfer_v10,
            11: _migrate_transfer_v11,
            12: _migrate_transfer_v12,
            13: _migrate_transfer_v13,
            14: _migrate_transfer_v14,
        },
        base_version=4,
        timeout=20,
    )


def dumps(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def load(s):
    return json.loads(s)


PUBLIC_SOURCES = ("nyaa", "dmhy", "mikan", "manual")


def v1_hash(hashes):
    matches = [h for h in hashes if re.fullmatch("[0-9a-f]{40}", h)]
    return matches[0] if len(matches) == 1 else None


def awaiting_episode_metadata(row):
    """WEB 散集可以先登记加速，拿到 qB 清单后才能提交到 115。"""
    return (
        row["link_role"] == "episode"
        and row["tier"] == "web"
        and row["status"] in ("queued", "submitting", "metadata")
    )


def boost_waits(row):
    """还没核对完清单，但可以先登记加速的单集。清单核对与下载器同步各自运行，
    暂扣中的单集可能已经显示为下载中或已暂停。"""
    return awaiting_episode_metadata(row) or bool(
        row["held"]
        and row["link_role"] == "episode"
        and not row["review_issue"]
        and row["status"] in ("downloading", "paused_remote")
    )


def accelerable(row):
    """Public qB task eligible for a boost. Needs the cloud_jobs join.

    Mirrors what `acceleration._eligible` accepts: a held download has no reviewed file
    list yet, and only a single episode may queue for a boost while it waits for one."""
    return (
        row["scope"] == "public"
        and row["source"] in PUBLIC_SOURCES
        and row["link_role"] in ("pack", "episode")
        and (boost_waits(row) or (row["status"] == "downloading" and not row["held"]))
        and row["cloud_kind"] != "direct"
        and v1_hash(load(row["hashes"])) is not None
    )


def boostable(row):
    """Accelerable, and no 115 boost is running for it now."""
    return accelerable(row) and row["cloud_phase"] in (None, "failed", "cancelled")


def review_status(issue):
    return {
        "CHECK_SEASON_PACK": "pack_review",
        "NOT_SEASON_PACK": "pack_incomplete",
    }.get(issue["code"], "blocked")


def manifest_wait(row):
    """暂扣中的下载在等文件清单：从什么时候开始等、试过几次、卡在哪里。"""
    if not row["held"] or row["review_issue"] or row["status"] not in (
        "submitting", "metadata", "downloading", "paused_remote"
    ):
        return None
    attempts, due = row["review_attempts"] or 0, row["review_due"] or 0
    if row["sync_error"]:
        reason = "暂时读不到下载器，恢复后自动继续"
    elif row["status"] in ("submitting", "metadata"):
        reason = "下载器还没有取得种子元数据，可能暂时没有人做种"
    elif attempts:
        reason = "下载器还没有返回文件清单，可能仍在排队获取元数据"
    else:
        reason = "正在核对文件清单"
    return {
        "since": row["submitted"] or None,
        "attempts": attempts,
        # 核对失败时按次数推迟下一次（见 review._reschedule），倒推就是上次尝试的时间。
        "checked": due - min(120, 2 << min(attempts - 1, 6)) if attempts and due else None,
        "reason": reason,
    }


def public_transfer(row):
    data = {
        key: row[key]
        for key in ("id", "title", "source", "status", "message", "progress")
    }
    if "tier" in row.keys():
        data["tier"] = row["tier"] or "unknown"
    if "link_role" in row.keys() and row["link_role"] == "episode":
        data["target_keys"] = load(row["link_target_keys"] or "[]")
    if "pack_selection" in row.keys() and row["pack_selection"] and row["link_role"] == "pack":
        if selected := load(row["pack_selection"]).get("selected"):
            data["selected_keys"] = selected["keys"]
    if "cloud_kind" in row.keys():
        data["boostable"] = boostable(row)
        if wait := manifest_wait(row):
            data["manifest_wait"] = wait
        if row["cloud_kind"]:
            data["cloud"] = {
                k: row["cloud_" + k] for k in ("kind", "phase", "message", "progress", "done", "total")
            }
            if row["cloud_failure"]:
                data["cloud"]["failure"] = load(row["cloud_failure"])
    if "review_issue" in row.keys() and data["status"] not in ("retired", "retiring"):
        if row["review_issue"]:
            issue = load(row["review_issue"])
            data["status"] = review_status(issue)
            data["boostable"] = False
            data["message"] = issue["message"]
            if issue.get("coverage"):
                data["coverage"] = issue["coverage"]
        elif row["requested"] and data["status"] == "paused_remote":
            data["message"] = "清单已核对，已请求 qB 继续下载"
        if row["sync_error"]:
            data["message"] += "（下载器同步延迟）"
    return data
