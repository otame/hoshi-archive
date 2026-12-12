import React, { useState } from "react";
import { Notice } from "./ui";
import type {
  IssueDecision,
  ReportRow,
  ReportTransfer,
  ReportVideo,
  Target,
} from "./api/types";

// 片单的集序就是标准：从选的那一集起把这一季排完，再接后面的正片季；
// 从特别篇开始的只在特别篇里排。后端 media/decisions.py 的 sequence_from 是同一条规则。
export function sequenceFrom(targets: Target[], start: string): string[] {
  const numbered = targets
    .filter((t) => t.season != null && t.episode != null)
    .map((t) => ({ season: t.season as number, episode: t.episode as number, key: t.key }))
    .sort((a, b) => a.season - b.season || a.episode - b.episode);
  const first = numbered.find((t) => t.key === start);
  if (!first) return [];
  return numbered
    .filter(
      (t) =>
        (t.season > first.season ||
          (t.season === first.season && t.episode >= first.episode)) &&
        (t.season === first.season || first.season > 0),
    )
    .map((t) => t.key);
}

const byName = (a: ReportVideo, b: ReportVideo) =>
  a.relative.localeCompare(b.relative, undefined, {
    numeric: true,
    sensitivity: "base",
  });

function standing(video: ReportVideo) {
  if (!video.keys.length)
    return video.mapping === "manual" ? "现在：已忽略" : "现在：没对上";
  return (
    "现在：" +
    video.keys.join("、") +
    (video.mapping === "manual" ? "（手动指定）" : "")
  );
}

export default function Resequence({
  videos,
  transfers,
  targets,
  rows,
  disabled,
  send,
}: {
  videos: ReportVideo[];
  transfers: ReportTransfer[];
  targets: Target[];
  rows: ReportRow[];
  disabled: boolean;
  send: (payload: IssueDecision) => void;
}) {
  const groups = new Map<string, ReportVideo[]>();
  for (const video of videos) {
    const id = video.transfer_id || "";
    groups.set(id, [...(groups.get(id) || []), video]);
  }
  const ids = [...groups.keys()];
  // 先摆出最需要处理的那个任务：没对上的文件最多的。
  const loose = (id: string) =>
    (groups.get(id) || []).filter((v) => !v.keys.length).length;
  const suggested = ids.reduce(
    (best, id) => (loose(id) > loose(best) ? id : best),
    ids[0] || "",
  );
  const [picked, setPicked] = useState<string | null>(null),
    [skipped, setSkipped] = useState<string[]>([]),
    [chosenStart, setStart] = useState("");
  const transfer = picked != null && groups.has(picked) ? picked : suggested;
  const files = [...(groups.get(transfer) || [])].sort(byName);
  const selected = files.filter((v) => !skipped.includes(v.asset_id));

  const numbered = targets.filter((t) => t.season != null && t.episode != null);
  const missing = new Set(rows.filter((r) => !r.downloaded).map((r) => r.key));
  const start =
    chosenStart && numbered.some((t) => t.key === chosenStart)
      ? chosenStart
      : (numbered.find((t) => (t.season as number) > 0 && missing.has(t.key)) ||
          numbered.find((t) => (t.season as number) > 0) ||
          numbered[0])?.key || "";
  const sequence = sequenceFrom(targets, start);
  const titles = new Map(targets.map((t) => [t.key, t.title]));
  const assigned = new Map(selected.map((v, i) => [v.asset_id, sequence[i]]));
  const overflow = selected.length > sequence.length;
  const changed = selected.some(
    (v) =>
      v.mapping !== "manual" ||
      v.keys.length !== 1 ||
      v.keys[0] !== assigned.get(v.asset_id),
  );
  // 已经按原集号进了媒体库的文件：重排只管新对应，旧集号下的那份还在。
  const published = new Map(
    rows.filter((r) => r.published && r.relative).map((r) => [r.key, r.relative]),
  );
  const stale = selected.filter((v) =>
    v.keys.some(
      (key) => key !== assigned.get(v.asset_id) && published.get(key) === v.relative,
    ),
  );
  const manual = selected.filter((v) => v.mapping === "manual");

  if (!videos.length)
    return <p className="muted">还没有下载好的正片文件，下载完成后可以在这里重排。</p>;
  const name = (id: string) =>
    transfers.find((t) => t.id === id)?.title || (id ? "下载任务 " + id : "未归属任务的文件");
  return (
    <div className="reseq">
      <p className="muted">
        把一个下载任务里的文件按文件名顺序，依次对到片单里从某一集开始的连续几集。
        整包的集号和片单对不上时用它，比如文件从 01 数起，片单里却是第 29 集起。
      </p>
      <div className="inline">
        <label>
          下载任务
          <select
            value={transfer}
            onChange={(e) => {
              setPicked(e.target.value);
              setSkipped([]);
            }}
          >
            {ids.map((id) => (
              <option key={id} value={id}>
                {name(id)}（{groups.get(id)?.length} 个文件）
              </option>
            ))}
          </select>
        </label>
        <label>
          第一个文件对应
          <select value={start} onChange={(e) => setStart(e.target.value)}>
            {numbered.map((t) => (
              <option key={t.key} value={t.key}>
                {t.key}
                {t.title && t.title !== t.key ? " · " + t.title : ""}
              </option>
            ))}
          </select>
        </label>
      </div>
      <ul className="reseq-list" aria-label="要重排的文件">
        {files.map((video) => {
          const key = assigned.get(video.asset_id);
          const included = !skipped.includes(video.asset_id);
          return (
            <li key={video.asset_id} className={included ? "" : "is-skipped"}>
              <label>
                <input
                  type="checkbox"
                  checked={included}
                  onChange={(e) =>
                    setSkipped(
                      e.target.checked
                        ? skipped.filter((id) => id !== video.asset_id)
                        : [...skipped, video.asset_id],
                    )
                  }
                />
                <code>{video.relative}</code>
              </label>
              <span className="reseq-to">
                {!included
                  ? "不动"
                  : key
                    ? "→ " +
                      key +
                      (titles.get(key) && titles.get(key) !== key
                        ? " · " + titles.get(key)
                        : "")
                    : "→ 后面没有集了"}
              </span>
              <small className="muted">{standing(video)}</small>
            </li>
          );
        })}
      </ul>
      {overflow && (
        <Notice tone="warn">
          从 {start} 往后只有 {sequence.length} 集，选了 {selected.length}{" "}
          个文件。换一个起始集，或者取消勾选多出来的文件。
        </Notice>
      )}
      {!overflow && stale.length > 0 && (
        <Notice tone="warn">
          有 {stale.length}{" "}
          个文件已经按原来的集号进了媒体库。重排后新集号会入库，原集号下的那份不会自动撤下，需要到媒体库里手动删除。
        </Notice>
      )}
      <div className="actions">
        <button
          className="primary"
          disabled={disabled || !selected.length || overflow || !changed}
          onClick={() =>
            send({
              action: "resequence",
              files: selected.map((v) => v.asset_id),
              start,
            })
          }
        >
          {changed || !selected.length
            ? `保存这 ${selected.length} 个对应`
            : "已经是这个对应"}
        </button>
        {manual.length > 0 && (
          <button
            disabled={disabled}
            onClick={() =>
              send({
                action: "resequence",
                files: manual.map((v) => v.asset_id),
              })
            }
          >
            恢复自动识别（{manual.length} 个）
          </button>
        )}
      </div>
    </div>
  );
}
