import React, { useEffect, useState } from "react";
import {
  api,
  Back,
  Backdrop,
  Cover,
  Data,
  Empty,
  go,
  Notice,
  params,
  Pill,
  sourceReasonLabel,
  SubjectLibraryState,
  useAction,
  useLoad,
} from "./ui";
import type { SourceTierOverride } from "./api/types";

import Releases from "./Releases";
import SubscribePanel from "./SubscribePanel";
import { invalidateWallPages } from "./Wall";
import { useTitleArt } from "./artwork";
import "./work.css";
export { Wall } from "./Wall";
export { SearchBar, SearchResults } from "./Search";

function tierTagText(tier?: string | null): string {
  if (tier === "bd") return "BD";
  if (tier === "web") return "WEB";
  if (tier === "mixed") return "BD/WEB";
  return "待确认";
}

function SourceTierControl({
  subjectId,
  initial,
  isMovie = false,
  scopeLabel,
  scopeMismatch = false,
  onUpdated,
}: {
  subjectId: string | number;
  initial?: SubjectLibraryState | null;
  isMovie?: boolean;
  scopeLabel?: string;
  scopeMismatch?: boolean;
  onUpdated?: (updated: SubjectLibraryState) => void;
}) {
  const [state, setState] = useState<SubjectLibraryState | null>(initial ?? null);
  const action = useAction();
  const reqSeq = React.useRef(0);
  const aliveRef = React.useRef(true);
  useEffect(() => {
    aliveRef.current = true;
    return () => {
      aliveRef.current = false;
    };
  }, []);
  useEffect(() => {
    setState(initial ?? null);
  }, [initial, subjectId]);

  // Cold-start Plex sync: poll briefly so newly synced library state appears automatically.
  useEffect(() => {
    if (!state?.plex_syncing) return;
    let active = true;
    const timer = window.setTimeout(async () => {
      try {
        const fresh = await api(`/discovery/${subjectId}`);
        const libState: SubjectLibraryState | undefined = fresh?.library_state;
        if (active && aliveRef.current && libState) {
          setState(libState);
          onUpdated?.(libState);
        }
      } catch {
        // 这次刷新失败就保持现有状态，不打扰用户。
      }
    }, 1500);
    return () => {
      active = false;
      clearTimeout(timer);
    };
  }, [state?.plex_syncing, subjectId]);

  if (!state) return null;
  if (!state.in_library && !state.library_source_override) {
    if (state.plex_syncing) {
      return (
        <div className="work-source-bar" aria-label="已入库片源标注">
          <div className="work-source-info">
            <span className="work-source-pill work-source-pill-unknown">同步中</span>
            <span className="work-source-meta">正在读取 Plex 媒体库片源状态…</span>
          </div>
        </div>
      );
    }
    return null;
  }

  const effective = state.library_source || "unknown";
  const currentChoice: "auto" | "bd" | "web" =
    state.library_source_override === "bd" || state.library_source_override === "web"
      ? state.library_source_override
      : "auto";
  const reason = sourceReasonLabel(state.library_source_reason);
  const autoTag =
    state.library_source_override && state.library_source_auto
      ? `自动识别：${tierTagText(state.library_source_auto)}`
      : "";
  const presence = state.plex_downloaded
    ? isMovie || !state.plex_count
      ? "Plex 已入库"
      : `Plex 在库 ${state.plex_count} 集`
    : state.in_library
      ? "本地片库已入库"
      : "当前未在片库中";
  const infoParts = [
    scopeLabel ? `条目：${scopeLabel}` : "",
    presence,
    reason ? `依据：${reason}` : "",
    autoTag,
  ].filter(Boolean);

  function choose(tier: "auto" | "bd" | "web") {
    if (scopeMismatch || tier === currentChoice || action.busy) return;
    const seq = ++reqSeq.current;
    const targetSubject = subjectId;
    action.run(async () => {
      const updated = await api<SubjectLibraryState>(
        `/discovery/${targetSubject}/source-tier`,
        "PUT",
        { tier } satisfies SourceTierOverride,
      );
      if (aliveRef.current && reqSeq.current === seq) {
        setState(updated);
        onUpdated?.(updated);
      }
      invalidateWallPages();
      window.dispatchEvent(new Event("hoshi:tracking-changed"));
    });
  }

  return (
    <div className="work-source-bar" aria-label="已入库片源标注">
      <div className="work-source-info">
        <span className={`work-source-pill work-source-pill-${effective}`}>
          {tierTagText(effective)}
        </span>
        <span className="work-source-meta">{infoParts.join(" · ")}</span>
      </div>
      <div className="segments work-source-switch" role="group" aria-label="调整已入库片源">
        {(
          [
            ["auto", "自动"],
            ["bd", "BD"],
            ["web", "WEB"],
          ] as const
        ).map(([key, label]) => (
          <button
            key={key}
            type="button"
            disabled={action.busy || scopeMismatch}
            className={currentChoice === key ? "chosen" : ""}
            aria-pressed={currentChoice === key}
            onClick={() => choose(key)}
          >
            {label}
          </button>
        ))}
      </div>
      {scopeMismatch && (
        <p className="work-source-hint">
          当前预览的季集与原海报条目范围不一致；切回原播出季或更新对应范围后可调整片源标注。
        </p>
      )}
      {action.message && <Notice tone="error">{action.message}</Notice>}
    </div>
  );
}

export function Subject({
  id,
  provider,
  review,
}: {
  id: string;
  provider: string;
  review: boolean;
}) {
  const [p, P] = useState(provider),
    [order, O] = useState("aired"),
    [tick, T] = useState(0),
    [q, Q] = useState(""),
    [manual, M] = useState(""),
    [kind, K] = useState("tv"),
    [query, X] = useState("");
  const s = useLoad("/discovery/" + id, tick);
  const matches = useLoad(
    "/discovery/" + id + "/matches?" + params({ provider: p, order }) + query,
    tick,
  );
  const action = useAction();
  const v = s.data?.subject ?? s.data;
  const workPath = (m: Data) => {
    const targetProvider = m.work.provider || p;
    const targetOrder = m.order || order;
    return (
      "/work/" +
      [targetProvider, m.work.kind, m.work.source_id].join("/") +
      "?" +
      params({
        subject: id,
        order: targetOrder,
        keys: (["verified", "locked"].includes(m.status)
          ? m.keys || []
          : []
        ).join(","),
      })
    );
  };
  useEffect(() => {
    const items = matches.data?.items || [];
    const matched = items.filter(
      (item: Data) =>
        ["verified", "locked"].includes(item.status) ||
        (item.status === "suggested" && item.identity_match),
    );
    if (
      !review &&
      !matches.loading &&
      !query &&
      !items.some((item: Data) => item.status === "review") &&
      matched.length === 1 &&
      matched[0].work?.provider === p &&
      (matched[0].order || "aired") === order
    )
      location.replace("#" + workPath(matched[0]));
  }, [matches.data, matches.loading, review, query, p, order]);
  return (
    <>
      <Back href="/wall">新番海报墙</Back>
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
                value={p}
                onChange={(e) => {
                  P(e.target.value);
                  O("aired");
                  X("");
                }}
              >
                <option value="tmdb">TMDB</option>
                <option value="tvdb">TVDB</option>
              </select>
            </label>
            <label>
              集序
              <select value={order} onChange={(e) => O(e.target.value)}>
                <option value="aired">Aired</option>
                {p === "tvdb" && <option value="dvd">DVD</option>}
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
                m.work.provider || p,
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
                    p.toUpperCase() + " #" + m.work.source_id,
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
                        provider: p,
                        kind: m.work.kind,
                        source_id: m.work.source_id,
                        order,
                        keys: m.keys || [],
                        action: "reject",
                      });
                      invalidateWallPages();
                      window.dispatchEvent(new Event("hoshi:tracking-changed"));
                      T((x) => x + 1);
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
              <input value={q} onChange={(e) => Q(e.target.value)} />
            </label>
            <label>
              目标 ID
              <input value={manual} onChange={(e) => M(e.target.value)} />
            </label>
            <select
              aria-label="作品类型"
              value={kind}
              onChange={(e) => K(e.target.value)}
            >
              <option value="tv">剧集</option>
              <option value="movie">电影</option>
            </select>
            <button
              onClick={() => X("&" + params({ q, source_id: manual, kind }))}
            >
              查找候选
            </button>
          </div>
        </details>
      </section>
    </>
  );
}

function span(keys: string[]) {
  return keys.length > 3
    ? keys[0] + "–" + keys[keys.length - 1] + "（" + keys.length + " 集）"
    : keys.map((k) => (k === "movie" ? "电影正片" : k)).join("、");
}

type WorkProps = { provider: string; kind: string; id: string; search: string };
export function WorkPage(props: WorkProps) {
  const params = new URLSearchParams(props.search);
  const [order, setOrder] = useState(params.get("order") || "aired");
  return (
    <SeasonSourcePage
      key={order}
      {...props}
      order={order}
      setOrder={setOrder}
    />
  );
}

function SeasonSourcePage({
  provider,
  kind,
  id,
  search,
  order,
  setOrder,
}: WorkProps & { order: string; setOrder: (o: string) => void }) {
  const query = new URLSearchParams(search);
  const subject = query.get("subject");
  const [chosen, setChosen] = useState<string | null>(null);
  const [sourceMode, setSourceMode] = useState<"rss" | "bd" | null>(null);
  const [preview, setPreview] = useState(false),
    [strict, setStrict] = useState(false),
    [text, setText] = useState(false);
  const action = useAction();
  const [remembered, setRemembered] = useState("");
  const [loadTick, setLoadTick] = useState(0);
  const { data, error, loading } = useLoad(
    "/works/" +
      [provider, kind, id].join("/") +
      "/episodes?" +
      params({ order, subject_id: subject }),
    loadTick,
  );
  const scopes = useLoad(
    "/collections/scopes?" + params({ provider, kind, source_id: id, order }),
  );
  const work = data?.work;
  const items: Data[] = data?.items || [];
  const seasons = [...new Set<number>(items.map((t) => t.season ?? 0))].sort(
    (a, b) => a - b,
  );
  const forSeason = (season: number) =>
    items.filter((t) => (t.season ?? 0) === season).map((t) => t.key as string);
  const incoming = (query.get("keys") || "").split(",").filter(Boolean);
  const verified: string[] = data?.mapped_season_keys || [];
  const equal = (a: string[], b: string[]) =>
    a.length === b.length && a.every((k) => b.includes(k));
  const partial =
    verified.length > 0 && !seasons.some((s) => equal(forSeason(s), verified));
  const previous =
    order === (query.get("order") || "aired")
      ? seasons.find(
          (s) => incoming.length > 0 && equal(forSeason(s), incoming),
        )
      : undefined;
  const defaultChoice =
    subject || query.has("keys")
      ? previous !== undefined
        ? String(previous)
        : partial && equal(incoming, verified)
          ? "mapped"
          : ""
      : seasons.length
        ? String(seasons.find((s) => s > 0) ?? seasons[0])
        : "";
  const picked = chosen ?? defaultChoice;
  const keys =
    kind === "movie"
      ? ["movie"]
      : picked === "mapped"
        ? verified
        : picked !== ""
          ? forSeason(Number(picked))
          : [];
  const overlaps: Data[] = (scopes.data?.items || []).filter((s: Data) =>
    s.keys.some((k: string) => keys.includes(k)),
  );
  const selection = {
    work_ref: { provider, kind, source_id: id },
    order,
    keys,
    subject_id: subject,
    policy: {
      preview,
      strict_simplified: strict,
      text_only: text,
      allow_traditional: !strict,
    },
  };
  const back = query.get("back");
  const season = items.filter((t) => keys.includes(t.key));
  const regularSeasonEps = season.filter(
    (t) => t.season != null && t.season > 0 && t.episode != null,
  );
  const distinctSeasons = new Set(regularSeasonEps.map((t) => t.season));
  const minEp =
    distinctSeasons.size === 1 && regularSeasonEps.length > 0
      ? Math.min(...regularSeasonEps.map((t) => Number(t.episode)))
      : 1;
  const suggestedOffset = minEp > 1 ? minEp - 1 : 0;
  const recentCutoff = Date.now() - 120 * 86_400_000;
  const isRecentOrAiring =
    kind === "tv" &&
    season.some((t) => {
      if (!t.date) return false;
      const ms = Date.parse(String(t.date));
      return Number.isFinite(ms) && ms >= recentCutoff;
    });
  const effectiveSourceMode: "rss" | "bd" =
    kind === "movie" ? "bd" : (sourceMode ?? (isRecentOrAiring ? "rss" : "bd"));
  const expectedSubjectKeys = verified.length ? verified : incoming;
  const scopeMismatch = Boolean(
    subject &&
      kind === "tv" &&
      (expectedSubjectKeys.length > 0
        ? keys.length > 0 && !equal(keys, expectedSubjectKeys)
        : chosen !== null && picked !== "" && picked !== "1"),
  );
  const subjectScopeLabel = [
    data?.subject_library?.subject_title || "",
    expectedSubjectKeys.length > 0 ? span(expectedSubjectKeys) : "",
  ]
    .filter(Boolean)
    .join(" · ");
  const linkedSubjects: Data[] = Array.isArray(data?.linked_subjects)
    ? data.linked_subjects
    : [];
  const matchingLinked = !subject
    ? linkedSubjects.filter((ls: Data) =>
        kind === "movie"
          ? true
          : keys.length > 0 &&
            Array.isArray(ls.keys) &&
            equal(ls.keys as string[], keys),
      )
    : [];
  const activeLinked = matchingLinked.length === 1 ? matchingLinked[0] : null;
  const activeSubjectId = subject || (activeLinked ? String(activeLinked.subject_id) : null);
  const activeLibraryState = subject
    ? data?.subject_library
    : activeLinked?.library_state;
  const activeScopeLabel = subject
    ? subjectScopeLabel || undefined
    : activeLinked
      ? [
          activeLinked.title || "",
          kind === "tv" && Array.isArray(activeLinked.keys)
            ? span(activeLinked.keys)
            : "",
        ]
          .filter(Boolean)
          .join(" · ") || undefined
      : undefined;
  const titleArt = useTitleArt(
    work ? { provider, kind, source_id: id } : null,
    work?.title || "",
    work?.poster,
  );
  return (
    <>
      <Back href={"/wall" + (back ? "?" + back : "")}>
        {back ? "返回搜索结果" : "返回首页"}
      </Back>
      {titleArt.banner}
      <section className="hero work-hero">
        <Backdrop src={work?.poster} fallback={work?.poster_fallback} />
        <div className="cover">
          {work ? (
            <Cover
              src={work.poster}
              fallback={work.poster_fallback}
              alt={work.title}
            />
          ) : (
            <div className="nocover" />
          )}
        </div>
        <div className="hero-body">
          <div className="hero-title">
            {titleArt.banner ? (
              <p className="hero-name">{work?.title}</p>
            ) : (
              <h1>{work?.title || "作品详情"}</h1>
            )}
            {titleArt.button}
            {activeSubjectId && (
              <a className="link" href={"#/subjects/" + activeSubjectId + "?review=1"}>
                {subject ? "核对作品匹配" : "对应海报条目"}
              </a>
            )}
          </div>
          <div className="hero-meta">
            {[
              work?.original_title !== work?.title && work?.original_title,
              work?.year,
              kind === "movie" ? "电影" : "剧集",
              provider.toUpperCase() + " " + id,
            ]
              .filter(Boolean)
              .map((part, i) => (
                <span key={i}>{part}</span>
              ))}
          </div>
          {work?.overview && <p className="hero-overview">{work.overview}</p>}
          {activeSubjectId && (
            <SourceTierControl
              subjectId={activeSubjectId}
              initial={activeLibraryState}
              isMovie={kind === "movie"}
              scopeLabel={activeScopeLabel}
              scopeMismatch={subject ? scopeMismatch : false}
            />
          )}
        </div>
        <div className="work-choice">
          <Notice tone={error || action.message ? "error" : "info"}>
            {error ||
              action.message ||
              data?.mapping_notice ||
              (loading && !data && "正在读取季集…")}
          </Notice>
          {work && (
            <>
              {kind === "movie" ? (
                <p>电影正片</p>
              ) : (
                <div className="season-line">
                  <label>
                    下载季
                    <select
                      aria-label="下载季"
                      value={picked}
                      onChange={(e) => setChosen(e.target.value)}
                    >
                      <option value="" disabled>
                        请选择一季
                      </option>
                      {partial && (
                        <option value="mapped">
                          本番完整播出季 · {verified[0]}–
                          {verified[verified.length - 1]}
                        </option>
                      )}
                      {seasons.map((s) => (
                        <option value={s} key={s}>
                          {s ? "第 " + s + " 季" : "特别篇"} ·{" "}
                          {forSeason(s).length} 集
                        </option>
                      ))}
                    </select>
                  </label>
                  <span>
                    {keys.length
                      ? "整季 " + keys.length + " 集"
                      : "请选择要搜索的整季"}
                  </span>
                </div>
              )}
              <Notice tone="error">{scopes.error}</Notice>
              {overlaps.length > 0 && (
                <div className="notice notice-warn">
                  <b>与已有片单重叠</b>
                  {overlaps.map((s) => (
                    <p key={s.id}>
                      {span(keys.filter((k) => s.keys.includes(k)))}{" "}
                      <a href={"#/collections/" + s.id}>查看已有片单</a>
                    </p>
                  ))}
                </div>
              )}
              <div className="work-details">
                {season.length > 1 && (
                  <details>
                    <summary>查看各集标题与首播日期</summary>
                    <ol className="season-episodes">
                      {season.map((t) => (
                        <li key={t.key}>
                          <b>{t.key}</b>
                          <span>{t.title}</span>
                          <small>{t.date}</small>
                        </li>
                      ))}
                    </ol>
                  </details>
                )}
                <details>
                  <summary>集序与入库设置</summary>
                  <div className="inline">
                    <label>
                      集序
                      <select
                        aria-label="集序"
                        value={order}
                        onChange={(e) => setOrder(e.target.value)}
                      >
                        {(data?.orders || ["aired"]).map((o: string) => (
                          <option value={o} key={o}>
                            {o.toUpperCase()}
                          </option>
                        ))}
                      </select>
                    </label>
                    <small>
                      Plex 集序请使用{" "}
                      {provider === "tmdb" ? "The Movie Database" : "TheTVDB"} (
                      {order.toUpperCase()})。
                    </small>
                  </div>
                  <div className="checkrow">
                    <label>
                      <input
                        type="checkbox"
                        checked={preview}
                        onChange={(e) => setPreview(e.target.checked)}
                      />
                      入库前预览
                    </label>
                    <label>
                      <input
                        type="checkbox"
                        checked={strict}
                        onChange={(e) => setStrict(e.target.checked)}
                      />
                      仅简体中文
                    </label>
                    <label>
                      <input
                        type="checkbox"
                        checked={text}
                        onChange={(e) => setText(e.target.checked)}
                      />
                      仅文本字幕
                    </label>
                  </div>
                  {subject && (
                    <div className="actions">
                      <button
                        disabled={action.busy || !keys.length}
                        onClick={() =>
                          action.run(async () => {
                            await api(
                              "/discovery/" + subject + "/matches",
                              "PUT",
                              {
                                provider,
                                kind,
                                source_id: id,
                                order,
                                keys,
                                action: "confirm",
                              },
                            );
                            setRemembered("已保存 Bangumi 作品与集段对照");
                            invalidateWallPages();
                            window.dispatchEvent(new Event("hoshi:tracking-changed"));
                            setLoadTick((n) => n + 1);
                          })
                        }
                      >
                        将所选整季记为本番对应范围
                      </button>
                      <span role="status">{remembered}</span>
                    </div>
                  )}
                </details>
              </div>
            </>
          )}
        </div>
      </section>
      {work && kind === "tv" && (
        <div
          className="segments work-source-mode"
          role="group"
          aria-label="获取方式"
          style={{ margin: "18px 0 14px" }}
        >
          <button
            type="button"
            className={effectiveSourceMode === "rss" ? "chosen" : ""}
            aria-pressed={effectiveSourceMode === "rss"}
            onClick={() => setSourceMode("rss")}
          >
            订阅新番追更（RSS）
          </button>
          <button
            type="button"
            className={effectiveSourceMode === "bd" ? "chosen" : ""}
            aria-pressed={effectiveSourceMode === "bd"}
            onClick={() => setSourceMode("bd")}
          >
            搜索 BD 发行包
          </button>
        </div>
      )}
      {work && effectiveSourceMode === "rss" && kind === "tv" && (
        <SubscribePanel
          key={JSON.stringify({
            work_ref: selection.work_ref,
            order: selection.order,
            keys: selection.keys,
          })}
          mode="create"
          work={work}
          selection={selection}
          suggestedOffset={suggestedOffset}
          onSaved={(cid) => go("/collections/" + cid)}
        />
      )}
      {work && (effectiveSourceMode === "bd" || kind === "movie") && (
        <Releases
          key={JSON.stringify({
            work_ref: selection.work_ref,
            order: selection.order,
            keys: selection.keys,
            subject_id: selection.subject_id,
          })}
          collection={{ work }}
          selection={selection}
        />
      )}
    </>
  );
}
