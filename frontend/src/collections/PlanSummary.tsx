import { useState } from "react";
import type { PlanSummary } from "../api/types";
import { bytes } from "../lib/format";
import { episodeLabel } from "../components/readiness";
import { ArcMappingList, SeasonBreakdown } from "./ArcMappings";
import { languageName } from "./ConflictChoice";

function fileName(path: string) {
  return path.split(/[\\/]/).pop() || path;
}

function fpsText(fps?: number | null) {
  return typeof fps === "number" && fps > 0 ? `${Number(fps.toFixed(3))} fps` : "未知";
}

function embeddedSubs(tracks?: { subtitles: string[]; subtitle_languages?: string[] | null } | null) {
  if (tracks?.subtitle_languages?.length) {
    return tracks.subtitle_languages.map(languageName).join("、");
  }
  return tracks?.subtitles.join("、") || "没有";
}

function Count({ label, value, warn = false }: { label: string; value: string | number; warn?: boolean }) {
  return (
    <div className={warn ? "is-warn" : undefined}>
      <dt>{label}</dt>
      <dd>{value}</dd>
    </div>
  );
}

/** 入库预览开头的汇总：各几集、换掉哪些旧片、旧版特典的去留。同名和异名的替换都算在内。 */
export function PlanOverview({
  summary: s,
  disabled,
  settleExtras,
}: {
  summary: PlanSummary;
  disabled: boolean;
  /** 改动过的旧版特典：要留下的和要随旧版移除的，都是完整路径。 */
  settleExtras: (keep: string[], remove: string[]) => void;
}) {
  return (
    <>
      <dl className="plan-counts" aria-label="计划汇总">
        <Count label="新增正片" value={s.added} />
        <Count label="替换旧版" value={s.replaced} warn={s.replaced > 0} />
        <Count label="保持不变" value={s.kept} />
        <Count label="冲突" value={s.conflicts} warn={s.conflicts > 0} />
        {(s.paused ?? 0) > 0 && <Count label="暂停待核对" value={s.paused ?? 0} warn />}
        <Count label="新增特典" value={s.extras_added} />
        <Count
          label="移除旧文件"
          value={s.removed_files ? `${s.removed_files} 个（${bytes(s.removed_bytes)}）` : 0}
          warn={s.removed_files > 0}
        />
      </dl>
      {s.seasons && s.seasons.length > 1 && <SeasonBreakdown seasons={s.seasons} />}
      {s.arc_mappings && s.arc_mappings.length > 0 && <ArcMappingList arcs={s.arc_mappings} />}
      {s.old_extras.length > 0 && (
        <OldExtras
          // 重新生成预览以后，勾选从新的计划算起。
          key={JSON.stringify(s.old_extras.map((x) => [x.path, x.kept]))}
          extras={s.old_extras}
          disabled={disabled}
          settle={settleExtras}
        />
      )}
      {s.replacements.length > 0 && (
        <details className="plan-replacements">
          <summary>逐集查看换掉的旧片（{s.replacements.length}）</summary>
          {s.replacements.map((r) => (
            <div className="pathrow" key={r.key}>
              <div className="plan-kind">
                <b>{episodeLabel(r.key)}</b>
              </div>
              {r.old.map((old) => (
                <code key={old.path}>
                  {old.path}（{bytes(old.size)}）
                </code>
              ))}
              <code className="plan-to">→ {r.destination}</code>
              {(r.old[0]?.tracks?.fps || r.tracks?.fps) && (
                <small>
                  帧率：{fpsText(r.old[0]?.tracks?.fps)} → {fpsText(r.tracks?.fps)}
                </small>
              )}
              <small>
                音轨：{r.old[0]?.tracks?.audio.join("、") || "未知"} → {r.tracks?.audio.join("、") || "未知"}
              </small>
              <small>
                外挂字幕：{r.old_subtitles.join("、") || "没有"} → {r.new_subtitles.map(fileName).join("、") || "没有"}
                {!!(
                  r.old[0]?.tracks?.subtitles.length ||
                  r.tracks?.subtitles.length ||
                  r.old[0]?.tracks?.subtitle_languages?.length ||
                  r.tracks?.subtitle_languages?.length
                ) &&
                  `；内封字幕：${embeddedSubs(r.old[0]?.tracks)} → ${embeddedSubs(r.tracks)}`}
              </small>
            </div>
          ))}
        </details>
      )}
    </>
  );
}

function OldExtras({
  extras,
  disabled,
  settle,
}: {
  extras: PlanSummary["old_extras"];
  disabled: boolean;
  settle: (keep: string[], remove: string[]) => void;
}) {
  const [kept, setKept] = useState(() => new Set(extras.filter((x) => x.kept).map((x) => x.path)));
  // 新发行包里没有对应的排在前面：移除以后就没有了。
  const listed = [...extras].sort((a, b) => Number(b.unique) - Number(a.unique));
  const going = extras.filter((x) => x.unique && !x.kept);
  const keep = extras.filter((x) => !x.kept && kept.has(x.path)).map((x) => x.path);
  const remove = extras.filter((x) => x.kept && !kept.has(x.path)).map((x) => x.path);
  const toggle = (path: string) => {
    const next = new Set(kept);
    if (next.has(path)) next.delete(path);
    else next.add(path);
    setKept(next);
  };
  return (
    <div className="plan-extras" role="group" aria-label="旧版特典的去留">
      <strong>
        {going.length > 0
          ? `旧库独有且将移除 ${going.length} 个特典，共 ${bytes(going.reduce((n, x) => n + x.size, 0))}`
          : `旧版特典 ${extras.length} 个`}
      </strong>
      <p className="muted">
        勾选要留在媒体库里的，其余随旧版一起移除。在整理范围里忽略某个下载文件，只是不把它入库，不会留住旧库里的对应文件。
      </p>
      <ul>
        {listed.map((x) => (
          <li key={x.path}>
            <label title={x.path}>
              <input
                type="checkbox"
                checked={kept.has(x.path)}
                disabled={disabled}
                onChange={() => toggle(x.path)}
              />
              <code>{x.name}</code>
              {x.unique && <span className="tag">旧库独有</span>}
              <span className="muted">{bytes(x.size)}</span>
            </label>
          </li>
        ))}
      </ul>
      {keep.length + remove.length > 0 && (
        <button className="primary" disabled={disabled} onClick={() => settle(keep, remove)}>
          保存去留并重新生成预览
        </button>
      )}
    </div>
  );
}
