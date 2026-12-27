import { EpisodeMeter, Pill, Tone } from "../components/ui";
import type { SourceTier } from "../lib/source";
import {
  endedLabel,
  readyCount,
  scopePending,
  stageLabels,
  trackingLabel,
  trackingPaused,
  UNPICKED,
} from "../components/readiness";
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
    !!c.entry?.preview &&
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

// 追更过、现在不追了，但还有集没收到：播到一半取消了订阅。从 Plex 导入的没追更过，不是 aired。
export function stoppedEarly(c: CollectionBase): boolean {
  return c.lifecycle === "aired" && (c.progress?.published || 0) < readyCount(c).total;
}

// 入库后自动清理不敢删的源文件，一直占着空间，等人核对后手动清理。
// 还在排队、会自己重试的（pending）不算，原因写在片单页的说明里。
export function sourcesHeld(c: CollectionBase): boolean {
  return !!c.report?.complete && c.report.source_cleanup?.status === "protected";
}

export function downloadStatus(c: CollectionBase) {
  if (controlNames[c.state]) return controlNames[c.state];
  if (c.cancelled) return "已停止跟踪";
  const pending = scopePending(c);
  if (pending) return `${pending} 个视频待核对`;
  if (isSettled(c)) return settledLabel(c);
  // 连着 Plex 时，整理完的作品只需要回答一件事：Plex 里看得到了吗。
  const r = c.readiness;
  if (r?.done && r.plex !== "off") return stageLabels.plex;
  if (lacksSubtitles(c)) return `${stageLabels.subtitle} ${lacksSubtitles(c)} 集`;
  const { done, total } = readyCount(c);
  if (c.lifecycle === "aired") return endedLabel(c.progress?.published || 0, done, total);
  if (c.lifecycle === "tracking") {
    const paused = trackingPaused(c);
    if (!paused && c.subscription?.last_error) return "追更规则异常";
    return trackingLabel(done, total, paused);
  }
  if (c.report?.complete) return "已归档";
  // 只补几集的片单：点名的都到了就是补完了，这一季别的集没下载过，不算在这次里。
  const asked = r?.requested;
  if (asked && asked.done >= asked.total) return `本次 ${asked.total} 集已补齐`;
  const p = c.download_progress;
  if (!p?.count) return UNPICKED;
  if (awaitsPreview(c)) return "待核对入库";
  if (c.failure || c.report?.issues?.length) return "待处理";
  if (p.fraction === 1) return r?.stages?.organizing ? stageLabels.organizing : "下载完成";
  if (p.statuses.includes("downloading")) return stageLabels.downloading;
  if (p.statuses.includes("checking")) return "校验中";
  if (p.statuses.includes("paused_remote")) return "下载器已暂停";
  if (p.statuses.includes("metadata")) return "等待种子元数据";
  return stageLabels.waiting;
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

/**
 * 片单还没结束，但眼下不用处理。点名要的集都到了就算补齐。
 * 已经追平、只剩未播出的集或还在等字幕组发布的作品都归入等待更新。
 */
export function restingAs(c: CollectionBase): "topped" | "upcoming" | null {
  if (statusTone(c) === "warn" || c.cancelled || controlNames[c.state]) return null;
  const r = c.readiness;
  if (!r) return null;
  if (r.requested && r.requested.done >= r.requested.total) return "topped";
  // 追更期间即使当前集数全部就绪，停订前 done 仍为 false。
  if (
    c.lifecycle === "tracking" &&
    c.subscription?.enabled &&
    c.subscription.status === "active" &&
    r.total > 0 &&
    r.ready === r.total
  ) {
    return "upcoming";
  }
  const open = Object.entries(r.stages).reduce(
    (sum, [stage, count]) => sum + (stage === "ready" || stage === "library" ? 0 : count),
    0,
  );
  const upcoming = (r.unaired || 0) + (trackingPaused(c) ? 0 : r.unreleased || 0);
  return upcoming && upcoming === open ? "upcoming" : null;
}

// 就绪的不贴胶囊：它由就绪标记来说（列表里跟在片名后面，片单页里在状态行开头），
// 也不再补一句「已归档」「已完结」。还挂着事、停止了跟踪、源文件要人处理的才另外说。
export function StatusPill({ collection: c }: { collection: CollectionBase }) {
  if (!isSettled(c) || c.cancelled) return <Pill tone={statusTone(c)}>{downloadStatus(c)}</Pill>;
  const fault = settledFault(c) || (sourcesHeld(c) ? "源文件待处理" : "");
  return fault ? <Pill tone="warn">{fault}</Pill> : null;
}

export function sourceTierOf(c: CollectionBase): SourceTier | null {
  const raw = "source_tier" in c ? c.source_tier : c.report?.source_tier;
  if (raw === "bd" || raw === "dvd" || raw === "web" || raw === "mixed" || raw === "unknown") {
    return raw;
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
