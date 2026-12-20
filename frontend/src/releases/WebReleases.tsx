import { useState } from "react";
import type { PackPart, ReleaseItem, SearchStart, WebDownload, WebPick } from "../api/types";
import { Empty, Notice } from "../components/ui";
import { api } from "../api/client";
import { useAction } from "../api/load";
import { bytes } from "../lib/format";
import { Icon } from "../components/icons";
import "./tracking-panel.css";

export type Assumption = NonNullable<WebDownload["subtitle_assumption"]>;
export type WebTarget = { key: string; episode: number; season: number };

export function partLabel(part: PackPart) {
  const range = `第 ${part.first}–${part.last} 集`;
  return part.label ? `第 ${part.label} 季 → ${range}` : `只含${range}`;
}

export function WebSubtitles({ value, change }: { value: Assumption; change: (v: Assumption) => void }) {
  return (
    <label>
      WEB 字幕
      <select value={value} onChange={e => change(e.target.value as Assumption)}>
        <option value="hardsub_zh_hans">简中硬字幕</option>
        <option value="hardsub_zh_hant">繁中硬字幕</option>
        <option value="detect">实际检测</option>
      </select>
    </label>
  );
}

type Bangumi = { mikan_bangumi_id: string; title: string };
type Subgroup = { subgroup_id: string; name: string; updated_at: string };

export function WebSearch({ movie, title, disabled, reset, find }: {
  movie: boolean;
  title: string;
  disabled: boolean;
  reset: () => void;
  find: (options: SearchStart) => void;
}) {
  const [mikan, setMikan] = useState(!movie);
  const [name, setName] = useState(title);
  const [query, setQuery] = useState("");
  const [nyaa, setNyaa] = useState(movie);
  const [hits, setHits] = useState<Bangumi[]>([]);
  const [groups, setGroups] = useState<Subgroup[]>([]);
  const [bid, setBid] = useState("");
  const [sid, setSid] = useState("");
  const action = useAction();
  const busy = disabled || action.busy;

  async function loadGroups(id: string) {
    reset();
    setBid(id);
    setGroups([]);
    setSid("");
    const data = await api<{ items: Subgroup[] }>("/tracking/mikan/" + encodeURIComponent(id) + "/subgroups");
    if (!data.items.length) throw new Error("这部作品还没有字幕组发布。");
    setGroups(data.items);
  }

  async function lookup() {
    reset();
    setHits([]);
    setBid("");
    setGroups([]);
    setSid("");
    const data = await api<{ items: Bangumi[] }>("/tracking/mikan/search?q=" + encodeURIComponent(name.trim()));
    if (!data.items.length) throw new Error("蜜柑没有找到这部作品，换个片名试试。");
    setHits(data.items);
    if (data.items.length === 1) await loadGroups(data.items[0].mikan_bangumi_id);
  }

  return (
    <>
      <div className="release-switch" role="group" aria-label="WEB 片源">
        {[true, false].map(value => (
          <button key={String(value)} aria-pressed={mikan === value} disabled={busy}
            onClick={() => { if (value !== mikan) { setMikan(value); setSid(""); action.clear(); reset(); } }}>
            {value ? "Mikan 蜜柑" : "动漫花园"}
          </button>
        ))}
      </div>
      {mikan ? (
        <>
          <form className="release-search" onSubmit={e => {
            e.preventDefault();
            if (!busy && name.trim()) action.run(lookup);
          }}>
            <input aria-label={movie ? "搜索蜜柑电影" : "搜索蜜柑番剧"} placeholder={movie ? "输入电影名称" : "输入番剧名称"} value={name}
              disabled={busy} maxLength={200} onChange={e => {
                setName(e.target.value); setHits([]); setGroups([]); reset();
              }} />
            <button className="primary" disabled={busy || !name.trim()}>
              <Icon name="search" size={16} />{action.busy ? "读取中…" : "搜索蜜柑"}
            </button>
          </form>
          <Notice tone="error">{action.message}</Notice>
          {hits.length > 0 && (
            <div className="mikan-results" role="group" aria-label="蜜柑搜索结果">
              {hits.map(hit => (
                <button key={hit.mikan_bangumi_id} disabled={busy}
                  className={"mikan-chip" + (bid === hit.mikan_bangumi_id ? " chosen" : "")}
                  aria-pressed={bid === hit.mikan_bangumi_id}
                  onClick={() => action.run(() => loadGroups(hit.mikan_bangumi_id))}>
                  {hit.title}
                </button>
              ))}
            </div>
          )}
          {groups.length > 0 && (
            <div className="mikan-subgroup-list" role="group" aria-label="选择字幕组">
              {groups.map(group => (
                <button key={group.subgroup_id} disabled={busy}
                  className={"mikan-subgroup" + (sid === group.subgroup_id ? " chosen" : "")}
                  aria-pressed={sid === group.subgroup_id}
                  onClick={() => {
                    setSid(group.subgroup_id);
                    find({ target: "web", sources: ["mikan"], bangumi_id: bid, subgroup_id: group.subgroup_id });
                  }}>
                  <strong>{group.name}</strong>
                  <small>{group.updated_at || "查看全部发布"}</small>
                </button>
              ))}
            </div>
          )}
        </>
      ) : (
        <form className="release-search" onSubmit={e => {
          e.preventDefault();
          find({ target: "web", sources: nyaa ? ["dmhy", "nyaa"] : ["dmhy"], query });
        }}>
          <div className="release-sources">
            <label><input type="checkbox" checked={nyaa} disabled={busy}
              onChange={e => { setNyaa(e.target.checked); reset(); }} />同时搜 Nyaa</label>
          </div>
          <input aria-label="自定义搜索词" placeholder={movie ? "留空时自动使用片名和别名" : "留空时自动使用片名、季号和合集"} maxLength={200}
            value={query} disabled={busy} onChange={e => { setQuery(e.target.value); reset(); }} />
          <button className="primary" disabled={busy}><Icon name="search" size={16} />搜索片源</button>
        </form>
      )}
    </>
  );
}

function sourceInfo(item: ReleaseItem) {
  const url = item.origins[0].detail_url;
  const source = item.origins[0].source;
  return (
    <small>
      {[source === "nyaa" ? "Nyaa" : source === "dmhy" ? "动漫花园" : "蜜柑",
        item.group, item.resolution, bytes(item.size_bytes ?? undefined), item.published?.slice(0, 10),
        item.seeders != null && `做种 ${item.seeders}`].filter(Boolean).join(" · ")}
      {url && <> · <a className="link" href={url} target="_blank" rel="noreferrer">来源帖 ↗</a></>}
    </small>
  );
}

export function SkippedReleases({ items }: { items: ReleaseItem[] }) {
  if (!items.length) return null;
  return (
    <details>
      <summary>未匹配的发布 · {items.length}</summary>
      {items.map(item => <p key={item.id}>{item.title} · {item.skip_reason}</p>)}
    </details>
  );
}

export function WebMatches({ items, targets, occupied, disabled, assumption, change, choose, chosen,
  clear, submit, offset, setOffset }: {
  items: ReleaseItem[];
  targets: WebTarget[];
  occupied: Set<string>;
  disabled: boolean;
  assumption: Assumption;
  change: (v: Assumption) => void;
  choose: (item: ReleaseItem, button: HTMLButtonElement) => void;
  chosen?: string;
  clear: () => void;
  submit: (picks: WebPick[]) => void;
  offset: number;
  setOffset: (v: number) => void;
}) {
  const [group, setGroup] = useState("");
  const [resolution, setResolution] = useState("");
  const [include, setInclude] = useState("");
  const [exclude, setExclude] = useState("");
  const [overrides, setOverrides] = useState<Record<string, string>>({});
  const [omitted, setOmitted] = useState<Set<string>>(new Set());
  const groups = [...new Set(items.flatMap(item => item.groups))];
  const available = items.filter(item =>
    (!group || item.groups.includes(group)) && (!resolution || item.resolution === resolution) &&
    item.title.toLowerCase().includes(include.trim().toLowerCase()) &&
    (!exclude.trim() || !item.title.toLowerCase().includes(exclude.trim().toLowerCase())),
  );
  const matches = available.map((item): ReleaseItem => {
    if (!item.pack_options?.length) return item;
    const part = item.pack_options.find(p => p.first === offset + 1);
    return part ? { ...item, web_role: "pack", pack_part: part }
      : { ...item, web_role: null, skip_reason: "集号偏移与分段不符" };
  });
  const packs = matches.filter(item => item.web_role === "pack");
  const skipped = matches.filter(item => !item.web_role);
  const options = [...new Set(available.flatMap(item => item.pack_options?.map(p => p.first - 1) || []))];
  const episodes = new Map<number, ReleaseItem[]>();
  const numbers = new Set(targets.map(t => t.episode));
  for (const item of available) {
    if (item.web_role !== "episode" || item.raw_episode == null) continue;
    const number = item.raw_episode + (item.fixed_offset ?? offset);
    if (!numbers.has(number)) {
      skipped.push({ ...item, skip_reason: "偏移后超出目标范围" });
      continue;
    }
    const candidates = episodes.get(number) || [];
    candidates.push(item);
    episodes.set(number, candidates);
  }
  const picks: WebPick[] = [];
  const missing: string[] = [];
  const rows = targets.map(({ key, episode }) => {
    const options = (episodes.get(episode) || []).sort((a, b) => (b.revision || 1) - (a.revision || 1));
    const selected = options.find(o => o.id === overrides[key]) || options[0];
    const installed = occupied.has(key);
    const checked = !!selected && !installed && !omitted.has(key);
    if (!installed && !selected) missing.push(key);
    if (checked) picks.push({ target_key: key, release_id: selected.id, origin_id: selected.origins[0].id });
    return { key, selected, installed, checked, options };
  });

  function reset() {
    clear();
    setOverrides({});
    setOmitted(new Set());
  }

  return (
    <div className="web-matches">
      <div className="web-filters">
        {groups.length > 1 && <label>发布组
          <select value={group} onChange={e => { reset(); setGroup(e.target.value); }}>
            <option value="">全部发布组</option>
            {groups.map(name => <option key={name}>{name}</option>)}
          </select>
        </label>}
        <label>分辨率
          <select value={resolution} onChange={e => { reset(); setResolution(e.target.value); }}>
            <option value="">不限</option>
            {["2160p", "1080p", "720p", "480p"].map(res => <option key={res}>{res}</option>)}
          </select>
        </label>
        <label>标题包含<input value={include} placeholder="如 简体" onChange={e => { reset(); setInclude(e.target.value); }} /></label>
        <label>排除关键词<input value={exclude} placeholder="如 繁体" onChange={e => { reset(); setExclude(e.target.value); }} /></label>
        <label>集号偏移<input type="number" min={-999} max={999} value={offset}
          onChange={e => { reset(); setOffset(Number(e.target.value)); }} /></label>
      </div>
      {options.length > 0 && <div className="inline web-splits">
        <small>合集从 01 重新编号时，选择对应的起始集</small>
        {options.map(delta => <button key={delta} aria-pressed={offset === delta}
          onClick={() => { reset(); setOffset(delta); }}>从第 {delta + 1} 集开始</button>)}
      </div>}
      {offset !== 0 && <small>发布集号 {offset > 0 ? "+" : "−"} {Math.abs(offset)} = 片库集号。标题已指明分段时自动换算，不重复叠加。</small>}
      <div className="sectionline release-tools">
        <h3>WEB 整季包 <span>{packs.length}</span></h3>
        <a className="link" href="#web-episodes" onClick={e => {
          e.preventDefault();
          document.getElementById("web-episodes")?.scrollIntoView({ block: "start" });
        }}>查看散装单集 ↓</a>
      </div>
      {!packs.length && <Empty>没有匹配的整季包，可用下方单集补齐。</Empty>}
      {packs.map(item => (
        <article className={"pathrow release" + (chosen === item.id ? " is-chosen" : "")} key={item.id}>
          <div className="release-main">
            <strong>{item.title}</strong>
            {item.pack_part && <b className="web-range">{partLabel(item.pack_part)}</b>}
            {sourceInfo(item)}
            {item.pack_status === "review" && <small>下载时将核对文件清单</small>}
          </div>
          <button disabled={disabled} aria-pressed={chosen === item.id}
            onClick={e => choose(item, e.currentTarget)}>选择整季包</button>
        </article>
      ))}
      <section id="web-episodes" aria-label="散装单集">
        <div className="sectionline release-tools">
          <h3>散装单集 · {missing.length ? "已匹配" : "已配齐"} {targets.length - missing.length}/{targets.length} 集</h3>
          <div className="inline">
            <button className="textbtn" onClick={reset}>自动选齐</button>
            <button className="textbtn" onClick={() => setOmitted(new Set(targets.map(t => t.key)))}>清空</button>
          </div>
        </div>
        <Notice tone="warn">{missing.length ? "缺少 " + missing.join("、") : ""}</Notice>
        <small>优先选择修订版。请核对片名和字幕组，已入库或已提交的集会跳过。字幕设置适用于本片单的 WEB 版。</small>
        {rows.map(({ key, selected, installed, checked, options }) => (
          <div className="web-episode" key={key}>
            <label><input type="checkbox" checked={checked} disabled={disabled || installed || !selected}
              onChange={e => {
                const next = new Set(omitted);
                if (e.target.checked) next.delete(key); else next.add(key);
                setOmitted(next);
              }} />{key}</label>
            {installed ? <small>已入库或已提交</small> : !selected ? <small>暂无匹配</small> : (
              <div className="release-main">
                {options.length > 1 ? (
                  <select aria-label={key + " 候选"} value={selected.id}
                    onChange={e => setOverrides({ ...overrides, [key]: e.target.value })}>
                    {options.map(o => <option key={o.id} value={o.id}>{o.title}</option>)}
                  </select>
                ) : <strong>{selected.title}</strong>}
                {sourceInfo(selected)}
              </div>
            )}
          </div>
        ))}
        <div className="web-submit">
          <WebSubtitles value={assumption} change={change} />
          <button className="primary" disabled={disabled || !picks.length || !!chosen}
            onClick={() => submit(picks)}>用 qB 下载所选 {picks.length} 集</button>
        </div>
      </section>
      <SkippedReleases items={skipped} />
    </div>
  );
}
