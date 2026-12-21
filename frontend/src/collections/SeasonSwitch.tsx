import { warmCollection } from "../work/artwork";
import { Icon } from "../components/icons";
import type { CollectionBase, CollectionDetail, CollectionSibling } from "../api/types";
import { scopeName, scopeOf } from "./scope";
import { isFavorited, withMergedFavorites } from "./favorites";

// 同一部作品有几张片单时，片单页顶上的季切换。片库的海报墙把它们合成了一张海报，
// 进来以后靠这一排换季。叫法重了（同一季既有追更又有收藏）就在后面注明或编号。
export function siblingNames(siblings: (CollectionSibling | CollectionBase)[]): Map<string, string> {
  const base = siblings.map((s) => ({
    id: s.id,
    kind: s.kind,
    name:
      scopeName("seasons" in s ? {
        seasons: s.seasons,
        first: s.first_episode ?? null,
        last: s.last_episode ?? null,
      } : scopeOf(s)) || "电影",
  }));
  const names = new Map<string, string>();
  for (const item of base) {
    const same = base.filter((other) => other.name === item.name);
    // 同名的里面只有一张是追更，就管它叫「追更」；剩下的还重名再按先后编号。
    const tracking = same.filter((other) => other.kind === "tracking");
    const lone = tracking.length === 1 ? tracking[0] : null;
    const rest = same.filter((other) => other !== lone);
    names.set(
      item.id,
      item === lone && same.length > 1
        ? item.name + " · 追更"
        : rest.length > 1
          ? `${item.name}（${rest.indexOf(item) + 1}）`
          : item.name,
    );
  }
  return names;
}

/** 季切换里列出的片单。追更片单并进了 BD 收藏片单（merged_into）就不单列，
 *  两张算一页；正在看的就是那张追更片单（从「记录」点进来）时照列，好知道自己在哪。 */
export function listedSiblings(siblings: CollectionSibling[], current: string): CollectionSibling[] {
  return withMergedFavorites(siblings).filter((s) => !s.merged_into || s.id === current);
}

/** 片单页的主视觉按哪一季取：同一部剧有几张片单、这一张又只收一季时是那一季，否则是整部作品（null）。
 *  剧集组的季号不是 TMDB 的季号，那一季的海报对不上，用整部作品的。 */
export function ownSeason(
  kind: string,
  siblings: CollectionSibling[],
  seasons: number[],
  order: string,
): number | null {
  if (order.startsWith("group:")) return null;
  return kind === "tv" && siblings.length > 1 && seasons.length === 1 ? seasons[0] : null;
}

export function SeasonSwitch({
  current,
  siblings,
  work,
  favoriteOnly,
}: {
  current: string;
  siblings: CollectionSibling[];
  work: CollectionDetail["work"];
  favoriteOnly: boolean;
}) {
  if (siblings.length < 2) return null;
  const names = siblingNames(siblings);
  return (
    <nav className="segments season-switch" aria-label="这部作品的片单">
      {siblings.map((s) => (
        <a
          key={s.id}
          className={s.id === current ? "chosen" : ""}
          aria-current={s.id === current ? "page" : undefined}
          href={"#/collections/" + s.id + (s.merged_into
            ? "?record=1" + (favoriteOnly ? "&favorite=1" : "")
            : favoriteOnly ? "?favorite=1" : "")}
          // 悬停时先去取那一季的主视觉：点过去时海报和横幅多半已经到了。
          {...(s.id === current
            ? {}
            : warmCollection(s.id, {
                provider: work.provider,
                kind: work.kind,
                source_id: work.source_id,
                season: ownSeason(work.kind, siblings, s.seasons, s.order),
              }))}
        >
          {names.get(s.id)}
          {isFavorited(s) && (
            <span className="favorite-mark" role="img" aria-label="已收藏">
              <Icon name="bookmark" size={14} filled />
            </span>
          )}
        </a>
      ))}
    </nav>
  );
}
