import { useCallback, useEffect, useMemo, useState } from "react";
import { Empty, Frame, Notice, Tone } from "../components/ui";
import { api } from "../api/client";
import { useAction, useLoad } from "../api/load";
import { go } from "../lib/navigation";
import { Icon } from "../components/icons";
import { scopePending } from "../components/readiness";
import { usePollTick } from "../lib/polling";
import type { CloudBoostMany, CollectionBase, CollectionList } from "../api/types";
import { CollectionCard, PosterCard } from "./cards";
import { boostReceipt, canBoost, CleanupConfirm, hasSources } from "./downloads";
import {
  KIND_KEY,
  type KindFilter,
  kindFilters,
  kindOf,
  type LibraryView,
  matchesKindFilter,
  matchesSourceFilter,
  matchesWatchFilter,
  savedKind,
  savedView,
  type SourceFilter,
  sourceFilters,
  VIEW_KEY,
  type WatchFilter,
  watchFilters,
} from "./filters";
import { countWorks, useSameItems, useWorkGroups, type WorkGroup } from "./groups";
import { isSettled, settledFault } from "./status";

const none: CollectionList["items"] = [];

function ScopeReminder({ orders }: { orders: CollectionBase[] }) {
  const [shown, setShown] = useState(true);
  useEffect(() => {
    const timer = window.setTimeout(() => setShown(false), 10000);
    return () => window.clearTimeout(timer);
  }, []);
  if (!shown) return null;
  const first = orders[0];
  const count = orders.reduce((sum, c) => sum + scopePending(c), 0);
  return (
    <div className="toast notice notice-warn scope-reminder" role="alert">
      <Icon name="alert" size={16} />
      <span>{orders.length} 张片单有 {count} 个视频待核对</span>
      <a href={"#/collections/" + first.id}>去核对</a>
      <button type="button" className="quiet toast-close" aria-label="关闭核对提醒" onClick={() => setShown(false)}>
        <Icon name="close" size={14} />
      </button>
    </div>
  );
}

export function Collections() {
  const [tick, T] = useState(0);
  const [receipt, setReceipt] = useState(
    () => new URLSearchParams(location.hash.split("?")[1]).get("notice") || "",
  );
  const [receiptTone, setReceiptTone] = useState<Tone>("ok");
  const [watchFilter, setWatchFilter] = useState<WatchFilter>("all");
  const [sourceFilter, setSourceFilter] = useState<SourceFilter>("all");
  const [pickedKind, setPickedKind] = useState<KindFilter>(savedKind);
  const [name, setName] = useState("");
  const [selecting, setSelecting] = useState(false);
  const [selected, setSelected] = useState<Set<string>>(() => new Set());
  const [confirmBatch, setConfirmBatch] = useState(false);
  const boost = useAction();
  // 只在多选时去问 OpenList 连没连上：没连上就不提供 115 加速。
  const connected = !!useLoad(selecting ? "/openlist" : "").data?.connected;
  const poll = usePollTick(3500);
  // keep：再次打开片库时先画出上次的结果，后台再刷新；导航上悬停时也会先去取（main.tsx）。
  const { data, error } = useLoad<CollectionList>("/collections", tick + poll, true);
  const listed = useSameItems(data?.items || none);
  // 已经并进 BD 收藏片单的追更片单只是记录：片库里不单列，海报、列表、筛选和就绪都只算 BD 那张。
  // 要看它，在 BD 片单页的「记录」里点开。
  const all = useMemo(() => {
    const ids = new Set(listed.map((c) => c.id));
    const shown = listed.filter((c) => !c.merged_into || !ids.has(c.merged_into));
    return shown.length === listed.length ? listed : shown;
  }, [listed]);
  const reviews = all.filter(scopePending);
  const [view, setView] = useState<LibraryView>(savedView);
  function show(next: LibraryView) {
    setView(next);
    try {
      localStorage.setItem(VIEW_KEY, next);
    } catch {
      // 存不下也不要紧，只是下次打开回到海报墙。
    }
  }
  // 选过的类型和看法一样记在浏览器里：只想看番剧的人，下次打开还是只有番剧。
  function showKind(next: KindFilter) {
    setPickedKind(next);
    try {
      localStorage.setItem(KIND_KEY, next);
    } catch {
      // 存不下也不要紧，只是下次打开回到全部。
    }
  }
  // 片库里有哪几类。只有一类时不画这排按钮；记下的那一类已经没有片单时当作「全部」。
  const kinds = useMemo(() => new Set(all.map(kindOf)), [all]);
  const kindFilter: KindFilter =
    pickedKind !== "all" && kinds.has(pickedKind) ? pickedKind : "all";
  // 观看状态只有连上 Plex 才有。
  const watchKnown = all.some((c) => c.readiness?.watch);
  const needle = name.trim().toLowerCase();
  // useMemo：筛选条件和片单都没变时沿用同一批数组，下面按作品归组才不用每次重画都重来。
  const { kindCountBase, watchCountBase, sourceCountBase, items } = useMemo(() => {
    const searchMatched = all.filter(
      (c) =>
        !needle ||
        [c.work.title, c.work.original_title, ...(c.work.aliases || [])]
          .join("\n")
          .toLowerCase()
          .includes(needle),
    );
    // 每排按钮上的数字，是其余几排筛完之后、这一排各选项各有多少。
    const watched = searchMatched.filter((c) => matchesWatchFilter(c, watchFilter));
    const sourced = searchMatched.filter((c) => matchesSourceFilter(c, sourceFilter));
    const sourceCountBase = watched.filter((c) => matchesKindFilter(c, kindFilter));
    return {
      kindCountBase: watched.filter((c) => matchesSourceFilter(c, sourceFilter)),
      watchCountBase: sourced.filter((c) => matchesKindFilter(c, kindFilter)),
      sourceCountBase,
      items: sourceCountBase.filter((c) => matchesSourceFilter(c, sourceFilter)),
    };
  }, [all, needle, kindFilter, watchFilter, sourceFilter]);
  // 海报墙一部作品一张海报，列表一张片单一行：筛选按钮上的数字跟着当前的看法数。
  const tally = (list: CollectionBase[]) => (view === "posters" ? countWorks(list) : list.length);
  const works = useMemo(() => countWorks(all), [all]);
  const hasFilters =
    kindFilter !== "all" || watchFilter !== "all" || sourceFilter !== "all" || needle !== "";
  // Only orders that are on screen are acted on, so a filter change never hides a choice.
  // 多选后可以清理源文件，也可以交给 115 加速；两样都做不了的片单选不了。
  const boostable = (c: CollectionBase) => connected && canBoost(c);
  const pickable = (c: CollectionBase) => hasSources(c) || boostable(c);
  const blocked = connected
    ? "没有待清理的源文件，也没有可 115 加速的任务"
    : "没有已下载完成、待清理的任务";
  const selectable = items.filter(pickable);
  const picked = selectable.filter((c) => selected.has(c.id));
  const toClean = picked.filter(hasSources).map((c) => c.id);
  const toBoost = picked.filter(boostable).map((c) => c.id);
  const allChosen = selectable.length > 0 && picked.length === selectable.length;
  function stopSelecting() {
    setSelecting(false);
    setSelected(new Set());
    setConfirmBatch(false);
    boost.clear();
  }
  // useCallback：海报卡片靠它保持不变才能跳过重画。
  const toggle = useCallback((id: string) => {
    setConfirmBatch(false);
    setSelected((old) => {
      const next = new Set(old);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }, []);
  // 海报墙上整部作品一起选。
  const toggleWork = useCallback((ids: string[], on: boolean) => {
    setConfirmBatch(false);
    setSelected((old) => {
      const next = new Set(old);
      for (const id of ids) {
        if (on) next.add(id);
        else next.delete(id);
      }
      return next;
    });
  }, []);
  // 海报墙按作品排：同一部作品的几季是一张海报（筛选之后只算筛出来的那几季）。
  const groups = useWorkGroups(items);
  // 未就绪的排在前面单独一栏：要留意、要处理的就是这几部。有一季没就绪，或者还挂着要人
  // 处理的事（换 BD 时旧版还在、照样能看），这部作品就算未就绪。
  const ready = (g: WorkGroup) => g.members.every((c) => isSettled(c) && !settledFault(c));
  const pending = groups.filter((g) => !ready(g));
  const shelves: { name: string; groups: WorkGroup[] }[] =
    pending.length && pending.length < groups.length
      ? [
          { name: "未就绪", groups: pending },
          { name: "已就绪", groups: groups.filter(ready) },
        ]
      : [{ name: "", groups }];
  return (
    <>
      <Frame title="片库" tag={all.length ? `${works} 部作品` : undefined} />
      {all.length > 0 && (
        <div className="collections-filters">
          {kinds.size > 1 && (
            <div className="segments" role="group" aria-label="按类型筛选">
              {kindFilters
                .filter(([key]) => key === "all" || kinds.has(key))
                .map(([key, label]) => (
                  <button
                    key={key}
                    className={kindFilter === key ? "chosen" : ""}
                    aria-pressed={kindFilter === key}
                    onClick={() => showKind(key)}
                  >
                    {label}
                    <span className="count">
                      {tally(kindCountBase.filter((c) => matchesKindFilter(c, key)))}
                    </span>
                  </button>
                ))}
            </div>
          )}
          {watchKnown && (
            <div className="segments" role="group" aria-label="按观看进度筛选">
              {watchFilters.map(([key, label]) => (
                <button
                  key={key}
                  className={watchFilter === key ? "chosen" : ""}
                  aria-pressed={watchFilter === key}
                  onClick={() => setWatchFilter(key)}
                >
                  {label}
                  <span className="count">
                    {tally(watchCountBase.filter((c) => matchesWatchFilter(c, key)))}
                  </span>
                </button>
              ))}
            </div>
          )}
          <div className="segments" role="group" aria-label="按片源筛选">
            {sourceFilters.map(([key, label]) => (
              <button
                key={key}
                className={sourceFilter === key ? "chosen" : ""}
                aria-pressed={sourceFilter === key}
                onClick={() => setSourceFilter(key)}
              >
                {label}
                <span className="count">
                  {tally(sourceCountBase.filter((c) => matchesSourceFilter(c, key)))}
                </span>
              </button>
            ))}
          </div>
          {/* 多选和查找跟筛选放在同一行、靠右，和左边的分段控件上下对齐。 */}
          <div className="collections-tools">
            <div className="segments view-switch" role="group" aria-label="片库的看法">
              {(
                [
                  ["posters", "海报", "grid"],
                  ["list", "列表", "rows"],
                ] as const
              ).map(([key, label, icon]) => (
                <button
                  key={key}
                  type="button"
                  className={view === key ? "chosen" : ""}
                  aria-pressed={view === key}
                  aria-label={label}
                  title={label}
                  onClick={() => show(key)}
                >
                  <Icon name={icon} size={16} />
                </button>
              ))}
            </div>
            <button
              type="button"
              aria-pressed={selecting}
              onClick={() => (selecting ? stopSelecting() : setSelecting(true))}
            >
              <Icon name={selecting ? "close" : "check"} size={15} />
              {selecting ? "退出多选" : "多选"}
            </button>
            {(all.length > 6 || name.trim() !== "") && (
              <input
                type="search"
                className="collections-find"
                aria-label="按片名查找"
                placeholder="按片名查找"
                value={name}
                onChange={(e) => setName(e.target.value)}
              />
            )}
          </div>
        </div>
      )}
      <Notice tone={error ? "error" : receiptTone}>{error || receipt}</Notice>
      {!selecting && reviews.length > 0 && (
        <ScopeReminder key={reviews.map((c) => c.id + ":" + scopePending(c)).join(",")} orders={reviews} />
      )}
      {data && !all.length && (
        <Empty>
          片库还是空的。在首页挑一部作品，订阅追更或整季下载后就能在这里查看进度。
          <button className="primary" onClick={() => go("/wall")}>
            去首页挑片
          </button>
        </Empty>
      )}
      {all.length > 0 && !items.length && (
        <Empty>
          这里没有符合条件的片单。
          {hasFilters && (
            <button
              type="button"
              onClick={() => {
                showKind("all");
                setWatchFilter("all");
                setSourceFilter("all");
                setName("");
              }}
            >
              重置筛选
            </button>
          )}
        </Empty>
      )}
      {view === "posters" ? (
        shelves.map((shelf) => (
          <section
            key={shelf.name}
            className="lib-shelf"
            aria-label={shelf.name || "片库作品"}
          >
            {shelf.name && (
              <h2>
                {shelf.name}
                <small>{shelf.groups.length}</small>
              </h2>
            )}
            <div className="lib-posters">
              {shelf.groups.map((g) => {
                const able = selecting && g.members.some(pickable);
                return (
                  <PosterCard
                    key={g.key}
                    group={g}
                    selecting={selecting}
                    chosen={able && g.members.filter(pickable).every((c) => selected.has(c.id))}
                    toggle={toggleWork}
                    blocked={selecting && !able ? blocked : ""}
                    connected={connected}
                  />
                );
              })}
            </div>
          </section>
        ))
      ) : (
        <div className="download-list">
          {items.map((c) => (
            <CollectionCard
              key={c.id}
              collection={c}
              select={
                selecting
                  ? {
                      chosen: selected.has(c.id),
                      toggle: () => toggle(c.id),
                      blocked: pickable(c) ? "" : blocked,
                    }
                  : undefined
              }
              changed={() => T((v) => v + 1)}
              notify={(text, tone) => {
                setReceipt(text);
                setReceiptTone(tone);
              }}
              removed={(message) => {
                setReceipt(message);
                setReceiptTone("ok");
                T((v) => v + 1);
              }}
            />
          ))}
        </div>
      )}
      {selecting && (
        <div className="selection-bar" role="region" aria-label="多选">
          {confirmBatch && toClean.length > 0 ? (
            <CleanupConfirm
              ids={toClean}
              onClose={() => setConfirmBatch(false)}
              onDone={(text, tone) => {
                setReceipt(text);
                setReceiptTone(tone);
                stopSelecting();
                T((v) => v + 1);
              }}
            />
          ) : (
            <div className="actions">
              <span className="selection-count">
                {selectable.length
                  ? `已选 ${picked.length} 个片单`
                  : connected
                    ? "当前列表没有可清理或可加速的片单"
                    : "当前列表没有已下载完成、待清理的片单"}
              </span>
              <button
                type="button"
                disabled={!selectable.length}
                onClick={() =>
                  setSelected(
                    allChosen ? new Set() : new Set(selectable.map((c) => c.id)),
                  )
                }
              >
                {allChosen ? "取消全选" : "全选"}
              </button>
              {connected && (
                <button
                  type="button"
                  disabled={!toBoost.length || boost.busy}
                  title={picked.length && !toBoost.length ? "选中的片单没有可加速的下载任务" : undefined}
                  onClick={() =>
                    boost.run(async () => {
                      const result = await api("/cloud-boost", "POST", {
                        ids: toBoost,
                      } satisfies CloudBoostMany);
                      const receipt = boostReceipt(result);
                      setReceipt(receipt.text);
                      setReceiptTone(receipt.tone);
                      stopSelecting();
                      T((v) => v + 1);
                    })
                  }
                >
                  <Icon name="download" size={15} />
                  {boost.busy ? "正在提交…" : "115 加速"}
                </button>
              )}
              <button
                type="button"
                className="danger"
                disabled={!toClean.length}
                title={picked.length && !toClean.length ? "选中的片单没有已下载完成的任务" : undefined}
                onClick={() => setConfirmBatch(true)}
              >
                <Icon name="box" size={15} />
                清理源文件
              </button>
              <button type="button" className="quiet" onClick={stopSelecting}>
                取消
              </button>
              <Notice tone="error">{boost.message}</Notice>
            </div>
          )}
        </div>
      )}
    </>
  );
}
