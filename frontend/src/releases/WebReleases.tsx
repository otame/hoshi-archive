import { useState } from "react";
import type { PackPart, ReleaseItem, SearchStart, WebDownload, WebPick } from "../api/types";
import { Empty, Notice } from "../components/ui";
import { EpisodeMatchSelect } from "../components/EpisodeMatchSelect";
import { api } from "../api/client";
import { useAction } from "../api/load";
import { bytes } from "../lib/format";
import { SearchForm } from "./SearchForm";
import { DownloadMethod } from "./Cloud115";
import { sourceNames, type SearchSource } from "./releaseLabels";
import { manualOptions, matchEpisodes, validOffset, type WebTarget } from "./webEpisodes";
import "./tracking-panel.css";

export type Assumption = NonNullable<WebDownload["subtitle_assumption"]>;

export function WebOffset({ label, value, change }: {
  label: string;
  value: string;
  change: (value: string) => void;
}) {
  const valid = validOffset(value);
  return (
    <label>{label}
      <input type="number" aria-label={label} min={-999} max={999} required value={value}
        aria-invalid={!valid} onChange={e => change(e.target.value)} />
      {!valid && <small role="alert">请输入 -999 到 999 的整数</small>}
    </label>
  );
}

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
  const [sources, setSources] = useState<SearchSource[]>(["nyaa", "dmhy"]);
  const mikan = sources.includes("mikan");
  const [name, setName] = useState(title);
  const [query, setQuery] = useState("");
  const keyword = mikan && sources.length === 1 ? undefined : query;
  const [hits, setHits] = useState<Bangumi[]>([]);
  const [groups, setGroups] = useState<Subgroup[]>([]);
  const [bid, setBid] = useState("");
  const [sid, setSid] = useState("");
  const action = useAction();
  const busy = disabled || action.busy;
  const canLookup = !!name.trim() && (!hits.length || (!!bid && !groups.length));

  async function loadGroups(id: string) {
    reset();
    setBid(id);
    setGroups([]);
    setSid("");
    const data = await api<{ items: Subgroup[] }>("/tracking/mikan/" + encodeURIComponent(id) + "/subgroups");
    if (!data.items.length) throw new Error("这部作品还没有字幕组发布。");
    setGroups(data.items);
  }

  function resetMikan() {
    reset();
    action.clear();
    setHits([]);
    setBid("");
    setGroups([]);
    setSid("");
  }

  async function lookup() {
    resetMikan();
    const data = await api<{ items: Bangumi[] }>("/tracking/mikan/search?q=" + encodeURIComponent(name.trim()));
    if (!data.items.length) throw new Error("蜜柑没有找到这部作品，换个片名试试。");
    setHits(data.items);
    if (data.items.length === 1) await loadGroups(data.items[0].mikan_bangumi_id);
  }

  function submit(subgroupId = sid) {
    if (mikan && !subgroupId) {
      action.run(bid ? () => loadGroups(bid) : lookup);
      return;
    }
    find({
      target: "web", sources, query: keyword,
      ...(mikan && { bangumi_id: bid, subgroup_id: subgroupId }),
    });
  }

  function mikanHint() {
    if (action.busy) return bid ? "正在读取字幕组…" : "正在查找蜜柑作品…";
    if (!hits.length) return "先查找蜜柑作品，选好字幕组后自动搜索片源。";
    if (!bid) return "请选择蜜柑作品。";
    return "选中或切换字幕组后，自动搜索所有勾选的站点。";
  }

  return (
    <SearchForm
      sites={["nyaa", "dmhy", "mikan"]} sources={sources} setSources={setSources}
      query={keyword} setQuery={setQuery} disabled={busy} ready={!mikan || !!sid || canLookup}
      extraQuery={mikan && (
        <input aria-label={movie ? "搜索蜜柑电影" : "搜索蜜柑番剧"} placeholder="输入蜜柑作品名" value={name}
          disabled={busy} maxLength={200} onChange={e => {
            setName(e.target.value);
            resetMikan();
          }} />
      )}
      placeholder={mikan ? "其他站点的搜索词（选填）" : movie ? "留空时自动使用片名和别名" : "留空时自动使用片名、季号和合集"}
      discard={reset} submit={submit}
    >
      {mikan && (
        <section className="release-mikan" aria-label="蜜柑片源">
          {!action.message && <small className="muted" role="status">{mikanHint()}</small>}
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
                    submit(group.subgroup_id);
                  }}>
                  <strong>{group.name}</strong>
                  <small>{group.updated_at || "查看全部发布"}</small>
                </button>
              ))}
            </div>
          )}
        </section>
      )}
    </SearchForm>
  );
}

function sourceInfo(item: ReleaseItem) {
  const url = item.origins[0].detail_url;
  return (
    <small>
      {[item.sources.map(source => sourceNames[source]).join(" / "),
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

export function WebMatches({ items, targets, occupied, disabled, assumption, change, choose, chosen, connected,
  clear, submit, offset: offsetText, setOffset, entry }: {
  items: ReleaseItem[];
  targets: WebTarget[];
  /** 已经有着落的集，和占着它的是谁。 */
  occupied: ReadonlyMap<string, string>;
  disabled: boolean;
  assumption: Assumption;
  change: (v: Assumption) => void;
  choose: (item: ReleaseItem, button: HTMLButtonElement) => void;
  chosen?: string;
  connected: boolean;
  clear: () => void;
  submit: (picks: WebPick[], downloader: WebDownload["downloader"]) => void;
  offset: string;
  setOffset: (v: string) => void;
  /** 这次怎样入库。 */
  entry?: React.ReactNode;
}) {
  const [group, setGroup] = useState("");
  const [resolution, setResolution] = useState("");
  const [include, setInclude] = useState("");
  const [exclude, setExclude] = useState("");
  const [overrides, setOverrides] = useState<Record<string, string>>({});
  const [manual, setManual] = useState<Record<string, string>>({});
  const [adjust, setAdjust] = useState("");
  const [omitted, setOmitted] = useState<Set<string>>(new Set());
  const [useCloud, setUseCloud] = useState(false);
  const downloader = connected && useCloud ? "115" : "qb";
  const offset = Number(offsetText);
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
  const options = [...new Set(available.flatMap(item => item.pack_options?.map(p => p.first - 1) || []))];
  const { rows, picks, missing, skipped, singles, suggestion } =
    matchEpisodes(matches, targets, occupied, offset, manual, overrides, omitted);

  function changeOffset(value: string) {
    clear();
    setOverrides({});
    setOffset(value);
  }

  function toggle(key: string, checked: boolean) {
    const next = new Set(omitted);
    if (checked) next.delete(key); else next.add(key);
    setOmitted(next);
  }

  function reset() {
    clear();
    setOverrides({});
    setManual({});
    setAdjust("");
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
      </div>
      {options.length > 0 && <div className="inline web-splits">
        <small>合集从 01 重新编号时，选择对应的起始集</small>
        {options.map(delta => <button key={delta} aria-pressed={offset === delta}
          onClick={() => changeOffset(String(delta))}>从第 {delta + 1} 集开始</button>)}
      </div>}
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
        <div className="web-offset">
          <WebOffset label="集号偏移" value={offsetText} change={changeOffset} />
          {suggestion && suggestion.delta !== offset && (
            <button onClick={() => changeOffset(String(suggestion.delta))}>
              套用第 {suggestion.start} 集 → {suggestion.key}（{suggestion.delta > 0 ? "+" : ""}{suggestion.delta}）
            </button>
          )}
          {offsetText !== "0" && <button className="textbtn" onClick={() => changeOffset("0")}>归零</button>}
          <small>发布集号 + 偏移 = 片库集号。已识别的分段和手动指定的单集不叠加偏移。</small>
        </div>
        <Notice tone="warn">{missing.length ? "缺少 " + missing.join("、") : ""}</Notice>
        <small>优先选择修订版，已入库或已提交的集会跳过。集号对不上时，点「手动匹配」从筛选后的单集里选择。请核对片名和字幕组，字幕设置适用于本片单的 WEB 版。</small>
        {rows.map(({ key, episode, selected, installed, checked, options, pinned }) => (
          <div className="web-episode" key={key}>
            <label><input type="checkbox" checked={checked} disabled={disabled || installed || !selected}
              onChange={e => toggle(key, e.target.checked)} />{key}</label>
            {installed ? <small>{occupied.get(key)}</small> : (
              <div className="release-main">
                {adjust === key && (
                  <EpisodeMatchSelect episode={key} label="单集发布" choices={manual}
                    disabled={disabled} fallback="按集号自动匹配"
                    items={manualOptions(singles, episode)}
                    change={id => {
                      clear();
                      setManual({ ...manual, [key]: id });
                      if (id) toggle(key, true);
                    }} />
                )}
                {!selected ? <small>暂无匹配</small> : !pinned && adjust !== key && options.length > 1 ? (
                  <select aria-label={key + " 候选"} value={selected.id} disabled={disabled}
                    onChange={e => setOverrides({ ...overrides, [key]: e.target.value })}>
                    {options.map(o => <option key={o.id} value={o.id}>{o.title}</option>)}
                  </select>
                ) : <strong>{selected.title}</strong>}
                {pinned && <b className="web-range">已手动指定 · 第 {pinned.raw_episode} 集 → {key}</b>}
                {selected && sourceInfo(selected)}
              </div>
            )}
            {!installed && singles.length > 0 && (
              <button className="textbtn" disabled={disabled} aria-expanded={adjust === key}
                aria-label={(adjust === key ? "收起 " : "手动匹配 ") + key}
                onClick={() => setAdjust(adjust === key ? "" : key)}>
                {adjust === key ? "收起" : "手动匹配"}
              </button>
            )}
          </div>
        ))}
        <div className="web-submit">
          <WebSubtitles value={assumption} change={change} />
          {connected && <DownloadMethod value={useCloud} change={setUseCloud} hint="按集消耗配额" />}
          {entry}
          <button className="primary" disabled={disabled || !picks.length || !!chosen}
            onClick={() => submit(picks, downloader)}>用 {downloader === "115" ? "115" : "qB"} 下载所选 {picks.length} 集</button>
        </div>
        {connected && <small className="muted">{useCloud
          ? "每集单独提交一个 115 云下载任务。"
          : "提交后可在片单的「下载器任务」里多选公开单集，使用 115 加速。"}</small>}
      </section>
      <SkippedReleases items={[...matches.filter(item => !item.web_role), ...skipped]} />
    </div>
  );
}
