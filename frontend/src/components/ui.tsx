import React, { useEffect, useState } from "react";
import { Icon } from "./icons";
import { TrailMark } from "./StarTrails";
import { go } from "../lib/navigation";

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
  eager = false,
}: {
  src?: string | null;
  fallback?: string | null;
  alt: string;
  eager?: boolean;
}) {
  const [failed, setFailed] = useState<string[]>([]);
  useEffect(() => setFailed((urls) => urls.length ? [] : urls), [src, fallback]);
  const image = [src, fallback].find((url) => url && !failed.includes(url));
  return image ? (
    <img
      src={image}
      alt={alt}
      onError={() => setFailed((urls) => [...urls, image])}
      loading={eager ? "eager" : "lazy"}
      fetchPriority={eager ? "low" : undefined}
      decoding={eager ? "async" : undefined}
    />
  ) : (
    <div className="nocover" aria-label={alt}>
      暂无封面
    </div>
  );
}
