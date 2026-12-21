export const readiness = (
  done: boolean,
  watch: "watched" | "watching" | "unwatched" | null,
  stage = "ready",
) => ({
  done,
  total: 12,
  ready: done ? 12 : 0,
  settled: done ? 12 : 0,
  stages: done ? { ready: 12 } : { [stage]: 12 },
  plex: watch ? "listed" : "off",
  watch: watch
    ? {
        state: watch,
        watched: watch === "watched" ? 12 : watch === "watching" ? 5 : 0,
        available: 12,
        next: null,
        last_viewed: 0,
      }
    : null,
  open_url: "",
  episodes: [],
});

// 列表接口只带片单摘要，不含逐集的 report.rows。
export const order = (id: string, title: string, overrides: Record<string, unknown>) => ({
  id,
  created: "2026-10-01T00:00:00Z",
  updated: "2026-10-01T00:00:00Z",
  favorited_at: null as string | null,
  library_root: "/tv",
  failure: null,
  state: "active",
  control_note: "",
  cancelled: false,
  kind: "archive",
  lifecycle: "archived",
  order: "aired",
  work: { provider: "tmdb", kind: "tv", source_id: id, title, original_title: title, year: "2026" },
  targets: [{ key: "S01E01", season: 1, episode: 1, title: "Ep 1" }],
  policy: {},
  decisions: {},
  report: { complete: true, issues: [] },
  progress: { total: 12, downloaded: 12, subtitled: 12, published: 12, waived: 0 },
  download_progress: {
    count: 1,
    known: 1,
    finished: 1,
    completed_bytes: 100,
    total_bytes: 100,
    fraction: 1,
    statuses: ["ready"],
  },
  subscription: null,
  source_tier: "bd",
  awaiting_preview: false,
  ...overrides,
});
