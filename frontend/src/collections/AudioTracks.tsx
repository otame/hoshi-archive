import { useState } from "react";
import { Notice, Pill } from "../components/ui";
import { api } from "../api/client";
import { useAction } from "../api/load";
import type { AudioNote, AudioTracks as Audio } from "../api/types";
import { clock } from "../lib/format";
import { languageName } from "./ConflictChoice";

const heard = { ja: "日语", zh: "国语", yue: "粤语", en: "英语", ko: "韩语", other: "其他" } as const;
type Heard = keyof typeof heard;
const named = (code: string | null) =>
  code ? heard[code as Heard] || languageName(code) : "没有标明";
const states = {
  unmarked: { label: "未标语言", tone: "warn" },
  conflict: { label: "说法不一致", tone: "warn" },
  marked: { label: "已标明", tone: "ok" },
} as const;

/** 一集的音轨各是什么语言：文件标签、发布说明和 Plex 的识别值分开列，说不准的可以试听并记下。 */
export function AudioTracks({ collection, episode, disabled }: {
  collection: string;
  episode: string;
  disabled: boolean;
}) {
  const action = useAction();
  const [data, setData] = useState<Audio | null>(null);
  const address = "/collections/" + encodeURIComponent(collection) + "/audio-tracks";
  const load = () => action.run(async () =>
    setData(await api<Audio>(address + "?" + new URLSearchParams({ key: episode }))));
  const save = (note: AudioNote) => action.run(async () =>
    setData(await api<Audio>(address + "/note", "POST", note)));
  if (!data) {
    return (
      <div className="actions">
        <button disabled={disabled || action.busy} onClick={load}>
          {action.busy ? "正在读取音轨…" : "核对音轨语言"}
        </button>
        <Notice tone="error">{action.message}</Notice>
      </div>
    );
  }
  return (
    <section className="audio-tracks" aria-label="音轨语言">
      <p className="muted">
        发布说明：{data.claims.length ? data.claims.map(named).join("、") : "没有写明音轨语言"}
        {data.plex_message && `。Plex：${data.plex_message}`}
        。片库不改写音轨，语言没标明也照常入库。
      </p>
      <ul>
        {data.tracks.map((t, n) => (
          <Track key={t.index} track={t} order={n + 1} episode={episode} duration={data.duration}
            clip={`/api${address}/clip`} disabled={disabled || action.busy} save={save} />
        ))}
      </ul>
      <Notice tone="error">{action.message}</Notice>
    </section>
  );
}

function Track({ track: t, order, episode, duration, clip, disabled, save }: {
  track: Audio["tracks"][number];
  order: number;
  episode: string;
  duration: number;
  clip: string;
  disabled: boolean;
  save: (note: AudioNote) => void;
}) {
  const [at, setAt] = useState<number | null>(null);
  const [text, setText] = useState(t.note?.text || "");
  const [language, setLanguage] = useState<Heard | "">((t.note?.language as Heard) || "");
  const spots = duration > 60 ? [0.25, 0.5, 0.75].map((part) => Math.floor(duration * part)) : [0];
  return (
    <li>
      <div>
        <b>第 {order} 条</b> {[t.codec, t.channels, t.title].filter(Boolean).join(" · ")}
        {t.default && <Pill>文件默认</Pill>}
        <Pill tone={states[t.state].tone}>{states[t.state].label}</Pill>
      </div>
      <small>
        文件标签：{named(t.language)}
        {t.plex && `；Plex 识别为：${named(t.plex.language)}${t.plex.label ? `（${t.plex.label}）` : ""}${t.plex.selected ? "，当前选用" : ""}`}
      </small>
      {t.note && (
        <small>
          你听到的：{named(t.note.language)}{t.note.text && `，${t.note.text}`}
          {t.note.stale && "。视频文件之后变过，请重新核对"}
        </small>
      )}
      {(t.state !== "marked" || t.note) && (
        <>
          <div className="actions">
            {spots.map((spot) => (
              <button key={spot} type="button" disabled={disabled} onClick={() => setAt(spot)}>
                试听 {clock(spot)}
              </button>
            ))}
            {at !== null && (
              <audio controls autoPlay key={at} aria-label={`第 ${order} 条音轨 ${clock(at)} 起的片段`}
                src={clip + "?" + new URLSearchParams({ key: episode, index: String(t.index), at: String(at) })} />
            )}
          </div>
          <form
            className="inline"
            onSubmit={(e) => {
              e.preventDefault();
              save({ key: episode, index: t.index, language: language || null, text });
            }}
          >
            <label>
              听到的语言
              <select value={language} disabled={disabled} onChange={(e) => setLanguage(e.target.value as Heard | "")}>
                <option value="">没有结论</option>
                {Object.entries(heard).map(([code, label]) => <option key={code} value={code}>{label}</option>)}
              </select>
            </label>
            <input aria-label="判断依据" placeholder="判断依据，例如 12 分钟处的对白" maxLength={200}
              value={text} disabled={disabled} onChange={(e) => setText(e.target.value)} />
            <button disabled={disabled || (!language && !t.note)}>{language ? "记下" : "删掉备注"}</button>
          </form>
        </>
      )}
    </li>
  );
}
