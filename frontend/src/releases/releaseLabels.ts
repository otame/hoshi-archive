import type { Tone } from "../components/ui";
import type { Data } from "../api/client";
import type { SearchStart } from "../api/types";

export type SearchSource = NonNullable<SearchStart["sources"]>[number];
export const searchSources: SearchSource[] = ["nyaa", "dmhy", "u2"];

export const sourceNames: Record<string, string> = {
  nyaa: "Nyaa",
  dmhy: "动漫花园",
  mikan: "蜜柑",
  u2: "U2",
  manual: "手动导入",
};
export const typeNames: Record<string, string> = {
  bdrip: "BDRip",
  remux: "BD Remux",
  disc: "原盘",
  dvd: "DVD",
  web: "WEB / TV",
  cam: "影院拍摄",
  audio: "原声 / 音乐",
  unknown: "来源待核",
};
export const states: Record<string, string> = {
  queued: "待提交",
  submitting: "提交中",
  uncertain: "待核对",
  metadata: "等元数据",
  downloading: "下载中",
  paused_remote: "下载器已暂停",
  checking: "校验 / 搬移",
  waiting_files: "等文件",
  ready: "可整理",
  retiring: "正在清理源文件",
  retired: "已入库，源文件已清理",
  conflict: "来源冲突",
  rejected: "提交被拒",
  demo_manual: "仅记录",
  bound: "已绑定",
  blocked: "待处理",
  pack_review: "文件清单待核对",
  pack_incomplete: "清单里缺集",
};

export const stateTones: Record<string, Tone | "muted"> = {
  ready: "ok",
  retired: "ok",
  retiring: "ok",
  paused_remote: "muted",
  demo_manual: "muted",
  uncertain: "warn",
  conflict: "warn",
  blocked: "warn",
  pack_review: "warn",
  pack_incomplete: "warn",
  rejected: "error",
};
// 115 正在把文件交回 qB 的这几步不能打断。
export const cloudLocked = ["installing", "checking", "restoring"];

// An empty choice keeps the order in which the server recommends the packs.
export const orders: Record<string, (a: Data, b: Data) => number> = {
  seeders: (a, b) => (b.seeders ?? -1) - (a.seeders ?? -1),
  large: (a, b) => (b.size_bytes ?? -1) - (a.size_bytes ?? -1),
  small: (a, b) => (a.size_bytes ?? Infinity) - (b.size_bytes ?? Infinity),
  newest: (a, b) => String(b.published || "").localeCompare(a.published || ""),
};
