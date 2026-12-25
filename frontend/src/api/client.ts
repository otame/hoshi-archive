/** 宽松的接口数据类型，只留给还没在 api/types.ts 里写明响应形状的接口。 */
// eslint-disable-next-line @typescript-eslint/no-explicit-any -- 有意宽松，换成 unknown 要先给各调用处补类型。
export type Data = Record<string, any>;

import type { PackCoverage } from "./types";

/** 出错字段的位置：设置接口 422 时后端可以指明是哪个字段（列表里第几行）、在设置页哪个分区。 */
export interface ApiErrorMeta {
  status?: number;
  retryAfter?: number;
  field?: string;
  fields?: string[];
  allowedCombinations?: string[][];
  index?: number;
  settings?: { section: string; panel?: string };
  /** 种子里的文件和所选的集对不上时，逐个文件的对应结果。 */
  coverage?: PackCoverage;
}

export class ApiError extends Error {
  readonly status?: number;
  readonly retryAfter?: number;
  readonly field?: string;
  readonly fields?: string[];
  readonly allowedCombinations?: string[][];
  readonly index?: number;
  readonly settings?: { section: string; panel?: string };
  readonly coverage?: PackCoverage;
  constructor(
    message: string,
    readonly code?: string,
    meta: ApiErrorMeta = {},
  ) {
    super(message);
    this.status = meta.status;
    this.retryAfter = meta.retryAfter;
    this.field = meta.field;
    this.fields = meta.fields;
    this.allowedCombinations = meta.allowedCombinations;
    this.index = meta.index;
    this.settings = meta.settings;
    this.coverage = meta.coverage;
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
  const coverage = pick("coverage");
  if (coverage && Array.isArray(coverage.files) && Array.isArray(coverage.missing)) meta.coverage = coverage;
  const allowed = pick("allowed_combinations");
  if (Array.isArray(allowed)) {
    meta.allowedCombinations = allowed.filter(Array.isArray);
  }
  return meta;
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
export interface RequestTiming {
  path: string;
  networkMs: number;
  parseMs: number;
  serverTiming: string;
}

export const lastRequestTimings: RequestTiming[] = [];

const ETAG_CACHE_MAX = 32;
const etagCache = new Map<string, { etag: string; data: unknown }>();

function rememberEtag(path: string, etag: string, data: unknown) {
  etagCache.delete(path);
  etagCache.set(path, { etag, data });
  while (etagCache.size > ETAG_CACHE_MAX) {
    etagCache.delete(etagCache.keys().next().value!);
  }
}

async function send<T>(path: string, init: RequestInit): Promise<T> {
  const started = performance.now();
  const isGet = (init.method || "GET").toUpperCase() === "GET";
  const cached = isGet ? etagCache.get(path) : undefined;
  const reqInit: RequestInit = cached
    ? {
        ...init,
        headers: {
          ...(init.headers as Record<string, string> | undefined),
          "If-None-Match": cached.etag,
        },
      }
    : init;
  const response = await fetch("/api" + path, reqInit);
  const fetched = performance.now();
  if (response.status === 304 && cached) {
    const etag = response.headers.get("ETag") || cached.etag;
    rememberEtag(path, etag, cached.data);
    lastRequestTimings.push({
      path,
      networkMs: Math.round((fetched - started) * 10) / 10,
      parseMs: 0,
      serverTiming: response.headers.get("Server-Timing") || "",
    });
    if (lastRequestTimings.length > 50) lastRequestTimings.shift();
    return cached.data as T;
  }
  if (
    response.status === 401 &&
    response.headers.get("X-Hoshi-Auth") === "required"
  ) {
    etagCache.clear();
    window.dispatchEvent(new Event("hoshi:login-required"));
  }
  const data = await response.json().catch(() => ({}));
  const parsed = performance.now();
  lastRequestTimings.push({
    path,
    networkMs: Math.round((fetched - started) * 10) / 10,
    parseMs: Math.round((parsed - fetched) * 10) / 10,
    serverTiming: response.headers.get("Server-Timing") || "",
  });
  if (lastRequestTimings.length > 50) lastRequestTimings.shift();
  if (!response.ok) {
    const detail = data.detail ?? data.message;
    const rawRetry = Number(response.headers.get("Retry-After") || "");
    const meta: ApiErrorMeta = {
      ...(data && typeof data === "object" ? errorMeta(data) : {}),
      status: response.status,
      ...(Number.isFinite(rawRetry) && rawRetry > 0 ? { retryAfter: rawRetry } : {}),
    };
    throw new ApiError(
      formatApiDetail(detail) ?? "请求失败（" + response.status + "）",
      (detail && typeof detail === "object" && !Array.isArray(detail)
        ? detail.code
        : undefined) ?? data.code,
      meta,
    );
  }
  if (isGet) {
    const etag = response.headers.get("ETag");
    if (etag) rememberEtag(path, etag, data);
    else etagCache.delete(path);
  }
  return data;
}
