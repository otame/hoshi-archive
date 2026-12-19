import { params } from "../lib/navigation";

// 作品页要读的几份数据。条目页认出作品时按同样的地址预取，作品页接着用。
export function workPaths(
  provider: string,
  kind: string,
  id: string,
  order: string,
  subject: string | null,
) {
  return {
    episodes:
      "/works/" +
      [provider, kind, id].join("/") +
      "/episodes?" +
      params({ order, subject_id: subject }),
    scopes: "/collections/scopes?" + params({ provider, kind, source_id: id, order }),
    // TMDB 剧集的剧集组，和这部作品惯用的集序（preferred_order）。
    groups: provider === "tmdb" && kind === "tv" ? "/works/tmdb/tv/" + id + "/episode-groups" : "",
  };
}
