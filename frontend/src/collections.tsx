import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Back, Cover, Empty, EpisodeMeter, Frame, Notice, Pill, Tone } from "./ui";
import { api, Data } from "./api/client";
import { forgetKept, useAction, useLoad } from "./api/load";
import { bytes } from "./lib/format";
import { go } from "./lib/navigation";
import type { SourceTier } from "./lib/source";
import { Icon } from "./icons";
import Releases from "./Releases";
import { ArchiveScope, SeasonProgress, unresolvedPackFiles } from "./ArchiveScope";
import Subtitles from "./Subtitles";
import SubscribePanel, { verdictBadge } from "./SubscribePanel";
import Resequence from "./Resequence";
import OtherFilm from "./OtherFilm";
import { DetailPlaceholder, useReveal, useWorkArt, warmCollection, WorkBanner } from "./artwork";
import { ReadyBadge, ReadyMeter, scopePending, watchText } from "./readiness";
import { usePollTick } from "./polling";
import type {
  CloudBoostMany,
  CollectionBase,
  CollectionDetail,
  CollectionList,
  CollectionSibling,
  CollectionSubscription,
  CompareOrderRequest,
  IssueDecision,
  PlanApply,
  ReportRow,
  SourceCleanupPreview,
  SourceCleanupRun,
  UpgradeToggle,
} from "./api/types";
import { PosterBar, PosterFlag, PosterTileBody } from "./poster";
import "./collections.css";

const stages = [
  ["downloaded", "下载"],
  ["subtitle_satisfied", "字幕"],
  ["published", "入库"],
] as const;

function reportRows(c: CollectionBase): ReportRow[] {
  return (
    c.report?.rows ||
    c.targets.map((t) => ({ ...t, status: "missing" }))
  );
}

function Counts({ collection: c }: { collection: CollectionBase }) {
  const p = c.progress;
  const rows = reportRows(c);
  return (
    <div className="counts">
      {stages.map(([key, label]) => (
        <EpisodeMeter
          key={key}
          label={label}
          done={p[key === "subtitle_satisfied" ? "subtitled" : key] || 0}
          total={p.total || 0}
          cells={rows.map((r) => ({
            ok: !!r[key],
            note: (r.key === "movie" ? "电影" : r.key) + " " + (r.title || ""),
          }))}
        />
      ))}
    </div>
  );
}

const controlNames: Record<string, string> = {
  paused: "已暂停",
  pausing: "正在暂停",
  resuming: "正在继续",
  deleting: "正在删除",
};

// "入库前预览" holds finished files back until they are looked at.
// 片库列表不带逐集明细，由后端算好放在 awaiting_preview；详情里有明细，就地算。
function awaitsPreview(c: CollectionBase) {
  if ("awaiting_preview" in c && typeof c.awaiting_preview === "boolean") {
    return c.awaiting_preview;
  }
  return (
    !!c.policy?.preview &&
    reportRows(c).some((r) => r.status === "ready" && !r.published)
  );
}

// 文件都已入库，只差字幕：不会自己往下走了，得有人来补或者标记不需要。
function lacksSubtitles(c: CollectionBase): number {
  const r = c.readiness;
  const stages = r?.stages || {};
  if (!r || r.done || stages.downloading || stages.organizing || stages.waiting) return 0;
  return stages.subtitle || 0;
}

function downloadStatus(c: CollectionBase) {
  if (controlNames[c.state]) return controlNames[c.state];
  if (c.cancelled) return "已停止跟踪";
  const pending = scopePending(c);
  if (pending) return `${pending} 个视频待核对`;
  // 连着 Plex 时，整理完的作品只需要回答一件事：Plex 里看得到了吗。
  const r = c.readiness;
  if (r?.done && r.plex !== "off") {
    return r.ready >= r.total ? "Plex 就绪" : "已入库 · 等 Plex 扫描";
  }
  if (lacksSubtitles(c)) return `缺字幕 ${lacksSubtitles(c)} 集`;
  if (c.lifecycle === "aired") {
    const pub = c.progress?.published || 0;
    const total = c.progress?.total || 0;
    return total > 0 && pub >= total ? "已完结 · 全集已入库" : "已完结";
  }
  if (c.lifecycle === "tracking") {
    if (
      c.subscription &&
      (!c.subscription.enabled || c.subscription.status === "paused")
    ) {
      return "追更已暂停";
    }
    if (c.subscription?.last_error) return "追更规则异常";
    const pub = c.progress?.published || 0;
    const total = c.progress?.total || 0;
    return `追更中 ${pub}/${total}`;
  }
  if (c.report?.complete) {
    if (c.report.source_cleanup?.status === "completed") return "已归档，源文件已清理";
    if (c.report.source_cleanup?.status === "pending") return "已归档，待清理源文件";
    if (c.report.source_cleanup?.status === "protected") return "已归档（保留源文件）";
    return "已归档";
  }
  const p = c.download_progress;
  if (!p?.count) return "等待选择片源";
  if (awaitsPreview(c)) return "待核对入库";
  if (c.failure || c.report?.issues?.length) return "待处理";
  if (p.fraction === 1) return r?.stages?.organizing ? "整理中" : "下载完成";
  if (p.statuses.includes("downloading")) return "下载中";
  if (p.statuses.includes("checking")) return "校验中";
  if (p.statuses.includes("paused_remote")) return "下载器已暂停";
  if (p.statuses.includes("metadata")) return "等待种子元数据";
  return "等待下载";
}

function statusTone(c: CollectionBase): Tone | "muted" {
  const controlFailed = controlNames[c.state] && c.failure;
  if ((c.cancelled || controlNames[c.state]) && !controlFailed) {
    return "muted";
  }
  if (scopePending(c) || lacksSubtitles(c)) return "warn";
  if (c.lifecycle === "archived" || (c.kind !== "tracking" && c.report?.complete)) {
    return "ok";
  }
  if (
    c.failure ||
    c.report?.issues?.length ||
    awaitsPreview(c) ||
    c.subscription?.last_error ||
    (c.kind !== "tracking" && !c.download_progress?.count)
  )
    return "warn";
  return "info";
}

// 每一集都就绪了，但还挂着一件要人来看的事（导航角标数的就是这些）：就绪标记照给，另外说一句是什么事。
function settledFault(c: CollectionBase): string {
  if (statusTone(c) !== "warn") return "";
  if (c.failure || c.report?.issues?.length) return "待处理";
  if (awaitsPreview(c)) return "待核对入库";
  return c.subscription?.last_error ? "追更规则异常" : "";
}

// 「Plex 就绪」不贴胶囊：它由就绪标记来说（列表里跟在片名后面，片单页里在状态行开头）。
function StatusPill({ collection: c }: { collection: CollectionBase }) {
  const text = downloadStatus(c);
  if (text !== "Plex 就绪") return <Pill tone={statusTone(c)}>{text}</Pill>;
  const fault = settledFault(c);
  return fault ? <Pill tone="warn">{fault}</Pill> : null;
}

function sourceTierOf(c: CollectionBase): SourceTier | null {
  const raw = "source_tier" in c ? c.source_tier : c.report?.source_tier;
  if (raw === "bd" || raw === "web" || raw === "mixed" || raw === "unknown") {
    return raw;
  }
  return null;
}

function SourceTierBadge({ collection: c }: { collection: CollectionBase }) {
  const tier = sourceTierOf(c);
  if (tier === "bd") {
    return <span className="source-badge source-badge-bd">BD 压制</span>;
  }
  if (tier === "web") {
    return <span className="source-badge source-badge-web">WEB 源</span>;
  }
  if (tier === "mixed") {
    return <span className="source-badge source-badge-mixed">BD/WEB 混合</span>;
  }
  if (tier === "unknown") {
    return <span className="source-badge source-badge-unknown">已入库 · 片源未知</span>;
  }
  return null;
}

function DownloadProgress({ collection: c }: { collection: CollectionBase }) {
  const p = c.download_progress;
  if (!p?.count || c.report?.complete) return null;
  const percent =
    typeof p.fraction === "number" ? Math.round(p.fraction * 1000) / 10 : null;
  const cloud = cloudView(c);
  return (
    <div className="download-progress">
      <progress aria-label="下载进度" max={100} value={percent ?? undefined} />
      <div>
        <span>
          {p.known > 0
            ? bytes(p.completed_bytes) + " / " + bytes(p.total_bytes)
            : "等待下载大小"}
          {p.known > 0 && p.known < p.count && " · 部分任务大小待定"}
        </span>
        {percent !== null && <b>{percent}%</b>}
      </div>
      {cloud && (
        <>
          <progress
            className={"cloud-bar" + (cloud.failed ? " is-failed" : "")}
            aria-label="115 进度"
            max={100}
            value={cloud.failed ? 0 : (cloud.percent ?? undefined)}
          />
          <div>
            <span>
              {cloud.label}
              {cloud.amount && " · " + cloud.amount}
            </span>
            {cloud.percent !== null && <b>{cloud.percent}%</b>}
          </div>
          {cloud.message && (
            <small className={"cloud-note" + (cloud.failed ? " cloud-failed" : "")}>{cloud.message}</small>
          )}
        </>
      )}
      {c.control_note && <small>{c.control_note}</small>}
    </div>
  );
}

// At least one download has every byte and still holds its files. Downloads in
// progress are left alone; the preview lists them as skipped.
function hasSources(c: CollectionBase): boolean {
  return (c.download_progress?.finished || 0) > 0 && c.state !== "deleting";
}

// qB 正在下载的公开整包和单集，连接 OpenList 后可加速。
function canBoost(c: CollectionBase): boolean {
  return (c.download_progress?.accelerable || 0) > 0 && c.state !== "deleting";
}

// 115 任务走到哪一步：海报角标用短的，进度区用长的。
const cloudSteps: Record<string, [string, string]> = {
  queued: ["115 排队", "等待提交"],
  cloud: ["115 云下载", "云端下载"],
  review: ["115 核对", "核对文件清单"],
  sync: ["115 回传", "回传到本地"],
  installing: ["115 交接", "交接文件"],
  checking: ["115 校验", "等待 qB 校验"],
  restoring: ["115 恢复", "恢复原文件"],
};

type CloudView = {
  short: string;
  label: string;
  percent: number | null;
  amount: string;
  message: string;
  failed: boolean;
};

// 片单里进行中（没有就是失败了）的 115 任务；海报和进度区都按它来写。
function cloudView(c: CollectionBase): CloudView | null {
  const j = c.download_progress?.cloud;
  if (!j) return null;
  const name = j.kind === "direct" ? "115 云下载" : "115 加速";
  if (j.phase === "failed") {
    return { short: "", label: name + "未完成", percent: null, amount: "", message: j.message, failed: true };
  }
  const [short, step] = cloudSteps[j.phase] || ["115", j.phase];
  const syncing = j.phase === "sync" && j.total > 0;
  const fraction = j.phase === "cloud" ? j.progress : syncing ? j.done / j.total : null;
  return {
    short,
    // 任务自己的说明更具体（比如在等 qB 移文件、第几次重试），有就用它。
    label: name + " · " + (j.message || step) + (j.count > 1 ? `（${j.count} 个任务）` : ""),
    percent: fraction === null ? null : Math.round(fraction * 1000) / 10,
    amount: syncing ? bytes(j.done) + " / " + bytes(j.total) : "",
    message: "",
    failed: false,
  };
}

function boostReceipt(result: Data): { text: string; tone: Tone } {
  const skipped: Data[] = result.skipped || [];
  const parts: string[] = [];
  if (result.boosted) parts.push(`已开始用 115 加速 ${result.boosted} 个下载任务`);
  if (skipped.length) {
    const first = skipped[0];
    parts.push(
      `${skipped.length} 个任务未加速：${first.title ? `《${first.title}》` : ""}${first.reason}`,
    );
  }
  return {
    text: parts.join("；") || "没有可加速的下载任务",
    tone: result.boosted && !skipped.length ? "ok" : "warn",
  };
}

function cleanupReceipt(result: Data): { text: string; tone: Tone } {
  const items: Data[] = result.items || [];
  const kept = items.flatMap((i) => i.kept || []);
  const errors = items.flatMap((i) => i.errors || []);
  const parts: string[] = [];
  if (result.transfers) {
    parts.push(`已清理 ${result.files} 个下载源文件（${bytes(result.bytes)}）`);
  }
  if (kept.length) parts.push(`保留 ${kept.length} 个文件：${kept[0].reason}`);
  if (errors.length) {
    parts.push(`${result.failed} 个下载任务未能清理：${errors[0].reason}`);
  }
  return {
    text: parts.join("；") || "没有清理任何文件",
    tone: errors.length ? "warn" : "ok",
  };
}

function CleanupConfirm({
  ids,
  title,
  onClose,
  onDone,
}: {
  ids: string[];
  title?: string;
  onClose: () => void;
  onDone: (text: string, tone: Tone) => void;
}) {
  const [preview, setPreview] = useState<Data | null>(null);
  const [error, setError] = useState("");
  const action = useAction();
  const key = ids.join(",");
  useEffect(() => {
    const abort = new AbortController();
    setPreview(null);
    setError("");
    api("/source-cleanup/preview", "POST", { ids } satisfies SourceCleanupPreview, abort.signal)
      .then(setPreview)
      .catch((e) => {
        if (!abort.signal.aborted) setError((e as Error).message);
      });
    return () => abort.abort();
  }, [key]);
  const items: Data[] = preview?.items || [];
  const several = ids.length > 1;
  const ready = !!preview && preview.transfers > 0;
  const fonts = items.reduce((n, i) => n + (i.fonts || 0), 0);
  // One line per order and reason, so twelve episodes with the same reason read as one.
  const skipped = new Map<string, number>();
  for (const item of items) {
    for (const s of item.skipped || []) {
      const line = (several ? `《${item.title}》` : "") + s.reason;
      skipped.set(line, (skipped.get(line) || 0) + 1);
    }
  }
  const skippedLines = [...skipped.entries()];
  return (
    <div
      className="delete-confirm cleanup-confirm"
      role="group"
      aria-label="确认清理源文件"
    >
      <strong>
        {several
          ? `清理 ${ids.length} 个片单的下载源文件？`
          : `清理《${title || items[0]?.title || ""}》的下载源文件？`}
      </strong>
      {!preview && !error && <p>正在核对下载器任务和源文件…</p>}
      {preview && ready && (
        <p>
          将从下载器移除 {preview.transfers} 个任务并停止做种，删除其中{" "}
          {preview.files} 个下载文件，共 {bytes(preview.bytes)}
          。媒体库里的文件不受影响。
          {preview.shared_bytes > 0 &&
            ` 其中 ${bytes(preview.shared_bytes)} 还有其他硬链接（例如媒体库里的成品），删除后不会释放这部分空间。`}
        </p>
      )}
      {preview && !ready && <p>没有可清理的源文件。</p>}
      {ready &&
        items
          .filter((i) => i.unlinked_count > 0)
          .map((i) => (
            <p className="cleanup-warn" key={i.id}>
              {several && `《${i.title}》`}有 {i.unlinked_count}{" "}
              个视频没有入库记录（{i.unlinked.slice(0, 3).join("、")}
              {i.unlinked_count > 3 ? " 等" : ""}
              ），删除后需要重新下载。
            </p>
          ))}
      {ready && fonts > 0 && (
        <p>
          {preview.font_root
            ? `${fonts} 个字体文件会先收集到字体目录，再删除。`
            : (
              <>
                尚未设置字体目录，{fonts} 个字体文件会保留。可在{" "}
                <a href="#/settings?section=library&panel=roots">设置 → 目录与入库</a> 中设置。
              </>
            )}
        </p>
      )}
      {skippedLines.length > 0 && (
        <>
          <p>以下下载任务不会清理：</p>
          <ul className="cleanup-skipped">
            {skippedLines.slice(0, 6).map(([line, count]) => (
              <li key={line}>
                {line}
                {count > 1 && `（${count} 个任务）`}
              </li>
            ))}
            {skippedLines.length > 6 && <li>另有 {skippedLines.length - 6} 项</li>}
          </ul>
        </>
      )}
      <Notice tone="error">{error || action.message}</Notice>
      <div className="actions">
        <button disabled={action.busy} onClick={onClose}>
          {ready ? "取消" : "关闭"}
        </button>
        {ready && (
          <button
            className="danger"
            disabled={action.busy}
            onClick={() =>
              action.run(async () => {
                const result = await api("/source-cleanup", "POST", {
                  ids,
                  token: preview.token,
                } satisfies SourceCleanupRun);
                const receipt = cleanupReceipt(result);
                onDone(receipt.text, receipt.tone);
              })
            }
          >
            {action.busy ? "正在清理…" : "确认清理"}
          </button>
        )}
      </div>
    </div>
  );
}

function DownloadActions({
  collection: c,
  changed,
  removed,
  notify,
}: {
  collection: CollectionBase;
  changed: () => void;
  removed: (message: string) => void;
  notify?: (text: string, tone: Tone) => void;
}) {
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [confirmCleanup, setConfirmCleanup] = useState(false);
  const [cleaned, setCleaned] = useState<{ text: string; tone: Tone } | null>(
    null,
  );
  const action = useAction();
  const deleting = c.state === "deleting";
  const resume =
    c.cancelled || c.state === "paused" || c.state === "resuming";
  // 有可加速的 qB 任务时才去问 OpenList 连没连上。
  const boostable = canBoost(c) && c.state === "active" && !c.cancelled;
  const connected = !!useLoad(boostable ? "/openlist" : "").data?.connected;
  async function control(name: string) {
    try {
      const result = await api(
        "/collections/" + c.id + (name === "delete" ? "" : "/" + name),
        name === "delete" ? "DELETE" : "POST",
      );
      if (name === "delete") {
        // 片单页的数据会留在内存里（见 keptGet）：删掉以后按浏览器的后退，不该再画出这张片单。
        forgetKept("/collections/" + c.id);
        removed(
          ["已删除片单", result.note]
            .filter(Boolean)
            .join("。"),
        );
      } else {
        changed();
      }
    } catch (error) {
      changed();
      throw error;
    }
  }
  return (
    <div className="download-actions">
      {!confirmDelete && !confirmCleanup && (
        <div className="actions">
          {boostable && connected && (
            <button
              disabled={action.busy}
              onClick={() =>
                action.run(async () => {
                  const result = await api("/cloud-boost", "POST", {
                    ids: [c.id],
                  } satisfies CloudBoostMany);
                  changed();
                  if (!result.boosted) {
                    throw new Error(result.skipped?.[0]?.reason || "没有可加速的下载任务");
                  }
                })
              }
            >
              <Icon name="download" size={15} />
              115 加速
            </button>
          )}
          {hasSources(c) && (
            <button
              disabled={action.busy}
              onClick={() => {
                setCleaned(null);
                setConfirmCleanup(true);
              }}
            >
              <Icon name="box" size={15} />
              清理源文件
            </button>
          )}
          {!deleting && (c.cancelled || !c.report?.complete) && (
            <button
              disabled={action.busy}
              onClick={() =>
                action.run(() => control(resume ? "resume" : "pause"))
              }
            >
              <Icon name={resume ? "play" : "pause"} size={15} />
              {c.cancelled
                ? "恢复跟踪"
                : resume
                  ? "继续"
                  : c.state === "pausing"
                    ? "重试暂停"
                    : "暂停"}
            </button>
          )}
          <button
            className="quiet"
            disabled={action.busy}
            onClick={() => setConfirmDelete(true)}
          >
            <Icon name="trash" size={15} />
            {deleting ? "重试删除" : "删除"}
          </button>
        </div>
      )}
      {confirmDelete && (
        <div
          className="delete-confirm"
          role="group"
          aria-label="确认删除片单"
        >
          <strong>删除《{c.work.title}》的片单？</strong>
          <p>
            媒体库文件和当前仍在下载目录中的文件会保留。外部任务和其他片单共用的任务继续由下载器管理。
          </p>
          <div className="actions">
            <button
              disabled={action.busy}
              onClick={() => setConfirmDelete(false)}
            >
              取消
            </button>
            <button
              className="danger"
              disabled={action.busy}
              onClick={() => action.run(() => control("delete"))}
            >
              确认删除
            </button>
          </div>
        </div>
      )}
      {confirmCleanup && (
        <CleanupConfirm
          ids={[c.id]}
          title={c.work.title}
          onClose={() => setConfirmCleanup(false)}
          onDone={(text, tone) => {
            setConfirmCleanup(false);
            if (notify) notify(text, tone);
            else setCleaned({ text, tone });
            changed();
          }}
        />
      )}
      <Notice tone={action.message ? "error" : "warn"}>
        {action.message || (c.failure && controlNames[c.state] && c.failure)}
      </Notice>
      {cleaned && <Notice tone={cleaned.tone}>{cleaned.text}</Notice>}
    </div>
  );
}

type WatchFilter = "all" | "unwatched" | "watching" | "watched";
const watchFilters: [WatchFilter, string][] = [
  ["all", "全部"],
  ["unwatched", "没看过"],
  ["watching", "在看"],
  ["watched", "已看完"],
];

type SourceFilter = "all" | "bd" | "web" | "unknown";
const sourceFilters: [SourceFilter, string][] = [
  ["all", "全部片源"],
  ["bd", "BD 压制"],
  ["web", "WEB 源"],
  ["unknown", "片源未知"],
];

function matchesWatchFilter(c: CollectionBase, key: WatchFilter): boolean {
  return key === "all" || c.readiness?.watch?.state === key;
}

function matchesSourceFilter(c: CollectionBase, key: SourceFilter): boolean {
  if (key === "all") return true;
  const tier = sourceTierOf(c);
  if (key === "bd") return tier === "bd" || tier === "mixed";
  if (key === "web") return tier === "web" || tier === "mixed";
  return tier === "unknown" || tier === null;
}

// 番剧、剧场版、特别篇分开看。元数据库只分「剧集」和「电影」，没有 OVA 这一类：
// OVA 在那边大多记在剧集的特别篇（S00）里，所以只收特别篇的片单归到「特别篇 · OVA」。
type KindFilter = "all" | "series" | "movie" | "special";
const kindFilters: [KindFilter, string][] = [
  ["all", "全部"],
  ["series", "番剧"],
  ["movie", "剧场版"],
  ["special", "特别篇 · OVA"],
];
const KIND_KEY = "hoshi:library-kind";

function kindOf(c: CollectionBase): Exclude<KindFilter, "all"> {
  if (c.work.kind === "movie") return "movie";
  const seasons = (c.targets || []).map((t) => t.season);
  return seasons.length && seasons.every((season) => season === 0) ? "special" : "series";
}

function matchesKindFilter(c: CollectionBase, key: KindFilter): boolean {
  return key === "all" || kindOf(c) === key;
}

function savedKind(): KindFilter {
  try {
    const kind = localStorage.getItem(KIND_KEY);
    return kindFilters.some(([key]) => key === kind) ? (kind as KindFilter) : "all";
  } catch {
    return "all";
  }
}

// 片库默认是一面海报墙，像媒体库那样翻；要暂停、删除、看下载进度时切到列表。选过的看法记在浏览器里。
type LibraryView = "posters" | "list";
const VIEW_KEY = "hoshi:library-view";
function savedView(): LibraryView {
  try {
    return localStorage.getItem(VIEW_KEY) === "list" ? "list" : "posters";
  } catch {
    return "posters";
  }
}

// 每一集的文件和字幕都已到位（连着 Plex 时 Plex 也看到了），也没有暂停、删除这类操作还在进行。
// 停止跟踪时还缺着集的不算：done 只说「不会再有东西来了」，不说每一集都在。
function isSettled(c: CollectionBase): boolean {
  const r = c.readiness;
  return !!r?.done && r.ready >= r.total && !controlNames[c.state] && !scopePending(c);
}

// 就绪标记的样子和意思。没连 Plex 时，能确认的只到「文件和字幕都已放进媒体库」，
// 标记也不用 Plex 的样子。
function viaPlex(c: CollectionBase): boolean {
  return c.readiness?.plex !== "off";
}

function settledLabel(c: CollectionBase): string {
  return viaPlex(c) ? "Plex 就绪" : "已就绪";
}

const tierMarks: Record<SourceTier, string> = {
  bd: "BD",
  web: "WEB",
  mixed: "BD/WEB",
  unknown: "",
};

// 轮询每次都拿到一批新对象。内容没变的片单沿用上次的对象，海报卡片（React.memo）就不用重画。
function useSameItems<T extends { id: string }>(items: T[]): T[] {
  const seen = useRef(new Map<string, { text: string; item: T }>());
  return useMemo(() => {
    const next = new Map<string, { text: string; item: T }>();
    const same = items.map((item) => {
      const text = JSON.stringify(item);
      const old = seen.current.get(item.id);
      const kept = old && old.text === text ? old : { text, item };
      next.set(item.id, kept);
      return kept.item;
    });
    seen.current = next;
    return same;
  }, [items]);
}

// ---- 同一部作品的几张片单 ----
// 片单按季建（追更和洗版都只认单季），媒体库和 Plex 里却是一部剧一个文件夹。
// 海报墙照后者排：同一部作品的几张片单合成一张海报，点进去在片单页切换季。

/** 片单收的是哪几季（0 是特别篇）；只收一季时再说从第几集到第几集。 */
type Scope = { seasons: number[]; first: number | null; last: number | null };

function scopeOf(c: CollectionBase): Scope {
  const seasons = new Set<number>();
  let first = Infinity;
  let last = -Infinity;
  for (const t of c.targets || []) {
    if (typeof t.season === "number") seasons.add(t.season);
    if (typeof t.episode === "number") {
      first = Math.min(first, t.episode);
      last = Math.max(last, t.episode);
    }
  }
  const one = seasons.size === 1 && first <= last;
  return {
    seasons: [...seasons].sort((a, b) => a - b),
    first: one ? first : null,
    last: one ? last : null,
  };
}

/** 按正片季说：「第 2 季」「第 1–3 季」「第 1、3 季」；只有特别篇时是「特别篇」，电影为空。 */
function seasonsName(seasons: number[]): string {
  const regular = seasons.filter((s) => s > 0);
  if (!regular.length) return seasons.length ? "特别篇" : "";
  const run = regular.every((s, i) => i === 0 || s === regular[i - 1] + 1);
  const text =
    regular.length === 1
      ? String(regular[0])
      : run
        ? regular[0] + "–" + regular[regular.length - 1]
        : regular.join("、");
  return `第 ${text} 季`;
}

/** 片单的叫法。只收了一季的后半段（分割放送、中途开始追）时带上集数：「第 1 季 13–24 集」。 */
function scopeName(scope: Scope): string {
  const name = seasonsName(scope.seasons);
  if (!name || scope.first === null || scope.last === null || scope.first <= 1) return name;
  return scope.first === scope.last
    ? `${name} 第 ${scope.first} 集`
    : `${name} ${scope.first}–${scope.last} 集`;
}

/** 海报角标里放得下的写法：S2、S1–2、SP。 */
function scopeMark(scope: Scope): string {
  const regular = scope.seasons.filter((s) => s > 0);
  if (!regular.length) return scope.seasons.length ? "SP" : "";
  return (
    "S" + (regular.length === 1 ? regular[0] : regular[0] + "–" + regular[regular.length - 1])
  );
}

/** 「12 集」「第 2 季 · 12 集」「2 季 · 25 集」「特别篇 · 2 集」「电影」。第 1 季是默认的，不写。 */
// 后面单独播出的那一段还没开始收时，写成「24/36 集」。
function collected(total: number, later: number): string {
  return (later ? `${total - later}/${total}` : total) + " 集";
}

function scaleOf(members: CollectionBase[]): string {
  if (members[0].work.kind === "movie") return "电影";
  const seasons = new Set<number>();
  let episodes = 0,
    later = 0;
  for (const c of members) {
    for (const season of scopeOf(c).seasons) seasons.add(season);
    episodes += c.progress.total || 0;
    later += c.report?.later?.length || 0;
  }
  const regular = [...seasons].filter((s) => s > 0);
  const name =
    regular.length > 1
      ? regular.length + " 季"
      : regular.length === 1 && regular[0] === 1
        ? ""
        : seasonsName([...seasons]);
  return [name, collected(episodes, later)].filter(Boolean).join(" · ");
}

function workKey(c: CollectionBase): string {
  const w = c.work;
  return w.source_id ? [w.provider, w.kind, w.source_id].join(":") : "collection:" + c.id;
}

function countWorks(items: CollectionBase[]): number {
  return new Set(items.map(workKey)).size;
}

type WorkGroup = { key: string; members: CollectionBase[] };

// 正片季在前，只有特别篇的排最后；同一季里先播的在前，再按建片单的先后。
function bySeason(a: CollectionBase, b: CollectionBase): number {
  const place = (c: CollectionBase): [number, number] => {
    const scope = scopeOf(c);
    return [scope.seasons.find((s) => s > 0) ?? Infinity, scope.first ?? 0];
  };
  const [x, y] = [place(a), place(b)];
  return x[0] - y[0] || x[1] - y[1] || a.created.localeCompare(b.created);
}

// 把片单按作品归组，组的先后照片单原来的顺序（最新的那张在哪，这部作品就排在哪）。
// 成员没变的组沿用上次的对象，海报卡片（React.memo）就不用重画。
function useWorkGroups(items: CollectionBase[]): WorkGroup[] {
  const seen = useRef(new Map<string, WorkGroup>());
  return useMemo(() => {
    const found = new Map<string, CollectionBase[]>();
    for (const c of items) {
      const key = workKey(c);
      const members = found.get(key);
      if (members) members.push(c);
      else found.set(key, [c]);
    }
    const next = new Map<string, WorkGroup>();
    const groups: WorkGroup[] = [];
    for (const [key, members] of found) {
      if (members.length > 1) members.sort(bySeason);
      const old = seen.current.get(key);
      const kept =
        old &&
        old.members.length === members.length &&
        old.members.every((m, i) => m === members[i])
          ? old
          : { key, members };
      next.set(key, kept);
      groups.push(kept);
    }
    seen.current = next;
    return groups;
  }, [items]);
}

// 一张海报只说一句状态，说的是这部作品里最该留意的那张片单：等人处理的先说，其次是还在路上的；
// 都就绪了就是挂着事的那张，再没有就是第一季。点海报进的也是这一张。
function leadOf(members: CollectionBase[]): CollectionBase {
  const open = members.filter((c) => !isSettled(c));
  return (
    open.find(scopePending) ||
    open.find((c) => statusTone(c) === "warn") ||
    open.find((c) => statusTone(c) === "info") ||
    open[0] ||
    members.find((c) => settledFault(c)) ||
    members[0]
  );
}

function tierOf(members: CollectionBase[]): SourceTier | null {
  const tiers = new Set(members.map(sourceTierOf).filter((t) => t !== null));
  const known = [...tiers].filter((t) => t !== "unknown");
  if (!known.length) return tiers.size ? "unknown" : null;
  return known.length === 1 ? known[0] : "mixed";
}

// 几季合在一起看到哪了：都看完、都没看照直说，否则说一共看了多少集。
// text 给读屏念，可以带下一集；chip 是海报右下角那枚小标，和首页一样只说「已看完」「已看 N 集」，
// 一集都没看完的不贴。
function watchOf(
  members: CollectionBase[],
): { text: string; state: string; chip: string } | null {
  const movie = members[0].work.kind === "movie";
  const chipOf = (state: string, watched: number) =>
    state === "watched" ? "已看完" : watched > 0 && !movie ? `已看 ${watched} 集` : "";
  if (members.length === 1) {
    const r = members[0].readiness;
    const text = watchText(r, movie);
    const state = r?.watch?.state || "";
    return text ? { text, state, chip: chipOf(state, r?.watch?.watched || 0) } : null;
  }
  const seen = members.flatMap((c) => (c.readiness?.watch ? [c.readiness.watch] : []));
  if (!seen.length) return null;
  if (seen.length === members.length && seen.every((w) => w.state === "watched")) {
    return { text: "已看完", state: "watched", chip: "已看完" };
  }
  if (seen.every((w) => w.state === "unwatched")) {
    return { text: "还没看", state: "unwatched", chip: "" };
  }
  const watched = seen.reduce((sum, w) => sum + (w.watched || 0), 0);
  return { text: `已看 ${watched} 集`, state: "watching", chip: chipOf("watching", watched) };
}

// 海报墙上的一张：一部作品。海报、片名、年份和季数集数，右上角片源、右下角看到哪了。
// 还有没就绪的，在海报底部说明是哪一季卡在哪一步，正在下载的再画一条进度。
const PosterCard = React.memo(function PosterCard({
  group,
  selecting,
  chosen,
  toggle,
  blocked,
  connected,
}: {
  group: WorkGroup;
  selecting: boolean;
  chosen: boolean;
  // 多选时整部作品一起选：把这几张片单都选上或都去掉。
  toggle: (ids: string[], on: boolean) => void;
  // 多选时选不了的原因；空字符串表示可以选。
  blocked: string;
  // 连上了 OpenList：还在下载的片单可以选来做 115 加速。
  connected: boolean;
}) {
  const members = group.members;
  const c = leadOf(members);
  const work = c.work;
  const several = members.length > 1;
  const settled = members.every(isSettled);
  // 几季合在一张海报上时，状态前面说明是哪一季的。
  const mark = several ? scopeMark(scopeOf(c)) : "";
  const season = several ? scopeName(scopeOf(c)) : "";
  // 正在用 115 下载或加速时，角标和进度条说的是 115 这一路走到哪了。
  const cloud = settled || scopePending(c) ? null : cloudView(c);
  const boosting = cloud && !cloud.failed ? cloud : null;
  const status = boosting ? boosting.label : downloadStatus(c);
  // 就绪的不贴状态，除非还挂着一件要人来看的事。
  const said = settled ? settledFault(c) : boosting ? boosting.short : status;
  const flag = said && mark ? mark + " · " + said : said;
  const p = c.download_progress;
  // 下载都完成以后（在等字幕、等下一集、等 Plex 扫描）进度一直是 100%，不再画。
  const percent = boosting
    ? boosting.percent === null
      ? null
      : Math.round(boosting.percent)
    : !settled && p?.count && !c.report?.complete && typeof p.fraction === "number" && p.fraction < 1
      ? Math.round(p.fraction * 100)
      : null;
  const tier = tierOf(members);
  const watch = watchOf(members);
  const facts = [work.year, scaleOf(members)].filter(Boolean).join(" · ");
  const body = (
    <PosterTileBody
      poster={work.poster}
      fallback={work.poster_fallback}
      overlay={
        <>
          {tier && tierMarks[tier] && (
            <span className={"source-pill source-pill-" + tier + " lib-tier"}>{tierMarks[tier]}</span>
          )}
          {flag && (
            <PosterFlag tone={settled ? "warn" : statusTone(c)} percent={percent}>
              {flag}
            </PosterFlag>
          )}
          {percent !== null && <PosterBar percent={percent} />}
          {watch?.chip && <span className="watch-chip lib-watch">{watch.chip}</span>}
        </>
      }
      title={work.title}
      sub={facts}
    />
  );
  const state = settled ? settledLabel(c) : [season, status].filter(Boolean).join(" ");
  const title = work.title + " · " + state;
  // 读屏时按「片名、年份集数、片源、状态」念，不照海报上各个角标的摆放顺序。
  const spoken = [
    work.title,
    facts,
    tier && tierMarks[tier],
    state + (!settled && percent !== null ? " " + percent + "%" : ""),
    watch?.text,
  ]
    .filter(Boolean)
    .join(" · ");
  if (selecting) {
    const able = !blocked;
    const pickable = members
      .filter((m) => hasSources(m) || (connected && canBoost(m)))
      .map((m) => m.id);
    return (
      <label
        className={"poster-tile lib-card selecting" + (able ? "" : " unavailable")}
        title={able ? title : blocked}
      >
        <input
          type="checkbox"
          aria-label={`选择《${work.title}》`}
          disabled={!able}
          checked={able && chosen}
          onChange={() => toggle(pickable, !chosen)}
        />
        {body}
      </label>
    );
  }
  return (
    <a
      className="poster-tile lib-card"
      href={"#/collections/" + c.id}
      title={title}
      aria-label={spoken}
      {...warmCollection(c.id, work)}
    >
      {body}
    </a>
  );
});

function CollectionCard({
  collection: c,
  changed,
  removed,
  notify,
  select,
}: {
  collection: CollectionBase;
  changed: () => void;
  removed: (message: string) => void;
  notify?: (text: string, tone: Tone) => void;
  select?: { chosen: boolean; toggle: () => void; blocked: string };
}) {
  return (
    <article
      className={
        "download-card" +
        (select ? " selecting" : "") +
        (select?.blocked ? " unavailable" : "")
      }
      {...warmCollection(c.id, c.work)}
    >
      {select && (
        <label className="card-select" title={select.blocked || undefined}>
          <input
            type="checkbox"
            aria-label={`选择《${c.work.title}》`}
            disabled={!!select.blocked}
            checked={!select.blocked && select.chosen}
            onChange={select.toggle}
          />
        </label>
      )}
      <div className="cover">
        <Cover src={c.work.poster} fallback={c.work.poster_fallback} alt="" />
      </div>
      <div className="download-card-title">
        <h2>
          <a href={"#/collections/" + c.id}>{c.work.title}</a>
          {isSettled(c) && <ReadyBadge plex={viaPlex(c)} label={settledLabel(c)} />}
        </h2>
        <small>
          {/* 列表里还是一季一行，所以每行都说清是哪一季。 */}
          {c.work.year} · {scaleOf([c])} · {c.work.provider.toUpperCase()}
        </small>
        <div className="collection-badges">
          <StatusPill collection={c} />
          <SourceTierBadge collection={c} />
        </div>
      </div>
      <div className="download-card-state">
        {/* 列表里只说看到哪了；去 Plex 的入口留在作品详情页。 */}
        <ReadyMeter collection={c} />
        <DownloadProgress collection={c} />
      </div>
      {!select && (
        <DownloadActions
          collection={c}
          changed={changed}
          removed={removed}
          notify={notify}
        />
      )}
    </article>
  );
}

const none: CollectionList["items"] = [];

function ScopeReminder({ orders }: { orders: CollectionBase[] }) {
  const [shown, setShown] = useState(true);
  useEffect(() => {
    const timer = window.setTimeout(() => setShown(false), 10000);
    return () => window.clearTimeout(timer);
  }, []);
  if (!shown) return null;
  const first = orders[0];
  const count = orders.reduce((sum, c) => sum + scopePending(c), 0);
  return (
    <div className="toast notice notice-warn scope-reminder" role="alert">
      <Icon name="alert" size={16} />
      <span>{orders.length} 张片单有 {count} 个视频待核对</span>
      <a href={"#/collections/" + first.id}>去核对</a>
      <button type="button" className="quiet toast-close" aria-label="关闭核对提醒" onClick={() => setShown(false)}>
        <Icon name="close" size={14} />
      </button>
    </div>
  );
}

export function Collections() {
  const [tick, T] = useState(0);
  const [receipt, setReceipt] = useState(
    () => new URLSearchParams(location.hash.split("?")[1]).get("notice") || "",
  );
  const [receiptTone, setReceiptTone] = useState<Tone>("ok");
  const [watchFilter, setWatchFilter] = useState<WatchFilter>("all");
  const [sourceFilter, setSourceFilter] = useState<SourceFilter>("all");
  const [pickedKind, setPickedKind] = useState<KindFilter>(savedKind);
  const [name, setName] = useState("");
  const [selecting, setSelecting] = useState(false);
  const [selected, setSelected] = useState<Set<string>>(() => new Set());
  const [confirmBatch, setConfirmBatch] = useState(false);
  const boost = useAction();
  // 只在多选时去问 OpenList 连没连上：没连上就不提供 115 加速。
  const connected = !!useLoad(selecting ? "/openlist" : "").data?.connected;
  const poll = usePollTick(3500);
  // keep：再次打开片库时先画出上次的结果，后台再刷新；导航上悬停时也会先去取（main.tsx）。
  const { data, error } = useLoad<CollectionList>("/collections", tick + poll, true);
  const listed = useSameItems(data?.items || none);
  // 已经并进 BD 收藏片单的追更片单只是记录：片库里不单列，海报、列表、筛选和就绪都只算 BD 那张。
  // 要看它，在 BD 片单页的「记录」里点开。
  const all = useMemo(() => {
    const ids = new Set(listed.map((c) => c.id));
    const shown = listed.filter((c) => !c.merged_into || !ids.has(c.merged_into));
    return shown.length === listed.length ? listed : shown;
  }, [listed]);
  const reviews = all.filter(scopePending);
  const [view, setView] = useState<LibraryView>(savedView);
  function show(next: LibraryView) {
    setView(next);
    try {
      localStorage.setItem(VIEW_KEY, next);
    } catch {
      // 存不下也不要紧，只是下次打开回到海报墙。
    }
  }
  // 选过的类型和看法一样记在浏览器里：只想看番剧的人，下次打开还是只有番剧。
  function showKind(next: KindFilter) {
    setPickedKind(next);
    try {
      localStorage.setItem(KIND_KEY, next);
    } catch {
      // 存不下也不要紧，只是下次打开回到全部。
    }
  }
  // 片库里有哪几类。只有一类时不画这排按钮；记下的那一类已经没有片单时当作「全部」。
  const kinds = useMemo(() => new Set(all.map(kindOf)), [all]);
  const kindFilter: KindFilter =
    pickedKind !== "all" && kinds.has(pickedKind) ? pickedKind : "all";
  // 观看状态只有连上 Plex 才有。
  const watchKnown = all.some((c) => c.readiness?.watch);
  const needle = name.trim().toLowerCase();
  // useMemo：筛选条件和片单都没变时沿用同一批数组，下面按作品归组才不用每次重画都重来。
  const { kindCountBase, watchCountBase, sourceCountBase, items } = useMemo(() => {
    const searchMatched = all.filter(
      (c) =>
        !needle ||
        [c.work.title, c.work.original_title, ...(c.work.aliases || [])]
          .join("\n")
          .toLowerCase()
          .includes(needle),
    );
    // 每排按钮上的数字，是其余几排筛完之后、这一排各选项各有多少。
    const watched = searchMatched.filter((c) => matchesWatchFilter(c, watchFilter));
    const sourced = searchMatched.filter((c) => matchesSourceFilter(c, sourceFilter));
    const sourceCountBase = watched.filter((c) => matchesKindFilter(c, kindFilter));
    return {
      kindCountBase: watched.filter((c) => matchesSourceFilter(c, sourceFilter)),
      watchCountBase: sourced.filter((c) => matchesKindFilter(c, kindFilter)),
      sourceCountBase,
      items: sourceCountBase.filter((c) => matchesSourceFilter(c, sourceFilter)),
    };
  }, [all, needle, kindFilter, watchFilter, sourceFilter]);
  // 海报墙一部作品一张海报，列表一张片单一行：筛选按钮上的数字跟着当前的看法数。
  const tally = (list: CollectionBase[]) => (view === "posters" ? countWorks(list) : list.length);
  const works = useMemo(() => countWorks(all), [all]);
  const hasFilters =
    kindFilter !== "all" || watchFilter !== "all" || sourceFilter !== "all" || needle !== "";
  // Only orders that are on screen are acted on, so a filter change never hides a choice.
  // 多选后可以清理源文件，也可以交给 115 加速；两样都做不了的片单选不了。
  const boostable = (c: CollectionBase) => connected && canBoost(c);
  const pickable = (c: CollectionBase) => hasSources(c) || boostable(c);
  const blocked = connected
    ? "没有待清理的源文件，也没有可 115 加速的任务"
    : "没有已下载完成、待清理的任务";
  const selectable = items.filter(pickable);
  const picked = selectable.filter((c) => selected.has(c.id));
  const toClean = picked.filter(hasSources).map((c) => c.id);
  const toBoost = picked.filter(boostable).map((c) => c.id);
  const allChosen = selectable.length > 0 && picked.length === selectable.length;
  function stopSelecting() {
    setSelecting(false);
    setSelected(new Set());
    setConfirmBatch(false);
    boost.clear();
  }
  // useCallback：海报卡片靠它保持不变才能跳过重画。
  const toggle = useCallback((id: string) => {
    setConfirmBatch(false);
    setSelected((old) => {
      const next = new Set(old);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }, []);
  // 海报墙上整部作品一起选。
  const toggleWork = useCallback((ids: string[], on: boolean) => {
    setConfirmBatch(false);
    setSelected((old) => {
      const next = new Set(old);
      for (const id of ids) {
        if (on) next.add(id);
        else next.delete(id);
      }
      return next;
    });
  }, []);
  // 海报墙按作品排：同一部作品的几季是一张海报（筛选之后只算筛出来的那几季）。
  const groups = useWorkGroups(items);
  // 未就绪的排在前面单独一栏：要留意、要处理的就是这几部。有一季没就绪，或者还挂着要人
  // 处理的事（换 BD 时旧版还在、照样能看），这部作品就算未就绪。
  const ready = (g: WorkGroup) => g.members.every((c) => isSettled(c) && !settledFault(c));
  const pending = groups.filter((g) => !ready(g));
  const shelves: { name: string; groups: WorkGroup[] }[] =
    pending.length && pending.length < groups.length
      ? [
          { name: "未就绪", groups: pending },
          { name: "已就绪", groups: groups.filter(ready) },
        ]
      : [{ name: "", groups }];
  return (
    <>
      <Frame title="片库" tag={all.length ? `${works} 部作品` : undefined} />
      {all.length > 0 && (
        <div className="collections-filters">
          {kinds.size > 1 && (
            <div className="segments" role="group" aria-label="按类型筛选">
              {kindFilters
                .filter(([key]) => key === "all" || kinds.has(key))
                .map(([key, label]) => (
                  <button
                    key={key}
                    className={kindFilter === key ? "chosen" : ""}
                    aria-pressed={kindFilter === key}
                    onClick={() => showKind(key)}
                  >
                    {label}
                    <span className="count">
                      {tally(kindCountBase.filter((c) => matchesKindFilter(c, key)))}
                    </span>
                  </button>
                ))}
            </div>
          )}
          {watchKnown && (
            <div className="segments" role="group" aria-label="按观看进度筛选">
              {watchFilters.map(([key, label]) => (
                <button
                  key={key}
                  className={watchFilter === key ? "chosen" : ""}
                  aria-pressed={watchFilter === key}
                  onClick={() => setWatchFilter(key)}
                >
                  {label}
                  <span className="count">
                    {tally(watchCountBase.filter((c) => matchesWatchFilter(c, key)))}
                  </span>
                </button>
              ))}
            </div>
          )}
          <div className="segments" role="group" aria-label="按片源筛选">
            {sourceFilters.map(([key, label]) => (
              <button
                key={key}
                className={sourceFilter === key ? "chosen" : ""}
                aria-pressed={sourceFilter === key}
                onClick={() => setSourceFilter(key)}
              >
                {label}
                <span className="count">
                  {tally(sourceCountBase.filter((c) => matchesSourceFilter(c, key)))}
                </span>
              </button>
            ))}
          </div>
          {/* 多选和查找跟筛选放在同一行、靠右，和左边的分段控件上下对齐。 */}
          <div className="collections-tools">
            <div className="segments view-switch" role="group" aria-label="片库的看法">
              {(
                [
                  ["posters", "海报", "grid"],
                  ["list", "列表", "rows"],
                ] as const
              ).map(([key, label, icon]) => (
                <button
                  key={key}
                  type="button"
                  className={view === key ? "chosen" : ""}
                  aria-pressed={view === key}
                  aria-label={label}
                  title={label}
                  onClick={() => show(key)}
                >
                  <Icon name={icon} size={16} />
                </button>
              ))}
            </div>
            <button
              type="button"
              aria-pressed={selecting}
              onClick={() => (selecting ? stopSelecting() : setSelecting(true))}
            >
              <Icon name={selecting ? "close" : "check"} size={15} />
              {selecting ? "退出多选" : "多选"}
            </button>
            {(all.length > 6 || name.trim() !== "") && (
              <input
                type="search"
                className="collections-find"
                aria-label="按片名查找"
                placeholder="按片名查找"
                value={name}
                onChange={(e) => setName(e.target.value)}
              />
            )}
          </div>
        </div>
      )}
      <Notice tone={error ? "error" : receiptTone}>{error || receipt}</Notice>
      {!selecting && reviews.length > 0 && (
        <ScopeReminder key={reviews.map((c) => c.id + ":" + scopePending(c)).join(",")} orders={reviews} />
      )}
      {data && !all.length && (
        <Empty>
          片库还是空的。在首页挑一部作品，订阅追更或整季下载后就能在这里查看进度。
          <button className="primary" onClick={() => go("/wall")}>
            去首页挑片
          </button>
        </Empty>
      )}
      {all.length > 0 && !items.length && (
        <Empty>
          这里没有符合条件的片单。
          {hasFilters && (
            <button
              type="button"
              onClick={() => {
                showKind("all");
                setWatchFilter("all");
                setSourceFilter("all");
                setName("");
              }}
            >
              重置筛选
            </button>
          )}
        </Empty>
      )}
      {view === "posters" ? (
        shelves.map((shelf) => (
          <section
            key={shelf.name}
            className="lib-shelf"
            aria-label={shelf.name || "片库作品"}
          >
            {shelf.name && (
              <h2>
                {shelf.name}
                <small>{shelf.groups.length}</small>
              </h2>
            )}
            <div className="lib-posters">
              {shelf.groups.map((g) => {
                const able = selecting && g.members.some(pickable);
                return (
                  <PosterCard
                    key={g.key}
                    group={g}
                    selecting={selecting}
                    chosen={able && g.members.filter(pickable).every((c) => selected.has(c.id))}
                    toggle={toggleWork}
                    blocked={selecting && !able ? blocked : ""}
                    connected={connected}
                  />
                );
              })}
            </div>
          </section>
        ))
      ) : (
        <div className="download-list">
          {items.map((c) => (
            <CollectionCard
              key={c.id}
              collection={c}
              select={
                selecting
                  ? {
                      chosen: selected.has(c.id),
                      toggle: () => toggle(c.id),
                      blocked: pickable(c) ? "" : blocked,
                    }
                  : undefined
              }
              changed={() => T((v) => v + 1)}
              notify={(text, tone) => {
                setReceipt(text);
                setReceiptTone(tone);
              }}
              removed={(message) => {
                setReceipt(message);
                setReceiptTone("ok");
                T((v) => v + 1);
              }}
            />
          ))}
        </div>
      )}
      {selecting && (
        <div className="selection-bar" role="region" aria-label="多选">
          {confirmBatch && toClean.length > 0 ? (
            <CleanupConfirm
              ids={toClean}
              onClose={() => setConfirmBatch(false)}
              onDone={(text, tone) => {
                setReceipt(text);
                setReceiptTone(tone);
                stopSelecting();
                T((v) => v + 1);
              }}
            />
          ) : (
            <div className="actions">
              <span className="selection-count">
                {selectable.length
                  ? `已选 ${picked.length} 个片单`
                  : connected
                    ? "当前列表没有可清理或可加速的片单"
                    : "当前列表没有已下载完成、待清理的片单"}
              </span>
              <button
                type="button"
                disabled={!selectable.length}
                onClick={() =>
                  setSelected(
                    allChosen ? new Set() : new Set(selectable.map((c) => c.id)),
                  )
                }
              >
                {allChosen ? "取消全选" : "全选"}
              </button>
              {connected && (
                <button
                  type="button"
                  disabled={!toBoost.length || boost.busy}
                  title={picked.length && !toBoost.length ? "选中的片单没有可加速的下载任务" : undefined}
                  onClick={() =>
                    boost.run(async () => {
                      const result = await api("/cloud-boost", "POST", {
                        ids: toBoost,
                      } satisfies CloudBoostMany);
                      const receipt = boostReceipt(result);
                      setReceipt(receipt.text);
                      setReceiptTone(receipt.tone);
                      stopSelecting();
                      T((v) => v + 1);
                    })
                  }
                >
                  <Icon name="download" size={15} />
                  {boost.busy ? "正在提交…" : "115 加速"}
                </button>
              )}
              <button
                type="button"
                className="danger"
                disabled={!toClean.length}
                title={picked.length && !toClean.length ? "选中的片单没有已下载完成的任务" : undefined}
                onClick={() => setConfirmBatch(true)}
              >
                <Icon name="box" size={15} />
                清理源文件
              </button>
              <button type="button" className="quiet" onClick={stopSelecting}>
                取消
              </button>
              <Notice tone="error">{boost.message}</Notice>
            </div>
          )}
        </div>
      )}
    </>
  );
}

const stateNames: Record<string, string> = {
  missing: "缺片",
  ready: "待入库",
  published: "已入库",
  mapping_conflict: "映射冲突",
  mapping_required: "待指定集号",
  subtitle_required: "待补字幕",
  subtitle_invalid: "字幕有误",
  target_conflict: "目标冲突",
  target_outside: "目标路径越界",
  order_conflict: "集序冲突",
  probe_unavailable: "缺少探测程序",
  probe_failed: "文件无法识别",
  file_unavailable: "文件不可读",
  audio_file_unavailable: "外挂音频不可读",
  audio_mux_unavailable: "无法合并音轨",
  no_space: "空间不足",
  disc_unsupported: "原盘待处理",
  external_segments: "分段文件待处理",
  path_escape: "路径越界",
  invalid_name: "文件名无效",
  library_root: "媒体库目录有误",
};

function rowState(r: ReportRow): { label: string; tone: Tone | "muted" } {
  if (r.replaced) return { label: "已换成 BD 版", tone: "muted" };
  if (r.status === "ready" && r.replaces?.length)
    return { label: "待替换旧版", tone: "info" };
  if (r.published) return { label: "已入库", tone: "ok" };
  if (r.status === "missing") return { label: "缺片", tone: "muted" };
  if (r.status === "ready") return { label: "待入库", tone: "info" };
  return { label: stateNames[r.status ?? ""] || "待处理", tone: "warn" };
}

function subtitleState(r: ReportRow): { label: string; tone: Tone | "muted" } {
  if (r.local_simplified && r.subtitle_satisfied)
    return { label: "自带简中", tone: "ok" };
  if (r.subtitle_assumed === "hardsub_zh_hans" || r.subtitle_assumption === "hardsub_zh_hans")
    return { label: "内嵌简中", tone: "ok" };
  if (r.subtitle_assumed === "hardsub_zh_hant" || r.subtitle_assumption === "hardsub_zh_hant")
    return { label: "内嵌繁中", tone: "ok" };
  if (r.subtitle_satisfied) return { label: "字幕已满足", tone: "ok" };
  if (r.waived) return { label: "不再补字幕", tone: "muted" };
  return { label: "字幕待补", tone: r.downloaded ? "warn" : "muted" };
}

/** 库里还是追更 WEB 版的一集，BD 走到了哪一步：没下就是「BD 未下载」，下了就接着
 *  这一行自己的状态（待入库、待替换旧版……）。 */
function BdStep({ row }: { row: ReportRow }) {
  if (!row.downloaded) return <Pill tone="muted">BD 未下载</Pill>;
  const step = rowState(row);
  return <Pill tone={step.tone}>BD {step.label}</Pill>;
}

function tierBadge(r: ReportRow): string {
  const tier = String(r.tier || "").toLowerCase();
  const rev = Number(r.revision || 1);
  if (tier === "web") return rev > 1 ? `WEB v${rev}` : "WEB";
  if (tier === "bdrip") return "BDRip";
  if (tier === "remux") return "Remux";
  if (tier === "tv") return "TV";
  return "";
}

const lifecycleSteps = [
  { key: "tracking", label: "追更" },
  { key: "aired", label: "完结" },
] as const;

function lifecycleStepIndex(lifecycle: string): number {
  switch (lifecycle) {
    case "tracking":
      return 0;
    case "aired":
    case "archived":
      return 1;
    default:
      return -1;
  }
}

function LifecycleBar({ lifecycle }: { lifecycle: string }) {
  const idx = lifecycleStepIndex(lifecycle);
  if (idx < 0) return null;
  return (
    <ol className="lifecycle-bar" aria-label="追更状态">
      {lifecycleSteps.map((step, i) => (
        <li
          key={step.key}
          className={i < idx ? "is-done" : i === idx ? "is-current" : ""}
        >
          <span>{step.label}</span>
        </li>
      ))}
    </ol>
  );
}

function TrackingTab({
  collection,
  onChange,
}: {
  collection: CollectionDetail;
  onChange: () => void;
}) {
  const [subTick, setSubTick] = useState(0);
  const [pollMsg, setPollMsg] = useState("");
  const pollAction = useAction();
  const { data, error } = useLoad<CollectionSubscription>(
    "/collections/" + collection.id + "/subscription",
    subTick,
  );
  const sub = data?.subscription || null;
  const items = sub?.items || [];

  return (
    <div className="tracking-tab">
      <section className="panel tracking-tab-bar">
        <div className="sectionline">
          <div>
            <h2>订阅状态与手动拉取</h2>
            <p className="muted">
              {sub
                ? `状态：${sub.status === "completed" ? "已完结停订" : sub.enabled ? "运行中" : "已暂停"}` +
                  (sub.last_polled_at
                    ? " · 最近检查 " +
                      new Date(sub.last_polled_at * 1000).toLocaleString("zh-CN", {
                        hour12: false,
                      })
                    : "")
                : "尚未绑定追番规则"}
            </p>
          </div>
          {sub && (
            <button
              type="button"
              disabled={pollAction.busy}
              onClick={() =>
                pollAction.run(async () => {
                  setPollMsg("");
                  const res = await api(
                    "/collections/" + collection.id + "/subscription/poll",
                    "POST",
                    {},
                  );
                  setPollMsg(
                    `本次检查完成：新提交 ${res.submitted || 0} 集` +
                      (res.submitted_v2 ? `，v2 洗集 ${res.submitted_v2} 集` : "") +
                      (res.submitted_primary
                        ? `，换成主字幕组 ${res.submitted_primary} 集`
                        : "") +
                      `，跳过 ${res.skipped || 0} 条`,
                  );
                  window.dispatchEvent(new Event("hoshi:tracking-changed"));
                  setSubTick((n) => n + 1);
                  onChange();
                })
              }
            >
              <Icon name="refresh" size={15} />
              {pollAction.busy ? "拉取中…" : "立即拉取"}
            </button>
          )}
        </div>
        <Notice tone={error || pollAction.message || sub?.last_error ? "warn" : "ok"}>
          {error || pollAction.message || sub?.last_error || pollMsg}
        </Notice>
      </section>

      {data && (
        <SubscribePanel
          key={collection.id + ":" + (sub?.id || "new")}
          mode={sub ? "edit" : "create"}
          work={collection.work}
          collectionId={collection.id}
          initial={sub}
          suggestedOffset={Number(data.suggested_offset || 0)}
          onSaved={() => {
            setSubTick((n) => n + 1);
            onChange();
          }}
          onDeleted={() => {
            setSubTick((n) => n + 1);
            onChange();
          }}
        />
      )}

      {items.length > 0 && (
        <section className="panel feed-audit-panel" aria-label="RSS 命中与跳过审计">
          <div className="sectionline">
            <div>
              <h2>RSS 决策审计</h2>
              <p className="muted">最近拉取到的条目及其命中/跳过原因，便于核对规则。</p>
            </div>
            <Pill tone="muted">共 {items.length} 条</Pill>
          </div>
          <div className="tablewrap">
            <table>
              <thead>
                <tr>
                  <th>判定</th>
                  <th>目标集</th>
                  <th>种子标题</th>
                  <th>原因</th>
                </tr>
              </thead>
              <tbody>
                {items.map((item) => {
                  const badge = verdictBadge(item.verdict);
                  return (
                    <tr key={item.guid}>
                      <td>
                        <Pill tone={badge.tone}>{badge.label}</Pill>
                      </td>
                      <td>
                        <code>
                          {item.parsed?.target_key || "—"}
                          {(item.parsed?.revision ?? 0) > 1 ? ` v${item.parsed.revision}` : ""}
                        </code>
                      </td>
                      <td className="audit-title-cell">{item.title}</td>
                      <td>{item.reason}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </section>
      )}
    </div>
  );
}

// 片单的集序：aired、dvd，或 TMDB 剧集组（"group:<剧集组 ID>"）。
function orderName(order: string) {
  return order.startsWith("group:") ? "剧集组" : order.toUpperCase();
}

function OrderDiff({ collection: c }: { collection: CollectionDetail }) {
  const [provider, P] = useState(c.work.provider),
    [id, I] = useState(String(c.work.source_id)),
    [order, O] = useState(c.order);
  const [difference, D] = useState<Data | null>(null),
    action = useAction();
  // TMDB 剧集的剧集组也能当目标集序。
  const groups: Data[] =
    useLoad(
      provider === "tmdb" && c.work.kind === "tv" && /^\d+$/.test(id)
        ? "/works/tmdb/tv/" + id + "/episode-groups"
        : "",
      0,
      true,
    ).data?.items || [];
  return (
    <section className="panel">
      <h2>集序对照</h2>
      <p className="muted">
        对照旧集号、目标集号与已入库文件，可按新范围另建片单。
      </p>
      <div className="inline">
        <label>
          目标库
          <select
            value={provider}
            onChange={(e) => {
              P(e.target.value as typeof provider);
              I(
                e.target.value === c.work.provider
                  ? String(c.work.source_id)
                  : c.work.external_ids?.[e.target.value] || "",
              );
              D(null);
              O("aired");
            }}
          >
            <option value="tmdb">TMDB</option>
            <option value="tvdb">TVDB</option>
          </select>
        </label>
        <label>
          目标作品 ID
          <input
            value={id}
            onChange={(e) => {
              I(e.target.value);
              D(null);
              // 剧集组属于某一部剧，换了目标作品就回到播出集序。
              if (order.startsWith("group:")) O("aired");
            }}
          />
        </label>
        <label>
          目标集序
          <select
            value={order}
            onChange={(e) => {
              O(e.target.value as typeof order);
              D(null);
            }}
          >
            <option value="aired">Aired</option>
            {provider === "tvdb" && c.work.kind === "tv" && (
              <option value="dvd">DVD</option>
            )}
            {groups.map((g) => (
              <option key={g.id} value={"group:" + g.id}>
                剧集组：{g.name || g.id}
              </option>
            ))}
            {order.startsWith("group:") &&
              !groups.some((g) => "group:" + g.id === order) && (
                <option value={order}>剧集组：{order.slice(6)}</option>
              )}
          </select>
        </label>
        <button
          disabled={!id || action.busy}
          onClick={() =>
            action.run(async () =>
              D(
                await api("/collections/" + c.id + "/compare-order", "POST", {
                  provider,
                  source_id: id,
                  order,
                } satisfies CompareOrderRequest),
              ),
            )
          }
        >
          查看差异
        </button>
      </div>
      <Notice tone="error">{action.message}</Notice>
      {difference && (
        <>
          <div className="tablewrap">
            <table>
              <thead>
                <tr>
                  <th>原集号</th>
                  <th>目标集号</th>
                  <th>依据</th>
                  <th>既有文件</th>
                </tr>
              </thead>
              <tbody>
                {difference.changes.map((r: Data) => (
                  <tr key={r.from}>
                    <td>{r.from}</td>
                    <td>{r.to || "待匹配"}</td>
                    <td>{r.evidence}</td>
                    <td>
                      <code>{r.existing_path || "—"}</code>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <div className="actions">
            <button
              onClick={() =>
                go(
                  "/work/" +
                    [provider, c.work.kind, id].join("/") +
                    "?order=" +
                    encodeURIComponent(order) +
                    "&keys=" +
                    encodeURIComponent(difference.verified_keys.join(",")),
                )
              }
            >
              按新集序选择下载季
            </button>
          </div>
        </>
      )}
    </section>
  );
}

/* Says what this order is waiting for and goes straight to the place that settles it. */
function NextStep({
  collection: c,
  rows,
  open,
}: {
  collection: CollectionDetail;
  rows: ReportRow[];
  open: (tab: string) => void;
}) {
  if (c.cancelled || c.state !== "active") return null;
  const missing = rows.filter((r) => !r.downloaded);
  const blocked = rows.filter((r) => r.downloaded && r.issues?.length);
  const unsubbed = rows.filter(
    (r) => r.downloaded && !r.subtitle_satisfied && !r.waived,
  );
  const ready = rows.filter((r) => r.status === "ready" && !r.published);
  const packIssues = (c.report?.transfers || []).filter((t) =>
    ["pack_review", "pack_incomplete", "conflict", "uncertain", "rejected", "blocked"].includes(
      t.status,
    ),
  );
  const collectionIssues = (c.report?.issues || []).filter((i) => !i.key);
  const name = (list: ReportRow[]) =>
    list
      .slice(0, 3)
      .map((r) => (r.key === "movie" ? "正片" : r.key))
      .join("、") + (list.length > 3 ? " 等 " + list.length + " 集" : "");
  const step =
    c.subscription?.last_error
      ? { text: "追更订阅拉取异常：" + c.subscription.last_error, to: "tracking", label: "查看追更规则" }
      : missing.length === rows.length && !c.download_progress?.count && c.kind !== "tracking"
        ? { text: "还没有片源，先搜索并选一个发行包。", to: "releases", label: "去选片源" }
        : packIssues.length
          ? { text: "下载任务需要核对文件清单或状态。", to: "releases", label: "查看下载任务" }
          : blocked.length
            ? { text: name(blocked) + " 需要处理，展开该集可看原因。", to: "targets", label: "查看逐集状态" }
            : collectionIssues.length
              ? { text: collectionIssues[0].message || "片单有待处理项，请查看目标集提示。", to: "targets", label: "查看目标集" }
              : c.policy?.preview && ready.length
                ? { text: "已开启入库前预览，核对后再写入媒体库。", to: "plans", label: "去核对入库" }
                : unsubbed.length
                  ? { text: name(unsubbed) + " 还缺中文对白字幕。", to: "subs", label: "去补字幕" }
                  : c.failure
                    ? { text: "后台处理遇到错误，请查看记录或重试。", to: "history", label: "查看记录" }
                    : null;
  return step ? (
    <div className="next-step">
      <Icon name="alert" size={18} />
      <span>{step.text}</span>
      <button onClick={() => open(step.to)}>
        {step.label}
        <Icon name="right" size={14} />
      </button>
    </div>
  ) : null;
}

// 自动洗版在这张片单上的状态：在等什么、正在下什么，或者为什么不洗。
function UpgradeStrip({
  collection: c,
  changed,
}: {
  collection: CollectionDetail;
  changed: () => void;
}) {
  const info = c.upgrade_watch;
  const action = useAction();
  if (!info?.enabled) return null;
  const call = (path: string, method: string, body?: UpgradeToggle) =>
    action.run(async () => {
      await api("/collections/" + c.id + path, method, body);
      changed();
    });
  return (
    <div className="upgrade-strip" role="group" aria-label="自动洗版">
      <Pill tone={info.attention ? "warn" : info.busy ? "info" : info.rule ? "ok" : "muted"}>
        自动洗版
      </Pill>
      <span className="upgrade-strip-text">{action.message || info.text}</span>
      {!info.disabled && (info.rule || info.state === "partial") && !info.busy && (
        <button
          className="textbtn"
          disabled={action.busy || info.state === "queued"}
          onClick={() => call("/upgrade/check", "POST")}
        >
          立即检查
        </button>
      )}
      <button
        className="textbtn"
        disabled={action.busy}
        onClick={() => call("/upgrade", "PUT", { disabled: !info.disabled })}
      >
        {info.disabled ? "恢复洗版" : "这部不洗"}
      </button>
      <a className="textbtn" href="#/settings?section=release&panel=upgrade">
        洗版规则
      </a>
    </div>
  );
}

// 同一部作品有几张片单时，片单页顶上的季切换。片库的海报墙把它们合成了一张海报，
// 进来以后靠这一排换季。叫法重了（同一季既有追更又有收藏）就在后面注明或编号。
function siblingNames(siblings: CollectionSibling[]): Map<string, string> {
  const base = siblings.map((s) => ({
    id: s.id,
    kind: s.kind,
    name:
      scopeName({
        seasons: s.seasons,
        first: s.first_episode ?? null,
        last: s.last_episode ?? null,
      }) || "电影",
  }));
  const names = new Map<string, string>();
  for (const item of base) {
    const same = base.filter((other) => other.name === item.name);
    // 同名的里面只有一张是追更，就管它叫「追更」；剩下的还重名再按先后编号。
    const tracking = same.filter((other) => other.kind === "tracking");
    const lone = tracking.length === 1 ? tracking[0] : null;
    const rest = same.filter((other) => other !== lone);
    names.set(
      item.id,
      item === lone && same.length > 1
        ? item.name + " · 追更"
        : rest.length > 1
          ? `${item.name}（${rest.indexOf(item) + 1}）`
          : item.name,
    );
  }
  return names;
}

/** 季切换里列出的片单。追更片单并进了 BD 收藏片单（merged_into）就不单列，
 *  两张算一页；正在看的就是那张追更片单（从「记录」点进来）时照列，好知道自己在哪。 */
function listedSiblings(siblings: CollectionSibling[], current: string): CollectionSibling[] {
  return siblings.filter((s) => !s.merged_into || s.id === current);
}

/** 片单页的主视觉按哪一季取：同一部剧有几张片单、这一张又只收一季时是那一季，否则是整部作品（null）。
 *  剧集组的季号不是 TMDB 的季号，那一季的海报对不上，用整部作品的。 */
function ownSeason(
  kind: string,
  siblings: CollectionSibling[],
  seasons: number[],
  order: string,
): number | null {
  if (order.startsWith("group:")) return null;
  return kind === "tv" && siblings.length > 1 && seasons.length === 1 ? seasons[0] : null;
}

function SeasonSwitch({
  current,
  siblings,
  work,
}: {
  current: string;
  siblings: CollectionSibling[];
  work: CollectionDetail["work"];
}) {
  if (siblings.length < 2) return null;
  const names = siblingNames(siblings);
  return (
    <nav className="segments season-switch" aria-label="这部作品的片单">
      {siblings.map((s) => (
        <a
          key={s.id}
          className={s.id === current ? "chosen" : ""}
          aria-current={s.id === current ? "page" : undefined}
          href={"#/collections/" + s.id}
          // 悬停时先去取那一季的主视觉：点过去时海报和横幅多半已经到了。
          {...(s.id === current
            ? {}
            : warmCollection(s.id, {
                provider: work.provider,
                kind: work.kind,
                source_id: work.source_id,
                season: ownSeason(work.kind, siblings, s.seasons, s.order),
              }))}
        >
          {names.get(s.id)}
        </a>
      ))}
    </nav>
  );
}

function replacedText(s: CollectionSibling): string {
  return `已换成 BD ${s.replaced ?? 0}/${s.episodes} 集`;
}

function HistoryList({ entries }: { entries?: CollectionDetail["history"] }) {
  return (
    <ol className="history">
      {entries?.map((v, i) => (
        <li key={i}>
          <time dateTime={v.time}>
            {new Date(v.time).toLocaleString("zh-CN", { hour12: false })}
          </time>
          <div>
            <b>{v.label}</b>
            {v.message && <p>{v.message}</p>}
          </div>
        </li>
      ))}
    </ol>
  );
}

/** BD 片单页「记录」里的追更记录：并进来的追更片单当时的订阅、下载和入库记录，
 *  打开「记录」时才去读。要看它的逐集状态、追更规则，点开追更片单本身。 */
function TrackingRecord({ sibling }: { sibling: CollectionSibling }) {
  const { data } = useLoad<CollectionDetail>("/collections/" + sibling.id);
  return (
    <section className="panel" aria-label="追更记录">
      <div className="sectionline">
        <h2>追更记录</h2>
        <a className="textbtn" href={"#/collections/" + sibling.id + "?record=1"}>
          打开追更片单 →
        </a>
      </div>
      <p className="muted">
        这一季先追更收了 {sibling.episodes} 集 WEB 版，收 BD 以后并到这一页，
        {replacedText(sibling)}。
      </p>
      <HistoryList entries={data?.history} />
    </section>
  );
}

// opening：从地址 ?tab= 带进来的标签页，比如订阅页点海报进来时是 tracking（追更规则）。
export function Collection({
  id,
  opening,
  record = false,
}: {
  id: string;
  opening?: string | null;
  /** 从 BD 片单的「记录」点进来，要看的就是并进去的这张追更片单：不换成 BD 那一页。 */
  record?: boolean;
}) {
  const [tick, T] = useState(0),
    [chosenTab, B] = useState(opening || "targets"),
    [plan, V] = useState<Data | null>(null),
    [confirmCancel, CC] = useState(false);
  const [rel, R] = useState(""),
    [mapKeys, M] = useState(""),
    [expand, E] = useState("");
  const poll = usePollTick(2500, { restartOn: id });
  // keep：在片库或首页片架的卡片上悬停时已经预取过（prefetchCollection），点进来直接用。
  const { data: c, error } = useLoad<CollectionDetail>("/collections/" + id, tick + poll, true);
  // 并进 BD 收藏片单的追更片单只是记录：从订阅页、日志、首页这些地方点进来，直接换成 BD 那一页。
  // replace：按后退回到原来的页面，不会又被带回这里。地址里带的标签页照旧带过去。
  const host = record ? null : c?.siblings?.find((s) => s.id === id)?.merged_into;
  useEffect(() => {
    if (host)
      location.replace(
        "#/collections/" + host + (opening ? "?tab=" + encodeURIComponent(opening) : ""),
      );
  }, [host, opening]);
  const action = useAction(),
    change = () => T((v) => v + 1);
  const issueAction = async (payload: IssueDecision) => {
    await api("/issues/" + id + ".manual/resolve", "POST", payload);
    change();
  };
  // 同一部作品有几张片单时，只收一季的片单用那一季自己的海报，Logo 和横幅也可以单独选；
  // 只有一张片单时和片库的海报保持一致，用整部作品的。
  const siblings = listedSiblings(c?.siblings || [], id);
  const season = c ? ownSeason(c.work.kind, siblings, scopeOf(c).seasons, c.order) : null;
  const artRef = c?.work?.source_id
    ? { provider: c.work.provider, kind: c.work.kind, source_id: c.work.source_id, season }
    : null;
  const art = useWorkArt(artRef);
  const shown = useReveal(Boolean(c), art.ready);
  if (!c && error) return <Notice tone="error">{error}</Notice>;
  if (!c || host) return <DetailPlaceholder back={null} />;
  // 这一季有自己的海报就用它；那张图坏了再退回整部作品的。
  const seasonPoster = art.art?.poster || null;
  const poster = seasonPoster || c.work.poster;
  const posterFallback = seasonPoster ? c.work.poster : c.work.poster_fallback;
  const banner = (
    <WorkBanner
      back={shown ? <Back href="/collections">片库</Back> : null}
      work={artRef}
      art={art.art}
      onArt={art.setArt}
      shown={shown}
      title={c.work.title}
      poster={poster}
      posterFallback={posterFallback}
      facts={[
        c.work.original_title && c.work.original_title !== c.work.title
          ? c.work.original_title
          : "",
        c.work.year ? String(c.work.year) : "",
        c.work.kind === "movie" ? "电影" : "剧集",
        c.work.provider.toUpperCase() + " " + c.work.source_id,
      ].filter(Boolean)}
      overview={c.work.overview}
    />
  );
  if (!shown) return <DetailPlaceholder banner={banner} />;
  const report = c.report || {},
    rows = reportRows(c),
    disabled = c.cancelled || c.state !== "active" || action.busy;
  const hasTrackingTab = c.kind === "tracking" || Boolean(c.subscription);
  // 订阅已经删掉时，地址里带的追更规则页没有了，退回逐集状态。
  const tab = chosenTab === "tracking" && !hasTrackingTab ? "targets" : chosenTab;
  const canExpand = c.work.kind === "tv" && !hasTrackingTab && !c.cancelled && c.state === "active" &&
    report.transfers?.some((t) => !["retiring", "retired"].includes(t.status) && t.target_keys == null);
  const unassigned = canExpand
    ? unresolvedPackFiles(c).map((v) => v.asset_id)
    : [];
  const localSimplified = rows.filter((r) => r.local_simplified);
  const unsubbed = rows.filter(
    (r) => r.downloaded && !r.subtitle_satisfied && !r.waived,
  ).length;
  // 并进这张 BD 片单的追更片单（同一季先追更收的 WEB 版），和正在看的这张若就是被并进去的那张。
  const absorbed = (c.siblings || []).filter((s) => s.merged_into === c.id);
  const recordOf = (c.siblings || []).find((s) => s.id === c.id && s.merged_into);
  // BD 还没换到、在库里仍是追更 WEB 版的集：逐集状态照 WEB 版本身的片源、字幕和
  // 入库情况显示（这几集现在就能看），BD 走到哪一步另外标一个。
  const webByKey = new Map(
    absorbed.flatMap((s) => s.web_episodes || []).map((w) => [w.key, w] as const),
  );
  const later = new Set(report.later || []);
  const laterSpan = c.targets.filter((t) => later.has(t.key)).map((t) => t.episode);
  const notes: string[] = [
    later.size > 0 &&
      `第 ${laterSpan[0]}–${laterSpan[laterSpan.length - 1]} 集是这一季后面单独播出的一段，还没开始收，不影响这张片单完成。以后在「片源与下载」里下载，会接着入库`,
    // BD 还没收齐时，没换掉的集在媒体库里仍是追更的 WEB 版，照样能看。
    ...(isSettled(c)
      ? []
      : absorbed
          .filter((s) => (s.replaced ?? 0) < s.episodes)
          .map((s) => `追更时收的 WEB 版${replacedText(s)}，其余的等 BD 入库后换掉`)),
    localSimplified.length > 0 &&
      `源文件自带简中字幕 · ${localSimplified.length}/${rows.length} 集` +
        (localSimplified.every((r) => r.subtitle_satisfied)
          ? "，这些集无需另外下载字幕"
          : ""),
    report.source_cleanup?.message,
    report.fonts && report.fonts.files > 0 && `${report.fonts.files} 个字体已在字体目录中`,
  ].filter((note): note is string => Boolean(note));
  return (
    <>
      {banner}
      <SeasonSwitch current={c.id} siblings={siblings} work={c.work} />
      {recordOf && (
        <Notice>
          这一季已经有 BD 收藏片单，平时打开的是 BD 那一页，这里留着追更时的记录。{" "}
          <a href={"#/collections/" + recordOf.merged_into}>回到 BD 片单</a>
        </Notice>
      )}
      <section className="hero collection-hero">
        <div className="cover">
          <Cover src={poster} fallback={posterFallback} alt={c.work.title} />
        </div>
        <div className="hero-body">
          <div className="hero-title">
            <div>
              <div className="hero-meta">
                {/* 这一页的片名在上面的横幅里（常常是一张标题图），就绪标记就带着字放在状态行开头。 */}
                {isSettled(c) && (
                  <span className="ready-line">
                    <ReadyBadge plex={viaPlex(c)} quiet />
                    {settledLabel(c)}
                  </span>
                )}
                <StatusPill collection={c} />
                <SourceTierBadge collection={c} />
                {/* 集数和集序是一组：放不下时整组换行，不会在行尾或行首挂一个分隔点 */}
                <span className="hero-facts">
                  {/* 收的是哪一季写在集数前面：没有别的季可切换时，这里是唯一说明。 */}
                  {(c.work.kind === "movie"
                    ? "电影"
                    : [scopeName(scopeOf(c)), collected(c.progress.total, later.size)]
                        .filter(Boolean)
                        .join(" · ")) +
                    " · " +
                    c.work.provider.toUpperCase() +
                    " " +
                    orderName(c.order)}
                </span>
              </div>
              {hasTrackingTab && <LifecycleBar lifecycle={c.lifecycle || "tracking"} />}
            </div>
            <DownloadActions
              collection={c}
              changed={change}
              removed={(message) => go("/collections?notice=" + encodeURIComponent(message))}
            />
          </div>
        </div>
        <div className="collection-progress">
          <div className="collection-ready">
            <ReadyMeter collection={c} link />
          </div>
          <Counts collection={c} />
          <DownloadProgress collection={c} />
        </div>
      </section>
      <SeasonProgress collection={c} rows={rows} />
      {canExpand && (
          <ArchiveScope key={JSON.stringify([id, c.targets.length, report.scope_candidates, unassigned, report.transfers?.map((t) => t.id)])}
            collection={c} changed={() => { V(null); change(); }} />
        )}
      {c.work.kind === "movie" && (
        <OtherFilm collection={c} disabled={disabled} changed={change}
          send={(payload) => action.run(() => issueAction(payload))} />
      )}
      <NextStep collection={c} rows={rows} open={B} />
      <UpgradeStrip collection={c} changed={change} />
      {notes.length > 0 && (
        <ul className="collection-notes">
          {notes.map((note) => (
            <li key={note}>{note}</li>
          ))}
        </ul>
      )}
      {report.fonts?.problems?.map((problem: string, i: number) => (
        <Notice key={i} tone="warn">
          {problem}
        </Notice>
      ))}
      <Notice tone="error">
        {error ||
          action.message ||
          (c.failure && "后台任务待重试：" + c.failure)}
      </Notice>
      <div className="tabs" role="group" aria-label="片单内容">
        {[
          ["targets", "目标集"],
          ...(hasTrackingTab ? [["tracking", "追更规则"]] : []),
          ["releases", "片源与下载"],
          ["subs", "字幕"],
          ["plans", "入库预览"],
          ["order", "集序对照"],
          ["history", "记录"],
        ].map(([k, n]) => (
          <button
            key={k}
            className={tab === k ? "on" : ""}
            aria-pressed={tab === k}
            onClick={() => B(k)}
          >
            {n}
            {k === "subs" && unsubbed > 0 && (
              <span className="count count-warn" aria-hidden="true">
                {unsubbed}
              </span>
            )}
          </button>
        ))}
      </div>
      {tab === "tracking" && hasTrackingTab && (
        <TrackingTab collection={c} onChange={change} />
      )}
      {tab === "releases" && <Releases key={c.id} collection={c} onChange={change} />}
      {tab === "subs" && <Subtitles collection={c} onChange={change} />}
      {tab === "targets" && (
        <section className="panel">
          <div className="sectionline">
            <h2>逐集状态</h2>
            <button
              className={rows.some((r) => !r.downloaded && !later.has(r.key)) ? "primary" : ""}
              disabled={disabled}
              onClick={() => B("releases")}
            >
              选择片源 →
            </button>
          </div>
          {unassigned.length > 0 && <button onClick={() =>
            document.getElementById("archive-scope")?.scrollIntoView({ block: "center" })}>
            核对 {unassigned.length} 个未匹配文件，可跨季指定特别篇 ↑
          </button>}
          {report.issues
            ?.filter((i) => !i.key && i.code !== "OTHER_FILM" && !(i.asset_id && unassigned.includes(i.asset_id)
              && (i.code === "MAPPING_REQUIRED" || i.code === "MAPPING_CONFLICT")))
            .map((i) => (
              <Notice key={i.id} tone="warn">
                {i.message || i.code}
                {i.relative && " · " + i.relative}
                {i.code === "MAPPING_REQUIRED" && i.relative &&
                  c.targets.some((t) => t.season === 0) && (
                    <div className="inline">
                      <label>特别篇对应集号
                        <select value="" disabled={disabled}
                          onChange={(e) => {
                            const key = e.target.value;
                            if (key) action.run(() => issueAction({
                              action: "map", relative: i.asset_id || i.relative, keys: [key],
                            }));
                          }}>
                          <option value="">核对后指定…</option>
                          {c.targets.filter((t) => t.season === 0).map((t) =>
                            <option key={t.key} value={t.key}>{t.key} · {t.title}</option>)}
                        </select>
                      </label>
                    </div>
                  )}
              </Notice>
            ))}
          <div className="ep-list">
            {rows.map((r) => {
              const open = expand === r.key;
              const web = r.published ? undefined : webByKey.get(r.key);
              const sub = subtitleState(web || r);
              const state = later.has(r.key) && !web
                ? { label: "以后再收", tone: "muted" as const }
                : rowState(web || r);
              const seen = (c.readiness?.episodes || []).find(
                (e) => e.key === r.key,
              );
              return (
                <div className={"ep" + (open ? " is-open" : "")} key={r.key}>
                  <button
                    className="ep-row"
                    aria-expanded={open}
                    title={open ? "收起详情" : "查看详情"}
                    onClick={() => E(open ? "" : r.key)}
                  >
                    <b className="ep-key">{r.key === "movie" ? "电影" : r.key}</b>
                    <span className="ep-title">{r.title}</span>
                    <span className="ep-states">
                      {web ? (
                        <Pill tone="info">追更 {tierBadge(web) || "WEB"}</Pill>
                      ) : (
                        <>
                          {tierBadge(r) && (
                            <Pill tone={r.tier === "bdrip" || r.tier === "remux" ? "ok" : "info"}>
                              {tierBadge(r)}
                            </Pill>
                          )}
                          <Pill tone={r.downloaded ? "ok" : "muted"}>
                            {r.downloaded ? "已下载" : "未下载"}
                          </Pill>
                        </>
                      )}
                      <Pill tone={sub.tone}>{sub.label}</Pill>
                      <Pill tone={state.tone}>{state.label}</Pill>
                      {web && <BdStep row={r} />}
                      {seen?.stage === "plex" && <Pill tone="info">等 Plex 扫描</Pill>}
                      {seen?.watched ? (
                        <Pill tone="muted">已看</Pill>
                      ) : seen && seen.progress > 0 ? (
                        <Pill tone="muted">看到 {Math.round(seen.progress * 100)}%</Pill>
                      ) : null}
                    </span>
                    <Icon name="down" size={16} />
                  </button>
                  {open && (
                    <div className="ep-detail">
                      {r.issues?.map((i, n) => (
                        <Notice key={n} tone="warn">
                          {i.message}
                        </Notice>
                      ))}
                      <dl>
                        {r.source && (
                          <>
                            <dt>下载文件</dt>
                            <dd>
                              <code>{r.source}</code>
                            </dd>
                          </>
                        )}
                        {r.destination && (
                          <>
                            <dt>媒体库</dt>
                            <dd>
                              <code>{r.destination}</code>
                            </dd>
                          </>
                        )}
                        {web?.destination && (
                          <>
                            <dt>追更 WEB 版</dt>
                            <dd>
                              <code>{web.destination}</code>
                            </dd>
                          </>
                        )}
                        {r.external_audio?.map((name: string) => (
                          <React.Fragment key={name}>
                            <dt>外挂音频</dt>
                            <dd>
                              <code>{name}</code>
                            </dd>
                          </React.Fragment>
                        ))}
                        {r.audio_mux && (
                          <>
                            <dt>音轨</dt>
                            <dd>
                              已合入 {r.audio_mux.added} 条音轨，默认播放第 {r.audio_mux.track} 条音轨（{r.audio_mux.channels} 声道）。
                            </dd>
                          </>
                        )}
                        {r.subtitle && (
                          <>
                            <dt>字幕</dt>
                            <dd>
                              {r.subtitle.label ||
                                r.subtitle.name ||
                                r.subtitle.id}
                            </dd>
                          </>
                        )}
                      </dl>
                      {!r.source &&
                        !r.destination &&
                        !r.issues?.length && (
                          <p className="muted">还没有对应这一集的文件。</p>
                        )}
                      {((r.candidates?.length ?? 0) > 0 ||
                        (!r.subtitle_satisfied && r.downloaded)) && (
                        <div className="actions">
                          {r.candidates?.map((s) => (
                            <button
                              key={s.id}
                              disabled={disabled}
                              onClick={() =>
                                action.run(() =>
                                  issueAction({
                                    action: "subtitle",
                                    key: r.key,
                                    candidate_id: s.id,
                                  }),
                                )
                              }
                            >
                              {s.label || s.name || s.id} · 选用
                            </button>
                          ))}
                          {!r.subtitle_satisfied && r.downloaded && (
                            <>
                              <button
                                disabled={disabled}
                                onClick={() =>
                                  action.run(() =>
                                    issueAction({
                                      action: "waive",
                                      key: r.key,
                                    }),
                                  )
                                }
                              >
                                不再为此集补字幕
                              </button>
                              <button
                                disabled={disabled}
                                onClick={() =>
                                  action.run(() =>
                                    issueAction({
                                      action: "hard_sub",
                                      key: r.key,
                                      source_identity: r.source_identity,
                                    }),
                                  )
                                }
                              >
                                确认含目标硬字幕
                              </button>
                            </>
                          )}
                        </div>
                      )}
                    </div>
                  )}
                </div>
              );
            })}
          </div>
          <details>
            <summary>修正文件与目标集的对应</summary>
            <h4 className="map-title">
              {c.work.kind === "movie" ? "正片和花絮" : "整包按顺序重排"}
            </h4>
            <Resequence
              videos={report.videos || []}
              transfers={report.transfers || []}
              targets={c.targets}
              rows={rows}
              disabled={disabled}
              send={(payload) => action.run(() => issueAction(payload))}
            />
            <h4 className="map-title">单个文件</h4>
            <div className="inline map-form">
              <label>
                下载文件相对路径
                <input
                  value={rel}
                  onChange={(e) => R(e.target.value)}
                  list="asset-paths"
                />
              </label>
              <datalist id="asset-paths">
                {[
                  ...new Set(
                    [
                      ...rows.map((r) => r.relative),
                      ...(report.issues || []).flatMap((i) => [
                        i.relative,
                        ...(i.assets || []).map((a) => a.relative),
                      ]),
                      ...(report.extras || []).map((a) => a.relative),
                    ].filter((x): x is string => Boolean(x)),
                  ),
                ].map((x) => (
                  <option key={x} value={x} />
                ))}
              </datalist>
              <label>
                对应集号（逗号分隔）
                <input
                  value={mapKeys}
                  placeholder={c.work.kind === "movie" ? "movie" : "S01E01,S01E02"}
                  onChange={(e) => M(e.target.value)}
                />
              </label>
              <button
                disabled={disabled || !rel}
                onClick={() =>
                  action.run(() =>
                    issueAction({
                      action: "map",
                      relative: rel,
                      keys: mapKeys.split(/[,， ]+/).filter(Boolean),
                    }),
                  )
                }
              >
                保存映射
              </button>
            </div>
          </details>
          {report.extras && report.extras.length > 0 && (
            <details>
              <summary>附属文件（{report.extras.length}）</summary>
              {report.extras.map((x, i) => (
                <div className="pathrow" key={i}>
                  <code>{x.relative}</code>
                  <small>
                    {{ extra: "附加视频", auxiliary: "附属文件" }[
                      String(x.type)
                    ] || x.type}
                    {x.destination &&
                      " · " + (x.published ? "已整理" : "待整理") + "　" + x.destination}
                  </small>
                </div>
              ))}
            </details>
          )}
        </section>
      )}
      {tab === "order" && <OrderDiff collection={c} />}
      {tab === "plans" && (
        <section className="panel">
          <div className="sectionline">
            <div>
              <h2>入库预览</h2>
              <p className="muted">
                媒体库目录　<code>{c.library_root}</code>
              </p>
            </div>
            <div className="inline">
              <button
                disabled={disabled}
                onClick={() =>
                  action.run(async () =>
                    V(await api("/collections/" + id + "/plans", "POST", {})),
                  )
                }
              >
                生成预览
              </button>
              {plan && (
                <button
                  className="primary"
                  disabled={
                    disabled ||
                    !(
                      plan.files?.length ||
                      plan.swaps?.length ||
                      plan.layout_changes?.length
                    )
                  }
                  onClick={() =>
                    action.run(async () => {
                      await api("/plans/" + plan.id + "/apply", "POST", {
                        plan_version: plan.plan_version,
                      } satisfies PlanApply);
                      V(null);
                      change();
                    })
                  }
                >
                  执行此计划
                </button>
              )}
            </div>
          </div>
          {c.work.kind === "movie" &&
            c.work.provider === "tvdb" &&
            !(c.work.external_ids?.tmdb || c.work.external_ids?.imdb) && (
              <Notice tone="warn">
                该电影缺少可核实的 TMDB 或 IMDb 标识，无法附加 ID 标签。请在
                Plex 中核对匹配结果。
              </Notice>
            )}
          {plan && (
            <div className="plan">
              {plan.layout_changes?.length ? (
                <p>更新 {plan.layout_changes.length} 个已入库文件的命名</p>
              ) : (
                <p>
                  {plan.files?.length || 0} 个文件
                  {plan.swaps?.length ? ` · ${plan.swaps.length} 集 v2 替换` : ""} · 预计写入{" "}
                  {(Number(plan.required_bytes || 0) / 1048576).toFixed(1)} MiB
                </p>
              )}
              {plan.layout_changes?.map((file: Data) => (
                <div className="pathrow" key={file.old}>
                  <code>{file.old}</code>
                  <code>→ {file.new}</code>
                </div>
              ))}
              {plan.issues?.map((i: Data, n: number) => (
                <Notice key={n} tone="warn">
                  {i.key} {i.message}
                </Notice>
              ))}
              {plan.files?.map((f: Data, n: number) => (
                <div className="pathrow" key={n}>
                  <div className="plan-kind">
                    {!String(f.key).startsWith("extra:") && (
                      <b>{f.key === "movie" ? "电影" : f.key}</b>
                    )}
                    <span className="tag">
                      {f.kind === "extra" ? "附加视频" : f.kind === "video" ? "视频" : "字幕"}
                    </span>
                    <span className="tag tag-type">
                      {{ hardlink: "硬链接", copy: "复制", mux: "无损合并音轨", existing: "已有文件" }[
                        String(f.mode)
                      ] || f.mode}
                    </span>
                  </div>
                  <code>{f.source}</code>
                  {f.audio?.map((audio: Data) => <code key={audio.path}>＋ {audio.relative}</code>)}
                  <code className="plan-to">→ {f.destination}</code>
                </div>
              ))}
              {plan.swaps?.map((s: Data, n: number) => (
                <div className="pathrow" key={"swap-" + n}>
                  <div className="plan-kind">
                    <b>{s.key === "movie" ? "电影" : s.key}</b>
                    <span className="tag">v{s.new_revision || s.revision || 2} 洗集</span>
                    <span className="tag tag-type">原子替换</span>
                  </div>
                  <code>{s.source}</code>
                  <code className="plan-to">→ {s.destination}</code>
                </div>
              ))}
            </div>
          )}
        </section>
      )}
      {tab === "history" && (
        <section className="panel">
          <div className="sectionline">
            <h2>任务记录</h2>
            <div className="inline">
              <button
                disabled={disabled}
                onClick={() =>
                  action.run(async () => {
                    await api("/collections/" + id + "/retry", "POST", {});
                    change();
                  })
                }
              >
                <Icon name="refresh" size={15} />
                重试当前阶段
              </button>
              <button
                className="quiet"
                disabled={disabled}
                onClick={() => CC(!confirmCancel)}
              >
                停止跟踪
              </button>
            </div>
          </div>
          {confirmCancel && (
            <div className="notice notice-warn stop-confirm">
              <span>
                停止后，该片单将结束自动整理和清理，之后可在页面顶部恢复跟踪。
              </span>
              <button
                className="danger"
                disabled={disabled}
                onClick={() =>
                  action.run(async () => {
                    await api("/collections/" + id + "/cancel", "POST", {});
                    CC(false);
                    change();
                  })
                }
              >
                确认停止
              </button>
            </div>
          )}
          <HistoryList entries={c.history} />
        </section>
      )}
      {tab === "history" && absorbed.map((s) => <TrackingRecord key={s.id} sibling={s} />)}
      {c.progress.published > 0 && (
        <div className="footnote">
          文件已入库，待 Plex 扫描
          {(c.progress.waived ?? 0) > 0 && ` · ${c.progress.waived} 集不再补字幕`}
        </div>
      )}
    </>
  );
}
