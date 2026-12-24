import { useState } from "react";
import { Notice } from "../components/ui";
import { api } from "../api/client";
import { useAction, useLoad } from "../api/load";
import { unaired } from "../releases/packScope";
import type { ArchiveExpansion, ArchiveOptions, CollectionDetail, ReportRow } from "../api/types";

function label(season: number) {
  return season === 0 ? "特别篇" : "第 " + season + " 季";
}

type Props = { collection: CollectionDetail; changed: () => void };

export function unresolvedPackFiles(c: CollectionDetail) {
  const active = new Set(c.report?.transfers?.filter((t) =>
    !["retiring", "retired"].includes(t.status) && t.target_keys == null).map((t) => t.id));
  return (c.report?.videos || []).filter((v) =>
    v.transfer_id && active.has(v.transfer_id) && !v.keys.length &&
    v.mapping !== "manual" && v.mapping !== "extra");
}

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
  const pending = c.report?.scope_candidates || [];
  const suggestions = new Map(options.items.flatMap((s) => s.files.map((f) => [f.asset_id, f] as const)));
  const files = [...pending.map((f) => suggestions.get(f.asset_id) ?? { ...f, keys: [] }), ...options.unassigned]
    .sort((a, b) => a.relative.localeCompare(b.relative, "zh", { numeric: true }));
  const occupied = new Set(options.occupied);
  const targets = [...c.targets, ...options.items.flatMap((s) => s.targets)]
    .filter((t) => t.season != null)
    .sort((a, b) => a.season! - b.season! || a.episode! - b.episode!);
  const [picked, pick] = useState<number[]>([]);
  const [assigned, assign] = useState<Record<string, string>>(() =>
    Object.fromEntries(files.flatMap((f) => f.keys.length === 1 && !occupied.has(f.keys[0])
      ? [[f.asset_id, f.keys[0]]] : [])));
  const [checked, check] = useState<string[]>([]);
  const [query, search] = useState("");
  const [start, setStart] = useState("");
  const [confirm, setConfirm] = useState(false);
  const matches = new Set(targets.filter((t) => (t.key + " " + t.title).toLowerCase().includes(query.trim().toLowerCase())));
  const batch = files.filter((f) => checked.includes(f.asset_id));
  const first = targets.findIndex((t) => t.key === start);
  const series = targets.slice(first, first + batch.length);
  const valid = first >= 0 && series.length === batch.length &&
    series.every((t, i) => t.season === series[0].season && t.episode === series[0].episode! + i && !occupied.has(t.key));
  function fill(value: string) {
    assign({ ...assigned, ...Object.fromEntries(batch.map((f, i) => [f.asset_id, value || series[i].key])) });
    check([]);
    setStart("");
  }
  const review = Object.fromEntries(Object.entries(assigned).filter(([, value]) => value));
  const keys = Object.values(review).filter((v) => v.startsWith("S"));
  const ignored = Object.values(review).filter((v) => v === "ignore").length;
  const extras = Object.values(review).filter((v) => v === "extra").length;
  const conflicts = new Set(keys.filter((k, i) => keys.indexOf(k) !== i || occupied.has(k)));
  const additions = options.items.flatMap((s) => s.targets.filter((t) => picked.includes(s.season) || keys.includes(t.key)));
  // 按这次选择追加以后，范围里的集各是什么状态。
  const published = new Set((c.report?.rows || []).filter((r) => r.published).map((r) => r.key));
  const result = [...c.targets, ...additions];
  const present = result.filter((t) => published.has(t.key)).length;
  const waiting = result.filter((t) => !published.has(t.key) && (occupied.has(t.key) || keys.includes(t.key))).length;
  const upcoming = result.filter((t) => !occupied.has(t.key) && !keys.includes(t.key) && unaired(t)).length;
  const submit = (dismiss: boolean) => action.run(async () => {
    const body: ArchiveExpansion = dismiss
      ? { token: options.token, dismiss: true }
      : { token: options.token, seasons: picked, review };
    await api("/collections/" + c.id + "/archive-scope", "POST", body);
    close();
    changed();
  });
  return (
    <>
      {files.length > 0 && (
        <div className="scope-group">
          <p>只追加指定的集。可按集号或标题查找，留空的文件稍后核对。</p>
          {pending.some((f) => f.season === 0) && targets.some((t) => t.season === 0) && (
            <p className="muted">特别篇归入 S00。不同小剧场的编号可能重复，请按标题核对，分组连续编号。</p>
          )}
          {!targets.some((t) => t.season === 0) &&
            <p className="muted">当前集序没有收录特别篇，可将小剧场作为附属视频保存到 Other。</p>}
          <div className="scope-tools">
            <input type="search" placeholder="搜索集号或标题" aria-label="搜索集号或标题"
              value={query} onChange={(e) => search(e.target.value)} />
            <label><input type="checkbox" checked={batch.length === files.length}
              onChange={(e) => check(e.target.checked ? files.map((f) => f.asset_id) : [])} />
              全选文件（{batch.length}/{files.length}）</label>
          </div>
          {batch.length > 0 && (
            <div className="scope-tools">
              <select aria-label="连续编号起始集" value={start} onChange={(e) => setStart(e.target.value)}>
                <option value="">选择起始集…</option>
                {targets.filter((t) => t.key === start || matches.has(t)).map((t) =>
                  <option key={t.key} value={t.key} disabled={occupied.has(t.key)}>{t.key} · {t.title}</option>)}
              </select>
              <button disabled={!valid} onClick={() => fill("")}>按显示顺序连续编号</button>
              <button onClick={() => fill("extra")}>作为附属视频</button>
              <button onClick={() => fill("ignore")}>忽略所选</button>
              {start && !valid && <small>连续集号不足或已占用，请调整起始集或文件数。</small>}
            </div>
          )}
          <div className="scope-files">
            {files.map((f) => {
              const id = f.asset_id;
              const value = assigned[id] || "";
              const parts = f.relative.split(/[\\/]/);
              const name = parts.length > 2 ? parts.slice(-2).join("/") : f.relative;
              return (
                <div className="scope-file" key={id}>
                  <label title={f.relative}>
                    <input type="checkbox" checked={checked.includes(id)}
                      onChange={(e) => check(e.target.checked ? [...checked, id] : checked.filter((k) => k !== id))} />
                    <code>{name}</code>
                  </label>
                  <select aria-label={f.relative + " 对应集号"} value={value} aria-invalid={conflicts.has(value)}
                    onChange={(e) => assign({ ...assigned, [id]: e.target.value })}>
                    <option value="">待核对</option>
                    <option value="extra">作为附属视频 · Other</option>
                    <option value="ignore">忽略，不入库</option>
                    {targets.filter((t) => t.key === value || matches.has(t)).map((t) => (
                      <option key={t.key} value={t.key} disabled={occupied.has(t.key)}>
                        {t.key} · {t.title}{occupied.has(t.key) ? "（已有文件）" : ""}
                      </option>
                    ))}
                  </select>
                </div>
              );
            })}
          </div>
          <p className="muted">已指定 {keys.length} 集 · 附属视频 {extras} 个 · 忽略 {ignored} 个 · 待核对 {files.length - Object.keys(review).length} 个文件</p>
          {ignored > 0 && <p>忽略的文件不会入库，整单完成后下载源可能被自动清理。</p>}
        </div>
      )}
      {options.items.length === 0 && !files.length && <p>当前集序没有其他可追加的集。</p>}
      {options.items.length > 0 && <p className="muted">也可勾选整季追加，未下载的集将显示为缺片。</p>}
      {options.items.map(({ season, targets, files, covered }) => (
        <div key={season} className="scope-group">
          <label>
            <input type="checkbox" checked={picked.includes(season)}
              onChange={(e) => pick(e.target.checked
                ? [...picked, season] : picked.filter((s) => s !== season))} />
            <b>{label(season)} · 追加全部 {targets.length} 集</b>
            <small>{files.length ? "已识别 " + covered + "/" + targets.length + " 集" : "暂未识别到文件"}</small>
          </label>
        </div>
      ))}
      <p className="scope-totals" role="status">
        追加后共 {result.length} 集：已入库 {present} · 待入库 {waiting} · 未播 {upcoming} · 缺片 {result.length - present - waiting - upcoming}
      </p>
      <Notice tone="error">{action.message || (conflicts.size > 0 && "目标集重复或已占用，请核对 " + [...conflicts].join("、"))}</Notice>
      <div className="actions">
        <button className="primary" disabled={action.busy || (!picked.length && !Object.keys(review).length) || !!conflicts.size}
          onClick={() => submit(false)}>
          追加并重新整理（新增 {additions.length} 集）
        </button>
        {pending.length > 0 && <button disabled={action.busy} onClick={() => setConfirm(!confirm)}>仅保留原范围</button>}
      </div>
      {confirm && <div className="scope-tools">
        <span>不保存本次选择，跳过全部范围外视频。入库完成后，下载源文件可能被自动清理。</span>
        <button disabled={action.busy} onClick={() => submit(true)}>确认跳过</button>
        <button onClick={() => setConfirm(false)}>取消</button>
      </div>}
    </>
  );
}

export function ArchiveScope({ collection: c, changed }: Props) {
  const pending = c.report?.scope_candidates || [];
  const unresolved = unresolvedPackFiles(c);
  const count = pending.length + unresolved.length;
  const [expanded, expand] = useState(count > 0);
  const [tick, bump] = useState(0);
  const path = "/collections/" + c.id + "/archive-scope";
  const { data, error } = useLoad<ArchiveOptions>(expanded ? path : "", tick);
  return (
    <section className="panel archive-scope" id="archive-scope">
      <div className="sectionline">
        <div>
          <b>{pending.length ? "发现不在当前范围里的视频" : count ? "核对文件与目标集" : "入库范围"}</b>
          {count > 0 && <p className="muted">共 {count} 个文件待核对，确认前保留下载源文件。</p>}
        </div>
        <button onClick={() => expand(!expanded)}>
          {expanded ? "收起" : count ? "核对文件" : "追加入库范围"}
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
