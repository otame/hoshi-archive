import { useCallback, useEffect, useMemo, useState } from "react";
import { Notice } from "../components/ui";
import { api } from "../api/client";
import { useAction } from "../api/load";
import { pollTimeout } from "../lib/polling";
import type { PlexImportJob, PlexImportOverview, PlexImportUnit } from "../api/types";

// 把 Plex 里早就有的作品收进片库：每一季（或一部电影）建一张片单，现有文件原样登记，
// 不移动、不改名。清单要读整份 Plex 索引，所以点了才加载。

const TIER_LABELS: Record<string, string> = { bd: "BD", web: "WEB", mixed: "BD+WEB" };

function unitName(unit: { title: string; season: number | null }) {
  return unit.season ? `${unit.title} · 第 ${unit.season} 季` : unit.title;
}

/** disabled：相关设置还没保存或正在保存；reason 写明为什么暂时不能认领。 */
export default function PlexImport({
  disabled = false,
  reason = "",
}: {
  disabled?: boolean;
  reason?: string;
}) {
  const [data, setData] = useState<PlexImportOverview | null>(null);
  const [job, setJob] = useState<PlexImportJob | null>(null);
  const [picked, setPicked] = useState<Set<string>>(new Set());
  const [open, setOpen] = useState<Set<string>>(new Set());
  const [hold, setHold] = useState(false);
  const action = useAction();

  const load = useCallback(async (select: boolean) => {
    const next = await api<PlexImportOverview>("/plex/import");
    setData(next);
    setJob(next.job);
    const ready = next.units.filter((u) => u.status === "ready").map((u) => u.id);
    // 第一次打开默认全选；认领完重新读清单时，只留下还能认领的那些。
    setPicked((old) => new Set(select ? ready : ready.filter((id) => old.has(id))));
  }, []);

  const running = job?.state === "running";
  useEffect(() => {
    if (!running) return;
    return pollTimeout(async () => {
      try {
        const next = await api<PlexImportJob>("/plex/import/job");
        if (next.state === "running") setJob(next);
        else {
          // 认领结束：片库多了片单，清单上对应的条目要变成「已在片库」。
          await load(false);
          setJob(next);
          window.dispatchEvent(new Event("plex-library-changed"));
        }
      } catch {
        setJob((old) => (old ? { ...old } : old)); // 网络抖动：过一会儿再问。
      }
    }, 1000);
  }, [running, job, load]);

  const groups = useMemo(() => {
    const found = new Map<string, { key: string; title: string; units: PlexImportUnit[] }>();
    for (const unit of data?.units ?? []) {
      const group = found.get(unit.section_key) ?? {
        key: unit.section_key,
        title: unit.section_title || "未命名媒体库",
        units: [],
      };
      group.units.push(unit);
      found.set(unit.section_key, group);
    }
    return [...found.values()];
  }, [data]);

  function toggle(ids: string[], on: boolean) {
    setPicked((old) => {
      const next = new Set(old);
      for (const id of ids) {
        if (on) next.add(id);
        else next.delete(id);
      }
      return next;
    });
  }

  const locked = disabled || action.busy || running;
  const skipped = job?.state === "done" ? (job.skipped ?? []) : [];

  return (
    <div className="plex-import" role="group" aria-label="从 Plex 认领">
      <p>
        给 Plex 里已经有的每一季、每部电影建一张片单，现有文件原样登记：不移动、不改名、不删除。
        收进片库之后，它们才会出现在片库里，也才参与自动洗版。
      </p>
      {action.message && <Notice tone="error">{action.message}</Notice>}
      {reason && <small className="settings-blocked">{reason}</small>}
      {!data && (
        <button type="button" disabled={locked} onClick={() => action.run(() => load(true))}>
          {action.busy ? "正在读取…" : "查看可以认领的作品"}
        </button>
      )}
      {data && data.plex.state !== "ready" && (
        <Notice tone="info">{data.plex.message || "Plex 媒体库还没有同步好，同步完成后再来。"}</Notice>
      )}
      {data && data.plex.state === "ready" && groups.length === 0 && (
        <Notice tone="info">Plex 里没有可以认领的作品。</Notice>
      )}
      {data && groups.length > 0 && (
        <>
          {data.upgrade_enabled && (
            <>
              <Notice tone="warn">
                自动洗版已开启：认领后几分钟内就会按你的规则搜索更好的版本，找到就下载并替换现有文件。
                改过名的文件认不出压制组，开着「BD 换成指定压制组」时会被当成别的组重新下载。
              </Notice>
              <label className="plex-import-hold">
                <input
                  type="checkbox"
                  checked={hold}
                  disabled={locked}
                  onChange={(e) => setHold(e.target.checked)}
                />
                <span>
                  这一批先不洗版
                  <small>片单标成「这部不洗」，之后可以在片单页逐张「恢复洗版」。</small>
                </span>
              </label>
            </>
          )}
          <ul className="plex-import-groups">
            {groups.map((group) => {
              const ready = group.units.filter((u) => u.status === "ready").map((u) => u.id);
              const chosen = ready.filter((id) => picked.has(id)).length;
              const exists = group.units.filter((u) => u.status === "exists").length;
              const blocked = group.units.length - ready.length - exists;
              const expanded = open.has(group.key);
              return (
                <li key={group.key} className="plex-import-group">
                  <div className="plex-import-group-head">
                    <label>
                      <input
                        type="checkbox"
                        aria-label={`全选 ${group.title}`}
                        disabled={locked || ready.length === 0}
                        checked={ready.length > 0 && chosen === ready.length}
                        ref={(box) => {
                          if (box) box.indeterminate = chosen > 0 && chosen < ready.length;
                        }}
                        onChange={(e) => toggle(ready, e.target.checked)}
                      />
                      <strong>{group.title}</strong>
                    </label>
                    <small>
                      {ready.length > 0 ? `已选 ${chosen} / ${ready.length}` : "没有可认领的"}
                      {exists > 0 && ` · ${exists} 个已在片库`}
                      {blocked > 0 && ` · ${blocked} 个不能认领`}
                    </small>
                    <button
                      type="button"
                      className="quiet"
                      aria-expanded={expanded}
                      onClick={() =>
                        setOpen((old) => {
                          const next = new Set(old);
                          if (expanded) next.delete(group.key);
                          else next.add(group.key);
                          return next;
                        })
                      }
                    >
                      {expanded ? "收起" : "展开"}
                    </button>
                  </div>
                  {expanded && (
                    <ul className="plex-import-units">
                      {group.units.map((unit) => (
                        <li key={unit.id} className={unit.status === "ready" ? "" : "is-off"}>
                          <label>
                            <input
                              type="checkbox"
                              disabled={locked || unit.status !== "ready"}
                              checked={unit.status === "ready" && picked.has(unit.id)}
                              onChange={(e) => toggle([unit.id], e.target.checked)}
                            />
                            <span>{unitName(unit)}</span>
                          </label>
                          <small>
                            {unit.status === "ready"
                              ? [
                                  unit.kind === "movie" ? "电影" : `${unit.count} 集`,
                                  TIER_LABELS[unit.tier],
                                  // Plex 里这部剧按 TMDB 剧集组排集：认领成同一个剧集组的片单。
                                  unit.order?.startsWith("group:") ? "按 Plex 选的剧集组" : "",
                                ]
                                  .filter(Boolean)
                                  .join(" · ")
                              : unit.reason}
                          </small>
                        </li>
                      ))}
                    </ul>
                  )}
                </li>
              );
            })}
          </ul>
          <div className="plex-import-actions">
            <button
              type="button"
              disabled={locked || picked.size === 0}
              onClick={() =>
                action.run(async () => {
                  setJob(
                    await api<PlexImportJob>("/plex/import", "POST", {
                      ids: [...picked],
                      hold_upgrade: Boolean(data.upgrade_enabled && hold),
                    }),
                  );
                })
              }
            >
              {running
                ? `正在认领 ${job?.done ?? 0} / ${job?.total ?? 0}…`
                : `认领所选（${picked.size}）`}
            </button>
            <button
              type="button"
              className="quiet"
              disabled={locked}
              onClick={() => action.run(() => load(false))}
            >
              刷新清单
            </button>
          </div>
        </>
      )}
      {job?.state === "done" && (
        <div className="plex-import-result">
          <Notice tone={job.imported ? "ok" : "info"}>
            {job.imported
              ? `认领了 ${job.imported} 张片单、${job.episodes ?? 0} 集，已经在片库里。`
              : "这一批没有认领任何作品。"}
            {skipped.length > 0 && ` 跳过 ${skipped.length} 个：`}
          </Notice>
          {skipped.length > 0 && (
            <ul className="plex-import-skipped">
              {skipped.map((item) => (
                <li key={item.id}>
                  <span>{unitName(item)}</span>
                  <small>{item.reason}</small>
                </li>
              ))}
            </ul>
          )}
        </div>
      )}
    </div>
  );
}
