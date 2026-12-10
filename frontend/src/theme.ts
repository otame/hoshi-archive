import { useEffect, useState } from "react";

export type Theme = "auto" | "light" | "dark";
const KEY = "hoshi-theme";

function stored(): Theme {
  try {
    const value = localStorage.getItem(KEY);
    return value === "light" || value === "dark" ? value : "auto";
  } catch {
    return "auto";
  }
}

// index.html applies the same choice before the first paint.
function apply(theme: Theme) {
  const root = document.documentElement;
  if (theme === "auto") delete root.dataset.theme;
  else root.dataset.theme = theme;
  const dark =
    theme === "dark" ||
    (theme === "auto" &&
      typeof window !== "undefined" &&
      window.matchMedia?.("(prefers-color-scheme: dark)").matches);
  const color = dark ? "#0b0c11" : "#f4f2ec";
  document
    .querySelectorAll<HTMLMetaElement>('meta[name="theme-color"]')
    .forEach((meta) => {
      if (theme === "auto") {
        if (meta.media.includes("dark")) meta.content = "#0b0c11";
        else if (meta.media.includes("light")) meta.content = "#f4f2ec";
      } else {
        meta.content = color;
      }
    });
}

const listeners = new Set<(theme: Theme) => void>();

export function useTheme(): [Theme, (theme: Theme) => void] {
  const [theme, setTheme] = useState<Theme>(stored);
  useEffect(() => {
    listeners.add(setTheme);
    const onStorage = (event: StorageEvent) => {
      if (event.key !== KEY && event.key !== null) return;
      const next = stored();
      apply(next);
      listeners.forEach((notify) => notify(next));
    };
    window.addEventListener("storage", onStorage);
    return () => {
      listeners.delete(setTheme);
      window.removeEventListener("storage", onStorage);
    };
  }, []);
  return [
    theme,
    (next) => {
      try {
        localStorage.setItem(KEY, next);
      } catch {
        // 存储不可用时只在本次会话里生效。
      }
      apply(next);
      listeners.forEach((notify) => notify(next));
    },
  ];
}
