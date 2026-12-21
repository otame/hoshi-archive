import { useEffect, useMemo, useState } from "react";
import { Empty, Frame, Notice, Tone } from "../components/ui";
import { useLoad } from "../api/load";
import { go } from "../lib/navigation";
import { Icon } from "../components/icons";
import { scopePending } from "../components/readiness";
import { usePollTick } from "../lib/polling";
import type { CollectionBase, CollectionList } from "../api/types";
import { CollectionCard, PosterCard } from "./cards";
import { countWorks, useSameItems, useWorkGroups, type WorkGroup } from "./groups";
import { isSettled, settledFault } from "./status";
import { LibraryFilters } from "./LibraryFilters";
import { SelectionBar } from "./SelectionBar";
import { useLibraryFilters } from "./useLibraryFilters";
import { useLibrarySelection } from "./useLibrarySelection";
import { withMergedFavorites } from "./favorites";
import { useCollectionFavorite } from "./useCollectionFavorite";

const none: CollectionList["items"] = [];

function ScopeReminder({ orders, suffix }: { orders: CollectionBase[]; suffix: string }) {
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
      <a href={"#/collections/" + first.id + suffix}>去核对</a>
      <button type="button" className="quiet toast-close" aria-label="关闭核对提醒" onClick={() => setShown(false)}>
        <Icon name="close" size={14} />
      </button>
    </div>
  );
}

export function Collections({ search, replaceSearch }: {
  search: string;
  replaceSearch: (search: string) => void;
}) {
  const [tick, T] = useState(0);
  const [receipt, setReceipt] = useState(
    () => new URLSearchParams(search).get("notice") || "",
  );
  const [receiptTone, setReceiptTone] = useState<Tone>("ok");
  const poll = usePollTick(3500);
  // keep：再次打开片库时先画出上次的结果，后台再刷新；导航上悬停时也会先去取（main.tsx）。
  const load = useLoad<CollectionList>("/collections", tick + poll, true);
  const { data, error } = load;
  const listed = useSameItems(data?.items || none);
  // 已经并进 BD 收藏片单的追更片单只是记录：片库里不单列，海报、列表、筛选和就绪都只算 BD 那张。
  // 要看它，在 BD 片单页的「记录」里点开。
  const all = useMemo(() => {
    const ids = new Set(listed.map((c) => c.id));
    return withMergedFavorites(listed).filter((c) => !c.merged_into || !ids.has(c.merged_into));
  }, [listed]);
  const reviews = all.filter(scopePending);
  const filters = useLibraryFilters(all, search, replaceSearch);
  const { view, items, hasFilters, favoriteOnly, onlyFavoriteFilter, resetFilters } = filters;
  const { controls, error: favoriteError, undo } = useCollectionFavorite(load, favoriteOnly);
  const suffix = favoriteOnly ? "?favorite=1" : "";
  const emptyFavorites = data && onlyFavoriteFilter && !items.length;
  const selection = useLibrarySelection(items, view);
  const { selecting, selected, boostable, pickable, blocked, toggle, toggleWork } = selection;
  const works = useMemo(() => countWorks(all), [all]);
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
      {(all.length > 0 || emptyFavorites) && (
        <LibraryFilters filters={filters} selection={selection} all={all} />
      )}
      <Notice tone={error ? "error" : receiptTone}>{error || receipt}</Notice>
      <Notice tone="error">{favoriteError}</Notice>
      {favoriteOnly && undo && (
        <Notice>
          已取消收藏《{undo.title}》
          <button
            type="button"
            className="textbtn"
            disabled={controls.busyIds.has(undo.id)}
            onClick={() => controls.setFavorite(undo.id, true, undo.title)}
          >
            撤销
          </button>
        </Notice>
      )}
      {!selecting && reviews.length > 0 && (
        <ScopeReminder key={reviews.map((c) => c.id + ":" + scopePending(c)).join(",")} orders={reviews} suffix={suffix} />
      )}
      {emptyFavorites && (
        <Empty>
          还没有收藏片单。点击片单上的收藏按钮即可标记，仅保存在本地片库，不会同步到 Bangumi。
          <button type="button" onClick={resetFilters}>查看全部片单</button>
        </Empty>
      )}
      {data && !all.length && !emptyFavorites && (
        <Empty>
          片库还是空的。在首页挑一部作品，订阅追更或整季下载后就能在这里查看进度。
          <button className="primary" onClick={() => go("/wall")}>
            去首页挑片
          </button>
        </Empty>
      )}
      {all.length > 0 && !items.length && !emptyFavorites && (
        <Empty>
          这里没有符合条件的片单。
          {hasFilters && (
            <button type="button" onClick={resetFilters}>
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
                    favorites={controls}
                    suffix={suffix}
                    selecting={selecting}
                    chosen={able && g.members.filter(pickable).every((c) => selected.has(c.id))}
                    toggle={toggleWork}
                    blocked={selecting && !able ? blocked : ""}
                    pickable={pickable}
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
              favorites={controls}
              suffix={suffix}
              boostable={boostable(c)}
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
        <SelectionBar
          selection={selection}
          items={items}
          setReceipt={setReceipt}
          setReceiptTone={setReceiptTone}
          setTick={T}
        />
      )}
    </>
  );
}
