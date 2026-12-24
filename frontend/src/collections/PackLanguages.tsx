import { useState } from "react";
import { Notice, Pill } from "../components/ui";
import { api, type Data } from "../api/client";
import { useAction } from "../api/load";
import type { SubtitleOpening } from "../api/types";
import { clock } from "../lib/format";
import { languageName } from "./ConflictChoice";

export type Script = "zh-Hans" | "zh-Hant";
export type Languages = Record<string, Script>;

const basis: Record<string, string> = {
  content: "按对白识别",
  package: "按包名",
  inherited: "沿用以前确认的",
  user: "你指定的",
};

export function spokenOf(item: Data, languages: Languages): string {
  return languages[item.id] || item.language;
}

const vague = (code: string) => code === "und" || code === "zh";

/** 选用后写成什么文件名：中文都写成 .zh，没认出语言的播放器筛不出来。 */
function suffix(item: Data, spoken: string) {
  return spoken.startsWith("zh") ? item.written_as?.replace(/^\.[^.]+/, ".zh") : item.written_as;
}

/** 一份字幕的语言、依据、要写成的后缀和开头的对白。 */
export function ItemNote({ item, languages }: { item: Data; languages: Languages }) {
  const spoken = spokenOf(item, languages);
  const why = languages[item.id] ? basis.user : basis[item.language_source] || (vague(spoken) ? "" : "按文件名");
  return (
    <>
      <small className={spoken === "und" ? "is-warn" : undefined}>
        {languageName(spoken)}{why && `（${why}）`}
        {item.written_as && ` · 写入 ${suffix(item, spoken)}`}
        {item.preview?.length > 0 && ` · ${item.preview.slice(0, 2).join(" / ")}`}
      </small>
      {item.language_conflict && !languages[item.id] && (
        <small className="is-warn">
          文件名标的是{languageName(item.language)}，对白读起来是{languageName(item.language_conflict)}
        </small>
      )}
    </>
  );
}

/** 整批处理：按语言选中一组、给没认出语言的一起指定、确认只对上集号的是这一季。 */
export function PackGroups({ draft, languages, setLanguages, pick, busy }: {
  draft: Data;
  languages: Languages;
  setLanguages: (value: Languages) => void;
  /** 把这几份按集号填到各集，其余的集不动。 */
  pick: (items: Data[]) => void;
  busy: boolean;
}) {
  const items = (draft.items as Data[]).filter((i) => !i.unavailable);
  const bonus = items.filter((i) => i.bonus);
  const regular = items.filter((i) => !i.bonus);
  const ready = regular.filter((i) => i.hint &&
    (!i.review_reason || (i.needs_language && languages[i.id])));
  const groups = [...new Set(ready.map((i) => spokenOf(i, languages)))].map((code) =>
    [code, ready.filter((i) => spokenOf(i, languages) === code)] as const);
  const unknown = items.filter((i) => vague(i.language));
  const disputed = items.filter((i) => i.language_conflict);
  const open = regular.filter((i) => i.season_open);
  const mark = (list: Data[], code: Script) =>
    setLanguages({ ...languages, ...Object.fromEntries(list.map((i) => [i.id, code])) });
  const marks = (list: Data[]) => (["zh-Hans", "zh-Hant"] as const).map((code) => (
    <button key={code} type="button" disabled={busy}
      aria-pressed={list.every((i) => languages[i.id] === code)} onClick={() => mark(list, code)}>
      这 {list.length} 份都是{code === "zh-Hans" ? "简体" : "繁体"}
    </button>
  ));
  return (
    <div className="pack-groups">
      {(groups.length > 1 || bonus.length > 0) && (
        <div className="inline" role="group" aria-label="按语言整批选择">
          {groups.map(([code, list]) => (
            <button key={code} type="button" disabled={busy} onClick={() => pick(list)}>
              选{languageName(code)}（{list.length} 份）
            </button>
          ))}
          {bonus.length > 0 && (
            <span className="muted">另有特典 {bonus.length} 份，在对应的集里点「调整」指定</span>
          )}
        </div>
      )}
      {unknown.length > 0 && (
        <div role="group" aria-label="指定字幕语言">
          <p className="muted">
            {unknown.length} 份看不出是简体还是繁体。不指定也能选用，但写成的文件名没有中文标记时，播放器按中文筛选找不到它。
          </p>
          <div className="actions">{marks(unknown)}</div>
        </div>
      )}
      {disputed.length > 0 && (
        <div role="group" aria-label="核对名称与对白不符的字幕">
          <p className="muted">{disputed.length} 份的文件名和对白说法不一致，现在按文件名算。</p>
          <div className="actions">{marks(disputed)}</div>
        </div>
      )}
      {open.length > 0 && (
        <Notice tone="warn">
          {open.length} 份没有预选：{open[0].review_reason}。片长相同也不能说明是同一季，可以在一集里点「调整」对比开头的对白。{" "}
          <button type="button" className="textbtn" disabled={busy} onClick={() => pick(open)}>
            已核对是这一季，按集号选中
          </button>
        </Notice>
      )}
    </div>
  );
}

/** 这一集现在的字幕和候选字幕，开头几句并排看。 */
export function OpeningCompare({ base, episode, item, disabled }: {
  base: string;
  episode: string;
  item: string;
  disabled: boolean;
}) {
  const action = useAction();
  const [data, setData] = useState<SubtitleOpening | null>(null);
  if (!data) {
    return (
      <div>
        <button type="button" disabled={disabled || action.busy} onClick={() => action.run(async () =>
          setData(await api<SubtitleOpening>(base + "/opening?" + new URLSearchParams({ key: episode, item }))))}>
          {action.busy ? "正在读取…" : "对比开头的对白"}
        </button>
        <Notice tone="error">{action.message}</Notice>
      </div>
    );
  }
  return (
    <div className="pack-opening">
      {([["现在的", data.current], ["选中的", data.candidate]] as const).map(([name, side]) => (
        <section key={name} aria-label={name + "字幕开头"}>
          <Pill>{name}</Pill> <small>{side.label}</small>
          {side.lines.length ? (
            <ol>{side.lines.map((l, n) => <li key={n}><time>{clock(l.start)}</time> {l.text}</li>)}</ol>
          ) : <p className="muted">{side.message}</p>}
        </section>
      ))}
    </div>
  );
}
