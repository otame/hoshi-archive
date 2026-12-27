import { useEffect, useRef, useState } from "react";
import { Empty, Notice } from "../components/ui";
import { api, Data } from "../api/client";
import { useAction, useLoad } from "../api/load";
import { useOpenListConnected } from "../api/useOpenListConnected";
import { go } from "../lib/navigation";
import { safeSessionGet, safeSessionRemove, safeSessionSet } from "../lib/session";
import { WebMatches, WebSearch, type Assumption } from "./WebReleases";
import { validOffset, type WebTarget } from "./webEpisodes";
import "./releases.css";
import { pollTimeout, usePollTick } from "../lib/polling";
import type {
  PackCheck,
  SearchMore,
  SearchStart,
  TransferSubmit,
  WebAccepted,
  WebDownload,
  WebPick,
  WorkSearchDownload,
} from "../api/types";
import { cloudLocked, type SearchSource } from "./releaseLabels";
import { mergeTransfers, occupants, publishedTransfers } from "./transferModel";
import { useTransferBatch } from "./useTransferBatch";
import { SearchForm, SearchSources } from "./SearchForm";
import { ReleaseList } from "./ReleaseList";
import { BaiduImport } from "./BaiduImport";
import { ManualImport } from "./ManualImport";
import { TransferList } from "./TransferList";
import { ReleaseDock } from "./ReleaseDock";
import { EntryChoice, entryReceipt } from "./EntryChoice";
import { usePackScope } from "./PackRange";
import { isScoped, scopeBody, wholeScope, type PackScope } from "./packScope";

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
  const movie = collection.work.kind === "movie";
  const canWeb = collection.kind !== "tracking" && !multi && (movie
    ? targets.length === 1 && targets[0].key === "movie"
    : collection.work.kind === "tv" && targets[0]?.season != null && targets.every(t => t.season === targets[0].season));
  // 正片和特别篇一起选时没有 WEB 入口，说明为什么。
  const mixedSpecials = !!selection && !movie && !canWeb && targets.some(t => t.season === 0)
    && targets.some(t => t.season);
  const [targetWeb, setTargetWeb] = useState(!movie && initialWeb);
  const web = canWeb && targetWeb;
  const [assumption, setAssumption] = useState<Assumption>(
    collection.decisions?.web_subtitle_assumption || "hardsub_zh_hans",
  );
  // 保留输入中的空值，让用户可以先输入负号。
  const [offset, setOffset] = useState(() => String(!movie && targets[0]?.season
    ? Math.max(0, Math.min(...targets.map(t => t.episode)) - 1) : 0));
  const webOptions = { subtitle_assumption: assumption, ...(!movie && { episode_offset: Number(offset) }) };
  const [manualKey, setManualKey] = useState("");
  const restoreSearch = useRef(true);
  // 选中的发行包、手动导入的种子，各自收哪几集。
  const dockScope = usePackScope(), manualScope = usePackScope();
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
  // 自动入库的片单，只让这一次下载先预览；从作品页新建时，入库方式在那边选。
  const [previewOnce, setPreviewOnce] = useState(false);
  const policy = selection ? selection.policy : previewOnce ? { preview: true } : undefined;
  const connected = useOpenListConnected();
  const [localTransfers, setLocalTransfers] = useState<Data[]>([]);
  const [cloudTick, refreshCloud] = useState(0);
  const hasActiveCloud = !selection && Boolean(
    [...(collection.report?.transfers || []), ...localTransfers].some(
      (t: Data) => t.cloud && !["ready", "failed", "cancelled"].includes(t.cloud.phase),
    ),
  );
  const cloudPoll = usePollTick(3500, { enabled: hasActiveCloud, restartOn: cid });
  // 切到该标签页时由下方 effect 拉取一次 /transfers；之后仅在有活跃 115 云任务或显式操作后刷新。
  const latest = useLoad(
    !selection && (cloudPoll > 0 || cloudTick > 0) ? prefix + "/transfers" : "",
    cloudTick + cloudPoll,
  );
  const [magnet, setMagnet] = useState("");
  const [torrent, setTorrent] = useState<File | null>(null);
  const torrentInput = useRef<HTMLInputElement>(null);
  const [receipt, setReceipt] = useState("");
  const [refreshError, setRefreshError] = useState("");
  const [pollAttempt, setPollAttempt] = useState(0);
  const pollFailures = useRef(0);
  const [bind, setBind] = useState<Record<string, string>>({});
  // 刚移除的下载：片单报告要等后台重新整理才不再列出它，先在这里藏起来。
  const [removed, setRemoved] = useState<string[]>([]);
  const batchState = useTransferBatch({
    prefix,
    onRemoved: ids => setRemoved(old => [...old, ...ids]),
    onDone: () => {
      refreshCloud(n => n + 1);
      onChange?.();
    },
  });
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

  async function submitWeb(
    picks: WebPick[],
    downloader: WebDownload["downloader"] = "qb",
    files?: WebDownload["files"],
  ) {
    const payload: WebDownload = {
      picks, ...webOptions, downloader,
      policy,
      ...(files && { files }),
    };
    if (!result) throw new Error("请先搜索 WEB 片源");
    const accepted = await api<WebAccepted>("/searches/" + result.id + "/web-download", "POST", payload);
    if (selection) {
      go("/collections/" + accepted.collection_id);
      return;
    }
    setChosen(null);
    setPreviewOnce(false);
    const added = new Set(accepted.transfers.map(t => t.id));
    setLocalTransfers(old => [...old.filter(t => !added.has(t.id)), ...accepted.transfers]);
    refreshCloud(n => n + 1);
    setReceipt((movie ? "WEB 电影已提交" :
      picks[0].target_key ? `已提交 ${picks.length} 集，正在下载到剧集库` : "WEB 整季包已提交")
      + entryReceipt(accepted.entry));
    onChange?.();
  }

  function choose(item: Data, button: HTMLButtonElement) {
    chosenButton.current = button;
    setChosen(item);
    setOrigin(item.origins[0].id);
    setUseCloud(false);
    dockScope.reset(item.partial_keys
      ? { ...wholeScope, limited: true, keys: item.partial_keys } : wholeScope);
    setReceipt("");
    action.clear();
  }
  // 预检与正式提交按同一种下载方式计算整包或部分下载；手动选 115 即确认资源公开。
  const manualDownloader = connected && manualCloud
    ? { downloader: "115" as const, public_confirmed: true }
    : {};
  /** 下载之前取得种子，列出文件各是哪一集；不创建任务。 */
  function inspect(source: Pick<TransferSubmit, "release_id" | "origin_id" | "magnet" | "torrent_base64">) {
    const picked = !!source.release_id;
    const body = {
      ...source, ...scopeBody((picked ? dockScope : manualScope).scope),
      ...(picked ? (connected && useCloud && { downloader: "115" }) : manualDownloader),
      ...(!picked && web && {
        episode_offset: Number(offset), ...(manualKey && { target_keys: [manualKey] }),
      }),
    };
    return selection
      ? api<PackCheck>("/work-transfers/inspect", "POST", {
        ...selection, ...body, ...(picked && { search_id: result?.id }),
      })
      : api<PackCheck>(prefix + "/transfers/inspect", "POST", body);
  }
  // 发给 /collections/{cid}/transfers，或从作品页发给 /work-searches/{id}/download。
  function submit(payload: TransferSubmit & WorkSearchDownload) {
    const state = payload.release_id ? dockScope : manualScope;
    return state.attempt(() => send(payload, state.scope));
  }
  async function send(payload: TransferSubmit & WorkSearchDownload, scope: PackScope) {
    const scoped = isScoped(scope);
    // 请求标识只认种子来源；换过范围的提交不能被当成上一次的重放。
    if (scoped) payload = { ...payload, ...scopeBody(scope), idempotency_key: undefined };
    if (webPack && (movie || !scoped) && payload.release_id && payload.origin_id)
      return submitWeb([{ release_id: payload.release_id, origin_id: payload.origin_id }], payload.downloader, payload.files);
    if (web && !payload.release_id) {
      payload = { ...payload, ...webOptions, ...(manualKey ? {
        role: "episode", target_keys: [manualKey],
      } : {}) };
    }
    if (payload.magnet || payload.torrent_base64) payload = { ...payload, ...manualDownloader };
    if (selection && (payload.magnet || payload.torrent_base64)) {
      const accepted = await api("/work-transfers", "POST", { ...selection, ...payload });
      go("/collections/" + accepted.collection_id);
      return;
    }
    if (!selection && policy) payload = { ...payload, policy };
    const draft = selection && result;
    const accepted = await api(draft ? "/work-searches/" + draft.id + "/download" : prefix + "/transfers", "POST", payload);
    if (draft) {
      go("/collections/" + accepted.collection_id);
      return;
    }
    setLocalTransfers((old) => [...old.filter((t) => t.id !== accepted.id), accepted]);
    refreshCloud(n => n + 1);
    setReceipt("下载任务已受理 · " + accepted.title + entryReceipt(accepted.entry));
    setPreviewOnce(false);
    setChosen(null);
    if (!payload.release_id) manualScope.reset();
    if (payload.magnet)
      setMagnet((current) => current.trim() === payload.magnet ? "" : current);
    if (payload.torrent_base64 && torrentInput.current?.files?.[0] === torrent) {
      torrentInput.current.value = "";
      setTorrent(null);
    }
    onChange?.();
  }
  const transfers = mergeTransfers(
    localTransfers, collection.report?.transfers || [], latest.data?.items || [], removed,
  );
  const occupied = occupants(collection.report?.rows || [], draftOccupied, transfers.values());
  // 已经有文件入库的下载不给移除：入库后的源文件由清理流程处理。
  const published = publishedTransfers(collection.report?.rows || []);
  const removable = (t: Data) =>
    !selection &&
    !["retiring", "retired"].includes(t.status) &&
    !published.has(t.id) &&
    !cloudLocked.includes(t.cloud?.phase);

  const entry = !selection && collection.entry && (
    <EntryChoice entry={collection.entry} value={previewOnce} change={setPreviewOnce} disabled={!!disabled} />
  );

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
                    manualScope.reset();
                    setMagnet("");
                    setTorrent(null);
                    if (torrentInput.current) torrentInput.current.value = "";
                    setManualCloud(false);
                    setFilter("bd");
                  }}>{value ? (movie ? "WEB 电影" : "WEB 完结") : "BD 收藏"}</button>
              ))}
            </div>
          )}
        </div>
        {mixedSpecials && <p className="muted">
          WEB 完结一次只能下一季，或者只下特别篇。正片和特别篇一起选时，用 BD 收藏搜索同一个合集。
        </p>}
        {web ? (
          <>
            <p className="muted">{movie
              ? "下载 WEB 版正片到电影库，请核对片名和上映年份。"
              : "整季包或散装单集直接入剧集库，不添加订阅。开启自动洗版后可原位换成 BD。"}</p>
            <WebSearch movie={movie} title={collection.work.title} disabled={!!disabled} reset={clearSearch}
              find={options => action.run(() => find(options))} />
          </>
        ) : (
          <SearchForm sources={sources} setSources={setSources} query={query} setQuery={setQuery}
            disabled={!!disabled} submit={() => action.run(find)}
            discard={() => {
              setChosen(null);
              setResult(null);
            }} />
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
            <SearchSources result={result} disabled={!!disabled}
              more={source =>
                action.run(async () =>
                  setResult(
                    await api(
                      "/searches/" + result.id + "/more",
                      "POST",
                      { source } satisfies SearchMore,
                    ),
                  ),
                )
              } />
            {web && !movie ? (
              result.items.length > 0 ? (
                <WebMatches key={result.id} items={result.items} targets={targets} occupied={occupied}
                  disabled={!!disabled || !validOffset(offset)} assumption={assumption} change={setAssumption}
                  choose={choose} chosen={chosen?.id} clear={() => setChosen(null)}
                  connected={connected} submit={(picks, downloader) => action.run(() => submitWeb(picks, downloader))}
                  offset={offset} setOffset={setOffset} entry={entry} />
              ) : result.status === "done" && <Empty>没有可下载的发布，请换个字幕组或搜索词。</Empty>
            ) : (
              <ReleaseList result={result} movie={movie} filter={filter} setFilter={setFilter} order={order} setOrder={setOrder}
                chosen={chosen} setChosen={setChosen} disabled={!!disabled} choose={choose} />
            )}
          </>
        )}
      </section>
      {!selection && <BaiduImport prefix={prefix} disabled={!!disabled} />}
      {(!selection || !movie || web) && (
        <ManualImport web={web} movie={movie} draft={!!selection} targets={targets} occupied={occupied}
          manualKey={manualKey} setManualKey={setManualKey}
          offset={offset} setOffset={value => { setChosen(null); setOffset(value); }}
          assumption={assumption} setAssumption={setAssumption}
          connected={connected} manualCloud={manualCloud} setManualCloud={setManualCloud}
          magnet={magnet} setMagnet={setMagnet} torrent={torrent} setTorrent={setTorrent} torrentInput={torrentInput}
          disabled={!!disabled || (web && !validOffset(offset))} run={action.run} submit={submit} entry={entry}
          scope={manualScope} inspect={inspect} />
      )}
      {(transfers.size > 0 || batchState.batchNote) && (
        <TransferList tasks={[...transfers.values()]} targets={targets} occupied={occupied} removable={removable} prefix={prefix}
          connected={connected} disabled={!!disabled} batchState={batchState} bind={bind} setBind={setBind}
          run={action.run} refreshCloud={() => refreshCloud(n => n + 1)} onChange={onChange}
          setReceipt={setReceipt}
          onRemoved={(t, message) => {
            setRemoved((ids) => [...ids, t.id]);
            setReceipt("已移除下载 · " + t.title + "：" + message);
            onChange?.();
          }} />
      )}
      {chosen && (
        <ReleaseDock chosen={chosen} origin={origin} setOrigin={setOrigin} useCloud={useCloud} setUseCloud={setUseCloud}
          connected={connected} webPack={webPack} assumption={assumption} setAssumption={setAssumption}
          message={action.message} disabled={!!disabled} policy={selection?.policy} dockRef={confirmation}
          back={() => {
            setChosen(null);
            action.clear();
            chosenButton.current?.focus();
          }}
          run={action.run} submit={submit} entry={entry}
          range={{ state: dockScope, targets, occupied, inspect, fixed: movie }} />
      )}
    </>
  );
}
