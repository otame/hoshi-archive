import { quarterMonths, quarterNow, yearNow } from "../lib/calendar";
import { TIER_LABELS } from "../lib/source";

// 海报墙的筛选项、默认筛选和星期的叫法。

export const types: Record<string, string> = {
  TV: "TV",
  WEB: "WEB",
  Movie: "剧场版",
  OVA: "OVA",
};
export const regions: Record<string, string> = {
  ALL: "全部地区",
  JP: "日本",
  CN: "中国",
  HK: "中国香港",
  TW: "中国台湾",
  KR: "韩国",
  US: "美国",
  GB: "英国",
  FR: "法国",
  CA: "加拿大",
  OTHER: "其他地区",
  UNKNOWN: "地区未标注",
};
export const sorts = [
  ["date_desc", "首播时间 · 最新"],
  ["date_asc", "首播时间 · 最早"],
  ["score_desc", "评分 · 高到低"],
  ["score_asc", "评分 · 低到高"],
  ["votes_desc", "评分人数 · 最多"],
];
export const sourceTiers: Record<string, string> = {
  all: "全部",
  bd: TIER_LABELS.bd,
  dvd: TIER_LABELS.dvd,
  web: TIER_LABELS.web,
  unknown: TIER_LABELS.unknown,
  none: "未入库",
};
// Bangumi 收藏筛选：连了 Bangumi 账号才出现。
export const bangumiFilters: Record<string, string> = {
  all: "全部",
  any: "已收藏",
  watching: "在看",
  wish: "想看",
  done: "看过",
  on_hold: "搁置",
  dropped: "抛弃",
  none: "未收藏",
};
export const defaults = {
  year: yearNow,
  months: quarterMonths(quarterNow),
  region: "JP",
  types: "TV",
  score_min: "",
  score_max: "",
  votes_min: "",
  sort: "date_desc",
  downloaded: "all",
  source_tier: "all",
  favorite: "all",
  bangumi: "all",
};
export type Filters = typeof defaults;
export type View = "season" | "airing";
export const weekdays = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"];
// 「今天」以服务器为准（它所在的时区，离线测试环境里还会随可调时钟走），和追番页一致；
// 第一页回来之前先用浏览器的星期顶上。
export const browserWeekday = () => ((new Date().getDay() + 6) % 7) + 1;

// 偏离默认值的筛选，每条是 [显示的文字, 点掉它时恢复成的默认值]。
export function narrowedFilters(filters: Filters, pickedTypes: string[]) {
  const narrowed: [string, Partial<Filters>][] = [];
  const restore = (...keys: (keyof Filters)[]) =>
    Object.fromEntries(keys.map((k) => [k, defaults[k]])) as Partial<Filters>;
  if (filters.region !== defaults.region)
    narrowed.push([regions[filters.region] || filters.region, restore("region")]);
  if (filters.types !== defaults.types)
    narrowed.push([
      pickedTypes.map((t) => types[t] || t).join("、"),
      restore("types"),
    ]);
  if (filters.downloaded !== "all")
    narrowed.push([
      filters.downloaded === "yes" ? "Plex 已下载" : "Plex 未下载",
      restore("downloaded"),
    ]);
  if (filters.source_tier !== "all")
    narrowed.push([
      sourceTiers[filters.source_tier] || filters.source_tier,
      restore("source_tier"),
    ]);
  if (filters.favorite !== "all")
    narrowed.push([
      filters.favorite === "yes" ? "本地已收藏" : "本地未收藏",
      restore("favorite"),
    ]);
  if (filters.bangumi !== "all")
    narrowed.push([
      "Bangumi " + (bangumiFilters[filters.bangumi] || filters.bangumi),
      restore("bangumi"),
    ]);
  if (filters.score_min || filters.score_max)
    narrowed.push([
      `评分 ${filters.score_min || "0"}–${filters.score_max || "10"}`,
      restore("score_min", "score_max"),
    ]);
  if (filters.votes_min)
    narrowed.push([`评分人数 ≥ ${filters.votes_min}`, restore("votes_min")]);
  return narrowed;
}
