import { useState } from "react";
import type { IssueDecision, PlanSummary } from "../api/types";
import { bytes, clock } from "../lib/format";
import { episodeLabel } from "../components/readiness";
import { AudioTracks } from "./AudioTracks";
import { ArcMappingList, SeasonBreakdown } from "./ArcMappings";
import { languageName } from "./ConflictChoice";
import { extraKinds } from "./extraKinds";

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
  collection,
  summary: s,
  disabled,
  settleExtras,
  settle,
}: {
  collection: string;
  summary: PlanSummary;
  disabled: boolean;
  /** 改动过的旧版特典：要留下的和要随旧版移除的，都是完整路径。 */
  settleExtras: (keep: string[], remove: string[]) => void;
  /** 保存一个决定，再按它重新生成预览。 */
  settle: (payload: IssueDecision) => void;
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
      {!!s.held_subtitles?.length && <HeldSubtitles held={s.held_subtitles} />}
      {!!s.sidecars?.length && (
        <Sidecars sidecars={s.sidecars} skipped={!!s.sidecars_skipped} disabled={disabled} settle={settle} />
      )}
      {!!s.audio_unmarked?.length && (
        <UnmarkedAudio collection={collection} episodes={s.audio_unmarked} disabled={disabled} />
      )}
      {!!s.library_files?.length && (
        <LibraryFiles
          key={JSON.stringify(s.library_files.map((x) => [x.path, x.identity, x.replaced]))}
          files={s.library_files}
          disabled={disabled}
          settle={settle}
        />
      )}
      {!!s.extras?.length && (
        <NewExtras
          key={JSON.stringify(s.extras.map((x) => [x.relative, x.kept]))}
          extras={s.extras}
          disabled={disabled}
          settle={settle}
        />
      )}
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

const heldReasons = { waiting: "等待集号", unready: "视频还没下载好", outside: "视频不在片单里" };

/** 视频还没对应到集的字幕：等着视频一起定下来，不会放进 Other。 */
function HeldSubtitles({ held }: { held: NonNullable<PlanSummary["held_subtitles"]> }) {
  const waiting = held.filter((x) => x.reason === "waiting");
  const unready = held.filter((x) => x.reason === "unready");
  const outside = held.length - waiting.length - unready.length;
  return (
    <details className="plan-extras">
      <summary>
        {[
          waiting.length > 0 && `${waiting.length} 份字幕等待确认集号`,
          unready.length > 0 && `${unready.length} 份字幕的视频还没下载好`,
          outside > 0 && `${outside} 份字幕的视频不在这张片单里`,
        ].filter(Boolean).join("，")}
      </summary>
      <p className="muted">这次都不写入，也不放进 Other。在「目标集」里给同名视频定下集号以后，字幕跟着到那一集。</p>
      <ul>
        {held.map((x) => (
          <li key={x.relative}>
            <code>{x.relative}</code>
            <small className="muted">{heldReasons[x.reason]} · 同名视频 {fileName(x.video)}</small>
          </li>
        ))}
      </ul>
    </details>
  );
}

/** 视频已经有同语言的内封字幕时，外挂的那份要不要附带。 */
function Sidecars({ sidecars, skipped, disabled, settle }: {
  sidecars: NonNullable<PlanSummary["sidecars"]>;
  skipped: boolean;
  disabled: boolean;
  settle: (payload: IssueDecision) => void;
}) {
  return (
    <div className="plan-extras" role="group" aria-label="同语言的外挂字幕">
      <strong>{sidecars.length} 份外挂字幕，视频里已有同语言的内封字幕</strong>
      <p className="muted">
        {skipped
          ? "现在只保留内封字幕，外挂的不写入，也不放进 Other。"
          : "现在两种都保留，播放器里会各显示一条。"}
      </p>
      <details>
        <summary>逐份查看</summary>
        <ul>
          {sidecars.map((x) => (
            <li key={x.key + x.label}>
              <b>{episodeLabel(x.key)}</b> <code>{x.label}</code>
              <small className="muted">
                {[
                  languageName(x.language), x.format?.toUpperCase(),
                  x.end != null && `最后一句 ${clock(x.end)}`, `内封是「${x.embedded}」`,
                ].filter(Boolean).join(" · ")}
              </small>
            </li>
          ))}
        </ul>
      </details>
      <button disabled={disabled} onClick={() => settle({ action: skipped ? "attach_sidecars" : "skip_sidecars" })}>
        {skipped ? "也附带外挂字幕，重新生成预览" : "只保留内封字幕，重新生成预览"}
      </button>
    </div>
  );
}

/** 没标语言的音轨不影响入库，想弄清楚的可以先听一段。 */
function UnmarkedAudio({ collection, episodes, disabled }: {
  collection: string;
  episodes: string[];
  disabled: boolean;
}) {
  const [shown, setShown] = useState(episodes[0]);
  const episode = episodes.includes(shown) ? shown : episodes[0];
  return (
    <details className="plan-extras">
      <summary>{episodes.length} 集有音轨没标语言，照常入库</summary>
      <label className="inline">
        查看哪一集
        <select value={episode} onChange={(e) => setShown(e.target.value)}>
          {episodes.map((key) => <option key={key} value={key}>{episodeLabel(key)}</option>)}
        </select>
      </label>
      <AudioTracks key={episode} collection={collection} episode={episode} disabled={disabled} />
    </details>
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

/** 这几集在媒体库里还有别的文件，没有自动换掉：说明原因，由用户逐个选。 */
function LibraryFiles({
  files,
  disabled,
  settle,
}: {
  files: NonNullable<PlanSummary["library_files"]>;
  disabled: boolean;
  settle: (payload: IssueDecision) => void;
}) {
  const [going, setGoing] = useState(() => new Set(files.filter((x) => x.replaced).map((x) => x.path)));
  const changed = files.filter((x) => x.replaced !== going.has(x.path));
  const toggle = (path: string) => {
    const next = new Set(going);
    if (next.has(path)) next.delete(path);
    else next.add(path);
    setGoing(next);
  };
  return (
    <div className="plan-extras" role="group" aria-label="媒体库里的其他版本">
      <strong>这几集在媒体库里还有 {files.length} 个别的文件</strong>
      <p className="muted">
        默认保留，入库后会同时有两个版本。勾选要换掉的，新文件入库后再移除它和它的字幕，特典不动。
      </p>
      <ul>
        {files.map((x) => (
          <li key={x.key + x.path}>
            <label title={x.path}>
              <input
                type="checkbox"
                aria-label={"换掉 " + fileName(x.path)}
                checked={going.has(x.path)}
                disabled={disabled || !x.selectable}
                onChange={() => toggle(x.path)}
              />
              <b>{episodeLabel(x.key)}</b>
              <code>{x.path}</code>
              {x.plex != null && <span className="tag">{x.plex ? "Plex 可见" : "Plex 里没有"}</span>}
              <span className="muted">{bytes(x.size)}</span>
            </label>
            <small className="muted">
              {[
                x.reason,
                x.subtitles.length > 0 && "换掉时一起移除字幕 " + x.subtitles.map(fileName).join("、"),
              ].filter(Boolean).join("；")}
            </small>
          </li>
        ))}
      </ul>
      {changed.length > 0 && (
        <button
          className="primary"
          disabled={disabled}
          onClick={() =>
            settle({
              action: "replace_files",
              replacements: changed.map((x) => ({
                path: x.path,
                identity: x.identity,
                source_identity: x.source_identity,
                replace: going.has(x.path),
              })),
            })
          }
        >
          保存选择并重新生成预览
        </button>
      )}
    </div>
  );
}

/** 下载里的附加视频：放到哪里、带哪些字幕，不想要的可以在入库前取消。 */
function NewExtras({
  extras,
  disabled,
  settle,
}: {
  extras: NonNullable<PlanSummary["extras"]>;
  disabled: boolean;
  settle: (payload: IssueDecision) => void;
}) {
  const [kept, setKept] = useState(() => new Set(extras.filter((x) => x.kept).map((x) => x.relative)));
  const changed = extras.filter((x) => x.asset_id && x.kept !== kept.has(x.relative));
  const ignored = extras.filter((x) => !kept.has(x.relative)).length;
  const toggle = (name: string) => {
    const next = new Set(kept);
    if (next.has(name)) next.delete(name);
    else next.add(name);
    setKept(next);
  };
  return (
    <div className="plan-extras" role="group" aria-label="附加视频的去留">
      <strong>下载里有 {extras.length} 个附加视频</strong>
      <p className="muted">
        勾选的放进 Other。要改成某一集，到「目标集 → 修正文件与目标集的对应」里选。
        {ignored > 0 && "忽略的文件不入库，它所在的下载源也不会自动清理。"}
      </p>
      <ul>
        {extras.map((x) => (
          <li key={x.asset_id || x.relative}>
            <label title={x.relative}>
              <input
                type="checkbox"
                aria-label={"保留 " + fileName(x.relative)}
                checked={kept.has(x.relative)}
                disabled={disabled || !x.asset_id}
                onChange={() => toggle(x.relative)}
              />
              <code>{x.relative}</code>
              <span className="tag">{extraKinds[x.kind]}</span>
            </label>
            {(x.destination || x.subtitles.length > 0) && (
              <small className="muted">
                {[
                  x.destination && "→ " + x.destination,
                  x.subtitles.length > 0 && "字幕 " + x.subtitles.join("、"),
                ].filter(Boolean).join("；")}
              </small>
            )}
          </li>
        ))}
      </ul>
      {changed.length > 0 && (
        <button
          className="primary"
          disabled={disabled}
          onClick={() =>
            settle({
              action: "resequence",
              mappings: Object.fromEntries(changed.map((x) => [x.asset_id as string, []])),
              extras: changed.filter((x) => kept.has(x.relative)).map((x) => x.asset_id as string),
            })
          }
        >
          保存附加视频的去留并重新生成预览
        </button>
      )}
    </div>
  );
}
