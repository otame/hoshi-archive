import React, { useEffect, useRef, useState } from "react";
import { Icon } from "./icons";
import { TrailMark } from "./StarTrails";

export { Icon } from "./icons";

/** 宽松的接口数据类型，只留给还没在 api/types.ts 里写明响应形状的接口。 */
// eslint-disable-next-line @typescript-eslint/no-explicit-any -- 有意宽松，换成 unknown 要先给各调用处补类型。
export type Data = Record<string, any>;
export type SourceTier = "bd" | "web" | "mixed" | "unknown";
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

/** Bangumi 收藏状态（海报墙卡片的 bangumi 字段、设置里 Bangumi 账号一栏的计数）。 */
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

/** 出错字段的位置：设置接口 422 时后端可以指明是哪个字段（列表里第几行）、在设置页哪个分区。 */
export interface ApiErrorMeta {
  field?: string;
  fields?: string[];
  index?: number;
  settings?: { section: string; panel?: string };
}

export class ApiError extends Error {
  readonly field?: string;
  readonly fields?: string[];
  readonly index?: number;
  readonly settings?: { section: string; panel?: string };
  constructor(
    message: string,
    readonly code?: string,
    meta: ApiErrorMeta = {},
  ) {
    super(message);
    this.field = meta.field;
    this.fields = meta.fields;
    this.index = meta.index;
    this.settings = meta.settings;
  }
}

/** 从响应体里取出字段位置：先看顶层，再看对象形式的 detail；类型不对的一律不要。 */
function errorMeta(data: Data): ApiErrorMeta {
  const detail = data.detail && typeof data.detail === "object" && !Array.isArray(data.detail)
    ? (data.detail as Data)
    : {};
  const pick = (key: string) => (data[key] !== undefined ? data[key] : detail[key]);
  const meta: ApiErrorMeta = {};
  const field = pick("field");
  if (typeof field === "string" && field) meta.field = field;
  const fields = pick("fields");
  if (Array.isArray(fields)) {
    const names = fields.filter((f): f is string => typeof f === "string" && !!f);
    if (names.length) meta.fields = names;
  }
  const index = pick("index");
  if (Number.isInteger(index) && index >= 0) meta.index = index;
  const spot = pick("settings");
  if (spot && typeof spot === "object" && typeof spot.section === "string" && spot.section)
    meta.settings = {
      section: spot.section,
      ...(typeof spot.panel === "string" && spot.panel ? { panel: spot.panel } : {}),
    };
  return meta;
}

// 离开当前页之前先问一声：设置页有没保存的更改时登记，主导航、页内链接和浏览器后退都会经过这里。
type LeaveGuard = { stays: (route: string) => boolean; message: () => string };
let leaveGuard: LeaveGuard | null = null;

/** 登记离开前的确认，返回注销函数。stays(route) 为 true 的去处（比如同一页换分区）不问。 */
export function guardLeave(guard: LeaveGuard): () => void {
  leaveGuard = guard;
  return () => {
    if (leaveGuard === guard) leaveGuard = null;
  };
}

/** 要去 route（不带 #）之前调用；用户选择留下时返回 false。确认离开后不再重复询问。 */
export function mayLeave(route: string): boolean {
  const guard = leaveGuard;
  if (!guard || guard.stays(route)) return true;
  if (!window.confirm(guard.message())) return false;
  leaveGuard = null;
  return true;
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
  } catch {
    // 存储不可用（如隐私模式）时静默跳过，与 safeSessionGet 返回 null 对应。
  }
}

export function safeSessionRemove(key: string): void {
  try {
    sessionStorage.removeItem(key);
  } catch {
    // 同上，存储不可用时静默跳过。
  }
}

export async function api<T = Data>(
  path: string,
  method = "GET",
  payload?: unknown,
  signal?: AbortSignal,
): Promise<T> {
  return send<T>(path, {
    method,
    signal,
    headers: {
      "X-Hoshi-Client": "browser",
      ...(payload === undefined ? {} : { "Content-Type": "application/json" }),
    },
    body: payload === undefined ? undefined : JSON.stringify(payload),
  });
}
/** 上传文件：请求头和出错处理同 api()，请求体是 multipart/form-data。
 *  不写 Content-Type，由浏览器带上分隔符。 */
export async function apiForm<T = Data>(
  path: string,
  form: FormData,
  method = "POST",
  signal?: AbortSignal,
): Promise<T> {
  return send<T>(path, {
    method,
    signal,
    headers: { "X-Hoshi-Client": "browser" },
    body: form,
  });
}
/** 只放一个文件的表单，文件在 file 字段，文件名随文件带上。 */
export function fileForm(file: File): FormData {
  const form = new FormData();
  form.append("file", file, file.name);
  return form;
}
async function send<T>(path: string, init: RequestInit): Promise<T> {
  const response = await fetch("/api" + path, init);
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
      data && typeof data === "object" ? errorMeta(data) : {},
    );
  }
  return data;
}
// 详情页读到的数据留在内存里：再次打开同一部作品先画出上次的结果，同时在后台刷新；
// 条目页认出作品时也借它预取作品页的数据，跳过去时请求已经在路上。
const KEEP_MS = 10 * 60_000;
const KEEP_MAX = 60;
const kept = new Map<string, { data?: unknown; at?: number; pending?: Promise<unknown> }>();
// 收藏、确认对照、改片源之后，留着的旧结果都不再可信。
addEventListener("hoshi:tracking-changed", () => kept.clear());

/** 读一个 GET 接口并把结果留在内存里；同一路径正在读时接上那次请求，fresh 时重新问。
 *  T 是响应类型（见 api/types.ts），没给时退回宽松的 Data。 */
export function keptGet<T = Data>(path: string, fresh = false): Promise<T> {
  const entry = kept.get(path) || {};
  if (entry.pending && !fresh) return entry.pending as Promise<T>;
  const pending: Promise<unknown> = api<unknown>(path).then(
    (data) => {
      if (kept.get(path)?.pending === pending) {
        kept.delete(path);
        kept.set(path, { data, at: Date.now() });
        while (kept.size > KEEP_MAX) kept.delete(kept.keys().next().value!);
      }
      return data;
    },
    (error) => {
      const now = kept.get(path);
      // 服务端答了「不行」（比如片单已经删掉），上次的结果就不可信了；只是没连上的话先留着。
      if (now?.pending === pending) {
        if (error instanceof ApiError) kept.delete(path);
        else kept.set(path, { data: now.data, at: now.at });
      }
      throw error;
    },
  );
  kept.set(path, { ...entry, pending });
  return pending as Promise<T>;
}

export function prefetch(path: string) {
  keptGet(path).catch(() => {});
}

/** 这个路径上的东西已经删掉了：留着的旧结果不要再画出来。 */
export function forgetKept(path: string) {
  kept.delete(path);
}

function peekKept<T>(path: string): T | null {
  const entry = kept.get(path);
  return entry?.data && Date.now() - (entry.at || 0) < KEEP_MS ? (entry.data as T) : null;
}

/** 读取并在 tick 变化时刷新一个 GET 接口。T 是响应类型（见 api/types.ts），
 *  没给时退回宽松的 Data。
 *  `keep`：先用内存里上次的结果画出来，再在后台刷新（见 keptGet）。 */
export function useLoad<T = Data>(path: string, tick = 0, keep = false) {
  const [result, setResult] = useState<{
    data: T | null;
    error: string;
    loading: boolean;
  }>(() => ({ data: keep && path ? peekKept<T>(path) : null, error: "", loading: true }));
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
        : { data: keep ? peekKept<T>(path) : null, error: "", loading: true },
    );
    let loaded = false;
    const read = () => {
      const id = ++current.seq;
      const controller = new AbortController();
      current.controller = controller;
      current.busy = true;
      current.again = false;
      const mine = () => current.mounted && current.seq === id;
      // 第一次读可以接上已经在路上的预取；刷新必须重新问一遍。
      (keep
        ? keptGet<T>(path, refreshing || loaded)
        : api<T>(path, "GET", undefined, controller.signal)
      )
        .then((data) => {
          if (mine()) setResult({ data, error: "", loading: false });
        })
        .catch((e) => {
          if (!mine() || controller.signal.aborted) return;
          // Keep what is on screen when a refresh fails: forms and search results in
          // the page would otherwise be lost to a single dropped request.
          // 先画出来的旧结果（keep）只在没连上时留着：服务端答了「没有」，就不该再摆着它。
          // 留不留现在就定下：下面的更新函数可能等到下次渲染才执行，那时 finally 已经把 loaded 改成 true 了。
          const stays = refreshing || loaded || (keep && !(e instanceof ApiError));
          setResult((old) => ({
            data: stays ? old.data : null,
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
  }, [path, tick, keep]);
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
export function Backdrop({ src, fallback }: { src?: string | null; fallback?: string | null }) {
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
export function Cover({
  src,
  fallback,
  alt,
}: {
  src?: string | null;
  fallback?: string | null;
  alt: string;
}) {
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
