import React from "react";
import { Data, Icon } from "./ui";

// 一部作品只有一个问题要回答：在 Plex 里能看了吗？
// 每一集卡在哪一步由后端算好（backend/readiness.py），这里只负责说清楚。
export type Stage =
  | "waiting"
  | "downloading"
  | "organizing"
  | "subtitle"
  | "plex"
  | "ready";

// 离「就绪」最近的排在前面。
const order: Stage[] = ["plex", "subtitle", "organizing", "downloading", "waiting"];

function stageName(stage: Stage, c: Data): string {
  switch (stage) {
    case "ready":
      return "就绪";
    case "plex":
      return "等 Plex 扫描";
    case "subtitle":
      return "缺字幕";
    case "organizing":
      return "整理中";
    case "downloading":
      return "下载中";
    default:
      if (c.lifecycle === "tracking" && !c.cancelled) return "等更新";
      return c.download_progress?.count ? "未下载" : "待选片源";
  }
}

export function isDone(c: Data): boolean {
  return Boolean(c.readiness?.done);
}

export function episodeLabel(key: string): string {
  return key === "movie" ? "电影" : key;
}

/** 「等 Plex 扫描 2 集 · 缺字幕 1 集」；全部就绪时为空。 */
export function stageSummary(c: Data): string {
  const stages: Record<string, number> = c.readiness?.stages || {};
  const movie = c.work?.kind === "movie";
  return order
    .filter((stage) => stages[stage])
    .map((stage) => stageName(stage, c) + (movie ? "" : ` ${stages[stage]} 集`))
    .join(" · ");
}

export function readyCount(c: Data): { label: string; done: number; total: number } {
  const r = c.readiness || {};
  const plex = r.plex && r.plex !== "off";
  return {
    // 没连 Plex 时，能确认的只到「文件和字幕都已放进媒体库」这一步。
    label: plex ? "Plex 就绪" : "已就绪",
    done: (plex ? r.ready : r.settled) || 0,
    total: r.total || 0,
  };
}

export function ReadyMeter({ collection: c }: { collection: Data }) {
  const r = c.readiness;
  if (!r) return null;
  const { label, done, total } = readyCount(c);
  const episodes: Data[] = r.episodes || [];
  const ticks = episodes.length > 1 && episodes.length <= 64;
  const summary = stageSummary(c);
  return (
    <div
      className={"meter ready-meter" + (total > 0 && done >= total ? " is-full" : "")}
      role="group"
      aria-label={`${label} ${done}/${total}`}
    >
      <div className="meter-head">
        <span>{label}</span>
        <b>
          {done}
          <i> / {total}</i>
        </b>
      </div>
      <div className="meter-track" aria-hidden="true">
        {ticks ? (
          episodes.map((episode) => (
            <i
              key={episode.key}
              className={"s-" + episode.stage + (episode.watched ? " is-seen" : "")}
              title={
                episodeLabel(episode.key) +
                " · " +
                stageName(episode.stage, c) +
                (episode.watched ? " · 已看" : "")
              }
            />
          ))
        ) : (
          <i className="bar">
            <i style={{ width: (total ? (done / total) * 100 : 0) + "%" }} />
          </i>
        )}
      </div>
      {summary && <p className="ready-stages">{summary}</p>}
    </div>
  );
}

const nextNames: Record<Stage, string> = {
  ready: "已就绪",
  plex: "等 Plex 扫描",
  subtitle: "缺字幕",
  organizing: "整理中",
  downloading: "下载中",
  waiting: "还没到",
};

/** 观看进度来自 Plex，这里只显示，不改动。 */
export function watchText(r: Data | undefined, movie = false): string {
  const watch = r?.watch;
  if (!watch) return "";
  if (watch.state === "watched") return "已看完";
  if (watch.state === "unwatched") return "还没看";
  const next = watch.next;
  const seen = movie ? "看了一部分" : `已看 ${watch.watched} 集`;
  if (!next) return seen;
  const key = episodeLabel(next.key);
  if (next.progress > 0) {
    const percent = `看到 ${Math.round(next.progress * 100)}%`;
    // 电影只有一个条目，不用再说是哪一集。
    if (movie) return percent;
    return watch.watched ? `${seen} · ${key} ${percent}` : `${key} ${percent}`;
  }
  return `${seen} · 下一集 ${key} ${nextNames[next.stage as Stage] || ""}`.trim();
}

export function WatchLine({
  readiness: r,
  movie = false,
  link = true,
}: {
  readiness: Data | undefined;
  movie?: boolean;
  link?: boolean;
}) {
  const text = watchText(r, movie);
  const url = r?.watch?.next?.open_url || r?.open_url;
  if (!text && !(link && url)) return null;
  return (
    <p className={"watch-line" + (r?.watch ? " is-" + r.watch.state : "")}>
      {text && (
        <span>
          <Icon name="eye" size={14} />
          {text}
        </span>
      )}
      {link && url && <PlexLink href={url} />}
    </p>
  );
}

export function PlexLink({ href, className = "" }: { href: string; className?: string }) {
  return (
    <a
      className={("plex-link " + className).trim()}
      href={href}
      target="_blank"
      rel="noreferrer"
    >
      在 Plex 中打开
      <Icon name="external" size={13} />
    </a>
  );
}
