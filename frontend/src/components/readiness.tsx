import type { Data } from "../api/client";
import { Icon } from "./icons";
import "./ready-badge.css";

// 一部作品只有一个问题要回答：在 Plex 里能看了吗？
// 每一集卡在哪一步由后端算好（backend/readiness.py），这里只负责说清楚。
export type Stage =
  | "waiting"
  | "downloading"
  | "organizing"
  | "subtitle"
  | "plex"
  | "library"
  | "ready";

// 离「就绪」最近的排在前面。
const order: Stage[] = ["plex", "subtitle", "organizing", "downloading", "waiting"];

// 各页说到同一步时用同一个词。
export const stageLabels: Record<Stage, string> = {
  waiting: "等待下载",
  downloading: "下载中",
  organizing: "整理中",
  subtitle: "缺字幕",
  plex: "等 Plex 扫描",
  // 这张片单没有收，Plex 里原本就有。
  library: "库内已有",
  ready: "就绪",
};
/** 还没选过片源，和「等待下载」是两回事：要人来选。 */
export const UNPICKED = "待选片源";

function stageName(stage: Stage, c: Data): string {
  if (stage !== "waiting") return stageLabels[stage];
  if (c.lifecycle === "tracking" && !c.cancelled) return trackingPaused(c) ? "已暂停" : "追更中";
  // 只补几集的片单，点名的都到了，剩下的是没人下载过的。
  const asked = c.readiness?.requested;
  if (asked && asked.done >= asked.total) return UNPICKED;
  return c.download_progress?.count ? stageLabels.waiting : UNPICKED;
}

/** 只补了几集的片单：「本次补 1/1 集 · 12 集库内已有」。整季收的没有前半句。 */
export function requestedText(c: Data): string {
  const asked = c.readiness?.requested;
  const had = c.readiness?.stages?.library || 0;
  return [
    asked && `本次补 ${asked.done}/${asked.total} 集`,
    had > 0 && (c.work?.kind === "movie" ? "库内已有" : `${had} 集库内已有`),
  ]
    .filter(Boolean)
    .join(" · ");
}

export function trackingPaused(c: Data): boolean {
  const sub = c.subscription;
  return !!sub && (!sub.enabled || sub.status === "paused");
}

/** 「追更中 3/12」。done 一律是就绪的集数（见 readyCount），各页的数字才对得上。 */
export function trackingLabel(done: number, total: number, paused = false): string {
  if (paused) return "追更已暂停";
  return "追更中" + (total > 1 ? ` ${done}/${total}` : "");
}

/** 不再追更的片单：每一集都入库了才叫「已完结」，中途取消订阅的写明停在哪。 */
export function endedLabel(published: number, done: number, total: number): string {
  return published >= total ? "已完结" : `已停止追更 ${done}/${total}`;
}

export function episodeLabel(key: string): string {
  return key === "movie" ? "电影" : key;
}

/** 未就绪的集各卡在哪一步，离就绪最近的在前；全部就绪时为空。 */
export function pendingStages(c: Data): { stage: Stage; text: string }[] {
  const stages: Record<string, number> = c.readiness?.stages || {};
  const movie = c.work?.kind === "movie";
  // 还没播出的不用人管，和等着下载、等着选片源的分开说。
  const unaired: number = c.readiness?.unaired || 0;
  return order.flatMap((stage) => {
    const parts: [string, number][] =
      stage === "waiting"
        ? [
            [stageName(stage, c), (stages.waiting || 0) - unaired],
            ["未播出", unaired],
          ]
        : [[stageName(stage, c), stages[stage] || 0]];
    return parts
      .filter(([, count]) => count > 0)
      .map(([name, count]) => ({ stage, text: name + (movie ? "" : ` ${count} 集`) }));
  });
}

/** 「等 Plex 扫描 2 集 · 缺字幕 1 集」；全部就绪时为空。 */
export function stageSummary(c: Data): string {
  return pendingStages(c)
    .map((item) => item.text)
    .join(" · ");
}

export function scopePending(c: Data): number {
  return c.state === "active" && !c.cancelled ? c.report?.scope_candidates?.length || 0 : 0;
}

// 下载任务自己还会往下走的几种状态。在下载器里暂停了的、被拦下等人处理的不在其中。
const movingTransfers = ["submitting", "queued", "metadata", "checking", "downloading", "retiring"];
// 片单页的整理进度停在这两步时，等的是人（选字幕、核对入库）。
const heldStages = ["selectable_subtitles", "ready_to_archive"];

/**
 * 这张片单眼下有没有不用人管、自己会往下走的事：暂停、继续、删除还没做完，下载任务在排队或在下，
 * 在整理、在写入媒体库，或者在等 Plex 扫描。定时刷新按它定间隔（lib/polling.ts 的 usePolling）：
 * 页面上的片单都停着时不必盯得那么紧。
 * 等人处理的（待选片源、待核对入库、缺字幕、出了问题）和只能等的（还没播出、字幕组还没发）都不算。
 * 片库列表里的一项和片单详情都能问；详情多知道的几件事（staging 之后的）列表里没有，自然略过。
 */
export function inFlight(c: Data): boolean {
  if (c.state !== "active") return c.state !== "paused";
  if (c.cancelled) return false;
  const stages: Record<string, number> = c.readiness?.stages || {};
  const transfers = c.download_progress;
  if (transfers?.statuses?.some((status: string) => movingTransfers.includes(status))) return true;
  if (transfers?.cloud && transfers.cloud.phase !== "failed") return true;
  if (stages.plex) return true;
  if (
    c.staging ||
    c.mapping_progress?.updating ||
    // 后端自己说「过一会儿再来看」：在等整理、在识别分集，或者有预览正在生成。
    c.organize_progress?.retry_after ||
    c.adoption_state?.phase === "scanning" ||
    c.subtitle_autofill?.state === "queued"
  )
    return true;
  // 下载好了还没入库的集：没停下来等人，就是后台正在整理。
  const held =
    c.awaiting_preview ||
    heldStages.includes(c.organize_progress?.stage) ||
    c.failure ||
    c.report?.issues?.length ||
    scopePending(c);
  return !!stages.organizing && !held;
}

export function readyCount(c: Data): { label: string; done: number; total: number } {
  const r = c.readiness || {};
  const plex = r.plex && r.plex !== "off";
  return {
    // 没连 Plex 时，能确认的只到「文件和字幕都已放进媒体库」这一步。
    label: scopePending(c) ? "可播放集数" : plex ? "Plex 就绪" : "已就绪",
    done: (plex ? r.ready : r.settled) || 0,
    total: r.total || 0,
  };
}

/**
 * 片名后面的就绪标记：这部作品每一集都能看了，不用在每张卡片上再写一遍「Plex 就绪」。
 * 连着 Plex 时是一枚 Plex 配色的圆标（金色底、朝右的深色箭头），意思是在 Plex 里可以播了。
 * 没连 Plex 时能确认的只到「文件和字幕都已入库」，换成灰色圆标加对勾，不借 Plex 的样子。
 * label 是鼠标停上去和读屏时说的话；旁边已经写了字、或者外层自己有朗读文字时传 quiet，
 * 读屏就不再念一遍。
 */
export function ReadyBadge({
  plex = true,
  label = plex ? "Plex 就绪" : "已就绪",
  quiet = false,
}: {
  plex?: boolean;
  label?: string;
  quiet?: boolean;
}) {
  const said = quiet
    ? { "aria-hidden": true as const }
    : { role: "img", "aria-label": label, title: label };
  return (
    <span className={"ready-badge" + (plex ? " is-plex" : "")} {...said}>
      <svg viewBox="0 0 24 24" aria-hidden="true">
        <circle className="ready-badge-disc" cx="12" cy="12" r="10" />
        {plex ? (
          <path className="ready-badge-arrow" d="M9.2 6.9h3.3l3.6 5.1-3.6 5.1H9.2l3.6-5.1z" />
        ) : (
          <path className="ready-badge-check" d="m7.6 12.5 3 3 5.8-6.4" />
        )}
      </svg>
    </span>
  );
}

// 进度条上从左到右的顺序，和一集往前走的顺序相反：已经到位的在前。
const drawn: Stage[] = ["ready", "library", "plex", "subtitle", "organizing", "downloading", "waiting"];

/**
 * 一条进度加一行说明。颜色只有三种意思：绿＝文件已经到位（实心是 Plex 也看到了，
 * 浅色是还在等它扫描），琥珀＝等你处理，灰＝还在路上。下面那行是图例，也是待办。
 * 库里原本就有的集也算到位，下面另外写明有几集，和这张片单收来的分得开。
 * 观看进度来自 Plex，只写字，不往进度条上叠。
 */
export function ReadyMeter({ collection: c, link = false }: { collection: Data; link?: boolean }) {
  const r = c.readiness;
  if (!r) return null;
  const { label, done, total } = readyCount(c);
  const episodes: Data[] = r.episodes || [];
  const stages: Record<string, number> = r.stages || {};
  const full = total > 0 && done >= total;
  const pending = pendingStages(c);
  const asked = requestedText(c);
  const watch = watchText(r, c.work?.kind === "movie");
  const url: string = link ? r.open_url || "" : "";
  return (
    <div
      className={"meter ready-meter" + (full ? " is-full" : "")}
      role="group"
      aria-label={`${label} ${done}/${total}`}
    >
      <div className="meter-head">
        {/* 全部就绪由片名旁的就绪标记来说，这里只是这条进度的名字，不再变绿打勾。 */}
        <span>{label}</span>
        <b>
          {done}
          <i> / {total}</i>
        </b>
      </div>
      <div className="meter-track" aria-hidden="true">
        {episodes.length > 0 && episodes.length <= 64
          ? episodes.map((episode) => (
              <i
                key={episode.key}
                className={"s-" + episode.stage}
                title={
                  episodeLabel(episode.key) +
                  " · " +
                  stageName(episode.stage, c) +
                  (episode.watched ? " · 已看" : "")
                }
              />
            ))
          : // 集数太多画不下一集一格，改成按比例分段。
            drawn
              .filter((stage) => stages[stage])
              .map((stage) => (
                <i key={stage} className={"s-" + stage} style={{ flexGrow: stages[stage] }} />
              ))}
      </div>
      {(asked || pending.length > 0 || watch || url) && (
        <div className="ready-foot">
          {asked && <span className="ready-asked">{asked}</span>}
          {pending.length > 0 && (
            <ul className="ready-stages">
              {pending.map((item) => (
                <li key={item.text} className={"s-" + item.stage}>
                  {item.text}
                </li>
              ))}
            </ul>
          )}
          {(watch || url) && (
            <p className={"watch-line" + (r.watch ? " is-" + r.watch.state : "")}>
              {watch && <span>{watch}</span>}
              {url && <PlexLink href={url} />}
            </p>
          )}
        </div>
      )}
    </div>
  );
}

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
  return `${seen} · 下一集 ${key} ${next.stage === "ready" ? "已就绪" : stageLabels[next.stage as Stage] || ""}`.trim();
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
