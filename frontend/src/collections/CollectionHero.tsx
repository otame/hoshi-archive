import { Cover } from "../components/ui";
import { go } from "../lib/navigation";
import { ReadyBadge, ReadyMeter } from "../components/readiness";
import type { CollectionDetail, CollectionSibling } from "../api/types";
import { FavoriteButton } from "./FavoriteButton";
import type { FavoriteControls } from "./useCollectionFavorite";
import { orderName } from "./OrderDiff";
import { LifecycleBar } from "./detailParts";
import { DownloadActions, DownloadProgress, useBoostAvailability } from "./downloads";
import { collected, scopeName, scopeOf } from "./scope";
import {
  Counts,
  isSettled,
  settledLabel,
  SourceTierBadge,
  StatusPill,
  viaPlex,
} from "./status";

// 片单页横幅下面的那一块：海报、状态行和片单的操作，旁边是就绪情况和下载、字幕、入库的进度。
export function CollectionHero({
  collection: c,
  favorites,
  favoriteOnly,
  absorbed,
  poster,
  posterFallback,
  later,
  hasTrackingTab,
  changed: change,
}: {
  collection: CollectionDetail;
  favorites: FavoriteControls;
  favoriteOnly: boolean;
  absorbed: CollectionSibling[];
  poster?: string | null;
  posterFallback?: string | null;
  /** 这一季后面单独播出、还没开始收的那几集。 */
  later: Set<string>;
  hasTrackingTab: boolean;
  changed: () => void;
}) {
  const { boostable } = useBoostAvailability([c]);
  const member = { ...c, absorbed };
  return (
    <section className="hero collection-hero">
      <div className="cover">
        <Cover src={poster} fallback={posterFallback} alt={c.work.title} />
      </div>
      <div className="hero-body">
        <div className="hero-title">
          <div>
            <div className="hero-meta">
              {/* 这一页的片名在上面的横幅里（常常是一张标题图），就绪标记就带着字放在状态行开头。 */}
              {isSettled(c) && (
                <span className="ready-line">
                  <ReadyBadge plex={viaPlex(c)} quiet />
                  {settledLabel(c)}
                </span>
              )}
              <StatusPill collection={c} />
              <SourceTierBadge collection={c} />
              <FavoriteButton members={[member]} controls={favorites} />
              {/* 集数和集序是一组：放不下时整组换行，不会在行尾或行首挂一个分隔点 */}
              <span className="hero-facts">
                {/* 收的是哪一季写在集数前面：没有别的季可切换时，这里是唯一说明。 */}
                {(c.work.kind === "movie"
                  ? "电影"
                  : [scopeName(scopeOf(c)), collected(c.progress.total, later.size)]
                      .filter(Boolean)
                      .join(" · ")) +
                  " · " +
                  c.work.provider.toUpperCase() +
                  " " +
                  orderName(c.order)}
              </span>
            </div>
            {hasTrackingTab && <LifecycleBar lifecycle={c.lifecycle || "tracking"} />}
          </div>
          <DownloadActions
            collection={c}
            boostable={boostable(c)}
            changed={change}
            removed={(message) => go("/collections?" + (favoriteOnly ? "favorite=1&" : "") +
              "notice=" + encodeURIComponent(message))}
          />
        </div>
      </div>
      <div className="collection-progress">
        <div className="collection-ready">
          <ReadyMeter collection={c} link />
        </div>
        <Counts collection={c} />
        <DownloadProgress collection={c} />
      </div>
    </section>
  );
}
