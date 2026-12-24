import { useState } from "react";
import { api } from "../api/client";
import { useAction, useLoad } from "../api/load";
import { Notice, Pill } from "../components/ui";
import type { MovieParts as Parts, MoviePartSubtitles, SubtitleOnlyOverview } from "../api/types";
import { clock } from "../lib/format";
import { languageName } from "./ConflictChoice";

const tones = { ok: "ok", warn: "warn", conflict: "error" } as const;

function range(from: { start?: number | null; end?: number | null }) {
  return from.start == null ? "" : `，对白 ${clock(from.start)}–${clock(from.end)}`;
}

/** 分段电影：Plex 里是一部，每段各配一份字幕、各比各的时长，任一段有冲突就都不写。 */
export function MovieParts({
  collectionId, disabled, onChange,
}: {
  collectionId: string;
  disabled: boolean;
  onChange: () => void;
}) {
  const [tick, setTick] = useState(0);
  const base = `/collections/${encodeURIComponent(collectionId)}/subtitle-only`;
  const { data, error } = useLoad<SubtitleOnlyOverview>(base, tick);
  if (error && !data) return <Notice tone="error">{error}</Notice>;
  if (!data?.movie_parts) return null;
  return (
    <PartForm
      view={data.movie_parts}
      base={base}
      disabled={disabled}
      saved={() => {
        setTick((n) => n + 1);
        onChange();
      }}
    />
  );
}

export function PartForm({
  view, base, disabled, saved,
}: {
  view: Parts;
  base: string;
  disabled: boolean;
  saved: () => void;
}) {
  const [picked, setPicked] = useState<Record<string, string>>({});
  const [replace, setReplace] = useState(false);
  const [done, setDone] = useState("");
  const action = useAction();
  const choice = (path: string, suggested?: string | null) => picked[path] ?? suggested ?? "";
  const rows = view.segments.map((s) => {
    const id = choice(s.path, s.suggested);
    const option = view.options.find((o) => o.id === id);
    return { ...s, id, option, fit: option?.fits[s.path] };
  });
  const choices = Object.fromEntries(rows.filter((r) => r.id).map((r) => [r.path, r.id]));
  const conflict = rows.some((r) => r.fit?.state === "conflict");
  const twice = new Set(Object.values(choices)).size < Object.keys(choices).length;
  return (
    <section className="pack-review" aria-label="分段电影的字幕">
      <header>
        <div>
          <h3>分段电影，{view.segments.length} 段各配一份字幕</h3>
          <p>按播放顺序排列。只在各段旁边写字幕，不改动视频，Plex 里仍是一部电影。</p>
        </div>
      </header>
      {view.note && <Notice tone="warn">{view.note}</Notice>}
      {!view.options.length && (
        <p className="muted">先在「在线搜索」或「上传字幕包」里读入字幕包，再回来给各段选字幕。</p>
      )}
      <div className="pack-rows">
        {rows.map((r, i) => (
          <div className={"pack-row" + (r.option ? " is-matched" : "")} key={r.path}>
            <div className="pack-episode">
              <b>第 {i + 1} 段</b>
              <small>{clock(r.duration)}</small>
            </div>
            <div className="pack-match">
              <code>{r.name}</code>
              {r.subtitles.map((s) => (
                <small key={s.name} className={s.state === "ok" ? undefined : "is-warn"}>
                  现有 {s.name}（{languageName(s.language)}）{range(s)}{s.text && `。${s.text}`}
                </small>
              ))}
              {view.options.length > 0 && (
                <select
                  aria-label={`第 ${i + 1} 段的字幕`}
                  value={r.id}
                  disabled={disabled || action.busy}
                  onChange={(e) => setPicked({ ...picked, [r.path]: e.target.value })}
                >
                  <option value="">这一段先不配</option>
                  {view.options.map((o) => (
                    <option key={o.id} value={o.id}>
                      {o.label}（{languageName(o.language)}{range(o)}）
                    </option>
                  ))}
                </select>
              )}
              {r.fit && (
                <small className={r.fit.state === "ok" ? undefined : "is-warn"}>
                  <Pill tone={tones[r.fit.state]}>
                    {r.fit.state === "ok" ? "时长相符" : r.fit.state === "warn" ? "请核对" : "有冲突"}
                  </Pill>{" "}
                  {r.fit.text}
                </small>
              )}
              {!!r.option?.preview.length && (
                <details>
                  <summary>预览字幕文本</summary>
                  <p>{r.option.preview.join(" / ")}</p>
                </details>
              )}
            </div>
          </div>
        ))}
      </div>
      {twice && <Notice tone="warn">同一份字幕不能配给两段。</Notice>}
      {conflict && <Notice tone="warn">有一段的字幕对不上，现在各段都不会写。请换一份或先不配。</Notice>}
      <Notice tone="error">{action.message}</Notice>
      {done && <Notice tone="ok">{done}</Notice>}
      {view.options.length > 0 && (
        <div className="pack-confirm">
          <label className="subtitle-only-toggle">
            <input type="checkbox" checked={replace} disabled={disabled || action.busy}
              onChange={(e) => setReplace(e.target.checked)} />
            覆盖已有同名字幕
          </label>
          <button
            className="primary"
            disabled={disabled || action.busy || conflict || twice || !Object.keys(choices).length}
            onClick={() =>
              action.run(async () => {
                setDone("");
                const result = await api<{ written: string[] }>(base + "/parts", "POST", {
                  choices, replace,
                } satisfies MoviePartSubtitles);
                setDone(`已写入 ${result.written.length} 段的字幕，视频没有改动`);
                setReplace(false);
                saved();
              })}
          >
            确认写入（{Object.keys(choices).length} 段）
          </button>
        </div>
      )}
    </section>
  );
}
