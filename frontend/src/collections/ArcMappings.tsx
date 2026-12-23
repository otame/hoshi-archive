import type { ArcMappingEntry, SeasonPlanCount } from "../api/types";
import { Pill } from "../components/ui";

function seasonName(season: number) {
  return season === 0 ? "特别篇" : `S${String(season).padStart(2, "0")}`;
}

function keyRange(keys: string[]) {
  if (!keys.length) return "未定位";
  if (keys.length === 1) return keys[0];
  return `${keys[0]}–${keys[keys.length - 1]}`;
}

/** 跨季入库预览里的按季汇总（如 S01 24/24 集 · S02 28/28 集）。 */
export function SeasonBreakdown({ seasons }: { seasons: SeasonPlanCount[] }) {
  if (seasons.length < 2) return null;
  return (
    <div className="plan-seasons" role="group" aria-label="各季预排汇总">
      {seasons.map((s) => (
        <div className={"plan-season" + (s.paused > 0 ? " is-paused" : "")} key={s.season}>
          <b>{seasonName(s.season)}</b>
          <span>
            视频 {s.videos}/{s.total} 集
          </span>
          <span>
            字幕 {s.subtitles}/{s.total} 集
          </span>
          {s.paused > 0 && <Pill tone="warn">暂停 {s.paused} 集</Pill>}
        </div>
      ))}
    </div>
  );
}

/** 跨季/篇目合集按篇名预排的各篇目列表：有疑问的篇目排在前面并标出原因，其余保持就绪。 */
export function ArcMappingList({
  arcs,
  compact = false,
}: {
  arcs: ArcMappingEntry[];
  compact?: boolean;
}) {
  if (!arcs.length) return null;
  const paused = arcs.filter((a) => a.status === "paused");
  const ordered = [
    ...paused,
    ...arcs.filter((a) => a.status !== "paused"),
  ];
  const heading = paused.length
    ? `按篇名预排 ${arcs.length} 个篇目，其中 ${paused.length} 个有疑问已暂停，其余保持预排`
    : `按篇名预排 ${arcs.length} 个篇目，全部已对齐`;
  const body = (
    <ul className="arc-list">
      {ordered.map((a) => (
        <li
          key={a.directory + ":" + a.target_keys.join(",")}
          className={"arc-row" + (a.status === "paused" ? " is-paused" : "")}
        >
          <div className="arc-head">
            <b>{a.arc}</b>
            <span className="arc-range">{keyRange(a.target_keys)}</span>
            <Pill tone={a.status === "paused" ? "warn" : "ok"}>
              {a.status === "paused" ? "已暂停" : "已预排"}
            </Pill>
            <span className="muted">
              视频 {a.videos}/{a.expected} · 字幕 {a.subtitles}/{a.expected}
            </span>
          </div>
          <code className="arc-dir">{a.directory}</code>
          {a.message && <small className="arc-warn">{a.message}</small>}
        </li>
      ))}
    </ul>
  );
  if (compact) {
    return (
      <details className="plan-arcs" open={paused.length > 0}>
        <summary>{heading}</summary>
        {body}
      </details>
    );
  }
  return (
    <div className="plan-arcs" role="group" aria-label="按篇名预排">
      <strong>{heading}</strong>
      {body}
    </div>
  );
}
