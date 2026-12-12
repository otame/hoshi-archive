import { useState } from "react";
import { api, Notice, useAction, useLoad } from "./ui";
import type { ArchiveExpansion, ArchiveOptions, CollectionDetail, ReportRow } from "./api/types";

function label(season: number) {
  return season === 0 ? "特别篇" : "第 " + season + " 季";
}

type Props = { collection: CollectionDetail; changed: () => void };

export function SeasonProgress({ collection: c, rows }: { collection: CollectionDetail; rows: ReportRow[] }) {
  const seasons = [...new Set(c.targets.map((t) => t.season))]
    .filter((s): s is number => s != null)
    .sort((a, b) => Number(!a) - Number(!b) || a - b);
  if (seasons.length < 2) return null;
  const lookup = new Map(rows.map((r) => [r.key, r]));
  return (
    <div className="season-progress" aria-label="各季进度">
      {seasons.map((s) => {
        const group = c.targets.filter((t) => t.season === s).map((t) => lookup.get(t.key));
        const published = group.filter((r) => r?.published).length;
        return (
          <div key={s}>
            <b>{label(s)}</b>
            <progress aria-label={label(s) + "入库进度"} value={published} max={group.length} />
            <span>下载 {group.filter((r) => r?.downloaded).length}/{group.length}</span>
            <span>字幕 {group.filter((r) => r?.subtitle_satisfied).length}/{group.length}</span>
            <span>入库 {published}/{group.length}</span>
          </div>
        );
      })}
    </div>
  );
}

function Editor({ collection: c, changed, options, close }: Props & {
  options: ArchiveOptions; close: () => void;
}) {
  const action = useAction();
  const [picked, pick] = useState(() => options.items
    .filter((s) => s.covered === s.targets.length).map((s) => s.season));
  const [assigned, assign] = useState<Record<string, string>>({});
  const selected = options.items.filter((s) => picked.includes(s.season));
  const mappings = Object.fromEntries(selected.flatMap((s) =>
    s.files.filter((f) => assigned[f.asset_id]).map((f) => [f.asset_id, assigned[f.asset_id]])));
  const duplicates = new Set(Object.values(mappings)).size !== Object.keys(mappings).length;
  const submit = (dismiss: boolean) => action.run(async () => {
    const body: ArchiveExpansion = dismiss
      ? { token: options.token, dismiss: true }
      : { token: options.token, seasons: picked, mappings };
    await api("/collections/" + c.id + "/archive-scope", "POST", body);
    close();
    changed();
  });
  return (
    <>
      <p className="muted">复用原下载任务，保留已入库的集和手动选择。缺少的集会继续显示为缺片。</p>
      {options.items.length === 0 && <p>当前集序没有其他可追加的季度。</p>}
      {options.items.map((item) => {
        const { season, targets, files, covered } = item;
        const checked = picked.includes(season);
        const known = new Set(files.flatMap((f) => f.keys));
        return (
          <div key={season} className="scope-group">
            <label>
              <input type="checkbox" checked={checked}
                onChange={(e) => pick(e.target.checked
                  ? [...picked, season] : picked.filter((s) => s !== season))} />
              <b>{label(season)} · {targets.length} 集</b>
              <small>{files.length ? "已识别 " + covered + "/" + targets.length + " 集" : "暂未识别到文件"}</small>
            </label>
            {files.length > 0 && (
              <details open={files.some((f) => !f.keys.length)}>
                <summary>核对 {files.length} 个文件</summary>
                {files.map((f) => (
                  <div className="scope-file" key={f.asset_id}>
                    <code>{f.relative}</code>
                    {f.keys.length ? <b>{f.keys.join("、")}</b> : (
                      <select aria-label={f.relative + " 对应集号"}
                        disabled={!checked} value={assigned[f.asset_id] || ""}
                        onChange={(e) => assign({ ...assigned, [f.asset_id]: e.target.value })}>
                        <option value="">待确认集号</option>
                        {targets.filter((t) => !known.has(t.key)).map((t) =>
                          <option key={t.key} value={t.key}>{t.key} · {t.title}</option>)}
                      </select>
                    )}
                  </div>
                ))}
              </details>
            )}
          </div>
        );
      })}
      <Notice tone="error">{action.message || (duplicates && "有多个文件指向同一集，请核对")}</Notice>
      <div className="actions">
        <button className="primary" disabled={action.busy || !picked.length || duplicates}
          onClick={() => submit(false)}>
          追加并重新整理（{selected.reduce((n, s) => n + s.targets.length, 0)} 集）
        </button>
        {!!c.report?.scope_candidates?.length &&
          <button disabled={action.busy} onClick={() => submit(true)}>仅保留原范围</button>}
      </div>
    </>
  );
}

export function ArchiveScope({ collection: c, changed }: Props) {
  const pending = c.report?.scope_candidates || [];
  const [expanded, expand] = useState(pending.length > 0);
  const [tick, bump] = useState(0);
  const path = "/collections/" + c.id + "/archive-scope";
  const { data, error } = useLoad<ArchiveOptions>(expanded ? path : "", tick);
  return (
    <section className="panel archive-scope">
      <div className="sectionline">
        <div>
          <b>{pending.length ? "发现可能属于其他季度或特别篇的视频" : "入库范围"}</b>
          {pending.length > 0 && <p className="muted">共 {pending.length} 个文件待核对，确认前保留下载源文件。</p>}
        </div>
        <button onClick={() => expand(!expanded)}>
          {expanded ? "收起" : "追加入库范围"}
        </button>
      </div>
      {expanded && (error
        ? <Notice tone="error">{error} <button onClick={() => bump(tick + 1)}>重试</button></Notice>
        : data ? <Editor key={data.token} options={data} collection={c}
            changed={changed} close={() => expand(false)} />
        : <p>正在核对当前集序…</p>)}
    </section>
  );
}
