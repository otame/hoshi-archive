import React, { useEffect, useRef, useState } from "react";
import { Icon } from "./icons";
import { TrailMark } from "./StarTrails";

export { Icon } from "./icons";

export type Data = Record<string, any>;
export type SourceTier = "bd" | "web" | "mixed" | "unknown";
export type LifecycleState = "tracking" | "aired" | "collecting" | "archived";

export interface ArchiveBadge {
  collection_id: string;
  kind: "archive" | "tracking" | string;
  lifecycle: LifecycleState | string;
  published: number;
  total: number;
  source_tier: SourceTier | null;
}

export interface TrackingSummaryItem {
  collection_id: string;
  title: string;
  poster?: string | null;
  lifecycle: LifecycleState | string;
  published: number;
  total: number;
}

export interface TrackingSummary {
  tracking_count: number;
  aired_count: number;
  archived_count: number;
  aired_items: TrackingSummaryItem[];
}

export interface PlexSection {
  key: string;
  title: string;
  type: "movie" | "show" | string;
  locations?: string[];
}

export interface SubjectLibraryState {
  subject_id: number;
  subject_title?: string;
  in_library: boolean;
  plex_downloaded: boolean;
  plex_count: number;
  plex_state?: string;
  plex_syncing?: boolean;
  plex_source_tier?: SourceTier | null;
  plex_source_reason?: string | null;
  library_source?: SourceTier | null;
  library_source_auto?: SourceTier | null;
  library_source_override?: "bd" | "web" | null;
  library_source_reason?: string | null;
  library_source_count?: number | null;
}

export interface WallCard {
  subject_id: number;
  title: string;
  original_title?: string;
  date?: string;
  type: string;
  score?: number | null;
  votes: number;
  regions?: string[];
  poster?: string;
  plex_downloaded?: boolean;
  plex_count?: number;
  plex_watched?: number;
  plex_open?: string;
  plex_source_tier?: SourceTier | null;
  plex_source_reason?: string | null;
  in_library?: boolean;
  library_source?: SourceTier | null;
  library_source_auto?: SourceTier | null;
  library_source_override?: "bd" | "web" | null;
  library_source_reason?: string | null;
  library_source_count?: number | null;
  archive_badge?: ArchiveBadge;
  weekday?: number | null;
  bangumi?: BangumiMark;
}

export type BangumiMark = "watching" | "wish" | "done" | "on_hold" | "dropped";
export const BANGUMI_LABELS: Record<BangumiMark, string> = {
  watching: "在看",
  wish: "想看",
  done: "看过",
  on_hold: "搁置",
  dropped: "抛弃",
};

const SOURCE_REASON_LABELS: Record<string, string> = {
  manual: "手动指定",
  app_ledger: "本应用入库记录",
  plex_section: "Plex 媒体库规则",
  tracking_root: "追番目录",
  filename_bd: "文件名/压制组特征",
  filename_web: "文件名/字幕组特征",
  lossless_audio: "无损音轨",
  bd_audio: "蓝光高清音轨",
  pgs_subtitle: "蓝光 PGS 字幕",
  bitmap_subtitle: "图形字幕 (VobSub/DVD)",
  high_bitrate: "高码率压制/原盘",
  mkv_external_sub: "MKV + 外挂字幕",
  mp4_hardsub: "MP4 内嵌字幕",
  mp4_softsub: "MP4 内封字幕",
  mkv_softsub: "MKV 内封字幕",
  lossy_stream_web: "常规流媒体音视频",
  mixed: "同时包含 BD 与 WEB",
  unknown: "待确认片源",
};

export function sourceReasonLabel(reason?: string | null): string {
  if (!reason) return "";
  return SOURCE_REASON_LABELS[reason] || "";
}

/** 已入库片源角标：海报墙与作品搜索结果共用的文字、色调与说明。 */
export function sourceRibbon(
  source?: SourceTier | null,
  reasonCode?: string | null,
): { text: string; tone: SourceTier; detail: string } {
  const reason = sourceReasonLabel(reasonCode);
  const withReason = (base: string) => (reason ? `${base}（${reason}）` : base);
  if (source === "bd") return { text: "BD", tone: "bd", detail: withReason("BD 压制源") };
  if (source === "web") return { text: "WEB", tone: "web", detail: withReason("WEB 源") };
  if (source === "mixed") {
    return { text: "BD/WEB", tone: "mixed", detail: withReason("BD 与 WEB 混合片源") };
  }
  return { text: "", tone: "unknown", detail: "已入库 · 待确认片源" };
}
export const today = new Date();
export const yearNow = today.getFullYear();
export const quarterNow = Math.floor(today.getMonth() / 3);
export const quarters = ["冬季", "春季", "夏季", "秋季"];
export const quarterMonths = (q: number) =>
  [q * 3 + 1, q * 3 + 2, q * 3 + 3].join(",");

export class ApiError extends Error {
  constructor(message: string, readonly code?: string) {
    super(message);
  }
}

function formatApiDetail(detail: unknown): string | undefined {
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) {
    const parts = detail
      .map((item) =>
        typeof item === "string"
          ? item
          : item && typeof item === "object"
            ? (item as Data).msg || (item as Data).message
            : "",
      )
      .filter(Boolean);
    return parts.length ? parts.join("；") : undefined;
  }
  if (detail && typeof detail === "object") {
    const d = detail as Data;
    return d.message ?? d.code;
  }
  return undefined;
}

export function safeSessionGet(key: string): string | null {
  try {
    return sessionStorage.getItem(key);
  } catch {
    return null;
  }
}

export function safeSessionSet(key: string, value: string): void {
  try {
    sessionStorage.setItem(key, value);
  } catch {}
}

export function safeSessionRemove(key: string): void {
  try {
    sessionStorage.removeItem(key);
  } catch {}
}

export async function api<T = Data>(
  path: string,
  method = "GET",
  payload?: unknown,
  signal?: AbortSignal,
): Promise<T> {
  const response = await fetch("/api" + path, {
    method,
    signal,
    headers: {
      "X-Hoshi-Client": "browser",
      ...(payload === undefined ? {} : { "Content-Type": "application/json" }),
    },
    body: payload === undefined ? undefined : JSON.stringify(payload),
  });
  if (
    response.status === 401 &&
    response.headers.get("X-Hoshi-Auth") === "required"
  ) {
    window.dispatchEvent(new Event("hoshi:login-required"));
  }
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const detail = data.detail ?? data.message;
    throw new ApiError(
      formatApiDetail(detail) ?? "请求失败（" + response.status + "）",
      (detail && typeof detail === "object" && !Array.isArray(detail)
        ? detail.code
        : undefined) ?? data.code,
    );
  }
  return data;
}
export function useLoad(path: string, tick = 0) {
  const [result, setResult] = useState<{
    data: Data | null;
    error: string;
    loading: boolean;
  }>({ data: null, error: "", loading: true });
  // A poll must never discard the answer it is still waiting for, or a server that is
  // slower than the polling interval would leave the page empty forever.
  const job = useRef<{
    seq: number;
    path: string;
    busy: boolean;
    again: boolean;
    mounted: boolean;
    controller: AbortController | null;
  }>({ seq: 0, path: "", busy: false, again: false, mounted: false, controller: null });
  useEffect(() => {
    job.current.mounted = true;
    return () => {
      job.current.mounted = false;
      job.current.seq++;
      job.current.controller?.abort();
      job.current.controller = null;
      job.current.path = "";
    };
  }, []);
  useEffect(() => {
    const current = job.current;
    if (!path) {
      current.seq++;
      current.controller?.abort();
      current.controller = null;
      current.path = "";
      current.busy = false;
      current.again = false;
      setResult({ data: null, error: "", loading: false });
      return;
    }
    const refreshing = current.path === path;
    if (refreshing && current.busy) {
      current.again = true;
      return;
    }
    if (!refreshing) {
      current.controller?.abort();
      current.controller = null;
      current.busy = false;
      current.again = false;
    }
    current.path = path;
    setResult((old) =>
      refreshing
        ? { ...old, loading: true, error: old.error }
        : { data: null, error: "", loading: true },
    );
    let loaded = false;
    const read = () => {
      const id = ++current.seq;
      const controller = new AbortController();
      current.controller = controller;
      current.busy = true;
      current.again = false;
      const mine = () => current.mounted && current.seq === id;
      api(path, "GET", undefined, controller.signal)
        .then((data) => {
          if (mine()) setResult({ data, error: "", loading: false });
        })
        .catch((e) => {
          if (!mine() || controller.signal.aborted) return;
          // Keep what is on screen when a refresh fails: forms and search results in
          // the page would otherwise be lost to a single dropped request.
          setResult((old) => ({
            data: refreshing || loaded ? old.data : null,
            error: e.message,
            loading: false,
          }));
        })
        .finally(() => {
          if (!mine()) return;
          loaded = true;
          current.busy = false;
          current.controller = null;
          if (current.again) read();
        });
    };
    read();
  }, [path, tick]);
  return result;
}
export function useAction() {
  const [busy, b] = useState(false),
    [message, m] = useState("");
  return {
    busy,
    message,
    clear: () => m(""),
    run: async (fn: () => Promise<void>) => {
      b(true);
      m("");
      try {
        await fn();
      } catch (e) {
        m((e as Error).message);
      } finally {
        b(false);
      }
    },
  };
}
export type Tone = "info" | "ok" | "warn" | "error";
export function Notice({
  children,
  tone = "info",
}: {
  children: React.ReactNode;
  tone?: Tone;
}) {
  return children ? (
    <div className={"notice notice-" + tone} role="status">
      {children}
    </div>
  ) : null;
}
export function Empty({ children }: { children: React.ReactNode }) {
  return (
    <div className="empty">
      <TrailMark />
      {children}
    </div>
  );
}
export function Pill({
  tone = "muted",
  children,
}: {
  tone?: Tone | "muted";
  children: React.ReactNode;
}) {
  return <span className={"pill pill-" + tone}>{children}</span>;
}

/* One tick per episode, so a gap shows which episode is missing and not only how many. */
export function EpisodeMeter({
  label,
  cells,
  done,
  total,
}: {
  label: string;
  cells: { ok: boolean; note: string }[];
  done: number;
  total: number;
}) {
  const ticks = cells.length > 1 && cells.length <= 64;
  return (
    <div className={"meter" + (total > 0 && done >= total ? " is-full" : "")}>
      <div className="meter-head">
        <span>{label}</span>
        <b>
          {done}
          <i> / {total}</i>
        </b>
      </div>
      <div className="meter-track" aria-hidden="true">
        {ticks ? (
          cells.map((cell, i) => (
            <i key={i} className={cell.ok ? "on" : ""} title={cell.note} />
          ))
        ) : (
          <i className="bar">
            <i style={{ width: (total ? (done / total) * 100 : 0) + "%" }} />
          </i>
        )}
      </div>
    </div>
  );
}
export function go(path: string) {
  location.hash = path;
}
export function params(input: Data) {
  const p = new URLSearchParams();
  Object.entries(input).forEach(([k, v]) => {
    if (v !== "" && v !== null && v !== undefined) p.set(k, String(v));
  });
  return p.toString();
}
export async function file64(file: File): Promise<string> {
  if (file.size > 36 * 1024 * 1024) throw new Error("请选择小于 36 MiB 的文件");
  return new Promise((resolve, reject) => {
    const r = new FileReader();
    r.onload = () => resolve(String(r.result).split(",")[1]);
    r.onerror = () => reject(Error("文件读取失败"));
    r.readAsDataURL(file);
  });
}
export function Frame({
  title,
  tag,
  children,
}: {
  title: string;
  tag?: string;
  children?: React.ReactNode;
}) {
  return (
    <div className="pagehead">
      <div>
        <h1>{title}</h1>
        {tag && <div className="pagehead-tag">{tag}</div>}
      </div>
      {children}
    </div>
  );
}
export function Back({ href, children }: { href: string; children: React.ReactNode }) {
  return (
    <button className="back" onClick={() => go(href)}>
      <Icon name="left" size={16} />
      {children}
    </button>
  );
}
/* The cover, blurred behind a header, so each work brings its own colour to the page. */
export function Backdrop({ src, fallback }: { src?: string; fallback?: string }) {
  const [failed, setFailed] = useState<string[]>([]);
  useEffect(() => setFailed((urls) => (urls.length ? [] : urls)), [src, fallback]);
  const image = [src, fallback].find((url) => url && !failed.includes(url));
  return image ? (
    <div className="backdrop" aria-hidden="true">
      <img
        src={image}
        alt=""
        onError={() => setFailed((urls) => [...urls, image])}
      />
    </div>
  ) : null;
}
export function Cover({ src, fallback, alt }: { src?: string; fallback?: string; alt: string }) {
  const [failed, setFailed] = useState<string[]>([]);
  useEffect(() => setFailed((urls) => urls.length ? [] : urls), [src, fallback]);
  const image = [src, fallback].find((url) => url && !failed.includes(url));
  return image ? (
    <img src={image} alt={alt} onError={() => setFailed((urls) => [...urls, image])} loading="lazy" />
  ) : (
    <div className="nocover" aria-label={alt}>
      暂无封面
    </div>
  );
}

export function bytes(value?: number) {
  if (value == null) return "体积未知";
  const units = ["B", "KiB", "MiB", "GiB", "TiB"];
  let size = value,
    unit = 0;
  while (size >= 1024 && unit < units.length - 1) {
    size /= 1024;
    unit++;
  }
  return `${size.toLocaleString("zh-CN", { maximumFractionDigits: 1 })} ${units[unit]}`;
}
