import { useEffect, useState } from "react";
import { api } from "../api/client";
import { useLoad } from "../api/load";
import { pollTimeout, usePollTick } from "../lib/polling";
import type { CollectionDetail, IssueDecision } from "../api/types";
import { useCollectionFavorite } from "./useCollectionFavorite";

export type MappingUpdate = {
  payload: IssueDecision;
  files: Set<string>;
  saving: boolean;
  previousFailure?: string | null;
};

function mappingUpdate(c: CollectionDetail | null, payload: IssueDecision): MappingUpdate | null {
  if (payload.action !== "map" && payload.action !== "resequence") return null;
  const files = new Set(payload.files ?? Object.keys(payload.mappings ?? {}));
  if (payload.relative) {
    for (const v of c?.report.videos || []) {
      if (payload.relative === v.asset_id || payload.relative === v.relative) files.add(v.asset_id);
    }
  }
  return { payload, files, saving: true, previousFailure: c?.failure };
}

// 其他文件变化也会生成新版计划，要看这次指定的文件是否真的更新了。
function awaitingMapping(c: CollectionDetail, { payload, files, previousFailure }: MappingUpdate) {
  if (c.cancelled || c.state !== "active" || (c.failure && c.failure !== previousFailure)) return false;
  return c.report?.videos?.some((video) => {
    if (!files.has(video.asset_id)) return false;
    if (payload.files && !payload.start) return video.mapping === "manual";
    const keys = payload.mappings?.[video.asset_id] ?? payload.keys;
    return (
      video.mapping !== "manual" ||
      video.keys.join() !== keys?.join() ||
      Boolean(video.extra) !== Boolean(payload.extras?.includes(video.asset_id))
    );
  });
}

/** 片单页读的这张片单：定时重读，页面上改了东西以后调 change 马上再读一次。
 *  host 是它并进去的那张 BD 收藏片单，有的话正在换到那一页，这一页不用画。 */
export function useCollectionDetail(
  id: string,
  opening: string | null | undefined,
  record: boolean,
  favoriteOnly: boolean,
) {
  const [tick, T] = useState(0);
  const poll = usePollTick(2500, { restartOn: id });
  // keep：在片库或首页片架的卡片上悬停时已经预取过（prefetchCollection），点进来直接用。
  const load = useLoad<CollectionDetail>("/collections/" + id, tick + poll, true);
  const { data, error } = load;
  const favorites = useCollectionFavorite(load);
  const [mapping, setMapping] = useState<MappingUpdate | null>(null);
  const change = () => T((v) => v + 1);
  const issueAction = async (payload: IssueDecision) => {
    const update = mappingUpdate(data, payload);
    if (update) setMapping(update);
    try {
      const saved = await api<{ decisions?: { mappings?: Record<string, string[]> } }>(
        "/issues/" + id + ".manual/resolve", "POST", payload,
      );
      if (update) {
        // 按顺序排的请求只有起点，回包里才有每个文件实际存下的集号。
        const mappings = payload.start ? saved.decisions?.mappings : payload.mappings;
        setMapping({ ...update, payload: { ...payload, mappings }, saving: false });
      }
      change();
    } catch (e) {
      if (update) setMapping(null);
      throw e;
    }
  };

  const waiting = mapping && !mapping.saving && data && awaitingMapping(data, mapping);
  useEffect(() => {
    if (!mapping || mapping.saving) return;
    if (!waiting) {
      setMapping(null);
      return;
    }
    // 立即重读可能早于后台规划。稍后补读一次，之后沿用常规轮询。
    const refresh = pollTimeout(() => T((v) => v + 1), 500);
    // 目录离线等情况会保留上一次报告，不能一直锁住表单。
    const release = setTimeout(() => setMapping(null), 30_000);
    return () => {
      refresh();
      clearTimeout(release);
    };
  }, [mapping, waiting]);
  const c = waiting && data ? {
    ...data,
    report: {
      ...data.report,
      issues: data.report.issues?.filter((i) => !(
        i.asset_id && mapping.files.has(i.asset_id) &&
        (i.code === "MAPPING_REQUIRED" || i.code === "MAPPING_CONFLICT")
      )),
    },
  } : data;
  // 并进 BD 收藏片单的追更片单只是记录：从订阅页、日志、首页这些地方点进来，直接换成 BD 那一页。
  // replace：按后退回到原来的页面，不会又被带回这里。地址里带的标签页照旧带过去。
  const host = record ? null : c?.siblings?.find((s) => s.id === id)?.merged_into;
  useEffect(() => {
    if (!host) return;
    const params = new URLSearchParams();
    if (opening) params.set("tab", opening);
    if (favoriteOnly) params.set("favorite", "1");
    location.replace("#/collections/" + host + (params.size ? "?" + params : ""));
  }, [host, opening, favoriteOnly]);
  return { c, error, host, change, issueAction, favorites, mapping: mapping?.saving || waiting ? mapping : null };
}
