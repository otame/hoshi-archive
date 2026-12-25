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
import { isSettled, restingAs, settledFault } from "./status";
import { LibraryFilters } from "./LibraryFilters";
import { SelectionBar } from "./SelectionBar";
import { useLibraryFilters } from "./useLibraryFilters";
import { useLibrarySelection } from "./useLibrarySelection";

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

/** 列表迟迟没有更新时，说明看到的是什么时候的状态。 */
function StaleNote({ collected }: { collected?: string }) {
  const [late, setLate] = useState(false);
  useEffect(() => {
    setLate(false);
    if (!collected) return;
    const timer = window.setTimeout(() => setLate(true), 12_000);
    return () => window.clearTimeout(timer);
  }, [collected]);
  if (!late || !collected) return null;
  return (
    <Notice tone="warn">
      片库读取较慢，现在显示的是 {new Date(collected).toLocaleTimeString("zh-CN", { hour12: false })} 的状态，读到新的会自动更新。
    </Notice>
  );
}

export function Collections({ search }: { search: string }) {
  const [tick, T] = useState(0);
  const [receipt, setReceipt] = useState(
    () => new URLSearchParams(search).get("notice") || "",
  );
  const [receiptTone, setReceiptTone] = useState<Tone>("ok");
  const poll = usePollTick(3500);
  // keep：再次打开片库时先画出上次的结果，后台再刷新；导航上悬停时也会先去取（main.tsx）。
  const { data, error } = useLoad<CollectionList>("/collections", tick + poll, true);
  const listed = useSameItems(data?.items || none);
  // 已经并进 BD 片单的追更片单只是记录：片库里不单列，海报、列表、筛选和就绪都只算 BD 那张。
  // 要看它，在 BD 片单页的「记录」里点开。
  const all = useMemo(() => {
    const ids = new Set(listed.map((c) => c.id));
    const shown = listed.filter((c) => !c.merged_into || !ids.has(c.merged_into));
    return shown.length === listed.length ? listed : shown;
  }, [listed]);
  const reviews = all.filter(scopePending);
  const filters = useLibraryFilters(all);
  const { view, items, hasFilters, resetFilters } = filters;
  const selection = useLibrarySelection(items, view);
  const { selecting, selected, boostable, blocked, toggle, toggleWork } = selection;
  const works = useMemo(() => countWorks(all), [all]);
  // 海报墙按作品排：同一部作品的几季是一张海报（筛选之后只算筛出来的那几季）。
  const groups = useWorkGroups(items);
  // 未就绪的排在前面单独一栏：要留意、要处理的就是这几部。有一季没就绪，或者还挂着要人
  // 处理的事（换 BD 时旧版还在、照样能看），这部作品就算未就绪。
  const ready = (g: WorkGroup) => g.members.every((c) => isSettled(c) && !settledFault(c));
  // 点名要的集都到了、或者只剩没播出和等字幕组发布的，不用人处理，不和未就绪的混在一起。
  const shelfOf = (g: WorkGroup) => {
    if (ready(g)) return "已就绪";
    const open = g.members.filter((c) => !isSettled(c) || settledFault(c)).map(restingAs);
    if (open.some((rest) => !rest)) return "未就绪";
    return open.includes("topped") ? "本次已补齐" : "等待更新";
  };
  const sorted = ["未就绪", "本次已补齐", "等待更新", "已就绪"]
    .map((name) => ({ name, groups: groups.filter((g) => shelfOf(g) === name) }))
    .filter((shelf) => shelf.groups.length);
  const shelves = sorted.length > 1 ? sorted : [{ name: "", groups }];
  return (
    <>
      <Frame title="片库" tag={all.length ? `${works} 部作品` : undefined} />
      {all.length > 0 && (
        <LibraryFilters filters={filters} selection={selection} all={all} />
      )}
      <Notice tone={error ? "error" : receiptTone}>{error || receipt}</Notice>
      <StaleNote collected={data?.collected_at} />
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
              {shelf.groups.map((g) => (
                <PosterCard
                  key={g.key}
                  group={g}
                  selecting={selecting}
                  chosen={selecting && g.members.every((c) => selected.has(c.id))}
                  toggle={toggleWork}
                  blocked={blocked}
                />
              ))}
            </div>
          </section>
        ))
      ) : (
        <div className="download-list">
          {items.map((c) => (
            <CollectionCard
              key={c.id}
              collection={c}
              boostable={boostable(c)}
              select={
                selecting
                  ? {
                      chosen: selected.has(c.id),
                      toggle: () => toggle(c.id),
                      blocked,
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
