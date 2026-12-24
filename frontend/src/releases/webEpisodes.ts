import type { ReleaseItem, WebPick } from "../api/types";

export type WebTarget = { key: string; episode: number; season: number };
type Single = ReleaseItem & { raw_episode: number };

export function validOffset(value: string) {
  const offset = Number(value);
  return value !== "" && Number.isInteger(offset) && Math.abs(offset) <= 999;
}

// 同一集的不同字幕、分辨率只算一次。整段编号完全吻合才给快捷选项，仍由用户决定是否应用。
function offsetSuggestion(singles: Single[], targets: WebTarget[]) {
  const raw = new Set(singles.filter(item => item.fixed_offset == null).map(item => item.raw_episode));
  if (!raw.size || raw.size !== targets.length) return;
  const first = targets.reduce((a, b) => a.episode < b.episode ? a : b);
  const start = Math.min(...raw);
  const delta = first.episode - start;
  if (delta && Math.abs(delta) <= 999 && targets.every(t => raw.has(t.episode - delta))) {
    return { start, key: first.key, delta };
  }
}

export function matchEpisodes(
  items: ReleaseItem[], targets: WebTarget[], occupied: Pick<ReadonlySet<string>, "has">, offset: number,
  manual: Record<string, string>, overrides: Record<string, string>, omitted: Set<string>,
) {
  const singles = items.filter((item): item is Single =>
    item.web_role === "episode" && item.raw_episode != null,
  );
  const byId = new Map(singles.map(item => [item.id, item]));
  // 先留出手动指定的发布，避免它在原集号下又被自动选中。
  const reserved = new Set(Object.values(manual));
  const episodes = new Map(targets.map(t => [t.episode, [] as Single[]]));
  const skipped: ReleaseItem[] = [];
  for (const item of singles) {
    if (reserved.has(item.id)) continue;
    const candidates = episodes.get(item.raw_episode + (item.fixed_offset ?? offset));
    if (candidates) candidates.push(item);
    else skipped.push({ ...item, skip_reason: "偏移后超出目标范围" });
  }
  const picks: WebPick[] = [];
  const missing: string[] = [];
  const rows = targets.map(({ key, episode }) => {
    const options = (episodes.get(episode) || []).sort((a, b) => (b.revision || 1) - (a.revision || 1));
    const pinned = byId.get(manual[key]);
    const selected = pinned || options.find(o => o.id === overrides[key]) || options[0];
    const installed = occupied.has(key);
    const checked = !!selected && !installed && !omitted.has(key);
    if (!installed && !selected) missing.push(key);
    if (checked) picks.push({
      target_key: key, release_id: selected.id, origin_id: selected.origins[0].id,
      ...(pinned && { episode_offset: episode - pinned.raw_episode }),
    });
    return { key, episode, selected, installed, checked, options, pinned };
  });
  return { rows, picks, missing, skipped, singles, suggestion: offsetSuggestion(singles, targets) };
}

export function manualOptions(singles: Single[], episode: number) {
  return singles.filter(item => item.fixed_offset == null
    ? Math.abs(episode - item.raw_episode) <= 999
    : episode === item.raw_episode + item.fixed_offset,
  ).sort((a, b) => a.raw_episode - b.raw_episode || (b.revision || 1) - (a.revision || 1))
    .map(item => ({ id: item.id, label: `第 ${item.raw_episode} 集 · ${item.title}` }));
}
