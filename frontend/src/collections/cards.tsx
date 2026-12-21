import React from "react";
import { Cover, Tone } from "../components/ui";
import type { SourceTier } from "../lib/source";
import { warmCollection } from "../work/artwork";
import { ReadyBadge, ReadyMeter, scopePending } from "../components/readiness";
import type { CollectionBase } from "../api/types";
import { PosterBar, PosterFlag, PosterTileBody } from "../components/poster";
import { cloudView, DownloadActions, DownloadProgress } from "./downloads";
import { leadOf, tierOf, watchOf, type WorkGroup } from "./groups";
import { scaleOf, scopeMark, scopeName, scopeOf } from "./scope";
import { FavoriteButton } from "./FavoriteButton";
import type { FavoriteControls } from "./useCollectionFavorite";
import {
  downloadStatus,
  isSettled,
  settledFault,
  settledLabel,
  SourceTierBadge,
  StatusPill,
  statusTone,
  viaPlex,
} from "./status";

const tierMarks: Record<SourceTier, string> = {
  bd: "BD",
  web: "WEB",
  mixed: "BD/WEB",
  unknown: "",
};

// 海报墙上的一张：一部作品。海报、片名、年份和季数集数，右上角片源、右下角看到哪了。
// 还有没就绪的，在海报底部说明是哪一季卡在哪一步，正在下载的再画一条进度。
export const PosterCard = React.memo(function PosterCard({
  group,
  favorites,
  suffix,
  selecting,
  chosen,
  toggle,
  blocked,
  pickable,
}: {
  group: WorkGroup;
  favorites: FavoriteControls;
  suffix: string;
  selecting: boolean;
  chosen: boolean;
  // 多选时整部作品一起选：把这几张片单都选上或都去掉。
  toggle: (ids: string[], on: boolean) => void;
  // 多选时选不了的原因；空字符串表示可以选。
  blocked: string;
  pickable: (c: CollectionBase) => boolean;
}) {
  const members = group.members;
  const c = leadOf(members);
  const work = c.work;
  const several = members.length > 1;
  const settled = members.every(isSettled);
  // 几季合在一张海报上时，状态前面说明是哪一季的。
  const mark = several ? scopeMark(scopeOf(c)) : "";
  const season = several ? scopeName(scopeOf(c)) : "";
  // 正在用 115 下载或加速时，角标和进度条说的是 115 这一路走到哪了。
  const cloud = settled || scopePending(c) ? null : cloudView(c);
  const boosting = cloud && !cloud.failed ? cloud : null;
  const status = boosting ? boosting.label : downloadStatus(c);
  // 就绪的不贴状态，除非还挂着一件要人来看的事。
  const said = settled ? settledFault(c) : boosting ? boosting.short : status;
  const flag = said && mark ? mark + " · " + said : said;
  const p = c.download_progress;
  // 下载都完成以后（在等字幕、等下一集、等 Plex 扫描）进度一直是 100%，不再画。
  const percent = boosting
    ? boosting.percent === null
      ? null
      : Math.round(boosting.percent)
    : !settled && p?.count && !c.report?.complete && typeof p.fraction === "number" && p.fraction < 1
      ? Math.round(p.fraction * 100)
      : null;
  const tier = tierOf(members);
  const watch = watchOf(members);
  const facts = [work.year, scaleOf(members)].filter(Boolean).join(" · ");
  const body = (
    <PosterTileBody
      poster={work.poster}
      fallback={work.poster_fallback}
      overlay={
        <>
          {tier && tierMarks[tier] && (
            <span className={"source-pill source-pill-" + tier + " lib-tier"}>{tierMarks[tier]}</span>
          )}
          {flag && (
            <PosterFlag tone={settled ? "warn" : statusTone(c)} percent={percent}>
              {flag}
            </PosterFlag>
          )}
          {percent !== null && <PosterBar percent={percent} />}
          {watch?.chip && <span className="watch-chip lib-watch">{watch.chip}</span>}
        </>
      }
      title={work.title}
      sub={facts}
    />
  );
  const state = settled ? settledLabel(c) : [season, status].filter(Boolean).join(" ");
  const title = work.title + " · " + state;
  // 读屏时按「片名、年份集数、片源、状态」念，不照海报上各个角标的摆放顺序。
  const spoken = [
    work.title,
    facts,
    tier && tierMarks[tier],
    state + (!settled && percent !== null ? " " + percent + "%" : ""),
    watch?.text,
  ]
    .filter(Boolean)
    .join(" · ");
  if (selecting) {
    const able = !blocked;
    return (
      <label
        className={"poster-tile lib-card selecting" + (able ? "" : " unavailable")}
        title={able ? title : blocked}
      >
        <input
          type="checkbox"
          aria-label={`选择《${work.title}》`}
          disabled={!able}
          checked={able && chosen}
          onChange={() => toggle(members.filter(pickable).map((m) => m.id), !chosen)}
        />
        {body}
      </label>
    );
  }
  return (
    <div className="lib-card-wrap">
      <a
        className="poster-tile lib-card"
        href={"#/collections/" + c.id + suffix}
        title={title}
        aria-label={spoken}
        {...warmCollection(c.id, work)}
      >
        {body}
      </a>
      <FavoriteButton members={members} controls={favorites} poster />
    </div>
  );
});

export function CollectionCard({
  collection: c,
  favorites,
  suffix,
  boostable,
  changed,
  removed,
  notify,
  select,
}: {
  collection: CollectionBase;
  favorites: FavoriteControls;
  suffix: string;
  boostable: boolean;
  changed: () => void;
  removed: (message: string) => void;
  notify?: (text: string, tone: Tone) => void;
  select?: { chosen: boolean; toggle: () => void; blocked: string };
}) {
  return (
    <article
      className={
        "download-card" +
        (select ? " selecting" : "") +
        (select?.blocked ? " unavailable" : "")
      }
      {...warmCollection(c.id, c.work)}
    >
      {select && (
        <label className="card-select" title={select.blocked || undefined}>
          <input
            type="checkbox"
            aria-label={`选择《${c.work.title}》`}
            disabled={!!select.blocked}
            checked={!select.blocked && select.chosen}
            onChange={select.toggle}
          />
        </label>
      )}
      <div className="cover">
        <Cover src={c.work.poster} fallback={c.work.poster_fallback} alt="" />
      </div>
      <div className="download-card-title">
        <h2>
          <a href={"#/collections/" + c.id + suffix}>{c.work.title}</a>
          {isSettled(c) && <ReadyBadge plex={viaPlex(c)} label={settledLabel(c)} />}
        </h2>
        <small>
          {/* 列表里还是一季一行，所以每行都说清是哪一季。 */}
          {c.work.year} · {scaleOf([c])} · {c.work.provider.toUpperCase()}
        </small>
        <div className="collection-badges">
          <StatusPill collection={c} />
          <SourceTierBadge collection={c} />
          {!select && <FavoriteButton members={[c]} controls={favorites} />}
        </div>
      </div>
      <div className="download-card-state">
        {/* 列表里只说看到哪了；去 Plex 的入口留在作品详情页。 */}
        <ReadyMeter collection={c} />
        <DownloadProgress collection={c} />
      </div>
      {!select && (
        <DownloadActions
          collection={c}
          boostable={boostable}
          changed={changed}
          removed={removed}
          notify={notify}
        />
      )}
    </article>
  );
}
