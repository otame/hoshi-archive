import { params } from "../lib/navigation";
import type { Filters } from "./wallOptions";

// 这一屏向服务器要哪个地址。评分、人数填得不对时不发请求（query 为空），只给出 filterWarning；
// 每页张数还没量出来（pageSize 为 0）时也不发。
export function wallPaths({
  filters,
  airing,
  weekday,
  page,
  pageSize,
}: {
  filters: Filters;
  airing: boolean;
  weekday: number;
  page: number;
  pageSize: number;
}) {
  const scoreMin = filters.score_min.trim();
  const scoreMax = filters.score_max.trim();
  const votesMin = filters.votes_min.trim();
  const scoreMinNum = scoreMin === "" ? null : Number(scoreMin);
  const scoreMaxNum = scoreMax === "" ? null : Number(scoreMax);
  const votesMinNum = votesMin === "" ? null : Number(votesMin);
  const filterWarning =
    (scoreMinNum !== null && (!Number.isFinite(scoreMinNum) || scoreMinNum < 0 || scoreMinNum > 10)) ||
    (scoreMaxNum !== null && (!Number.isFinite(scoreMaxNum) || scoreMaxNum < 0 || scoreMaxNum > 10))
      ? "评分筛选需在 0 至 10 之间"
      : scoreMinNum !== null && scoreMaxNum !== null && scoreMinNum > scoreMaxNum
        ? "最低评分不能高于最高评分"
        : votesMinNum !== null && (!Number.isInteger(votesMinNum) || votesMinNum < 0)
          ? "最低评分人数需为非负整数"
          : "";
  function pagePath(n: number) {
    if (!pageSize || filterWarning) return "";
    if (!airing) return seasonPath(filters, n);
    return (
      "/discovery/airing?" +
      params({
        types: filters.types,
        region: filters.region,
        score_min: scoreMin,
        score_max: scoreMax,
        votes_min: votesMin,
        sort: filters.sort,
        downloaded: filters.downloaded,
        source_tier: filters.source_tier,
        favorite: filters.favorite,
        bangumi: filters.bangumi,
        weekday: weekday || "",
        limit: pageSize,
        page: n,
      })
    );
  }
  function seasonPath(f: Filters, n: number) {
    return (
      "/discovery?" +
      params({
        ...f,
        score_min: scoreMin,
        score_max: scoreMax,
        votes_min: votesMin,
        limit: pageSize,
        page: n,
      })
    );
  }
  return { filterWarning, query: pagePath(page), pagePath, seasonPath };
}
