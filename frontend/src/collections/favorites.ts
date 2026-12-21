import type { CollectionBase, CollectionSibling, CollectionSummary } from "../api/types";

type Source = CollectionBase | CollectionSibling;
type Row = Source & { absorbed?: Source[] };

// 只在展示时挂上追更记录。原始片单、缓存和各行自己的收藏时间都保持独立。
export function withMergedFavorites<T extends CollectionSummary | CollectionSibling>(rows: T[]) {
  const merged = new Map<string, T[]>();
  for (const row of rows) {
    if (!row.merged_into) continue;
    const sources = merged.get(row.merged_into) || [];
    sources.push(row);
    merged.set(row.merged_into, sources);
  }
  if (!merged.size) return rows;
  return rows.map((row) => {
    const absorbed = merged.get(row.id);
    return absorbed ? { ...row, absorbed } : row;
  });
}

function latest(row: Row) {
  let stamp = row.favorited_at || "";
  for (const source of row.absorbed || []) {
    if (source.favorited_at && source.favorited_at > stamp) stamp = source.favorited_at;
  }
  return stamp;
}

export function isFavorited(row: Row) {
  return Boolean(latest(row));
}

// 归组时首次遇见的位置就是整部作品最新的收藏时间，组内仍按季排。
export function byFavorite(a: CollectionBase, b: CollectionBase) {
  return latest(b).localeCompare(latest(a)) ||
    b.created.localeCompare(a.created) || a.id.localeCompare(b.id);
}

export function favoriteSources(row: Row): Source[] {
  return [row, ...row.absorbed || []];
}

/** 无收藏时标记宿主，唯一收藏时只取消真实来源，多个来源留给选择浮层。 */
export function favoriteTarget(row: Row) {
  const marked = favoriteSources(row).filter((source) => source.favorited_at);
  if (marked.length > 1) return null;
  return marked[0] || row;
}
