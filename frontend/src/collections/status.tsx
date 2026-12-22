import { EpisodeMeter, Pill, Tone } from "../components/ui";
import type { SourceTier } from "../lib/source";
import { scopePending } from "../components/readiness";
import type { CollectionBase, ReportRow } from "../api/types";

const stages = [
  ["downloaded", "下载"],
  ["subtitle_satisfied", "字幕"],
  ["published", "入库"],
] as const;

export function reportRows(c: CollectionBase): ReportRow[] {
  return (
    c.report?.rows ||
    c.targets.map((t) => ({ ...t, status: "missing" }))
  );
}

export function Counts({ collection: c }: { collection: CollectionBase }) {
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

export const controlNames: Record<string, string> = {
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
  // 已经确认过，后台正在写入。
  if ("staging" in c && c.staging) return false;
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

export function downloadStatus(c: CollectionBase) {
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

export function statusTone(c: CollectionBase): Tone | "muted" {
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
export function settledFault(c: CollectionBase): string {
  if (statusTone(c) !== "warn") return "";
  if (c.failure || c.report?.issues?.length) return "待处理";
  if (awaitsPreview(c)) return "待核对入库";
  return c.subscription?.last_error ? "追更规则异常" : "";
}

// 「Plex 就绪」不贴胶囊：它由就绪标记来说（列表里跟在片名后面，片单页里在状态行开头）。
export function StatusPill({ collection: c }: { collection: CollectionBase }) {
  const text = downloadStatus(c);
  if (text !== "Plex 就绪") return <Pill tone={statusTone(c)}>{text}</Pill>;
  const fault = settledFault(c);
  return fault ? <Pill tone="warn">{fault}</Pill> : null;
}

export function sourceTierOf(c: CollectionBase): SourceTier | null {
  const raw = "source_tier" in c ? c.source_tier : c.report?.source_tier;
  if (raw === "bd" || raw === "web" || raw === "mixed" || raw === "unknown") {
    return raw;
  }
  return null;
}

export function SourceTierBadge({ collection: c }: { collection: CollectionBase }) {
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

// 每一集的文件和字幕都已到位（连着 Plex 时 Plex 也看到了），也没有暂停、删除这类操作还在进行。
// 停止跟踪时还缺着集的不算：done 只说「不会再有东西来了」，不说每一集都在。
export function isSettled(c: CollectionBase): boolean {
  const r = c.readiness;
  return !!r?.done && r.ready >= r.total && !controlNames[c.state] && !scopePending(c);
}

// 就绪标记的样子和意思。没连 Plex 时，能确认的只到「文件和字幕都已放进媒体库」，
// 标记也不用 Plex 的样子。
export function viaPlex(c: CollectionBase): boolean {
  return c.readiness?.plex !== "off";
}

export function settledLabel(c: CollectionBase): string {
  return viaPlex(c) ? "Plex 就绪" : "已就绪";
}
