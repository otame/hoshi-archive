import { useState } from "react";
import type { Data } from "../api/client";
import type { FeedSpec } from "../api/types";
import { keywordSources, type FeedType } from "./subscribeModel";
import { useSubscribeMikan } from "./useSubscribeMikan";

/** 订阅源的草稿：选了哪种来源、各来源填的内容，以及试匹配和保存时要发出去的源。 */
export function useSubscribeSource({
  mode,
  work,
  initial,
  setPreview,
  setStatusMsg,
}: {
  mode: "create" | "edit";
  work: Data;
  initial?: Data | null;
  /** 订阅源一改，上一次试匹配的结果就不作数了。 */
  setPreview: (preview: Data | null) => void;
  setStatusMsg: (message: string) => void;
}) {
  // 已存的源：第一个主订阅源在这里编辑，蜜柑的备用字幕组在字幕组卡片上勾选，其余原样保留。
  const storedFeeds: Data[] = Array.isArray(initial?.feeds) ? initial.feeds : [];
  const firstFeed: Data = storedFeeds.find((f) => !f.backup) || storedFeeds[0] || {};
  const storedBackups = storedFeeds.filter((f) => f.backup && f.type === "mikan");
  const [feedType, setFeedType] = useState<FeedType>(
    (firstFeed.type as FeedType) || "mikan",
  );
  // 未改过的地址直接读原订阅，换源保存后不再沿用旧订阅的脱敏占位符。
  const [customDraft, setCustomUrl] = useState<string | null>(null);
  const customUrl = customDraft ?? (firstFeed.type === "custom_rss" ? firstFeed.url || "" : "");
  const [keyword, setKeyword] = useState<string>(
    firstFeed.keyword || work?.title || "",
  );
  const mikan = useSubscribeMikan({
    work,
    firstFeed,
    storedBackups,
    setPreview,
    setStatusMsg,
  });
  const { selectedBangumi, selectedSubgroup, subgroupName, mikanUrl, backups } = mikan;

  function buildFeedSpec(): FeedSpec {
    if (feedType === "mikan") {
      return {
        type: "mikan",
        bangumi_id: selectedBangumi,
        subgroup_id: selectedSubgroup,
        subgroup_name: subgroupName,
        url: mikanUrl,
      };
    }
    if (keywordSources[feedType]) {
      return { type: feedType, keyword: keyword.trim() };
    }
    return { type: "custom_rss", url: customUrl.trim() };
  }

  const extraFeeds: FeedSpec[] =
    mode === "edit"
      ? (storedFeeds.filter(
          (f) => f !== firstFeed && !storedBackups.includes(f),
        ) as FeedSpec[])
      : [];
  // 备用字幕组跟着蜜柑主订阅源走；换成关键词或自定义 RSS 时不发。
  const activeBackups = feedType === "mikan" ? backups : [];

  function allFeeds(): FeedSpec[] {
    return [buildFeedSpec(), ...activeBackups];
  }

  // 换番后要等新字幕组的地址。空地址只允许沿用原订阅，避免后端补回旧番的地址。
  const sameMikan =
    firstFeed.type === "mikan" &&
    selectedBangumi === (firstFeed.bangumi_id || "") &&
    selectedSubgroup === (firstFeed.subgroup_id || "");
  const keepingStoredSecret =
    mode === "edit" && Boolean(firstFeed.has_secret) && feedType === firstFeed.type &&
    (feedType !== "mikan" || sameMikan);

  const feedReady =
    feedType === "mikan"
      ? Boolean(mikanUrl || (sameMikan && selectedBangumi) || keepingStoredSecret)
      : feedType === "custom_rss"
        ? Boolean(customUrl.trim() || keepingStoredSecret)
        : Boolean(keyword.trim());

  return {
    firstFeed,
    feedType,
    setFeedType,
    customUrl,
    setCustomUrl,
    keyword,
    setKeyword,
    mikan,
    extraFeeds,
    activeBackups,
    allFeeds,
    keepingStoredSecret,
    feedReady,
  };
}

export type SubscribeSourceState = ReturnType<typeof useSubscribeSource>;
