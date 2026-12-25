import { useState } from "react";
import { api } from "../api/client";
import { useAction } from "../api/load";
import { Notice } from "../components/ui";
import { bytes } from "../lib/format";
import type { ReportRow, SubtitleCandidate, SubtitleConflict, SubtitleFile } from "../api/types";
import { chosenText, languageName, type Choice, type Settle } from "./ConflictChoice";
import { episodeLabel } from "../components/readiness";

function describe(file: SubtitleFile) {
  return file.problem ? `不能用：${file.problem}` : file.preview.join(" / ") || "没有可显示的对白";
}

/** 字幕已经匹配好，但要写入的位置上有另一份同名字幕：对比两份，由用户选留哪份。 */
export function SubtitleChoice({
  conflict: s, chosen, disabled, settle,
}: {
  conflict: SubtitleConflict;
  /** 已经选过、还在等后台处理的选择。 */
  chosen: Choice | undefined;
  disabled: boolean;
  settle: Settle;
}) {
  const [confirming, setConfirming] = useState(false);
  if (chosen) return <Notice>{chosenText[chosen]}</Notice>;
  const { incoming, existing } = s;
  return (
    <div className="conflict" role="group" aria-label="选择字幕">
      <Notice tone="warn">字幕已经匹配好，但媒体库里有另一份同名字幕，还没有写入。请选择留下哪份。</Notice>
      <table>
        <thead>
          <tr>
            <td />
            <th scope="col">新匹配的</th>
            <th scope="col">媒体库里现有的</th>
          </tr>
        </thead>
        <tbody>
          <tr>
            <th scope="row">语言</th>
            <td>{languageName(incoming.language)}</td>
            <td>{languageName(existing.language)}{!existing.managed && "（不是片库写入的）"}</td>
          </tr>
          <tr><th scope="row">大小</th><td>{bytes(incoming.size)}</td><td>{bytes(existing.size)}</td></tr>
          <tr><th scope="row">对白</th><td>{describe(incoming)}</td><td>{describe(existing)}</td></tr>
          <tr>
            <th scope="row">文件</th>
            <td><code>{incoming.label}</code></td>
            <td><code title={s.path}>{existing.label}</code></td>
          </tr>
        </tbody>
      </table>
      {confirming ? (
        <div className="delete-confirm conflict-confirm" role="group" aria-label="确认换成新匹配的字幕">
          <p>新字幕核对无误后，替换媒体库里的这一份，换掉后不能恢复。写入失败时保留原来的。</p>
          <div className="actions">
            <button className="danger" disabled={disabled} onClick={() => settle("replace_subtitle", [s])}>确认替换</button>
            <button disabled={disabled} onClick={() => setConfirming(false)}>取消</button>
          </div>
        </div>
      ) : (
        <div className="actions">
          <button disabled={disabled} onClick={() => setConfirming(true)}>换成新匹配的</button>
          <button disabled={disabled || !!s.keep_blocked} title={s.keep_blocked || undefined}
            onClick={() => settle("keep_subtitle", [s])}>保留现有的</button>
        </div>
      )}
    </div>
  );
}

/** 好几集的字幕都撞上同名文件时，在列表上面一次处理；现有字幕不能用的只能换。 */
export function SubtitleBatch({
  rows, disabled, settle,
}: {
  rows: ReportRow[];
  disabled: boolean;
  settle: Settle;
}) {
  const [choice, setChoice] = useState<Choice | null>(null);
  const all = rows.flatMap((r) => r.subtitle_conflicts || []);
  const items = choice === "keep_subtitle" ? all.filter((s) => !s.keep_blocked) : all;
  return (
    <div className="conflict-batch" role="group" aria-label="处理同名字幕">
      <div className="conflict-batch-line">
        <span>{rows.length} 集的字幕还没有写入，媒体库里有另一份同名的</span>
        <button disabled={disabled} aria-pressed={choice === "replace_subtitle"}
          onClick={() => setChoice("replace_subtitle")}>全部换成新匹配的</button>
        <button disabled={disabled || all.every((s) => s.keep_blocked)} aria-pressed={choice === "keep_subtitle"}
          onClick={() => setChoice("keep_subtitle")}>全部保留现有的</button>
      </div>
      {choice && (
        <div className="delete-confirm conflict-confirm" role="group" aria-label="确认同名字幕的处理">
          <strong>
            {choice === "replace_subtitle"
              ? `替换媒体库里的这 ${items.length} 份字幕？换掉后不能恢复`
              : `保留媒体库里的这 ${items.length} 份字幕？`}
          </strong>
          {items.length < all.length && <p>另有 {all.length - items.length} 份现有字幕不能用，需要单独处理。</p>}
          <ul>{items.map((s) => <li key={s.path}><code>{s.path}</code></li>)}</ul>
          <div className="actions">
            <button className={choice === "replace_subtitle" ? "danger" : "primary"} disabled={disabled}
              onClick={() => { settle(choice, items); setChoice(null); }}>
              {choice === "replace_subtitle" ? "确认替换" : "确认保留"}
            </button>
            <button disabled={disabled} onClick={() => setChoice(null)}>取消</button>
          </div>
        </div>
      )}
    </div>
  );
}

const sources: Record<string, string> = {
  content: "按对白识别", user: "手动指定", inherited: "沿用同一份以前确认的",
};
const purposes: Record<string, string> = {
  dialogue: "对白", partial: "只有招牌或歌词", unknown: "用途待确认",
};
const places = { library: "媒体库", download: "下载文件", record: "片库保存的记录" } as const;

/** 将行内候选引用与 report.subtitle_candidates 共享池合并。 */
export function resolveCandidate(
  entry: SubtitleCandidate,
  pool?: Record<string, SubtitleCandidate>,
): SubtitleCandidate {
  if (!entry.ref || !pool) return entry;
  const base = pool[entry.ref];
  return base ? { ...base, ...entry } : entry;
}

/** 已经写进媒体库的字幕用文件夹里的实际文件名，不用它在字幕包里的原名。 */
export function subtitleName(s: SubtitleCandidate): string {
  const written = s.copies?.find((c) => c.kind === "library");
  return written?.path.split(/[\\/]/).pop() || s.label || s.name || s.id;
}

/** 这一集可选的字幕。语言没标明的，选用时可以一起指定是简体还是繁体。 */
export function SubtitleOptions({
  collectionId, row, sharedCandidates, disabled, pick,
}: {
  collectionId?: string;
  row: ReportRow;
  sharedCandidates?: Record<string, SubtitleCandidate>;
  disabled: boolean;
  pick: (candidate: string, language?: "zh-Hans" | "zh-Hant") => void;
}) {
  const [previews, setPreviews] = useState<Record<string, string[]>>({});
  const [loadingPreview, setLoadingPreview] = useState<string>("");
  if (!row.candidates?.length) return null;
  const resolved = row.candidates.map((raw) => resolveCandidate(raw, sharedCandidates));
  const loadPreview = async (id: string) => {
    if (!collectionId || previews[id] || loadingPreview === id) return;
    setLoadingPreview(id);
    try {
      const data = await api<{ preview?: string[] }>(`/collections/${collectionId}/subtitles/${id}/preview`);
      setPreviews((prev) => ({ ...prev, [id]: data.preview || [] }));
    } catch {
      // ignore on-demand preview failure
    } finally {
      setLoadingPreview("");
    }
  };
  return (
    <>
    {row.subtitle_review && !row.subtitle_satisfied && (
      <div role="group" aria-label={episodeLabel(row.key) + " 片外字幕核对"}>
        <Notice tone="warn">
          {`正片已有字幕「${row.subtitle_review.label}」。${row.subtitle_review.reason}。`
            + "片外如果只是宣传或下集预告，可以确认正片完整；字幕文件不会改动。"}
        </Notice>
        <button disabled={disabled} onClick={() => pick(row.subtitle_review!.id)}>
          正片字幕完整，使用这份
        </button>
      </div>
    )}
    {row.subtitle_open && row.subtitle && (
      <Notice>
        {`有几份${languageName(String(row.subtitle.language))}字幕，对应的配音或地区版本不同。`
          + `现在按默认顺序用「${subtitleName(row.subtitle)}」，还不是你的选择，请核对后选用。`}
      </Notice>
    )}
    <p className="muted">
      「选用」决定片库认哪一份字幕，外挂的会写到视频旁边。播放时默认显示哪条由播放器设置和文件里的标记决定，片库不改。
    </p>
    {row.published && (
      <p className="muted">选用后会换下片库以前写的同语言字幕；你自己放的文件和其他语言不动。</p>
    )}
    <ul className="sub-options" aria-label={episodeLabel(row.key) + " 的可选字幕"}>
      {resolved.filter((s) => !s.same_as).map((s) => {
        const vague = s.language === "und" || s.language === "zh";
        const previewLines = previews[s.id] ?? s.preview;
        return (
          <li key={s.id}>
            <button disabled={disabled || !!s.invalid} onClick={() => pick(s.id)}>
              {subtitleName(s)} · {row.subtitle?.id === s.id ? "正在使用" : "选用"}
            </button>
            {vague && !s.invalid && (
              <>
                <button disabled={disabled} onClick={() => pick(s.id, "zh-Hans")}>标为简体并选用</button>
                <button disabled={disabled} onClick={() => pick(s.id, "zh-Hant")}>标为繁体并选用</button>
              </>
            )}
            {collectionId && s.has_preview && !previewLines?.length && (
              <button
                type="button"
                className="textbtn"
                disabled={loadingPreview === s.id}
                onClick={() => void loadPreview(s.id)}
              >
                {loadingPreview === s.id ? "加载预览…" : "查看对白预览"}
              </button>
            )}
            <CandidateNote candidate={previewLines ? { ...s, preview: previewLines } : s} />
            {collectionId && s.player_note && row.published && (
              <TrackExport collection={collectionId} episode={row.key} track={s.id} disabled={disabled} />
            )}
          </li>
        );
      })}
    </ul>
    </>
  );
}

/** 内封轨没标语言：在视频旁边另存一份带中文标记的外挂，视频和做种都不受影响。 */
function TrackExport({ collection, episode, track, disabled }: {
  collection: string; episode: string; track: string; disabled: boolean;
}) {
  const action = useAction();
  const [written, setWritten] = useState("");
  return (
    <>
      <button
        type="button"
        className="textbtn"
        disabled={disabled || action.busy}
        onClick={() => action.run(async () => {
          const done = await api<{ subtitle_relative: string }>(
            `/collections/${collection}/subtitle-only/export`, "POST", { key: episode, candidate_id: track },
          );
          setWritten(done.subtitle_relative.split("/").pop() || "");
        })}
      >
        {action.busy ? "正在读取整条字幕…" : "另存为带中文标记的外挂"}
      </button>
      <Notice tone="error">{action.message}</Notice>
      {written && <Notice tone="ok">已写入 {written}，视频没有改动</Notice>}
    </>
  );
}

function CandidateNote({ candidate: s }: { candidate: SubtitleCandidate }) {
  const spoken = (Array.isArray(s.language) ? s.language : s.language ? [s.language] : [])
    .map(languageName)
    .join("、");
  const basis = sources[s.language_source || ""];
  const text = [
    spoken && `语言 ${spoken}${basis ? `（${basis}）` : ""}`,
    s.dub && `对应${s.dub}配音`,
    s.region && `${s.region}版`,
    s.purpose && purposes[s.purpose],
    s.source === "embedded" && `内封${s.bitmap ? "图形" : ""}轨${s.default ? "，文件默认" : ""}`,
    s.written_as && `写入 ${s.written_as}`,
    s.preview?.slice(0, 2).join(" / "),
  ].filter(Boolean).join(" · ");
  const fault = s.invalid || s.warning ||
    (s.converted_from && `原文件是 ${s.converted_from} 编码，已按原文转成 UTF-8`) ||
    (s.repaired_head && "原文件的文件头损坏，已只修文件头");
  return (
    <>
      {text && <small>{text}</small>}
      {s.copies && s.copies.length > 1 && (
        <small>
          同一份内容在 {s.copies.length} 处：
          {s.copies.map((c) => `${places[c.kind]} ${c.path}`).join("；")}
        </small>
      )}
      {s.language_conflict && (
        <small className="is-warn">对白读起来是{languageName(s.language_conflict)}，和名称不一致</small>
      )}
      {s.skipped && <small>已选择只保留内封字幕，这份不附带</small>}
      {s.player_note && <small className="is-warn">{s.player_note}</small>}
      {fault && <small className="is-warn">{fault}</small>}
    </>
  );
}
