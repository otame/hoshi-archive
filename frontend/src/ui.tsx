import React, { useEffect, useState } from "react";

export type Data = Record<string, any>;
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
      typeof detail === "string"
        ? detail
        : (detail?.message ??
            detail?.code ??
            "请求失败（" + response.status + "）"),
      detail?.code ?? data.code,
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
  useEffect(() => {
    let active = true;
    if (!path) {
      setResult({ data: null, error: "", loading: false });
      return;
    }
    setResult((old) => ({ ...old, loading: true, error: "" }));
    api(path)
      .then((data) => active && setResult({ data, error: "", loading: false }))
      .catch(
        (e) =>
          active && setResult({ data: null, error: e.message, loading: false }),
      );
    return () => {
      active = false;
    };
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
export function Notice({ children }: { children: React.ReactNode }) {
  return children ? (
    <div className="notice" role="status">
      {children}
    </div>
  ) : null;
}
export function Empty({ children }: { children: React.ReactNode }) {
  return <div className="empty">{children}</div>;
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
        {tag && <div className="overline">{tag}</div>}
        <h1>{title}</h1>
      </div>
      {children}
    </div>
  );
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
