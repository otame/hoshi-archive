import { useState } from "react";
import type { IssueDecision, ReportVideo, Target } from "../api/types";
import { Notice } from "../components/ui";
import { extraKinds, isBonus } from "./extraKinds";
import type { MappingUpdate } from "./useCollectionDetail";

const EXTRA = "extra";
const IGNORE = "ignore";

const saved = (v: ReportVideo) => (v.mapping === "manual" && !v.extra ? IGNORE : EXTRA);

/** 自动归入 Other 的附加视频：逐个保留、忽略，或者改成某一集。只发改动过的。 */
export function BonusVideos({
  videos,
  targets,
  disabled: busy,
  mapping,
  send,
}: {
  videos: ReportVideo[];
  targets: Target[];
  disabled: boolean;
  mapping: MappingUpdate | null;
  send: (payload: IssueDecision) => void;
}) {
  const [picks, setPicks] = useState<Record<string, string>>({});
  const bonus = videos
    .filter(isBonus)
    .sort((a, b) => a.relative.localeCompare(b.relative, undefined, { numeric: true }));
  if (!bonus.length) return null;
  const updating = bonus.some((v) => mapping?.files.has(v.asset_id));
  const disabled = busy || updating;
  const pickOf = (v: ReportVideo) => picks[v.asset_id] ?? saved(v);
  const changed = bonus.filter((v) => pickOf(v) !== saved(v));
  const keys = changed.map(pickOf).filter((pick) => pick !== EXTRA && pick !== IGNORE);
  const taken = [...new Set(keys.filter((key, i) =>
    keys.indexOf(key) !== i || videos.some((v) => v.keys.includes(key))))];
  const manual = bonus.filter((v) => v.mapping === "manual");
  return (
    <section aria-label="附加视频">
      <h4 className="map-title">附加视频（{bonus.length}）</h4>
      <p className="muted">
        按文件名自动归入 Other 的视频。不想要的选「忽略」，认错了的改成对应的集。
      </p>
      <ul className="reseq-list">
        {bonus.map((v) => (
          <li key={v.asset_id}>
            <code>{v.relative}</code>
            <select
              className="reseq-to"
              aria-label={v.relative + " 的去留"}
              disabled={disabled}
              value={pickOf(v)}
              onChange={(e) => setPicks({ ...picks, [v.asset_id]: e.target.value })}
            >
              <option value={EXTRA}>保留，放进 Other</option>
              <option value={IGNORE}>忽略，不入库</option>
              {targets.map((t) => (
                <option key={t.key} value={t.key}>
                  {t.key === "movie" ? "正片" : t.key + (t.title ? " · " + t.title : "")}
                </option>
              ))}
            </select>
            <small className="muted">
              {extraKinds[v.bonus || "other"]} ·{" "}
              {v.mapping !== "manual" ? "自动归入" : v.extra ? "已指定保留" : "已忽略"}
            </small>
          </li>
        ))}
      </ul>
      {taken.length > 0 && (
        <Notice tone="warn">
          {taken.map((key) => (key === "movie" ? "正片" : key)).join("、")}{" "}
          会对到不止一个文件，保存后要再选留下哪一个才能入库。
        </Notice>
      )}
      <div className="actions">
        <button
          disabled={disabled || !changed.length}
          onClick={() =>
            send({
              action: "resequence",
              mappings: Object.fromEntries(changed.map((v) => {
                const pick = pickOf(v);
                return [v.asset_id, pick === EXTRA || pick === IGNORE ? [] : [pick]];
              })),
              extras: changed.filter((v) => pickOf(v) === EXTRA).map((v) => v.asset_id),
            })
          }
        >
          {updating
            ? mapping?.saving ? "保存中…" : "已保存，正在更新…"
            : changed.length ? `保存这 ${changed.length} 个附加视频` : "附加视频没有改动"}
        </button>
        {manual.length > 0 && (
          <button
            disabled={disabled}
            onClick={() => {
              setPicks({});
              send({ action: "resequence", files: manual.map((v) => v.asset_id) });
            }}
          >
            附加视频恢复自动归类（{manual.length} 个）
          </button>
        )}
      </div>
    </section>
  );
}
