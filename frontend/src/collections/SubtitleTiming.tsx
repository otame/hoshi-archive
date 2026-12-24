import { useState } from "react";
import { api } from "../api/client";
import { useAction, useLoad } from "../api/load";
import { Notice, Pill } from "../components/ui";
import { episodeLabel } from "../components/readiness";
import type { EndingBranch, ReportRow, SubtitleTiming as Timing, SubtitleTimingApply } from "../api/types";
import { clock } from "../lib/format";
import { languageName } from "./ConflictChoice";

const segments = { head: "片头", middle: "片中", tail: "片尾" } as const;
const signed = (seconds: number) => (seconds > 0 ? "+" : "") + seconds.toFixed(2) + " 秒";

/** 核对已入库的字幕和画面差多少：只给建议，确认后才写。 */
export function SubtitleTiming({
  collectionId, rows, disabled, onChange,
}: {
  collectionId: string;
  rows: ReportRow[];
  disabled: boolean;
  onChange: () => void;
}) {
  const ready = rows.filter((r) => r.published && r.destination);
  const [picked, setPicked] = useState("");
  const [file, setFile] = useState("");
  const [offset, setOffset] = useState("");
  const [tried, setTried] = useState("");
  const [tick, setTick] = useState(0);
  const [done, setDone] = useState("");
  const action = useAction();
  const key = picked || ready[0]?.key || "";
  const address = `/collections/${encodeURIComponent(collectionId)}/subtitle-timing`;
  const params = new URLSearchParams({
    key, ...(file ? { file } : {}), ...(tried ? { offset: tried } : {}),
  });
  const { data, error, loading } = useLoad<Timing>(key ? `${address}?${params}` : "", tick);
  const busy = disabled || action.busy;
  const reset = () => {
    setFile("");
    setOffset("");
    setTried("");
    setDone("");
    action.clear();
  };
  const send = (body: Partial<SubtitleTimingApply>, message: string) =>
    action.run(async () => {
      if (!data) return;
      setDone("");
      await api(address, "POST", {
        key, file: data.file, identity: data.identity, ...body,
      } as SubtitleTimingApply);
      setOffset("");
      setTried("");
      setDone(message);
      setTick((n) => n + 1);
      onChange();
    });
  if (!ready.length) return <p className="muted">还没有已入库的集。入库以后可以在这里核对字幕时间。</p>;
  return (
    <div className="subtitle-only subtitle-timing">
      <p className="muted">
        拿外挂字幕和视频内封的字幕比出现时间，看是不是整体早了或晚了。只给建议，确认后才会改，对白和样式不变。
      </p>
      <div className="subtitle-only-filters">
        <label>
          集{" "}
          <select aria-label="要核对的集" value={key} disabled={busy}
            onChange={(e) => {
              setPicked(e.target.value);
              reset();
            }}>
            {ready.map((r) => <option key={r.key} value={r.key}>{episodeLabel(r.key)}</option>)}
          </select>
        </label>
        {data && data.files.length > 1 && (
          <label>
            字幕{" "}
            <select aria-label="要核对的字幕" value={data.file} disabled={busy}
              onChange={(e) => {
                reset();
                setFile(e.target.value);
              }}>
              {data.files.map((f) => (
                <option key={f.name} value={f.name}>
                  {f.name}（{languageName(f.language)}{f.managed ? "" : "，你自己的"}）
                </option>
              ))}
            </select>
          </label>
        )}
      </div>
      {loading && <p className="muted">正在读取字幕时间…</p>}
      <Notice tone="error">{error || action.message}</Notice>
      {done && <Notice tone="ok">{done}</Notice>}
      {data && (
        <>
          <p className="muted">
            {data.file} · {data.cues} 句 · 对白 {clock(data.first)}–{clock(data.last)} · 片长 {clock(data.duration)}
            {data.reference && ` · 对照 ${data.reference.label}`}
          </p>
          {data.coverage && (
            <Notice tone={data.coverage.state === "tail" ? "info" : "warn"}>{data.coverage.text}</Notice>
          )}
          <Notice tone={data.state === "aligned" ? "ok" : data.state === "offset" ? "info" : "warn"}>
            {data.message}
          </Notice>
          {data.windows.length > 0 && (
            <table>
              <thead>
                <tr>
                  <th scope="col">位置</th>
                  <th scope="col">可比较</th>
                  <th scope="col">现在对得上</th>
                  <th scope="col">平移 {signed(data.offset)} 后</th>
                  <th scope="col">单看这一段的偏移</th>
                </tr>
              </thead>
              <tbody>
                {data.windows.map((w) => (
                  <tr key={w.segment}>
                    <th scope="row">{segments[w.segment]}</th>
                    <td>{w.samples} 句</td>
                    <td>{w.before} 句</td>
                    <td>{w.after} 句</td>
                    <td>{w.offset == null ? "量不出" : signed(w.offset)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
          <Frames data={data} address={address} episode={key} />
          {!data.blocked ? (
            <form
              className="subtitle-only-filters"
              onSubmit={(e) => {
                e.preventDefault();
                setTried(offset);
              }}
            >
              <label>
                平移秒数（正数是延后）{" "}
                <input
                  type="number" step="0.001" min={-600} max={600} aria-label="平移秒数" disabled={busy}
                  value={offset || (data.offset ? String(data.offset) : "")}
                  onChange={(e) => setOffset(e.target.value)}
                />
              </label>
              <button disabled={busy || !offset || offset === tried}>预览效果</button>
              <button
                type="button" className="primary"
                disabled={busy || loading || !data.offset || (!!offset && Number(offset) !== data.offset)}
                onClick={() =>
                  send({ offset: data.offset }, `已确认平移 ${signed(data.offset)}，正在写回 ${data.writes_to}`)}
              >
                确认平移 {signed(data.offset)}
              </button>
              <small className="muted">
                写回原来的位置，只替换片库自己写的这一份；写入失败时原字幕仍在。
              </small>
            </form>
          ) : (
            <p className="muted">{data.blocked}。</p>
          )}
          {data.endings.length > 0 && (
            <Endings
              branches={data.endings} main={data.duration} busy={busy}
              write={(b) => send({ ending: b.path }, `已给 ${b.name} 写入 ${b.cues.length} 句字幕，正片字幕没有改动`)}
            />
          )}
        </>
      )}
    </div>
  );
}

function Frames({ data, address, episode }: { data: Timing; address: string; episode: string }) {
  const [shown, setShown] = useState("");
  if (!data.samples.length) return null;
  const picture = (at: number) =>
    `/api${address}/frame?` + new URLSearchParams({ key: episode, at: Math.max(0, at).toFixed(3) });
  return (
    <ul className="timing-samples">
      {data.samples.map((s) => {
        const moved = s.start + data.offset;
        const open = shown === s.segment + data.file;
        return (
          <li key={s.segment}>
            <Pill>{segments[s.segment]}</Pill> <span>{s.text}</span>
            <small className="muted">
              现在 {clock(s.start, 2)}–{clock(s.end, 2)}
              {data.offset !== 0 && `，平移后 ${clock(moved, 2)}–${clock(s.end + data.offset, 2)}`}
              {s.reference != null && `，内封字幕在 ${clock(s.reference, 2)}`}
            </small>
            <button type="button" className="textbtn"
              onClick={() => setShown(open ? "" : s.segment + data.file)}>
              {open ? "收起画面" : "对照画面"}
            </button>
            {open && (
              <div className="timing-frames">
                <figure>
                  <img src={picture(s.start + 0.2)} alt={`${segments[s.segment]}这句现在出现时的画面`} />
                  <figcaption>现在 {clock(s.start, 2)}</figcaption>
                </figure>
                {data.offset !== 0 && (
                  <figure>
                    <img src={picture(moved + 0.2)} alt={`${segments[s.segment]}这句平移后出现时的画面`} />
                    <figcaption>平移后 {clock(moved, 2)}</figcaption>
                  </figure>
                )}
              </div>
            )}
          </li>
        );
      })}
    </ul>
  );
}

/** 正片之后的对白换算到独立片尾上。几种语言的片尾是二选一，各算各的。 */
function Endings({
  branches, main, busy, write,
}: {
  branches: EndingBranch[];
  main: number;
  busy: boolean;
  write: (branch: EndingBranch) => void;
}) {
  const [asking, setAsking] = useState("");
  return (
    <section aria-label="独立片尾">
      <h3>独立片尾</h3>
      <p className="muted">
        正片（{clock(main, 2)}）之后还有对白，像是属于单独存放的片尾。选定一段后只给它新建字幕，正片和另一段都不动。
      </p>
      {branches.map((b) => (
        <div className="pack-option" key={b.path}>
          <div>
            <strong>{b.name}</strong>
            <small className="pack-meta">
              <Pill>{languageName(b.language)}</Pill>
              片尾 {clock(b.duration, 2)}，接在正片后共 {clock(b.total, 2)}
            </small>
            {b.cues.map((c, i) => (
              <small key={i}>{clock(c.start, 2)}–{clock(c.end, 2)} {c.text}</small>
            ))}
            {b.blocked && <small className="is-warn">{b.blocked}</small>}
          </div>
          {asking === b.path ? (
            <div className="actions">
              <button className="primary" disabled={busy}
                onClick={() => {
                  setAsking("");
                  write(b);
                }}>确认写入</button>
              <button onClick={() => setAsking("")}>取消</button>
            </div>
          ) : (
            <button disabled={busy || !!b.blocked} onClick={() => setAsking(b.path)}>
              给这一段写入 {b.cues.length} 句
            </button>
          )}
        </div>
      ))}
    </section>
  );
}
