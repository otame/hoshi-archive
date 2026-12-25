import { useState } from "react";
import type { Data } from "../api/client";
import { useLoad } from "../api/load";
import { useReveal, useWorkArt } from "./artwork";
import { workPaths } from "./workPaths";

/** 作品页要读的几份数据（季集、已有片单的范围、剧集组）和主视觉的图。setLoadTick 加一就重读季集。 */
export function useWorkData(
  provider: string,
  kind: string,
  id: string,
  requestedOrder: string,
  subject: string | null,
) {
  const [loadTick, setLoadTick] = useState(0);
  const paths = workPaths(provider, kind, id, requestedOrder, subject);
  const { data, error } = useLoad(paths.episodes, loadTick, true);
  const order: string =
    data?.order || (requestedOrder === "preferred" ? "aired" : requestedOrder);
  const scopePath =
    requestedOrder === "preferred" && !data?.order
      ? ""
      : workPaths(provider, kind, id, order, subject).scopes;
  const scopes = useLoad(scopePath, 0, true);
  // 横幅和 Logo 只看网址里的作品编号，和季集一起开始读，不用等季集回来。
  const [ref] = useState(() => ({ provider, kind, source_id: id }));
  const art = useWorkArt(ref);
  const shown = useReveal(Boolean(data || error), art.ready);
  // order=preferred 时 /episodes 已带回 episode_groups；显式切换集序时再从 /episode-groups 读取。
  const groupList = useLoad(requestedOrder === "preferred" ? "" : paths.groups, 0, true);
  const groups: Data[] = data?.episode_groups ?? groupList.data?.items ?? [];
  return { data, error, order, scopes, ref, art, shown, groups, setLoadTick };
}
