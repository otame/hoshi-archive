import React from "react";
import { Cover, type Tone } from "./ui";
import { TIER_LABELS, type SourceTier } from "../lib/source";
import "./poster.css";

/**
 * 竖版海报卡的里层（片库、订阅、首页片架共用）：
 * 2:3 海报，overlay 叠在海报上（角标、状态条）；一行片名，mark 跟在片名后面，放不下时省略的是片名；一行副信息。
 * 外层由各页自己包：链接、勾选框，片架排行榜在前面再放名次。外层加 poster-tile 类。
 */
export function PosterTileBody({
  poster,
  fallback,
  overlay,
  title,
  mark,
  sub,
}: {
  poster?: string | null;
  fallback?: string | null;
  overlay?: React.ReactNode;
  title: React.ReactNode;
  mark?: React.ReactNode;
  sub?: React.ReactNode;
}) {
  return (
    <>
      <span className="poster-tile-art is-portrait">
        <Cover src={poster} fallback={fallback} alt="" />
        {overlay}
      </span>
      <strong className="poster-tile-name">
        <span className="poster-tile-title">{title}</span>
        {mark}
      </strong>
      <small className="poster-tile-sub">{sub}</small>
    </>
  );
}

/**
 * 片源胶囊：BD / WEB / BD/WEB，全站只有这一种样子。认不出片源时不画，
 * 片单页和作品页要写明「片源未知」的传 unknown。位置由各页用 className 自己摆。
 */
export function SourcePill({
  tier,
  unknown = false,
  className = "",
  children,
  ...rest
}: {
  tier?: SourceTier | null;
  unknown?: boolean;
} & React.HTMLAttributes<HTMLSpanElement>) {
  if (!tier || (tier === "unknown" && !unknown)) return null;
  return (
    <span className={`source-pill source-pill-${tier} ${className}`.trim()} {...rest}>
      {children ?? TIER_LABELS[tier]}
    </span>
  );
}

/** 副信息行里的评分：金色的星加一位小数，没有评分就写「暂无评分」。 */
export function PosterScore({ score }: { score?: number | null }) {
  return score ? (
    <>
      <b aria-hidden="true">★</b> {score.toFixed(1)}
    </>
  ) : (
    <>暂无评分</>
  );
}

/**
 * 海报底部的状态条：一层渐暗，白字前一个小圆点，圆点颜色跟着 tone（不给就是白点）。
 * 给了 percent 就在右边写百分比；底边那条进度另用 PosterBar 画。
 */
export function PosterFlag({
  tone,
  percent,
  children,
}: {
  tone?: Tone | "muted" | null;
  percent?: number | null;
  children: React.ReactNode;
}) {
  return (
    <span className={"poster-flag" + (tone ? " is-" + tone : "")}>
      <span>{children}</span>
      {percent != null && <b>{percent}%</b>}
    </span>
  );
}

/** 贴着海报底边的细进度条。 */
export function PosterBar({ percent }: { percent: number }) {
  return (
    <span className="poster-bar" aria-hidden="true">
      <i style={{ width: percent + "%" }} />
    </span>
  );
}
