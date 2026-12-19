import React, { useEffect, useRef, useState } from "react";
import { Empty, Notice, Pill, Tone } from "../components/ui";
import { api, Data } from "../api/client";
import { useAction, useLoad } from "../api/load";
import { bytes, file64 } from "../lib/format";
import { go } from "../lib/navigation";
import { safeSessionGet, safeSessionRemove, safeSessionSet } from "../lib/session";
import { Icon } from "../components/icons";
import { Cloud115Transfer } from "./Cloud115";
import { foldedMatches, matchLabels } from "../lib/searchMatch";
import { partLabel, WebMatches, WebSearch, WebSubtitles, type Assumption, type WebTarget } from "./WebReleases";
import "./releases.css";
import { pollTimeout, usePollTick } from "../lib/polling";
import type {
  SearchMore,
  SearchStart,
  SeasonManifestConfirm,
  TransferBatch,
  TransferBoost,
  TransferRemoval,
  TransferReconcile,
  TransferSubmit,
  WebAccepted,
  WebDownload,
  WebPick,
  WorkSearchDownload,
} from "../api/types";

type SearchSource = NonNullable<SearchStart["sources"]>[number];
const searchSources: SearchSource[] = ["nyaa", "dmhy", "u2"];

const sourceNames: Record<string, string> = {
  nyaa: "Nyaa",
  dmhy: "动漫花园",
  mikan: "蜜柑",
  u2: "U2",
  manual: "手动导入",
};
const typeNames: Record<string, string> = {
  bdrip: "BDRip",
  remux: "BD Remux",
  disc: "原盘",
  web: "WEB / TV",
  unknown: "来源未标明",
};
const states: Record<string, string> = {
  queued: "待提交",
  submitting: "提交中",
  uncertain: "待核对",
  metadata: "等元数据",
  downloading: "下载中",
  paused_remote: "下载器已暂停",
  checking: "校验 / 搬移",
  waiting_files: "等文件",
  ready: "可整理",
  retiring: "正在清理源文件",
  retired: "已入库，源文件已清理",
  conflict: "来源冲突",
  rejected: "提交被拒",
  demo_manual: "仅记录",
  bound: "已绑定",
  blocked: "待处理",
  pack_review: "整季文件待核对",
  pack_incomplete: "正片未覆盖整季",
};

const stateTones: Record<string, Tone | "muted"> = {
  ready: "ok",
  retired: "ok",
  retiring: "ok",
  paused_remote: "muted",
  demo_manual: "muted",
  uncertain: "warn",
  conflict: "warn",
  blocked: "warn",
  pack_review: "warn",
  pack_incomplete: "warn",
  rejected: "error",
};
// 115 正在把文件交回 qB 的这几步不能打断。
const cloudLocked = ["installing", "checking", "restoring"];

/** 移除下错的下载：删掉 qB 里的任务和已经下载的文件，片单里不再列出它。 */
function RemoveTransfer({
  path,
  disabled,
  onRemoved,
}: {
  path: string;
  disabled: boolean;
  onRemoved: (message: string) => void;
}) {
  const action = useAction();
  return (
    <details>
      <summary>移除这个下载</summary>
      <p className="muted">
        从 qB 删除这个任务和已经下载的文件，片单里不再列出它。删掉的文件不能恢复；片库里已有的文件不受影响。
      </p>
      <Notice tone="error">{action.message}</Notice>
      <button
        type="button"
        className="danger"
        disabled={disabled || action.busy}
        onClick={() =>
          action.run(async () => {
            const done = await api(path, "DELETE");
            onRemoved(done.message);
          })
        }
      >
        删除任务和已下载的文件
      </button>
    </details>
  );
}

// An empty choice keeps the order in which the server recommends the packs.
const orders: Record<string, (a: Data, b: Data) => number> = {
  seeders: (a, b) => (b.seeders ?? -1) - (a.seeders ?? -1),
  large: (a, b) => (b.size_bytes ?? -1) - (a.size_bytes ?? -1),
  small: (a, b) => (a.size_bytes ?? Infinity) - (b.size_bytes ?? Infinity),
  newest: (a, b) => String(b.published || "").localeCompare(a.published || ""),
};

function ReleaseRow({ item: r, selected, disabled, choose }: {
  item: Data;
  selected: boolean;
  disabled: boolean;
  choose: (item: Data, button: HTMLButtonElement) => void;
}) {
  return (
    <article
      className={
        "pathrow release" + (selected ? " is-chosen" : "")
      }
    >
      <div className="release-main">
        <strong>{r.title}</strong>
        <div className="release-tags">
          {r.match_level && (
            <span className={`tag release-match is-${r.match_level}`}>{matchLabels[r.match_level]}</span>
          )}
          <span className="tag tag-type">
            {typeNames[r.type] || r.type}
          </span>
          {[
            r.group,
            r.resolution,
            r.codec,
            r.bit_depth && r.bit_depth + "bit",
            r.pack_part
              ? partLabel(r.pack_part)
              : r.pack_status === "season" && "整季包",
          ]
            .filter(Boolean)
            .map((t, idx) => (
              <span className="tag" key={idx + ":" + t}>
                {t}
              </span>
            ))}
        </div>
        <small>
          {[
            r.match_reason,
            r.coverage &&
              "预计覆盖 " +
                r.coverage +
                "（含 " +
                r.estimated_targets +
                " 个目标集）",
            r.pack_status === "review" && "将按文件清单核对集数",
            r.sources
              .map((s: string) => sourceNames[s] || s)
              .join(" / "),
            r.published?.slice(0, 10),
          ]
            .filter(Boolean)
            .join(" · ")}
        </small>
        {r.preference_matches?.length > 0 && (
          <small className="release-pref">
            <Icon name="check" size={13} />
            符合偏好：{r.preference_matches.join("、")}
          </small>
        )}
      </div>
      <dl className="release-numbers">
        <div>
          <dt>体积</dt>
          <dd>{bytes(r.size_bytes)}</dd>
        </div>
        <div className={r.seeders === 0 ? "is-low" : ""}>
          <dt>做种</dt>
          <dd>{r.seeders == null ? "未知" : r.seeders}</dd>
        </div>
      </dl>
      <button
        disabled={disabled}
        aria-pressed={selected}
        onClick={event => choose(r, event.currentTarget)}
      >
        选择发行包
      </button>
    </article>
  );
}

export default function Releases({
  collection,
  onChange,
  selection,
  initialWeb = false,
  multi = false,
}: {
  collection: Data;
  onChange?: () => void;
  selection?: Data;
  initialWeb?: boolean;
  multi?: boolean;
}) {
  const cid = collection.id,
    prefix = "/collections/" + cid;
  const targets: WebTarget[] = collection.targets || [];
  const canWeb = collection.work.kind === "tv" && collection.kind !== "tracking" && !multi &&
    !!targets[0]?.season && targets.every(t => t.season === targets[0].season);
  const [targetWeb, setTargetWeb] = useState(initialWeb);
  const web = canWeb && targetWeb;
  const [assumption, setAssumption] = useState<Assumption>(
    collection.decisions?.web_subtitle_assumption || "hardsub_zh_hans",
  );
  const [offset, setOffset] = useState(() => targets.length ? Math.max(0, Math.min(...targets.map(t => t.episode)) - 1) : 0);
  const [manualKey, setManualKey] = useState("");
  const restoreSearch = useRef(true);
  const [draftOccupied, setDraftOccupied] = useState<string[]>([]);
  const [sources, setSources] = useState<SearchSource[]>(
    selection ? ["nyaa", "dmhy"] : ["nyaa", "dmhy", "u2"],
  );
  const [query, setQuery] = useState("");
  const [filter, setFilter] = useState("bd");
  const [order, setOrder] = useState("");
  const [result, setResult] = useState<Data | null>(null);
  const [chosen, setChosen] = useState<Data | null>(null);
  const confirmation = useRef<HTMLElement>(null);
  const chosenButton = useRef<HTMLButtonElement | null>(null);
  const [origin, setOrigin] = useState("");
  const webPack = web || (canWeb && chosen?.web_role === "pack" &&
    chosen.origins.some((o: Data) => o.id === origin && o.source !== "u2"));
  const [useCloud, setUseCloud] = useState(false);
  const [manualCloud, setManualCloud] = useState(false);
  const connected = !!useLoad("/openlist").data?.connected;
  const [cloudTick, refreshCloud] = useState(0);
  const showCloud = !selection && (connected || collection.report?.transfers?.some((t: Data) => t.cloud));
  const cloudPoll = usePollTick(3500, { enabled: !!showCloud, restartOn: cid });
  const latest = useLoad(showCloud ? prefix + "/transfers" : "", cloudTick + cloudPoll);
  const [magnet, setMagnet] = useState("");
  const [torrent, setTorrent] = useState<File | null>(null);
  const torrentInput = useRef<HTMLInputElement>(null);
  const [receipt, setReceipt] = useState("");
  const [refreshError, setRefreshError] = useState("");
  const [pollAttempt, setPollAttempt] = useState(0);
  const pollFailures = useRef(0);
  const [bind, setBind] = useState<Record<string, string>>({});
  const [localTransfers, setLocalTransfers] = useState<Data[]>([]);
  // 刚移除的下载：片单报告要等后台重新整理才不再列出它，先在这里藏起来。
  const [removed, setRemoved] = useState<string[]>([]);
  const [picking, setPicking] = useState(false);
  const [picked, setPicked] = useState(new Set<string>());
  const [confirmIds, setConfirmIds] = useState<string[]>([]);
  const [batchNote, setBatchNote] = useState("");
  const batch = useAction();
  const action = useAction();
  const disabled =
    collection.cancelled ||
    (collection.state && collection.state !== "active") ||
    action.busy ||
    (selection && !selection.keys.length);

  useEffect(() => {
    if (!chosen) return;
    confirmation.current?.focus({ preventScroll: true });
    // The confirmation is docked over the list, so keep the chosen pack clear of it.
    chosenButton.current
      ?.closest(".release")
      ?.scrollIntoView({ block: "nearest" });
  }, [chosen]);

  // Keep a user's chosen origin and results while the parent polls the collection.
  useEffect(() => {
    if (selection) return;
    setResult(null);
    setChosen(null);
    setReceipt("");
    setQuery("");
    setLocalTransfers([]);
    setRemoved([]);
    setRefreshError("");
    pollFailures.current = 0;
    let active = true;
    api(prefix + "/transfers")
      .then((x) => active && setLocalTransfers(x.items))
      .catch((e) => active && setRefreshError(e.message));
    const previous = safeSessionGet("release-search:" + cid);
    if (previous)
      api("/searches/" + previous)
        .then((r) => active && restoreSearch.current && setResult(r))
        .catch(() => safeSessionRemove("release-search:" + cid));
    return () => {
      active = false;
    };
  }, [cid, prefix, selection]);

  useEffect(() => {
    if (!result || result.status !== "searching") return;
    let active = true;
    const delay =
      pollFailures.current > 0
        ? Math.min(5000, 1200 * pollFailures.current)
        : 900;
    const stop = pollTimeout(
      () =>
        api("/searches/" + result.id)
          .then((r) => {
            if (active) {
              pollFailures.current = 0;
              setResult(r);
              setRefreshError("");
            }
          })
          .catch((e) => {
            if (!active) return;
            pollFailures.current += 1;
            if (pollFailures.current <= 4) {
              setRefreshError("查询暂时中断，正在重试…（" + e.message + "）");
              setPollAttempt((n) => n + 1);
            } else {
              setRefreshError(e.message);
              setResult({ ...result, status: "interrupted" });
            }
          }),
      delay,
    );
    return () => {
      active = false;
      stop();
    };
  }, [result, pollAttempt]);

  function clearSearch() {
    restoreSearch.current = false;
    action.clear();
    setReceipt("");
    setChosen(null);
    setResult(null);
    setRefreshError("");
    pollFailures.current = 0;
  }

  async function find(search: SearchStart = { sources, query }) {
    clearSearch();
    // 从作品页进来时 selection 是选好的作品和集（同新建片单），再加上搜索条件。
    const r = await api(
      selection ? "/work-searches" : prefix + "/searches",
      "POST",
      { ...selection, ...search },
    );
    if (!selection && search.target !== "web") safeSessionSet("release-search:" + cid, r.id);
    if (selection && search.target === "web") {
      setDraftOccupied(r.occupied_keys || []);
      if (r.subtitle_assumption) setAssumption(r.subtitle_assumption);
    }
    setResult(r);
  }

  async function submitWeb(picks: WebPick[]) {
    const payload: WebDownload = {
      picks, episode_offset: offset, subtitle_assumption: assumption,
      downloader: !picks[0].target_key && connected && useCloud ? "115" : "qb",
      policy: selection?.policy,
    };
    if (!result) throw new Error("请先搜索 WEB 片源");
    const accepted = await api<WebAccepted>("/searches/" + result.id + "/web-download", "POST", payload);
    if (selection) {
      go("/collections/" + accepted.collection_id);
      return;
    }
    setChosen(null);
    const added = new Set(accepted.transfers.map(t => t.id));
    setLocalTransfers(old => [...old.filter(t => !added.has(t.id)), ...accepted.transfers]);
    setReceipt(picks[0].target_key ? `已提交 ${picks.length} 集，正在下载到剧集库` : "WEB 整季包已提交");
    onChange?.();
  }

  function choose(item: Data, button: HTMLButtonElement) {
    chosenButton.current = button;
    setChosen(item);
    setOrigin(item.origins[0].id);
    setUseCloud(false);
    setReceipt("");
    action.clear();
  }
  // 发给 /collections/{cid}/transfers，或从作品页发给 /work-searches/{id}/download。
  async function submit(payload: TransferSubmit & WorkSearchDownload) {
    if (webPack && payload.release_id && payload.origin_id)
      return submitWeb([{ release_id: payload.release_id, origin_id: payload.origin_id }]);
    if (web) {
      payload = { ...payload, subtitle_assumption: assumption, episode_offset: offset, ...(manualKey ? {
        role: "episode", target_keys: [manualKey],
      } : {}) };
    }
    // 选「115 云下载（仅公开种子）」本身就是确认公开。
    if (connected && manualCloud && payload.role !== "episode" && (payload.magnet || payload.torrent_base64))
      payload = { ...payload, downloader: "115", public_confirmed: true };
    if (selection && (payload.magnet || payload.torrent_base64)) {
      const accepted = await api("/work-transfers", "POST", { ...selection, ...payload });
      go("/collections/" + accepted.collection_id);
      return;
    }
    const draft = selection && result;
    const accepted = await api(draft ? "/work-searches/" + draft.id + "/download" : prefix + "/transfers", "POST", payload);
    if (draft) {
      go("/collections/" + accepted.collection_id);
      return;
    }
    setLocalTransfers((old) => [...old.filter((t) => t.id !== accepted.id), accepted]);
    setReceipt("下载任务已受理 · " + accepted.title);
    setChosen(null);
    if (payload.magnet)
      setMagnet((current) => current.trim() === payload.magnet ? "" : current);
    if (payload.torrent_base64 && torrentInput.current?.files?.[0] === torrent) {
      torrentInput.current.value = "";
      setTorrent(null);
    }
    onChange?.();
  }
  const candidates: Data[] = (result?.items || []).filter(
    (r: Data) =>
      filter === "all" ||
      (filter === "bd"
        ? ["bdrip", "remux"].includes(r.type)
        : r.type === filter),
  );
  const compare = orders[order];
  if (compare) candidates.sort(compare);
  const recommended = candidates.filter(r => !Object.hasOwn(foldedMatches, r.match_level));
  const renderRelease = (item: Data) => (
    <ReleaseRow key={item.id} item={item} selected={chosen?.id === item.id}
      disabled={!!disabled} choose={choose} />
  );
  const transfers = new Map<string, Data>();
  [...localTransfers, ...(collection.report?.transfers || [])].forEach((t) =>
    transfers.set(t.id, t),
  );
  for (const fresh of latest.data?.items || []) {
    const known = transfers.get(fresh.id);
    const status = ["pack_review", "pack_incomplete"].includes(known?.status) && fresh.cloud?.phase === "review"
      ? known?.status : fresh.status;
    if (fresh.cloud || known?.cloud || fresh.boostable || known?.boostable)
      transfers.set(fresh.id, { ...known, ...fresh, status, cloud: fresh.cloud });
  }
  for (const id of removed) transfers.delete(id);
  const occupied = new Set<string>((collection.report?.rows || []).filter((row: Data) => row.published).map((row: Data) => row.key));
  for (const key of draftOccupied) occupied.add(key);
  for (const task of transfers.values()) {
    if (!["rejected", "retired"].includes(task.status))
      for (const key of task.target_keys || []) occupied.add(key);
  }
  // 已经有文件入库的下载不给移除：入库后的源文件由清理流程处理。
  const published = new Set(
    (collection.report?.rows || [])
      .filter((r: Data) => r.published && r.transfer_id)
      .map((r: Data) => r.transfer_id),
  );
  const removable = (t: Data) =>
    !selection &&
    !["retiring", "retired"].includes(t.status) &&
    !published.has(t.id) &&
    !cloudLocked.includes(t.cloud?.phase);
  const detail = chosen?.origins.find((o: Data) => o.id === origin)?.detail_url;
  const tasks = [...transfers.values()];
  const selectable = tasks.filter(removable);
  const selected = selectable.filter(t => picked.has(t.id));
  const allPicked = !!selectable.length && selected.length === selectable.length;
  const toBoost = selected.filter(t => t.boostable).map(t => t.id);
  const busy = !!disabled || batch.busy;

  function selectMode(value: boolean) {
    setPicking(value);
    setPicked(new Set());
    setConfirmIds([]);
    batch.clear();
  }

  function finishBatch(note: string) {
    setBatchNote(note);
    selectMode(false);
    refreshCloud(n => n + 1);
    onChange?.();
  }

  async function boostSelected() {
    const result = await api<TransferBoost>(prefix + "/transfers/boost", "POST", { ids: toBoost } satisfies TransferBatch);
    const skipped = result.skipped.length ? `，跳过 ${result.skipped.length} 个，${result.skipped[0].reason}` : "";
    finishBatch(`已发起 115 加速 ${result.boosted} 个${skipped}`);
  }

  async function removeSelected() {
    const result = await api<TransferRemoval>(prefix + "/transfers/remove", "POST", { ids: confirmIds } satisfies TransferBatch);
    setRemoved(old => [...old, ...result.removed]);
    finishBatch(result.message);
  }

  return (
    <>
      <section className="panel releases">
        <div className="sectionline">
          <h2>{selection ? "搜索片源" : "搜索发行包"}</h2>
          {canWeb && (
            <div className="release-switch" role="group" aria-label="下载目标">
              {[false, true].map(value => (
                <button key={String(value)} aria-pressed={web === value} disabled={action.busy}
                  onClick={() => {
                    if (value === web) return;
                    clearSearch();
                    setTargetWeb(value);
                    setManualKey("");
                    setMagnet("");
                    setTorrent(null);
                    if (torrentInput.current) torrentInput.current.value = "";
                    setManualCloud(false);
                    setFilter("bd");
                  }}>{value ? "WEB 完结" : "BD 收藏"}</button>
              ))}
            </div>
          )}
        </div>
        {web ? (
          <>
            <p className="muted">整季包或散装单集直接入剧集库，不添加订阅。开启自动洗版后可原位换成 BD。</p>
            <WebSearch title={collection.work.title} disabled={!!disabled} reset={clearSearch}
              find={options => action.run(() => find(options))} />
          </>
        ) : (
        <form
          className="release-search"
          onSubmit={(e) => {
            e.preventDefault();
            action.run(find);
          }}
        >
          <div className="release-sources" role="group" aria-label="片源站点">
            {searchSources.map((name) => (
              <label key={name}>
                <input
                  type="checkbox"
                  checked={sources.includes(name)}
                  onChange={(e) => {
                    setChosen(null);
                    setResult(null);
                    setSources(
                      e.target.checked
                        ? [...sources, name]
                        : sources.filter((s) => s !== name),
                    );
                  }}
                />
                <span>{sourceNames[name]}</span>
              </label>
            ))}
          </div>
          <input
            aria-label="自定义搜索词"
            value={query}
            placeholder="搜索词，留空时自动使用片名和别名"
            onChange={(e) => {
              setQuery(e.target.value);
              setChosen(null);
              setResult(null);
            }}
          />
          <button className="primary" disabled={disabled || !sources.length}>
            <Icon name="search" size={16} />
            搜索片源
          </button>
        </form>
        )}
        <Notice
          tone={
            (!chosen && action.message) || refreshError ? "error" : "ok"
          }
        >
          {(!chosen && action.message) || refreshError || receipt}
        </Notice>
        {result?.status === "interrupted" && (
          <div className="actions">
            <button
              type="button"
              onClick={() => {
                pollFailures.current = 0;
                setRefreshError("");
                setResult({ ...result, status: "searching" });
              }}
            >
              重试查询
            </button>
          </div>
        )}
        {result && (
          <>
            <ul className="release-origins">
              {result.sources.map((s: Data) => (
                <li key={s.source}>
                  <b>{sourceNames[s.source]}</b>
                  <span>
                    {s.message}
                    {s.status === "config_required" && s.source === "u2" && (
                      <a href="#/settings?section=download&panel=prowlarr"> 前往设置</a>
                    )}
                    {s.queries?.length > 0 && (
                      <small>搜索词　{s.queries.join(" / ")}</small>
                    )}
                  </span>
                  {s.has_more && (
                    <button
                      className="textbtn"
                      disabled={disabled || s.status === "searching"}
                      onClick={() =>
                        action.run(async () =>
                          setResult(
                            await api(
                              "/searches/" + result.id + "/more",
                              "POST",
                              { source: s.source } satisfies SearchMore,
                            ),
                          ),
                        )
                      }
                    >
                      {["ok", "empty", "searching"].includes(s.status)
                        ? "载入更多"
                        : "重试此来源"}
                    </button>
                  )}
                </li>
              ))}
            </ul>
            {web ? (
              result.items.length > 0 ? (
                <WebMatches key={result.id} items={result.items} targets={targets} occupied={occupied}
                  disabled={!!disabled} assumption={assumption} change={setAssumption}
                  choose={choose} chosen={chosen?.id} clear={() => setChosen(null)}
                  submit={picks => action.run(() => submitWeb(picks))}
                  offset={offset} setOffset={setOffset} />
              ) : result.status === "done" && <Empty>没有可下载的发布，请换个字幕组或搜索词。</Empty>
            ) : (
            <>
            <div className="sectionline release-tools">
              <h3>
                发行包 <span>{recommended.length}{recommended.length !== candidates.length && ` / ${candidates.length}`}</span>
              </h3>
              <div className="inline">
                <label>
                  片源类型
                  <select
                    value={filter}
                    onChange={(e) => {
                      const next = e.target.value;
                      setFilter(next);
                      if (
                        chosen &&
                        next !== "all" &&
                        !(next === "bd"
                          ? ["bdrip", "remux"].includes(chosen.type)
                          : chosen.type === next)
                      ) {
                        setChosen(null);
                      }
                    }}
                  >
                    <option value="bd">蓝光压制 / Remux</option>
                    <option value="all">全部</option>
                    {Object.entries(typeNames).map(([k, v]) => (
                      <option value={k} key={k}>
                        {v}
                      </option>
                    ))}
                  </select>
                </label>
                <label>
                  发行包排序
                  <select
                    value={order}
                    onChange={(e) => setOrder(e.target.value)}
                  >
                    <option value="">推荐</option>
                    <option value="seeders">做种数</option>
                    <option value="large">体积从大到小</option>
                    <option value="small">体积从小到大</option>
                    <option value="newest">最近发布</option>
                  </select>
                </label>
              </div>
            </div>
            {candidates.length === 0 && filter === "bd" && result.items.some((r: Data) => r.type === "web") ? (
              <div className="inline">
                暂无符合条件的 BD，找到了 WEB 发行包。
                <button onClick={() => setFilter("web")}>查看 WEB 发行包</button>
              </div>
            ) : candidates.length === 0 && (
              <Empty>
                {result.status === "searching"
                  ? "正在搜索所选来源…"
                  : "当前范围内没有符合筛选条件的发行包。"}
              </Empty>
            )}
            {!recommended.some(r => r.match_level === "exact") && candidates.length > recommended.length && (
              <p className="muted release-match-note">
                {recommended.length ? "暂未找到高度匹配的发行包。" : "暂无可确认的发行包。"}
                另有 {candidates.length - recommended.length} 个结果，可展开核对。
              </p>
            )}
            {recommended.map(renderRelease)}
            {Object.entries(foldedMatches).map(([level, label]) => {
              const rows = candidates.filter(r => r.match_level === level);
              return rows.length > 0 && (
                <details className="release-fold" key={result.id + level}
                  onToggle={event => {
                    if (!event.currentTarget.open && chosen?.match_level === level) setChosen(null);
                  }}>
                  <summary>
                    {label}（{rows.length}）
                  </summary>
                  {rows.map(renderRelease)}
                </details>
              );
            })}
            </>
            )}
          </>
        )}
      </section>
      {(!selection || collection.work.kind === "tv") && (
        <section className="panel">
          <details>
            <summary>手动导入磁力或种子</summary>
            {web && <div className="inline import-row">
              <label>导入范围
                <select value={manualKey} onChange={e => { setManualKey(e.target.value); setManualCloud(false); }}>
                  <option value="">整季包</option>
                  {targets.map(t => <option key={t.key} value={t.key} disabled={occupied.has(t.key)}>单集 · {t.key}</option>)}
                </select>
              </label>
              <label>{manualKey ? "单集偏移" : "合集偏移"}<input type="number" min={-999} max={999} value={offset}
                onChange={e => { setChosen(null); setOffset(Number(e.target.value)); }} /></label>
              <WebSubtitles value={assumption} change={setAssumption} />
            </div>}
            {connected && !manualKey && <label className="inline import-row">
              下载方式
              <select value={manualCloud ? "115" : "qb"} onChange={e => setManualCloud(e.target.value === "115")}>
                <option value="qb">qBittorrent</option>
                <option value="115">115 云下载（仅公开种子）</option>
              </select>
            </label>}
            {selection && !web && <p className="muted">按上方选择的范围整理。获取文件清单后，片单会提示可追加的季度和特别篇。</p>}
            <div className="inline import-row">
              <label>
                磁力链接
                <input
                  type="text"
                  placeholder="magnet:?xt=…"
                  value={magnet}
                  onChange={(e) => {
                    setMagnet(e.target.value);
                  }}
                />
              </label>
              <button
                disabled={disabled || !magnet.trim()}
                onClick={() =>
                  action.run(() =>
                    submit({
                      magnet: magnet.trim(),
                    }),
                  )
                }
              >
                提交磁力
              </button>
            </div>
            <div className="inline import-row">
              <label>
                原始种子
                <input
                  type="file"
                  ref={torrentInput}
                  accept=".torrent,application/x-bittorrent"
                  onChange={(e) => {
                    setTorrent(e.target.files?.[0] || null);
                  }}
                />
              </label>
              <button
                disabled={disabled || !torrent}
                onClick={() =>
                  torrent &&
                  action.run(async () => {
                    if (torrent.size > 16 * 1024 * 1024)
                      throw new Error("种子最大为 16 MiB");
                    await submit({
                      torrent_base64: await file64(torrent),
                      filename: torrent.name,
                    });
                  })
                }
              >
                提交原始种子
              </button>
            </div>
          </details>
        </section>
      )}
      {(transfers.size > 0 || batchNote) && (
        <section className="panel" aria-label="下载器任务">
          <div className="sectionline">
            <h2>下载器任务</h2>
            {(!!selectable.length || picking) && <button type="button" aria-pressed={picking} disabled={busy}
              onClick={() => { selectMode(!picking); setBatchNote(""); }}>{picking ? "退出多选" : "多选"}</button>}
          </div>
          <Notice tone="info">{batchNote}</Notice>
          <Notice tone="error">{batch.message}</Notice>
          {picking && <div className="transfer-selection">
            {confirmIds.length ? <>
              <p>确认移除这 {confirmIds.length} 个下载？将删除星轨独占的 qB 任务和已下载的文件，无法恢复。共享任务只从本片单移除，不影响媒体库成品。</p>
              <div className="actions">
                <button disabled={batch.busy} onClick={() => setConfirmIds([])}>取消</button>
                <button className="danger" disabled={busy} onClick={() => batch.run(removeSelected)}>确认移除 {confirmIds.length} 个下载</button>
              </div>
            </> : <div className="actions">
              <span className="selection-count">已选 {selected.length} 个任务</span>
              <button disabled={busy || !selectable.length} onClick={() => setPicked(
                allPicked ? new Set() : new Set(selectable.map(t => t.id))
              )}>{allPicked ? "取消全选" : "全选"}</button>
              {connected && !!toBoost.length && <button disabled={busy}
                onClick={() => batch.run(boostSelected)}>115 加速所选（{toBoost.length} 个）</button>}
              <button className="danger" disabled={busy || !selected.length}
                onClick={() => setConfirmIds(selected.map(t => t.id))}>批量移除所选（{selected.length} 个）</button>
            </div>}
          </div>}
          {tasks.map((t) => (
            <div key={t.id} className="pathrow transfer">
              <div className="transfer-head">
                {picking && removable(t) && <input type="checkbox" aria-label={"选择下载 " + t.title}
                  checked={picked.has(t.id)} disabled={busy || !!confirmIds.length}
                  onChange={() => {
                    const next = new Set(picked);
                    if (next.has(t.id)) next.delete(t.id); else next.add(t.id);
                    setPicked(next);
                  }} />}
                <b>{t.title}</b>
                <Pill tone={stateTones[t.status] || "info"}>
                  {states[t.status] || t.status}
                </Pill>
              </div>
              {t.cloud?.kind !== "direct" && <div className="transfer-progress">
                <progress max={1} value={t.progress || 0} />
                <span>
                  {Math.round((t.progress || 0) * 100)}% ·{" "}
                  {sourceNames[t.source] || t.source}
                </span>
              </div>}
              {(t.cloud?.kind !== "direct" || t.cloud?.message !== t.message) && t.message && <small>{t.message}</small>}
              <Cloud115Transfer task={t} disabled={busy || picking} connected={connected}
                onAction={command => action.run(async () => {
                  await api(prefix + "/transfers/" + t.id + "/openlist", "POST", { action: command });
                  refreshCloud(n => n + 1);
                  onChange?.();
                })} />
              {t.status === "pack_review" && (
                <div>
                  <button disabled={disabled} onClick={() => action.run(async () => {
                    await api(prefix + "/transfers/" + t.id + "/confirm-season", "POST", {confirm_season_pack: true} satisfies SeasonManifestConfirm);
                    setReceipt("已确认整季覆盖，正在复核文件");
                    onChange?.();
                  })}>我已核对下载器文件清单，确认覆盖整季</button>
                </div>
              )}
              {t.status === "pack_incomplete" && (
                <p className="muted">
                  如果文件其实齐全，只是没有被识别，可在“目标集 → 修正文件与目标集的对应”中逐个指定集号，指定后会自动继续。
                </p>
              )}
              {t.status !== "retired" && t.status !== "retiring" && <small>
                {t.verified_keys?.length
                  ? "文件清单已核对覆盖 " + t.verified_keys.join("、")
                  : t.status === "ready"
                    ? "文件清单中暂无已核对的目标集"
                    : "等待可核对的文件清单"}
              </small>}
              {["conflict", "uncertain", "rejected"].includes(t.status) && (
                <details>
                  <summary>核对已有下载</summary>
                  <div className="inline">
                    <label>
                      下载器内的 infohash
                      <input
                        value={bind[t.id] || ""}
                        onChange={(e) =>
                          setBind({ ...bind, [t.id]: e.target.value })
                        }
                      />
                    </label>
                    <button
                      disabled={disabled || !bind[t.id]?.trim()}
                      onClick={() =>
                        action.run(async () => {
                          await api(
                            prefix + "/transfers/" + t.id + "/reconcile",
                            "POST",
                            { remote_hash: bind[t.id].trim().toLowerCase() } satisfies TransferReconcile,
                          );
                          onChange?.();
                        })
                      }
                    >
                      绑定现有任务
                    </button>
                    {t.status !== "conflict" && (
                      <button
                        disabled={disabled}
                        onClick={() =>
                          action.run(async () => {
                            await api(
                              prefix + "/transfers/" + t.id + "/reconcile",
                              "POST",
                              { confirm_resubmit: true } satisfies TransferReconcile,
                            );
                            onChange?.();
                          })
                        }
                      >
                        已核对无任务，重新提交
                      </button>
                    )}
                  </div>
                </details>
              )}
              {!picking && removable(t) && (
                <RemoveTransfer
                  path={prefix + "/transfers/" + t.id}
                  disabled={!!disabled}
                  onRemoved={(message) => {
                    setRemoved((ids) => [...ids, t.id]);
                    setReceipt("已移除下载 · " + t.title + "：" + message);
                    onChange?.();
                  }}
                />
              )}
            </div>
          ))}
        </section>
      )}
      {chosen && (
        <>
          <div className="dock-spacer" />
          <section
            className="dock release-dock"
            aria-label="确认发行包"
            tabIndex={-1}
            ref={confirmation}
          >
            <div className="release-dock-copy">
              <h3>确认整包下载 · {bytes(chosen.size_bytes)}</h3>
              {chosen.pack_part && <b className="web-range">{partLabel(chosen.pack_part)}</b>}
              <p title={chosen.title}>{chosen.title}</p>
              {["uncertain", "conflict"].includes(chosen.match_level) && (
                <small className="release-match-warning">{chosen.match_reason}，请确认后再下载</small>
              )}
              <Notice tone="error">{action.message}</Notice>
            </div>
            <div className="release-dock-actions">
              {webPack && <WebSubtitles value={assumption} change={setAssumption} />}
              <label>
                下载来源
                <select
                  value={origin}
                  onChange={(e) => { setOrigin(e.target.value); setUseCloud(false); }}
                >
                  {chosen.origins.map((o: Data) => (
                    <option key={o.id} value={o.id}>
                      {sourceNames[o.source]}
                    </option>
                  ))}
                </select>
              </label>
              {connected && chosen.origins.find((o: Data) => o.id === origin)?.source !== "u2" && (
                <label>
                  下载方式
                  <select value={useCloud ? "115" : "qb"} onChange={e => setUseCloud(e.target.value === "115")}>
                    <option value="qb">qBittorrent</option>
                    <option value="115">115 云下载（消耗配额）</option>
                  </select>
                </label>
              )}
              {detail && (
                <a
                  className="link"
                  target="_blank"
                  rel="noreferrer"
                  href={detail}
                >
                  查看来源帖 ↗
                </a>
              )}
              <button
                className="quiet"
                onClick={() => {
                  setChosen(null);
                  action.clear();
                  chosenButton.current?.focus();
                }}
              >
                返回比较
              </button>
              <button
                className="primary"
                disabled={disabled}
                onClick={() =>
                  action.run(() =>
                    submit({
                      release_id: chosen.id,
                      origin_id: origin,
                      ...(useCloud && connected ? { downloader: "115" as const } : {}),
                      idempotency_key: "release:" + chosen.id + ":" + origin + (useCloud && connected ? ":115" : ""),
                      ...(selection?.policy ? { policy: selection.policy } : {}),
                    }),
                  )
                }
              >
                确认下载
              </button>
            </div>
          </section>
        </>
      )}
    </>
  );
}
