// 追更订阅面板的词表：订阅源有哪几种、字幕形态怎么叫，试匹配和审计里的每种判定显示成什么。
import type { Tone } from "../components/ui";
import type { FeedSpec, SubscriptionUpsert, TrackingRules } from "../api/types";

export type FeedType = FeedSpec["type"];
export type Resolution = NonNullable<TrackingRules["resolution"]>;
export type SubtitleAssumption = NonNullable<SubscriptionUpsert["subtitle_assumption"]>;

// 新番追更只提供 WEB 更新快的 RSS 源；动漫花园 / Nyaa 偏 BD 检索，仅为旧订阅保留。
export const sourceTabs: [FeedType, string][] = [
  ["mikan", "Mikan 蜜柑"],
  ["anibt", "AniBT"],
  ["animegarden", "AnimeGarden"],
  ["custom_rss", "自定义 RSS"],
];
export const legacyTabs: Partial<Record<FeedType, string>> = {
  dmhy: "动漫花园（旧订阅）",
  nyaa: "Nyaa（旧订阅）",
};
export const keywordSources: Partial<Record<FeedType, { label: string; hint: string }>> = {
  anibt: { label: "AniBT 检索关键词", hint: "按标题检索 anibt.net 的新番发布" },
  animegarden: {
    label: "AnimeGarden 检索关键词",
    hint: "按标题检索 animes.garden（动漫花园镜像）的新番发布",
  },
  dmhy: { label: "动漫花园检索关键词", hint: "" },
  nyaa: { label: "Nyaa 检索关键词", hint: "" },
};

export const subtitleLabels: Record<SubtitleAssumption, string> = {
  hardsub_zh_hans: "内嵌简中",
  hardsub_zh_hant: "内嵌繁中",
  detect: "自动检测字幕轨",
};

const verdictLabels: Record<string, { label: string; tone: Tone | "muted" }> = {
  submit: { label: "命中下载", tone: "ok" },
  submit_v2: { label: "v2 洗集", tone: "info" },
  submit_primary: { label: "主组洗版", tone: "info" },
  deferred_primary: { label: "等备用入库", tone: "info" },
  skipped_backup: { label: "备用不需要", tone: "muted" },
  skipped_regex: { label: "正则跳过", tone: "muted" },
  skipped_batch: { label: "跳过合集", tone: "muted" },
  skipped_bd_source: { label: "跳过 BD 源", tone: "muted" },
  skipped_special: { label: "跳过小数/总集篇", tone: "muted" },
  skipped_unparsed: { label: "未识别集号", tone: "warn" },
  skipped_before_start: { label: "低于起始集", tone: "muted" },
  skipped_out_of_scope: { label: "超出目标范围", tone: "muted" },
  skipped_already_bd: { label: "已有 BD", tone: "ok" },
  skipped_lower_rev: { label: "已有同版", tone: "muted" },
  skipped_v2_disabled: { label: "v2 未开启", tone: "muted" },
  skipped_in_flight: { label: "在途下载", tone: "muted" },
  skipped_duplicate: { label: "重复哈希", tone: "muted" },
  submit_error: { label: "提交失败", tone: "error" },
};

export function verdictBadge(verdict: string) {
  return verdictLabels[verdict] || { label: verdict || "未知", tone: "muted" as const };
}
