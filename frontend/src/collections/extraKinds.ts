import type { PlanExtra, ReportVideo } from "../api/types";

/** 附加视频的类别，按文件名认出来的。 */
export const extraKinds: Record<PlanExtra["kind"], string> = {
  manner: "观影礼仪",
  greeting: "舞台问候",
  recap: "总集篇",
  menu: "菜单",
  interview: "访谈",
  preview: "预告",
  credits: "片头片尾",
  comic: "漫画",
  short: "短片",
  other: "附加视频",
};

/** 按文件名归入附加视频、现在也没对着哪一集的：不占整包的顺序，单独列出来逐个决定。 */
export const isBonus = (v: ReportVideo) => Boolean(v.bonus) && !v.keys.length;

export function duration(seconds: number) {
  return seconds < 60 ? `${Math.round(seconds)} 秒` : `${Math.round(seconds / 60)} 分钟`;
}
