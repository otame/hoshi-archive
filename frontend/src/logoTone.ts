import { useEffect, useState } from "react";

/**
 * 标题 Logo 总是压在深色主视觉上，而不少官方 Logo 是为浅色底画的深色字。
 * 读一遍像素：整体偏暗的反白显示，明暗混杂的加一圈浅色描边。
 */
export type LogoTone = "light" | "dark" | "mixed";

const STORE = "hoshi:logo-tone";
const known = new Map<string, LogoTone>();
const pending = new Map<string, Promise<LogoTone>>();
try {
  for (const [url, tone] of Object.entries(JSON.parse(localStorage.getItem(STORE) || "{}")))
    if (tone === "light" || tone === "dark" || tone === "mixed") known.set(url, tone);
} catch {
  // 读不到就重新量一遍。
}

function remember(url: string, tone: LogoTone) {
  known.set(url, tone);
  try {
    localStorage.setItem(STORE, JSON.stringify(Object.fromEntries([...known].slice(-400))));
  } catch {
    // 存不下不影响显示。
  }
}

function share(image: HTMLImageElement) {
  const canvas = document.createElement("canvas");
  canvas.width = 96;
  canvas.height = Math.min(192, Math.max(1, Math.round((image.naturalHeight / image.naturalWidth) * 96)));
  const context = canvas.getContext("2d", { willReadFrequently: true });
  if (!context) return 0;
  context.drawImage(image, 0, 0, canvas.width, canvas.height);
  const { data } = context.getImageData(0, 0, canvas.width, canvas.height);
  let solid = 0;
  let dark = 0;
  for (let i = 0; i < data.length; i += 4) {
    const alpha = data[i + 3] / 255;
    if (alpha < 0.2) continue;
    solid += alpha;
    const light = (0.2126 * data[i] + 0.7152 * data[i + 1] + 0.0722 * data[i + 2]) / 255;
    if (light < 0.3) dark += alpha;
  }
  return solid ? dark / solid : 0;
}

async function measure(url: string): Promise<LogoTone | null> {
  let local = "";
  try {
    // 页面上的 <img> 不带跨域标记，它留在缓存里的响应不能用来读像素，所以另取一份。
    // TMDB 的图片 CDN 允许跨域读取；不允许的站点读不到，保持原样显示。
    const cross = new URL(url, location.href).origin !== location.origin;
    const response = await fetch(
      url,
      cross ? { mode: "cors", cache: "no-store", credentials: "omit", referrerPolicy: "no-referrer" } : {},
    );
    if (!response.ok) return null;
    local = URL.createObjectURL(await response.blob());
    const image = new Image();
    await new Promise((resolve, reject) => {
      image.onload = resolve;
      image.onerror = reject;
      image.src = local;
    });
    const dark = share(image);
    return dark > 0.62 ? "dark" : dark > 0.22 ? "mixed" : "light";
  } catch {
    return null;
  } finally {
    if (local) URL.revokeObjectURL(local);
  }
}

export function logoTone(url: string): Promise<LogoTone> {
  const done = known.get(url);
  if (done) return Promise.resolve(done);
  let task = pending.get(url);
  if (!task) {
    task = measure(url).then((tone) => {
      pending.delete(url);
      if (tone) remember(url, tone);
      return tone || "light";
    });
    pending.set(url, task);
  }
  return task;
}

/** 给 Logo 图片用的 class：`is-dark-logo`、`is-mixed-logo` 或空。 */
export function useLogoTone(url?: string | null): string {
  const [tone, setTone] = useState<LogoTone>(() => (url && known.get(url)) || "light");
  useEffect(() => {
    if (!url) return setTone("light");
    setTone(known.get(url) || "light");
    let live = true;
    logoTone(url).then((found) => live && setTone(found));
    return () => {
      live = false;
    };
  }, [url]);
  return tone === "dark" ? " is-dark-logo" : tone === "mixed" ? " is-mixed-logo" : "";
}
