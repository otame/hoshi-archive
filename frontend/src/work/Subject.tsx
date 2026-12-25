import { useEffect, useState } from "react";
import { Back, Backdrop, Cover, Empty, Notice, Pill } from "../components/ui";
import { api, Data } from "../api/client";
import { prefetch, useAction, useLoad } from "../api/load";
import { go, params } from "../lib/navigation";
import { DetailPlaceholder, prefetchArtwork } from "./artwork";
import { SourceTierControl } from "./SourceTierControl";
import { workPaths } from "./workPaths";

export function Subject({
  id,
  provider,
  review,
}: {
  id: string;
  provider: string;
  review: boolean;
}) {
  const [selectedProvider, setProvider] = useState(provider);
  const [order, setOrder] = useState("aired");
  const [tick, setTick] = useState(0);
  const [q, setSearch] = useState("");
  const [manual, setManual] = useState("");
  const [kind, setKind] = useState("tv");
  const [query, setQuery] = useState("");
  const [browsing, setBrowsing] = useState(review);
  // 自动跳转到作品页时跳过 /discovery/{id}，仅在确认停留在条目页（review 或多候选/未匹配）时加载。
  const s = useLoad(browsing ? "/discovery/" + id : "", tick);
  const matches = useLoad(
    "/discovery/" + id + "/matches?" + params({ provider: selectedProvider, order }) + query,
    tick,
  );
  const action = useAction();
  const v = s.data?.subject ?? s.data;
  const workPath = (m: Data) => {
    const targetProvider = m.work.provider || selectedProvider;
    const targetOrder = m.order || order;
    return (
      "/work/" +
      [targetProvider, m.work.kind, m.work.source_id].join("/") +
      "?" +
      params({
        subject: id,
        // 播出集序不写进网址：作品页按这部作品惯用的集序打开（可能是某个剧集组）。
        order: targetOrder === "aired" ? "" : targetOrder,
        keys: (["verified", "locked"].includes(m.status)
          ? m.keys || []
          : []
        ).join(","),
      })
    );
  };
  const items: Data[] = matches.data?.items || [];
  const matched = items.filter(
    (item: Data) =>
      ["verified", "locked"].includes(item.status) ||
      (item.status === "suggested" && item.identity_match),
  );
  // 只对上一部作品时直接去作品页，这一页本身不露面。
  const target: Data | null =
    !review &&
    !matches.loading &&
    !query &&
    !items.some((item: Data) => item.status === "review") &&
    matched.length === 1 &&
    matched[0].work?.provider === selectedProvider &&
    (matched[0].order || "aired") === order
      ? matched[0]
      : null;
  const destination = target && workPath(target);
  useEffect(() => {
    if (!matches.loading && !target) setBrowsing(true);
  }, [matches.loading, target]);
  useEffect(() => {
    if (!target) return;
    // 作品页要读的东西先要上，再原地换过去。
    const work = { ...target.work, provider: target.work.provider || selectedProvider };
    const targetOrder = target.order || order;
    const prefetchOrder =
      targetOrder === "aired" && work.provider === "tmdb" && work.kind === "tv"
        ? "preferred"
        : targetOrder;
    const paths = workPaths(
      work.provider,
      work.kind,
      String(work.source_id),
      prefetchOrder,
      id,
    );
    prefetch(paths.episodes);
    if (prefetchOrder !== "preferred") prefetch(paths.scopes);
    prefetchArtwork(work);
    location.replace("#" + destination);
  }, [target, destination, selectedProvider, order, id]);
  if (!browsing) return <DetailPlaceholder />;
  return (
    <>
      <Back href="/wall">返回首页</Back>
      <Notice tone="error">{s.error}</Notice>
      {v && (
        <section className="hero">
          <Backdrop src={v.poster} />
          <div className="cover">
            <Cover src={v.poster} alt={v.title} />
          </div>
          <div className="hero-body">
            <h1>{v.title}</h1>
            {v.original_title !== v.title && (
              <p className="muted">{v.original_title}</p>
            )}
            <div className="hero-meta">
              <Pill>{v.type}</Pill>
              <b className="score">★ {v.score ?? "暂无评分"}</b>
              <span>{Number(v.votes || 0).toLocaleString()} 人评分</span>
              <span>{v.date || "首播未定"}</span>
            </div>
            {v.summary && <p className="hero-overview">{v.summary}</p>}
            {v.url && (
              <a className="link" href={v.url} target="_blank" rel="noreferrer">
                Bangumi 条目 ↗
              </a>
            )}
            <SourceTierControl
              subjectId={id}
              initial={v.library_state}
              isMovie={v.type === "Movie"}
            />
            {v.library_state?.cross_entry && (
              <div className="notice notice-info" role="note" aria-label="独立短剧覆盖对照">
                <b>Plex 已有同名独立短剧：{v.library_state.cross_entry.standalone_title}</b>
                <p>
                  已有 {v.library_state.cross_entry.existing_count} /{" "}
                  {v.library_state.cross_entry.expected_count} 集
                  {v.library_state.cross_entry.title_date_matched > 0
                    ? `（标题与日期相符 ${v.library_state.cross_entry.title_date_matched} 集）`
                    : ""}
                  {v.library_state.cross_entry.missing_count > 0
                    ? `，尚有 ${v.library_state.cross_entry.missing_count} 集待核（${v.library_state.cross_entry.missing_episodes.join("、")}）`
                    : "，已全部覆盖"}
                  。保留原条目归类并共享覆盖状态。
                </p>
              </div>
            )}
            {!!v.library_state?.episode_renumbering?.length && (
              <div className="notice notice-warn" role="note" aria-label="单集集号变更对照">
                <b>检测到单集改号（禁止按旧集号自动覆盖或静默改名）</b>
                {v.library_state.episode_renumbering.map((r: Data, idx: number) => (
                  <p key={idx}>
                    Plex 现用 {r.plex_key} · 当前元数据源 {r.provider_key}（单集 ID{" "}
                    {r.provider_episode_id}）
                    {r.occupied_by_new_content &&
                      ` · 原 ${r.plex_key} 现由新内容（ID ${r.occupying_episode_id}，${r.occupying_date || "日期未定"}）占用`}
                  </p>
                ))}
              </div>
            )}
          </div>
        </section>
      )}
      <section className="panel">
        <div className="sectionline">
          <div>
            <h2>{matches.loading ? "正在匹配作品" : "选择对应作品"}</h2>
            <p className="muted">选出这部动画在作品库中的条目，再选季和片源。</p>
          </div>
          <div className="inline">
            <label>
              来源
              <select
                aria-label="来源"
                value={selectedProvider}
                onChange={(e) => {
                  setProvider(e.target.value);
                  setOrder("aired");
                  setQuery("");
                }}
              >
                <option value="tmdb">TMDB</option>
                <option value="tvdb">TVDB</option>
              </select>
            </label>
            <label>
              集序
              <select value={order} onChange={(e) => setOrder(e.target.value)}>
                <option value="aired">Aired</option>
                {selectedProvider === "tvdb" && <option value="dvd">DVD</option>}
              </select>
            </label>
          </div>
        </div>
        <Notice tone={matches.error || action.message ? "error" : "info"}>
          {matches.error ||
            action.message ||
            (matches.loading && "正在核对目标来源…")}
        </Notice>
        {!matches.loading &&
          matches.data?.items?.map((m: Data, i: number) => (
            <article
              className="match"
              key={[
                m.work.provider || selectedProvider,
                m.work.kind,
                m.work.source_id,
                m.order || order,
                (m.keys || []).join(","),
                i,
              ].join(":")}
            >
              <div className="match-copy">
                <h3>{m.work.title}</h3>
                <small>
                  {[
                    m.work.original_title,
                    m.work.year,
                    m.work.kind === "movie" ? "电影" : "剧集",
                    selectedProvider.toUpperCase() + " #" + m.work.source_id,
                  ]
                    .filter(Boolean)
                    .join(" · ")}
                </small>
                {m.work.aliases?.length > 0 && (
                  <small>别名　{m.work.aliases.join("、")}</small>
                )}
                <p>
                  {m.evidence
                    ?.map((e: unknown) =>
                      typeof e === "string" ? e : JSON.stringify(e),
                    )
                    .join(" · ")}
                </p>
                <small>
                  {m.keys?.length ? m.keys.join("、") : "尚需确认季和集段"}
                </small>
                {m.cross_entry && (
                  <div className="notice notice-info">
                    <b>独立短剧对照（保留原有归类）</b>
                    <p>
                      库内已有 {m.cross_entry.existing_count} / {m.cross_entry.expected_count} 集，
                      标题与日期相符 {m.cross_entry.title_date_matched} 集
                      {m.cross_entry.missing_count > 0
                        ? `，待核 ${m.cross_entry.missing_count} 集（${m.cross_entry.missing_episodes.join("、")}）`
                        : ""}
                    </p>
                  </div>
                )}
                {!!m.episode_renumbering?.length && (
                  <div className="notice notice-warn">
                    <b>单集 ID 改号对照（请先确认映射）</b>
                    {m.episode_renumbering.map((r: Data, idx: number) => (
                      <p key={idx}>
                        Plex 现用 {r.plex_key} → 当前 {r.provider_key}（单集 ID{" "}
                        {r.provider_episode_id}）
                        {r.occupied_by_new_content &&
                          `；现行 ${r.plex_key} 为单集 ID ${r.occupying_episode_id}（${r.occupying_title || "新内容"}，${r.occupying_date || "日期未定"}），禁止按旧号覆盖`}
                      </p>
                    ))}
                  </div>
                )}
                {m.scope_difference && (
                  <div className="notice notice-warn">
                    <b>对照范围有变更</b>
                    <p>原选择：{m.scope_difference.before.join("、")}</p>
                    {m.scope_difference.proposals.length ? (
                      m.scope_difference.proposals.map((s: Data, n: number) => (
                        <p key={n}>
                          新候选：{s.work.title} ·{" "}
                          {s.keys.join("、") || "仅确认到系列"}
                        </p>
                      ))
                    ) : (
                      <p>上游暂无可验证的新范围。</p>
                    )}
                  </div>
                )}
              </div>
              <div className="match-actions">
                <button className="primary" onClick={() => go(workPath(m))}>
                  选季与片源
                </button>
                <button
                  className="quiet"
                  disabled={action.busy}
                  onClick={() =>
                    action.run(async () => {
                      await api("/discovery/" + id + "/matches", "PUT", {
                        provider: selectedProvider,
                        kind: m.work.kind,
                        source_id: m.work.source_id,
                        order,
                        keys: m.keys || [],
                        action: "reject",
                      });
                      window.dispatchEvent(new Event("hoshi:tracking-changed"));
                      setTick((x) => x + 1);
                    })
                  }
                >
                  排除此候选
                </button>
              </div>
            </article>
          ))}
        {matches.data && !matches.loading && !matches.data.items?.length && (
          <Empty>暂无可核实的候选，可输入目标库 ID。</Empty>
        )}
        <details>
          <summary>按别名或目标 ID 查找</summary>
          <div className="inline">
            <label>
              别名
              <input value={q} onChange={(e) => setSearch(e.target.value)} />
            </label>
            <label>
              目标 ID
              <input value={manual} onChange={(e) => setManual(e.target.value)} />
            </label>
            <select
              aria-label="作品类型"
              value={kind}
              onChange={(e) => setKind(e.target.value)}
            >
              <option value="tv">剧集</option>
              <option value="movie">电影</option>
            </select>
            <button
              onClick={() => setQuery("&" + params({ q, source_id: manual, kind }))}
            >
              查找候选
            </button>
          </div>
        </details>
      </section>
    </>
  );
}
