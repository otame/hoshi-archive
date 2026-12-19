import type { CollectionBase } from "../api/types";

// ---- 同一部作品的几张片单 ----
// 片单按季建（追更和洗版都只认单季），媒体库和 Plex 里却是一部剧一个文件夹。
// 海报墙照后者排：同一部作品的几张片单合成一张海报，点进去在片单页切换季。

/** 片单收的是哪几季（0 是特别篇）；只收一季时再说从第几集到第几集。 */
type Scope = { seasons: number[]; first: number | null; last: number | null };

export function scopeOf(c: CollectionBase): Scope {
  const seasons = new Set<number>();
  let first = Infinity;
  let last = -Infinity;
  for (const t of c.targets || []) {
    if (typeof t.season === "number") seasons.add(t.season);
    if (typeof t.episode === "number") {
      first = Math.min(first, t.episode);
      last = Math.max(last, t.episode);
    }
  }
  const one = seasons.size === 1 && first <= last;
  return {
    seasons: [...seasons].sort((a, b) => a - b),
    first: one ? first : null,
    last: one ? last : null,
  };
}

/** 按正片季说：「第 2 季」「第 1–3 季」「第 1、3 季」；只有特别篇时是「特别篇」，电影为空。 */
function seasonsName(seasons: number[]): string {
  const regular = seasons.filter((s) => s > 0);
  if (!regular.length) return seasons.length ? "特别篇" : "";
  const run = regular.every((s, i) => i === 0 || s === regular[i - 1] + 1);
  const text =
    regular.length === 1
      ? String(regular[0])
      : run
        ? regular[0] + "–" + regular[regular.length - 1]
        : regular.join("、");
  return `第 ${text} 季`;
}

/** 片单的叫法。只收了一季的后半段（分割放送、中途开始追）时带上集数：「第 1 季 13–24 集」。 */
export function scopeName(scope: Scope): string {
  const name = seasonsName(scope.seasons);
  if (!name || scope.first === null || scope.last === null || scope.first <= 1) return name;
  return scope.first === scope.last
    ? `${name} 第 ${scope.first} 集`
    : `${name} ${scope.first}–${scope.last} 集`;
}

/** 海报角标里放得下的写法：S2、S1–2、SP。 */
export function scopeMark(scope: Scope): string {
  const regular = scope.seasons.filter((s) => s > 0);
  if (!regular.length) return scope.seasons.length ? "SP" : "";
  return (
    "S" + (regular.length === 1 ? regular[0] : regular[0] + "–" + regular[regular.length - 1])
  );
}

/** 「12 集」「第 2 季 · 12 集」「2 季 · 25 集」「特别篇 · 2 集」「电影」。第 1 季是默认的，不写。 */
// 后面单独播出的那一段还没开始收时，写成「24/36 集」。
export function collected(total: number, later: number): string {
  return (later ? `${total - later}/${total}` : total) + " 集";
}

export function scaleOf(members: CollectionBase[]): string {
  if (members[0].work.kind === "movie") return "电影";
  const seasons = new Set<number>();
  let episodes = 0,
    later = 0;
  for (const c of members) {
    for (const season of scopeOf(c).seasons) seasons.add(season);
    episodes += c.progress.total || 0;
    later += c.report?.later?.length || 0;
  }
  const regular = [...seasons].filter((s) => s > 0);
  const name =
    regular.length > 1
      ? regular.length + " 季"
      : regular.length === 1 && regular[0] === 1
        ? ""
        : seasonsName([...seasons]);
  return [name, collected(episodes, later)].filter(Boolean).join(" · ");
}
