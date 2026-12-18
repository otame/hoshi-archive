import React from "react";
import type { Tone } from "./ui";
import "./poster.css";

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
