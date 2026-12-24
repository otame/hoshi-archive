import { useState } from "react";
import { api } from "../api/client";
import type {
  DurationCheck,
  DurationSource,
  HealthIssue,
  MediaCheckItem,
  MediaCheckReport,
  MediaCheckRequest,
  SampledWindow,
} from "../api/types";
import { Notice, Pill } from "../components/ui";
import { episodeLabel } from "../components/readiness";
import { bytes, clock } from "../lib/format";
import { languageName } from "./ConflictChoice";

const SEGMENT_NAMES: Record<SampledWindow["segment"], string> = {
  head: "片头",
  middle: "中段",
  tail: "片尾",
};

function formatClock(seconds: number) {
  const total = Math.max(0, Math.round(seconds));
  const hours = Math.floor(total / 3600);
  const mins = Math.floor((total % 3600) / 60);
  const secs = total % 60;
  const pad = (n: number) => String(n).padStart(2, "0");
  return hours ? `${hours}:${pad(mins)}:${pad(secs)}` : `${pad(mins)}:${pad(secs)}`;
}

function formatFps(fps?: number | null) {
  return typeof fps === "number" && fps > 0 ? `${Number(fps.toFixed(3))} fps` : "";
}

function metadataLine(item: MediaCheckItem) {
  const m = item.metadata;
  if (!m) return "";
  const parts: string[] = [];
  if (m.width && m.height) parts.push(`${m.width}×${m.height}`);
  if (m.codec) parts.push(m.codec.toUpperCase());
  const fps = formatFps(m.fps);
  if (fps) parts.push(fps);
  if (m.audio.length) parts.push("音轨 " + m.audio.join("、"));
  else if (m.audio_channels.length) parts.push("声道 " + m.audio_channels.join(" / "));
  const subParts = [
    m.subtitles.length ? "内封 " + m.subtitles.map(languageName).join("、") : "",
    m.sidecars.length ? "外挂 " + m.sidecars.map(languageName).join("、") : "",
  ].filter(Boolean);
  if (subParts.length) parts.push("字幕 " + subParts.join("；"));
  return parts.join(" · ");
}

function recount(items: MediaCheckItem[]) {
  return {
    total: items.length,
    ok: items.filter((i) => i.status === "ok").length,
    container: items.filter((i) => i.issues.container.length > 0).length,
    decode: items.filter((i) => i.issues.decode.length > 0).length,
    subtitle: items.filter((i) => i.issues.subtitle.length > 0).length,
    duration: items.filter((i) => ["conflict", "check"].includes(i.durations?.verdict || "")).length,
    light: items.filter((i) => i.check_level === "light").length,
    sampled: items.filter((i) => i.check_level === "sampled").length,
  };
}

function IssueGroup({
  title,
  kind,
  items,
}: {
  title: string;
  kind: "container" | "decode" | "subtitle";
  items: HealthIssue[];
}) {
  if (!items.length) return null;
  return (
    <div className={`media-check-group is-${kind}`} data-issue-kind={kind}>
      <strong>{title}</strong>
      <ul>
        {items.map((issue, idx) => (
          <li key={`${issue.code}-${issue.segment || ""}-${idx}`}>
            {issue.segment && <Pill tone="warn">{SEGMENT_NAMES[issue.segment]}</Pill>}
            <span>{issue.message}</span>
          </li>
        ))}
      </ul>
    </div>
  );
}

const durationSources: Record<DurationSource["source"], string> = {
  plex: "Plex", container: "容器", video: "视频轨", audio: "音轨",
};

/** 几处记录的时长。对不上只提醒核对：结论和要不要换源分开写。 */
function Durations({ found }: { found: DurationCheck }) {
  if (found.verdict === "ok") return null;
  const warn = found.verdict === "conflict" || found.verdict === "check";
  return (
    <div className="media-check-group" data-duration={found.verdict}>
      {warn && <strong>时长待核对</strong>}
      <p>{found.conclusion}</p>
      {found.advice && <p>建议：{found.advice}</p>}
      <details>
        <summary>各处记录的时长</summary>
        <ul>
          {found.sources.map((s) => (
            <li key={s.source}>
              <span>
                {durationSources[s.source]} {s.seconds < 60 ? s.seconds + " 秒" : clock(s.seconds)}
                {s.samples != null && `（${s.samples.toLocaleString()} 个样本）`}
              </span>
              <code>{s.path}</code>
            </li>
          ))}
        </ul>
      </details>
    </div>
  );
}

/** 轻量媒体检查 + 按需抽样解码面板。严格区分容器异常、解码/帧错误和字幕时间轴。 */
export function useMediaCheck(collectionId: string) {
  const [report, setReport] = useState<MediaCheckReport | null>(null);
  const [busyKey, setBusyKey] = useState<string | null>(null);
  const [error, setError] = useState("");

  const run = async (level: "light" | "sampled", keys?: string[]) => {
    const tag = keys?.length === 1 ? keys[0] : level;
    setBusyKey(tag);
    setError("");
    try {
      const body: MediaCheckRequest = { level, ...(keys ? { keys } : {}) };
      const next = (await api(
        `/collections/${collectionId}/media-check`,
        "POST",
        body,
      )) as MediaCheckReport;
      if (keys?.length && report) {
        const updated = new Map(next.items.map((i) => [i.key, i]));
        // 只查一集时没有同季的其他集可比，时长的结论沿用整季检查的。
        const merged = report.items.map((item) => {
          const fresh = updated.get(item.key);
          return fresh ? { ...fresh, durations: item.durations || fresh.durations } : item;
        });
        for (const item of next.items) {
          if (!merged.some((m) => m.key === item.key)) merged.push(item);
        }
        const counts = recount(merged);
        setReport({
          ...next,
          counts,
          items: merged,
          summary: next.items.length === 1 ? next.items[0].summary : next.summary,
        });
      } else {
        setReport(next);
      }
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusyKey(null);
    }
  };

  return { report, busyKey, error, run, clear: () => setReport(null) };
}

export function MediaCheckPanel({
  state,
  disabled,
}: {
  state: ReturnType<typeof useMediaCheck>;
  disabled: boolean;
}) {
  const { report, busyKey, error, run, clear } = state;
  if (!report && !error && !busyKey) return null;
  const flagged = report?.items.filter((i) => i.needs_sample && i.can_sample) || [];
  const busy = disabled || busyKey !== null;
  const hasProblems =
    (report?.counts.container || 0) +
      (report?.counts.decode || 0) +
      (report?.counts.subtitle || 0) +
      (report?.counts.duration || 0) >
    0;

  return (
    <div className="media-check" role="region" aria-label="媒体健康检查结果">
      <div className="media-check-head">
        <div>
          <strong>媒体健康检查</strong>
          {report && (
            <span className="media-check-badges">
              {report.counts.light > 0 && (
                <Pill tone="info">轻量检查 {report.counts.light}</Pill>
              )}
              {report.counts.sampled > 0 && (
                <Pill tone="muted">抽样解码 {report.counts.sampled}（非全片）</Pill>
              )}
            </span>
          )}
        </div>
        <div className="actions">
          {flagged.length > 0 && (
            <button
              className="primary"
              disabled={busy}
              onClick={() => run("sampled")}
            >
              {busyKey === "sampled"
                ? "正在抽样解码…"
                : `对 ${flagged.length} 个异常文件抽样解码（片头/中段/片尾）`}
            </button>
          )}
          {report && (
            <button disabled={busy} onClick={clear}>
              收起
            </button>
          )}
        </div>
      </div>

      {busyKey && !report && <p className="muted">正在检查容器、元数据与字幕时间轴…</p>}
      <Notice tone="error">{error}</Notice>

      {report && (
        <>
          <Notice tone={hasProblems ? "warn" : "ok"}>{report.summary}</Notice>
          <dl className="plan-counts media-check-counts" aria-label="检查分栏统计">
            <div>
              <dt>已检查</dt>
              <dd>{report.counts.total}</dd>
            </div>
            <div className={report.counts.container > 0 ? "is-warn" : undefined}>
              <dt>容器异常</dt>
              <dd>{report.counts.container}</dd>
            </div>
            <div className={report.counts.decode > 0 ? "is-warn" : undefined}>
              <dt>解码/帧错误</dt>
              <dd>{report.counts.decode}</dd>
            </div>
            <div className={report.counts.subtitle > 0 ? "is-warn" : undefined}>
              <dt>字幕时间轴</dt>
              <dd>{report.counts.subtitle}</dd>
            </div>
            <div className={report.counts.duration > 0 ? "is-warn" : undefined}>
              <dt>时长待核对</dt>
              <dd>{report.counts.duration}</dd>
            </div>
          </dl>

          {report.items.length > 0 && (
            <ul className="media-check-list">
              {report.items.map((item) => {
                const meta = metadataLine(item);
                const samplingThis = busyKey === item.key;
                const tone =
                  item.status === "ok"
                    ? "ok"
                    : item.status === "warning"
                      ? "warn"
                      : "error";
                return (
                  <li className="media-check-item" key={item.key}>
                    <div className="media-check-row">
                      <b className="ep-key">{episodeLabel(item.key)}</b>
                      <code title={item.path}>{item.name}</code>
                      <span className="muted">{bytes(item.size)}</span>
                      <Pill tone={item.check_level === "sampled" ? "info" : "muted"}>
                        {item.check_level === "sampled" ? "抽样解码（非全片）" : "轻量检查"}
                      </Pill>
                      <Pill tone={tone}>
                        {item.status === "ok"
                          ? "未见异常"
                          : item.status === "warning"
                            ? "建议核对"
                            : "发现异常"}
                      </Pill>
                      {item.can_sample && (
                        <button
                          disabled={busy}
                          onClick={() => run("sampled", [item.key])}
                        >
                          {samplingThis
                            ? "抽样中…"
                            : item.check_level === "sampled"
                              ? "重新抽样解码"
                              : "抽样解码"}
                        </button>
                      )}
                    </div>
                    <p className="media-check-summary">{item.summary}</p>
                    {meta && <small className="muted">{meta}</small>}
                    {item.checked_scope.length > 0 && (
                      <small className="muted">
                        检查范围：{item.checked_scope.join(" · ")}
                      </small>
                    )}
                    {item.sampled_windows && item.sampled_windows.length > 0 && (
                      <div className="media-check-windows">
                        {item.sampled_windows.map((w) => (
                          <span
                            key={w.segment}
                            className={w.ok ? "is-ok" : "is-error"}
                          >
                            {SEGMENT_NAMES[w.segment]} {formatClock(w.start)}：
                            {w.ok
                              ? `解出 ${w.frames ?? 0} 帧`
                              : w.error || "解码失败"}
                          </span>
                        ))}
                      </div>
                    )}
                    {item.durations && <Durations found={item.durations} />}
                    <div className="media-check-issues">
                      <IssueGroup
                        title="容器异常"
                        kind="container"
                        items={item.issues.container}
                      />
                      <IssueGroup
                        title="解码/帧错误"
                        kind="decode"
                        items={item.issues.decode}
                      />
                      <IssueGroup
                        title="字幕时间轴"
                        kind="subtitle"
                        items={item.issues.subtitle}
                      />
                    </div>
                  </li>
                );
              })}
            </ul>
          )}
        </>
      )}
    </div>
  );
}
