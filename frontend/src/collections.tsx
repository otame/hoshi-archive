import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  api,
  Back,
  bytes,
  Cover,
  Data,
  Empty,
  EpisodeMeter,
  forgetKept,
  Frame,
  go,
  Icon,
  Notice,
  Pill,
  SourceTier,
  Tone,
  useAction,
  useLoad,
} from "./ui";
import Releases from "./Releases";
import { ArchiveScope, SeasonProgress } from "./ArchiveScope";
import Subtitles from "./Subtitles";
import SubscribePanel, { verdictBadge } from "./SubscribePanel";
import Resequence from "./Resequence";
import { DetailPlaceholder, useReveal, useWorkArt, warmCollection, WorkBanner } from "./artwork";
import { ReadyBadge, ReadyMeter, watchText } from "./readiness";
import { usePollTick } from "./polling";
import type {
  CloudBoostMany,
  CollectionBase,
  CollectionDetail,
  CollectionList,
  CollectionSubscription,
  CompareOrderRequest,
  IssueDecision,
  PlanApply,
  ReportRow,
  SourceCleanupPreview,
  SourceCleanupRun,
  UpgradeToggle,
} from "./api/types";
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
  if (lacksSubtitles(c)) return "warn";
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

// qB 还在下载、可以交给 115 加速的公开整包。还要连上 OpenList 才能用。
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
            : `尚未设置字体目录，${fonts} 个字体文件会保留。`}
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
  // 有 qB 还在下载的公开整包时才去问 OpenList 连没连上。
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
  return !!r?.done && r.ready >= r.total && !controlNames[c.state];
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

// 海报墙上的一张：海报、片名、年份和集数、看到哪了。已经就绪的在片名后面跟一个就绪标记；
// 还没就绪的在海报底部说明卡在哪一步，正在下载的再画一条进度。
const PosterCard = React.memo(function PosterCard({
  collection: c,
  selecting,
  chosen,
  toggle,
  blocked,
}: {
  collection: CollectionBase;
  selecting: boolean;
  chosen: boolean;
  toggle: (id: string) => void;
  // 多选时选不了的原因；空字符串表示可以选。
  blocked: string;
}) {
  const movie = c.work.kind === "movie";
  const settled = isSettled(c);
  // 正在用 115 下载或加速时，角标和进度条说的是 115 这一路走到哪了。
  const cloud = settled ? null : cloudView(c);
  const boosting = cloud && !cloud.failed ? cloud : null;
  const status = boosting ? boosting.label : downloadStatus(c);
  // 就绪的不贴状态，除非还挂着一件要人来看的事。
  const flag = settled ? settledFault(c) : boosting ? boosting.short : status;
  const p = c.download_progress;
  // 下载都完成以后（在等字幕、等下一集、等 Plex 扫描）进度一直是 100%，不再画。
  const percent = boosting
    ? boosting.percent === null
      ? null
      : Math.round(boosting.percent)
    : !settled && p?.count && !c.report?.complete && typeof p.fraction === "number" && p.fraction < 1
      ? Math.round(p.fraction * 100)
      : null;
  const tier = sourceTierOf(c);
  const watch = watchText(c.readiness, movie);
  const facts = [c.work.year, movie ? "电影" : c.progress.total + " 集"].filter(Boolean).join(" · ");
  const body = (
    <>
      <span className="lib-art">
        <Cover src={c.work.poster} fallback={c.work.poster_fallback} alt="" />
        {tier && tierMarks[tier] && <span className="lib-tier">{tierMarks[tier]}</span>}
        {flag && (
          <span className={"lib-flag is-" + (settled ? "warn" : statusTone(c))}>
            <span>{flag}</span>
            {percent !== null && <b>{percent}%</b>}
          </span>
        )}
        {percent !== null && (
          <span className="lib-bar" aria-hidden="true">
            <i style={{ width: percent + "%" }} />
          </span>
        )}
      </span>
      <strong className="lib-name">
        <span className="lib-title">{c.work.title}</span>
        {/* 整张卡片的说明里已经写了「Plex 就绪」，这里不再单独朗读。 */}
        {settled && <ReadyBadge plex={viaPlex(c)} quiet />}
      </strong>
      <small className="lib-facts">{facts}</small>
      {watch && (
        <small className={"lib-watch" + (c.readiness?.watch ? " is-" + c.readiness.watch.state : "")}>
          {watch}
        </small>
      )}
    </>
  );
  const title = c.work.title + " · " + (settled ? settledLabel(c) : status);
  // 读屏时按「片名、年份集数、片源、状态」念，不照海报上各个角标的摆放顺序。
  const spoken = [
    c.work.title,
    facts,
    tier && tierMarks[tier],
    settled ? settledLabel(c) : status + (percent !== null ? " " + percent + "%" : ""),
    watch,
  ]
    .filter(Boolean)
    .join(" · ");
  if (selecting) {
    const able = !blocked;
    return (
      <label
        className={"lib-card selecting" + (able ? "" : " unavailable")}
        title={able ? title : blocked}
      >
        <input
          type="checkbox"
          aria-label={`选择《${c.work.title}》`}
          disabled={!able}
          checked={able && chosen}
          onChange={() => toggle(c.id)}
        />
        {body}
      </label>
    );
  }
  return (
    <a
      className="lib-card"
      href={"#/collections/" + c.id}
      title={title}
      aria-label={spoken}
      {...warmCollection(c.id, c.work)}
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
          {c.work.year} · {c.work.kind === "movie" ? "电影" : c.progress.total + " 集"}{" "}
          · {c.work.provider.toUpperCase()}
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

export function Collections() {
  const [tick, T] = useState(0);
  const [receipt, setReceipt] = useState(
    () => new URLSearchParams(location.hash.split("?")[1]).get("notice") || "",
  );
  const [receiptTone, setReceiptTone] = useState<Tone>("ok");
  const [watchFilter, setWatchFilter] = useState<WatchFilter>("all");
  const [sourceFilter, setSourceFilter] = useState<SourceFilter>("all");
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
  const all = useSameItems(data?.items || none);
  const [view, setView] = useState<LibraryView>(savedView);
  function show(next: LibraryView) {
    setView(next);
    try {
      localStorage.setItem(VIEW_KEY, next);
    } catch {
      // 存不下也不要紧，只是下次打开回到海报墙。
    }
  }
  // 观看状态只有连上 Plex 才有。
  const watchKnown = all.some((c) => c.readiness?.watch);
  const needle = name.trim().toLowerCase();
  const matchesSearch = (c: CollectionBase) =>
    !needle ||
    [c.work.title, c.work.original_title, ...(c.work.aliases || [])]
      .join("\n")
      .toLowerCase()
      .includes(needle);
  const searchMatched = all.filter(matchesSearch);
  const watchCountBase = searchMatched.filter((c) =>
    matchesSourceFilter(c, sourceFilter),
  );
  const sourceCountBase = searchMatched.filter((c) =>
    matchesWatchFilter(c, watchFilter),
  );
  const items = sourceCountBase.filter((c) =>
    matchesSourceFilter(c, sourceFilter),
  );
  const hasFilters = watchFilter !== "all" || sourceFilter !== "all" || needle !== "";
  // Only orders that are on screen are acted on, so a filter change never hides a choice.
  // 多选后可以清理源文件，也可以交给 115 加速；两样都做不了的片单选不了。
  const boostable = (c: CollectionBase) => connected && canBoost(c);
  const blocked = connected
    ? "没有待清理的源文件，也没有可 115 加速的任务"
    : "没有已下载完成、待清理的任务";
  const selectable = items.filter((c) => hasSources(c) || boostable(c));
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
  // 海报墙上还没就绪的排在前面单独一栏：要留意、要处理的就是这几部。
  const pending = items.filter((c) => !isSettled(c));
  const shelves: { name: string; items: CollectionBase[] }[] =
    pending.length && pending.length < items.length
      ? [
          { name: "还没就绪", items: pending },
          { name: "已就绪", items: items.filter(isSettled) },
        ]
      : [{ name: "", items }];
  return (
    <>
      <Frame title="片库" tag={all.length ? `${all.length} 部作品` : undefined} />
      {all.length > 0 && (
        <div className="collections-filters">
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
                    {watchCountBase.filter((c) => matchesWatchFilter(c, key)).length}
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
                  {sourceCountBase.filter((c) => matchesSourceFilter(c, key)).length}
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
      {data && !all.length && (
        <Empty>
          片库还是空的。在首页挑一部作品，订阅追更或下载 BD 后就能在这里查看进度。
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
                <small>{shelf.items.length}</small>
              </h2>
            )}
            <div className="lib-posters">
              {shelf.items.map((c) => (
                <PosterCard
                  key={c.id}
                  collection={c}
                  selecting={selecting}
                  chosen={selected.has(c.id)}
                  toggle={toggle}
                  blocked={selecting && !hasSources(c) && !boostable(c) ? blocked : ""}
                />
              ))}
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
                      blocked: !hasSources(c) && !boostable(c) ? blocked : "",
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

function OrderDiff({ collection: c }: { collection: CollectionDetail }) {
  const [provider, P] = useState(c.work.provider),
    [id, I] = useState(String(c.work.source_id)),
    [order, O] = useState(c.order);
  const [difference, D] = useState<Data | null>(null),
    action = useAction();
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
    </div>
  );
}

export function Collection({ id }: { id: string }) {
  const [tick, T] = useState(0),
    [tab, B] = useState("targets"),
    [plan, V] = useState<Data | null>(null),
    [confirmCancel, CC] = useState(false);
  const [rel, R] = useState(""),
    [mapKeys, M] = useState(""),
    [expand, E] = useState("");
  const poll = usePollTick(2500, { restartOn: id });
  // keep：在片库或首页片架的卡片上悬停时已经预取过（prefetchCollection），点进来直接用。
  const { data: c, error } = useLoad<CollectionDetail>("/collections/" + id, tick + poll, true);
  const action = useAction(),
    change = () => T((v) => v + 1);
  const issueAction = async (payload: IssueDecision) => {
    await api("/issues/" + id + ".manual/resolve", "POST", payload);
    change();
  };
  const artRef = c?.work?.source_id
    ? { provider: c.work.provider, kind: c.work.kind, source_id: c.work.source_id }
    : null;
  const art = useWorkArt(artRef);
  const shown = useReveal(Boolean(c), art.ready);
  if (!c && error) return <Notice tone="error">{error}</Notice>;
  if (!c) return <DetailPlaceholder back={null} />;
  const banner = (
    <WorkBanner
      back={shown ? <Back href="/collections">片库</Back> : null}
      work={artRef}
      art={art.art}
      onArt={art.setArt}
      shown={shown}
      title={c.work.title}
      poster={c.work.poster}
      posterFallback={c.work.poster_fallback}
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
  const localSimplified = rows.filter((r) => r.local_simplified);
  const unsubbed = rows.filter(
    (r) => r.downloaded && !r.subtitle_satisfied && !r.waived,
  ).length;
  const notes: string[] = [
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
      <section className="hero collection-hero">
        <div className="cover">
          <Cover
            src={c.work.poster}
            fallback={c.work.poster_fallback}
            alt={c.work.title}
          />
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
                  {(c.work.kind === "movie" ? "电影" : c.progress.total + " 集") +
                    " · " +
                    c.work.provider.toUpperCase() +
                    " " +
                    c.order.toUpperCase()}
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
      {c.work.kind === "tv" && !hasTrackingTab && !c.cancelled && c.state === "active" &&
        report.transfers?.some((t) => !["retiring", "retired"].includes(t.status)) && (
          <ArchiveScope key={JSON.stringify([id, c.targets.length, report.scope_candidates, report.transfers.map((t) => t.id)])}
            collection={c} changed={() => { V(null); change(); }} />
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
      {tab === "releases" && <Releases collection={c} onChange={change} />}
      {tab === "subs" && <Subtitles collection={c} onChange={change} />}
      {tab === "targets" && (
        <section className="panel">
          <div className="sectionline">
            <h2>逐集状态</h2>
            <button
              className={rows.some((r) => !r.downloaded) ? "primary" : ""}
              disabled={disabled}
              onClick={() => B("releases")}
            >
              选择片源 →
            </button>
          </div>
          {report.issues
            ?.filter((i) => !i.key)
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
              const sub = subtitleState(r);
              const state = rowState(r);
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
                      {tierBadge(r) && (
                        <Pill tone={r.tier === "bdrip" || r.tier === "remux" ? "ok" : "info"}>
                          {tierBadge(r)}
                        </Pill>
                      )}
                      <Pill tone={r.downloaded ? "ok" : "muted"}>
                        {r.downloaded ? "已下载" : "未下载"}
                      </Pill>
                      <Pill tone={sub.tone}>{sub.label}</Pill>
                      <Pill tone={state.tone}>{state.label}</Pill>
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
            <h4 className="map-title">整包按顺序重排</h4>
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
                  placeholder="S01E01,S01E02"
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
          <ol className="history">
            {c.history?.map((v, i) => (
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
        </section>
      )}
      {c.progress.published > 0 && (
        <div className="footnote">
          文件已入库，待 Plex 扫描
          {(c.progress.waived ?? 0) > 0 && ` · ${c.progress.waived} 集不再补字幕`}
        </div>
      )}
    </>
  );
}
