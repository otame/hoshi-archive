import { useRef, useState } from "react";
import { api, type Data } from "../api/client";
import type { FeedSpec } from "../api/types";
import { useLatestRead } from "./useLatestRead";

// 一个字幕组的最近发布：选中时才去蜜柑读（每组约 3 秒），读完留着，再点回来不用重读。
export type ReleaseState = { data?: Data; error?: string };

export type SubgroupRole = "primary" | "backup" | null;

/** 蜜柑订阅源的选择：搜番剧、读字幕组名单、定主字幕组和备用字幕组，按需读各组的最近发布。 */
export function useSubscribeMikan({
  work,
  firstFeed,
  storedBackups,
  setPreview,
  setStatusMsg,
}: {
  work: Data;
  /** 已存订阅里在面板上编辑的那个源；新建时是空对象。 */
  firstFeed: Data;
  storedBackups: Data[];
  setPreview: (preview: Data | null) => void;
  setStatusMsg: (message: string) => void;
}) {
  const [mikanQuery, setMikanQuery] = useState<string>(work?.title || "");
  const [mikanResults, setMikanResults] = useState<Data[]>([]);
  // 地址与番剧、字幕组一起初始化，重读订阅时不能单独替换其中一项。
  const [mikanUrl, setMikanUrl] = useState<string>(
    firstFeed.type === "mikan" ? firstFeed.url || "" : "",
  );
  const [selectedBangumi, setSelectedBangumi] = useState<string>(
    firstFeed.bangumi_id || "",
  );
  const [subgroups, setSubgroups] = useState<Data[]>([]);
  // 键是「番剧 ID:字幕组 ID」：换了番剧后，上一部晚到的回复不会算到同号字幕组头上。
  const [releases, setReleases] = useState<Record<string, ReleaseState>>({});
  const releaseJobs = useRef(new Set<string>());
  const [selectedSubgroup, setSelectedSubgroup] = useState<string>(
    firstFeed.subgroup_id || "",
  );
  const [subgroupName, setSubgroupName] = useState<string>(
    firstFeed.subgroup_name || "",
  );
  // 备用字幕组（同一部番的其他蜜柑字幕组），按勾选先后排。
  const [backups, setBackups] = useState<FeedSpec[]>(
    storedBackups.map((f) => ({ ...f, backup: true }) as FeedSpec),
  );
  // 下面列出哪一组的最近发布：最近点过或勾过的那组，没有就是主字幕组。
  const [focused, setFocused] = useState<string>("");
  const searchAction = useLatestRead();

  async function doMikanSearch(signal: AbortSignal) {
    const q = mikanQuery.trim();
    if (!q) return;
    setStatusMsg("");
    setPreview(null);
    setSubgroups([]);
    const res = await api("/tracking/mikan/search?q=" + encodeURIComponent(q), "GET", undefined, signal);
    if (signal.aborted) return;
    const hits: Data[] = res.items || [];
    setMikanResults(hits);
    if (hits.length === 1) {
      await loadSubgroups(hits[0].mikan_bangumi_id, signal);
    }
  }

  async function loadSubgroups(bangumiId: string, signal: AbortSignal) {
    // 还是已选的那部番（例如修改订阅时重新搜索）：保留已选的主字幕组和备用字幕组。
    // 换了番剧就全部清空，上一部的字幕组不会混进新选的番剧。
    const sameBangumi = bangumiId === selectedBangumi;
    const keepPrimary = sameBangumi ? selectedSubgroup : "";
    setSelectedBangumi(bangumiId);
    setPreview(null);
    setSubgroups([]);
    setFocused("");
    if (!sameBangumi) {
      setSelectedSubgroup("");
      setSubgroupName("");
      setMikanUrl("");
      setBackups([]);
    }
    // 这一步只读番剧页侧栏的字幕组名单和最后更新日期；每组的发布记录等选中了再读。
    const res = await api(
      "/tracking/mikan/" + encodeURIComponent(bangumiId) + "/subgroups",
      "GET",
      undefined,
      signal,
    );
    if (signal.aborted) return;
    const list: Data[] = res.items || [];
    setSubgroups(list);
    const kept = keepPrimary && list.find((sg) => sg.subgroup_id === keepPrimary);
    if (kept) {
      loadReleases(bangumiId, kept.subgroup_id);
    } else if (list.length > 0) {
      // 默认选最近更新的那组（蜜柑按更新时间排在最前），和以前一样。
      pickSubgroup(bangumiId, list[0]);
    }
  }

  function pickSubgroup(bangumiId: string, sg: Data) {
    setSelectedSubgroup(sg.subgroup_id);
    setSubgroupName(sg.name);
    setMikanUrl(sg.rss_url);
    // 原来是备用的设成主字幕组后就不再算备用；原来的主字幕组不自动变成备用。
    setBackups((old) => old.filter((f) => f.subgroup_id !== sg.subgroup_id));
    setFocused(sg.subgroup_id);
    setPreview(null);
    loadReleases(bangumiId, sg.subgroup_id);
  }

  function toggleBackup(bangumiId: string, sg: Data, on: boolean) {
    setBackups((old) => {
      const rest = old.filter((f) => f.subgroup_id !== sg.subgroup_id);
      if (!on) return rest;
      return [
        ...rest,
        {
          type: "mikan",
          bangumi_id: bangumiId,
          subgroup_id: sg.subgroup_id,
          subgroup_name: sg.name,
          url: sg.rss_url,
          backup: true,
        },
      ];
    });
    setFocused(on ? sg.subgroup_id : selectedSubgroup);
    setPreview(null);
    if (on) loadReleases(bangumiId, sg.subgroup_id);
  }

  function roleOf(subgroupId: string): SubgroupRole {
    if (subgroupId === selectedSubgroup) return "primary";
    return backups.some((f) => f.subgroup_id === subgroupId) ? "backup" : null;
  }

  // 不占用搜索按钮：读发布记录的时候也能改选别的字幕组、试匹配或直接订阅。
  // 读到了或正在读的不再重复请求；读失败的会从 releaseJobs 里拿掉，再点一次就重读。
  function loadReleases(bangumiId: string, subgroupId: string) {
    const key = bangumiId + ":" + subgroupId;
    if (releaseJobs.current.has(key)) return;
    releaseJobs.current.add(key);
    setReleases((old) => ({ ...old, [key]: {} }));
    api(
      "/tracking/mikan/" +
        encodeURIComponent(bangumiId) +
        "/subgroups/" +
        encodeURIComponent(subgroupId),
    ).then(
      (data) => setReleases((old) => ({ ...old, [key]: { data } })),
      (e) => {
        releaseJobs.current.delete(key);
        setReleases((old) => ({ ...old, [key]: { error: (e as Error).message } }));
      },
    );
  }

  return {
    mikanUrl,
    mikanQuery,
    setMikanQuery,
    mikanResults,
    selectedBangumi,
    subgroups,
    releases,
    selectedSubgroup,
    subgroupName,
    backups,
    focused,
    searchAction,
    doMikanSearch,
    loadSubgroups,
    pickSubgroup,
    toggleBackup,
    roleOf,
    loadReleases,
  };
}

export type SubscribeMikanState = ReturnType<typeof useSubscribeMikan>;
