/** Bangumi 收藏状态（海报墙卡片的 bangumi 字段、设置里 Bangumi 账号一栏的计数）。 */
export type BangumiMark = "watching" | "wish" | "done" | "on_hold" | "dropped";
export const BANGUMI_LABELS: Record<BangumiMark, string> = {
  watching: "在看",
  wish: "想看",
  done: "看过",
  on_hold: "搁置",
  dropped: "抛弃",
};
