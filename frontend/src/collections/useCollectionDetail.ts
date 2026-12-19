import { useEffect, useState } from "react";
import { useLoad } from "../api/load";
import { usePollTick } from "../lib/polling";
import type { CollectionDetail } from "../api/types";

/** 片单页读的这张片单：定时重读，页面上改了东西以后调 change 马上再读一次。
 *  host 是它并进去的那张 BD 收藏片单，有的话正在换到那一页，这一页不用画。 */
export function useCollectionDetail(
  id: string,
  opening: string | null | undefined,
  record: boolean,
) {
  const [tick, T] = useState(0);
  const poll = usePollTick(2500, { restartOn: id });
  // keep：在片库或首页片架的卡片上悬停时已经预取过（prefetchCollection），点进来直接用。
  const { data: c, error } = useLoad<CollectionDetail>("/collections/" + id, tick + poll, true);
  // 并进 BD 收藏片单的追更片单只是记录：从订阅页、日志、首页这些地方点进来，直接换成 BD 那一页。
  // replace：按后退回到原来的页面，不会又被带回这里。地址里带的标签页照旧带过去。
  const host = record ? null : c?.siblings?.find((s) => s.id === id)?.merged_into;
  useEffect(() => {
    if (host)
      location.replace(
        "#/collections/" + host + (opening ? "?tab=" + encodeURIComponent(opening) : ""),
      );
  }, [host, opening]);
  const change = () => T((v) => v + 1);
  return { c, error, host, change };
}
