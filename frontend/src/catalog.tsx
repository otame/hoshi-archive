import React, { useEffect, useState } from "react";
import { Back, Backdrop, Cover, Empty, Notice, Pill } from "./ui";
import { api, Data } from "./api/client";
import { prefetch, useAction, useLoad } from "./api/load";
import { go, params } from "./lib/navigation";
import { sourceReasonLabel, SubjectLibraryState } from "./lib/source";
import { Icon } from "./icons";
import type { SourceTierOverride } from "./api/types";

import Releases from "./Releases";
import SubscribePanel from "./SubscribePanel";
import { invalidateWallPages } from "./Wall";
import {
  DetailPlaceholder,
  MenuItem,
  MenuLabel,
  prefetchArtwork,
  useReveal,
  useWorkArt,
  WorkBanner,
} from "./artwork";
import "./work.css";
export { Wall } from "./Wall";
export { SearchBar, SearchResults } from "./Search";

// 作品页要读的几份数据。条目页认出作品时按同样的地址预取，作品页接着用。
function workPaths(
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
    matched[0].work?.provider === p &&
    (matched[0].order || "aired") === order
      ? matched[0]
      : null;
  const [browsing, setBrowsing] = useState(review);
  useEffect(() => {
    if (!matches.loading && !target) setBrowsing(true);
  }, [matches.loading, target]);
  useEffect(() => {
    if (!target) return;
    // 作品页要读的东西先要上，再原地换过去。
    const work = { ...target.work, provider: target.work.provider || p };
    const paths = workPaths(
      work.provider,
      work.kind,
      String(work.source_id),
      target.order || order,
      id,
    );
    prefetch(paths.episodes);
    prefetch(paths.scopes);
    if (paths.groups) prefetch(paths.groups);
    prefetchArtwork(work);
    location.replace("#" + workPath(target));
  }, [target]);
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
const seasonHints: Record<string, string> = {
  single: "自动匹配 · 唯一正片季",
  date: "按首播日期匹配",
  title: "按标题季号匹配",
  latest: "默认选择最新已开播季",
  undated: "播出日期未知，可切换季",
};

// 换集序前选中的集（TMDB/TVDB 单集编号）。各集序的集号不同，单集编号相同，
// 换过去后按它在新集序里找对应的季。explicit：是用户自己选的，不是页面默认的。
type Carry = { ids: string[]; explicit: boolean };

const GROUP_ORDER = "group:";

// 剧集组给季起的名字只是「Season 2」「Specials」这类时，不再重复写在季号后面。
const plainSeasonName = /^(season\s*\d+|第\s*\d+\s*[季期]|specials?|特别篇|特別編)$/i;

export function WorkPage(props: WorkProps) {
  const asked = new URLSearchParams(props.search).get("order");
  const { groups } = workPaths(props.provider, props.kind, props.id, "aired", null);
  // 网址没写集序时，先看这部作品惯用哪个集序：之前的片单是按剧集组排的，就接着用那个剧集组。
  const usual = useLoad(asked ? "" : groups, 0, true);
  const [view, setView] = useState<{ order: string; carry: Carry | null } | null>(null);
  const current =
    view ??
    (asked || !groups
      ? { order: asked || "aired", carry: null }
      : usual.data || usual.error
        ? { order: usual.data?.preferred_order || "aired", carry: null }
        : null);
  if (!current) return <DetailPlaceholder />;
  return (
    <SeasonSourcePage
      key={current.order}
      {...props}
      order={current.order}
      carry={current.carry}
      setOrder={(order, carry) => setView({ order, carry })}
    />
  );
}

function SeasonSourcePage({
  provider,
  kind,
  id,
  search,
  order,
  carry,
  setOrder,
}: WorkProps & {
  order: string;
  carry: Carry | null;
  setOrder: (o: string, carry: Carry) => void;
}) {
  const query = new URLSearchParams(search);
  const subject = query.get("subject");
  const [chosen, setChosen] = useState<string | null>(null);
  const [sourceMode, setSourceMode] = useState<"rss" | "season" | null>(null);
  const [batch, setBatch] = useState<number[] | null>(null);
  const multi = sourceMode === "season" ? batch : null;
  const [preview, setPreview] = useState(false),
    [strict, setStrict] = useState(false),
    [text, setText] = useState(false);
  const action = useAction();
  const [remembered, setRemembered] = useState("");
  const [showEpisodes, setShowEpisodes] = useState(false);
  const [showPolicy, setShowPolicy] = useState(false);
  const [loadTick, setLoadTick] = useState(0);
  const paths = workPaths(provider, kind, id, order, subject);
  const { data, error } = useLoad(paths.episodes, loadTick, true);
  const scopes = useLoad(paths.scopes, 0, true);
  // 横幅和 Logo 只看网址里的作品编号，和季集一起开始读，不用等季集回来。
  const [ref] = useState(() => ({ provider, kind, source_id: id }));
  const art = useWorkArt(ref);
  const shown = useReveal(Boolean(data || error), art.ready);
  const work = data?.work;
  const items: Data[] = data?.items || [];
  const seasons = [...new Set<number>(items.map((t) => t.season ?? 0))].sort(
    (a, b) => a - b,
  );
  const forSeason = (season: number) =>
    items.filter((t) => (t.season ?? 0) === season).map((t) => t.key as string);
  // TMDB 剧集的剧集组：每个都能当集序用，在「更多」菜单里和播出集序并列。
  const groupList = useLoad(paths.groups, 0, true);
  const groups: Data[] = groupList.data?.items || [];
  const groupOrder = order.startsWith(GROUP_ORDER);
  const seasonNames: Record<string, string> = data?.season_names || {};
  const seasonLabel = (s: number) => {
    const base = s ? "第 " + s + " 季" : "特别篇";
    const name = (seasonNames[String(s)] || "").trim();
    return name && !plainSeasonName.test(name) ? base + "（" + name + "）" : base;
  };
  // 换集序前选的集在这个集序里落在哪一季：整季对上的优先，否则取包含最多的那季。
  const carried = (() => {
    if (!carry?.ids.length) return undefined;
    const wanted = new Set(carry.ids);
    let best: number | undefined;
    let most = 0;
    for (const s of seasons) {
      const ids = items
        .filter((t) => (t.season ?? 0) === s)
        .map((t) => String(t.provider_episode_id));
      const shared = ids.filter((i) => wanted.has(i)).length;
      if (shared === wanted.size && shared === ids.length) return s;
      if (shared > most) [best, most] = [s, shared];
    }
    return best;
  })();
  // 网址里的集号按网址的集序数（没写就是播出集序，比如海报条目的本番对应范围）。剧集组集序下
  // 按每集记着的播出集号换成剧集组的集号；换不全就不用。
  const urlOrder = query.get("order") || "aired";
  const askedKeys = (query.get("keys") || "").split(",").filter(Boolean);
  const fromAired = new Map<string, string>(
    items.filter((t) => t.aired_key).map((t) => [t.aired_key as string, t.key as string]),
  );
  const translated =
    groupOrder && urlOrder === "aired" ? askedKeys.map((k) => fromAired.get(k)) : [];
  const sameOrder =
    order === urlOrder ||
    (askedKeys.length > 0 && translated.length === askedKeys.length && translated.every(Boolean));
  const incoming: string[] =
    order === urlOrder ? askedKeys : sameOrder ? (translated as string[]) : [];
  const verified: string[] = data?.mapped_season_keys || [];
  const equal = (a: string[], b: string[]) =>
    a.length === b.length && a.every((k) => b.includes(k));
  const mappedSeason = verified.length
    ? seasons.find((s) => equal(forSeason(s), verified))
    : undefined;
  const partial = verified.length > 0 && mappedSeason === undefined;
  const previous = sameOrder && incoming.length
    ? seasons.find((s) => equal(forSeason(s), incoming))
    : undefined;
  // 原集段已失效时不能静默扩大为整季。切换集序则按新集序重新匹配。
  const staleScope =
    subject && sameOrder && incoming.length > 0 &&
    previous === undefined && !equal(incoming, verified);
  const suggestion = data?.suggested_season;
  let defaultChoice = "";
  let seasonHint = "";
  // 换了集序：先跟着用户刚才自己选的集走，再按海报条目匹配；都没有时仍要选上一季。
  if (carry?.explicit && carried !== undefined) {
    defaultChoice = String(carried);
    seasonHint = "按切换前所选的集对应";
  } else if (previous !== undefined) {
    defaultChoice = String(previous);
    if (subject) seasonHint = "已匹配海报条目";
  } else if (subject && !staleScope && verified.length) {
    defaultChoice = partial ? "mapped" : String(mappedSeason);
    seasonHint = "已核实播出范围";
  } else if (subject && !staleScope && suggestion && seasons.includes(suggestion.season)) {
    defaultChoice = String(suggestion.season);
    seasonHint = seasonHints[suggestion.reason];
  } else if (carry && carried !== undefined) {
    defaultChoice = String(carried);
    seasonHint = "按切换前所选的集对应";
  } else if ((carry || (!subject && !query.has("keys"))) && seasons.length) {
    defaultChoice = String(seasons.find((s) => s > 0) ?? seasons[0]);
  }
  const picked = chosen ?? defaultChoice;
  const keys =
    kind === "movie"
      ? ["movie"]
      : multi
        ? seasons.filter((s) => multi.includes(s)).flatMap(forSeason)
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
  const lastAir = Math.max(...regularSeasonEps.map(t => Date.parse(t.date)).filter(Number.isFinite));
  const daysSinceAir = Math.floor((Date.now() - lastAir) / 86_400_000);
  const recommended = kind === "tv" && !multi && daysSinceAir <= 14 ? "rss" : "season";
  const effectiveSourceMode = kind === "movie" ? "season" : sourceMode ?? recommended;
  const expectedSubjectKeys = verified.length ? verified : sameOrder ? incoming : [];
  const scopeMismatch = Boolean(
    subject &&
      kind === "tv" &&
      (expectedSubjectKeys.length > 0
        ? keys.length > 0 && !equal(keys, expectedSubjectKeys)
        : chosen !== null && picked !== "" && picked !== (defaultChoice || "1")),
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
  const facts = [
    work?.original_title !== work?.title ? work?.original_title : "",
    work?.year ? String(work.year) : "",
    kind === "movie" ? "电影" : "剧集",
    provider.toUpperCase() + " " + id,
  ].filter(Boolean) as string[];
  const orders: string[] = data?.orders || ["aired"];
  const switchOrder = (next: string) => {
    if (next === order) return;
    setOrder(next, {
      ids: season.map((t) => String(t.provider_episode_id)),
      explicit: chosen !== null || multi !== null,
    });
  };
  // 本番对应范围按播出集序记：剧集组的集换成每集记着的播出集号。
  const airedOf = new Map<string, string>(
    items.filter((t) => t.aired_key).map((t) => [t.key as string, t.aired_key as string]),
  );
  const rememberKeys = groupOrder ? keys.map((k) => airedOf.get(k) || "") : keys;
  const rememberable = rememberKeys.length > 0 && rememberKeys.every(Boolean);
  const rememberScope = () =>
    action.run(async () => {
      await api("/discovery/" + subject + "/matches", "PUT", {
        provider,
        kind,
        source_id: id,
        order: groupOrder ? "aired" : order,
        keys: rememberKeys,
        action: "confirm",
      });
      setRemembered("已把所选整季记为这部动画的本番对应范围");
      invalidateWallPages();
      window.dispatchEvent(new Event("hoshi:tracking-changed"));
      setLoadTick((n) => n + 1);
    });
  // 次要操作（核对匹配、记录对应范围、集序）都收进主视觉角落的「更多」菜单。
  const menu = (
    <>
      {activeSubjectId && (
        <MenuItem
          icon="link"
          href={"#/subjects/" + activeSubjectId + "?review=1"}
          hint={subject ? "换一个对应作品，或排除错误候选" : "查看这部作品对应的 Bangumi 条目"}
        >
          {subject ? "核对作品匹配" : "对应海报条目"}
        </MenuItem>
      )}
      {subject && kind === "tv" && !multi && (
        <MenuItem
          icon="calendar"
          disabled={action.busy || !rememberable}
          hint="以后从海报墙进来时默认选中这一季"
          onClick={rememberScope}
        >
          将所选整季记为本番对应范围
        </MenuItem>
      )}
      {kind === "tv" && work && (
        <>
          <MenuLabel>
            集序
            <small>
              {groupOrder
                ? `入库后会自动把 Plex 里这部剧的集序改成 TMDB 剧集组「${data?.episode_group?.name || "当前剧集组"}」（需 Plex Media Server 1.43.6 起）`
                : `Plex 里请选 ${provider === "tmdb" ? "The Movie Database" : "TheTVDB"}（${order.toUpperCase()}）`}
            </small>
          </MenuLabel>
          {orders.map((o) => (
            <MenuItem key={o} pressed={o === order} onClick={() => switchOrder(o)}>
              {o === "dvd" ? "DVD 集序" : "播出集序（Aired）"}
            </MenuItem>
          ))}
          {groups.length > 0 && (
            <MenuLabel>
              TMDB 剧集组
              <small>按剧集组分季，集号随所选剧集组</small>
            </MenuLabel>
          )}
          {groups.map((g) => (
            <MenuItem
              key={g.id}
              pressed={order === GROUP_ORDER + g.id}
              hint={[
                g.type_label,
                g.group_count ? g.group_count + " 季" : "",
                g.episode_count ? g.episode_count + " 集" : "",
              ]
                .filter(Boolean)
                .join(" · ")}
              onClick={() => switchOrder(GROUP_ORDER + g.id)}
            >
              {g.name || "未命名剧集组"}
            </MenuItem>
          ))}
        </>
      )}
    </>
  );
  const banner = (
    <WorkBanner
      back={
        <Back href={"/wall" + (back ? "?" + back : "")}>
          {back ? "返回搜索结果" : "返回首页"}
        </Back>
      }
      work={ref}
      art={art.art}
      onArt={art.setArt}
      shown={shown}
      title={work?.title || "作品详情"}
      poster={art.art?.poster || work?.poster}
      posterFallback={art.art?.poster ? work?.poster : work?.poster_fallback}
      facts={work ? facts : []}
      overview={work?.overview}
      menu={menu}
    />
  );
  if (!shown) return <DetailPlaceholder banner={banner} />;
  const dates = season
    .map((t) => String(t.date || ""))
    .filter(Boolean)
    .sort();
  const airRange =
    dates.length === 0
      ? ""
      : dates[0] === dates[dates.length - 1]
        ? dates[0]
        : dates[0] + " – " + dates[dates.length - 1];
  const policyCount = [preview, strict, text].filter(Boolean).length;
  const methods = [
    {
      key: "rss" as const,
      icon: "rss" as const,
      title: "订阅追更",
      note: "跟随播出，新一集发布后自动下载入库",
    },
    {
      key: "season" as const,
      icon: "box" as const,
      title: "整季下载",
      note: "收藏 BD 或一次下载完结的 WEB 版",
    },
  ];
  return (
    <>
      {banner}
      <section className="work-setup work-plan" aria-label="选季与片源">
        <div className="work-choice work-season">
          <Notice tone={error || action.message ? "error" : "info"}>
            {error || action.message || data?.mapping_notice}
          </Notice>
          <Notice tone="ok">{remembered}</Notice>
          {work && (
            <>
              <div className="season-line">
                {kind === "movie" ? (
                  <b className="season-movie">电影正片</b>
                ) : multi ? (
                  <div className="archive-picker" role="group" aria-label="下载季">
                    <div className="sectionline">
                      <b>下载季 · 已选 {multi.length} 季，共 {keys.length} 集</b>
                      <div className="inline">
                        <button className="textbtn" onClick={() => setBatch(
                          multi.length === seasons.length ? [] : seasons
                        )}>
                          {multi.length === seasons.length ? "清空" : "全选"}
                        </button>
                        <button className="textbtn" onClick={() => {
                          if (multi.length) setChosen(String(multi.find((s) => s > 0) ?? multi[0]));
                          setBatch(null);
                        }}>单季选择</button>
                      </div>
                    </div>
                    <div className="archive-choices">
                      {[...seasons].sort((a, b) => Number(!a) - Number(!b)).map((s) => (
                        <label key={s}>
                          <input type="checkbox" checked={multi.includes(s)}
                            onChange={(e) => setBatch(e.target.checked
                              ? [...multi, s] : multi.filter((n) => n !== s))} />
                          {seasonLabel(s)}
                          <small>{forSeason(s).length} 集</small>
                        </label>
                      ))}
                    </div>
                    <small>选择包含这些季度的同一发行包，整包下载一次，按季整理。RSS 追番和自动洗版沿用单季模式。</small>
                  </div>
                ) : (
                  <>
                    <label className="season-pick">
                      <span>下载季</span>
                      <select
                        aria-label="下载季"
                        value={picked}
                        onChange={(e) => {
                          setChosen(e.target.value);
                          setRemembered("");
                        }}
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
                            {seasonLabel(s)} · {forSeason(s).length} 集
                          </option>
                        ))}
                      </select>
                    </label>
                    {seasons.length > 1 && (
                      <button type="button" className="season-toggle" onClick={() => {
                        setBatch(picked && picked !== "mapped" ? [Number(picked)] : []);
                        setRemembered("");
                        setSourceMode("season");
                      }}>多季合集</button>
                    )}
                    <span className="season-facts">
                      <span>
                        {keys.length
                          ? "整季 " + keys.length + " 集"
                          : staleScope
                            ? "原集段无法核实，请重新选季"
                            : "请选择要搜索的整季"}
                      </span>
                      {airRange && <span>{airRange}</span>}
                      {chosen === null && seasonHint && <span>{seasonHint}</span>}
                    </span>
                  </>
                )}
                <span className="season-toggles">
                  {season.length > 1 && (
                    <button
                      type="button"
                      className="season-toggle"
                      aria-expanded={showEpisodes}
                      onClick={() => setShowEpisodes((v) => !v)}
                    >
                      分集列表
                      <Icon name="down" size={14} />
                    </button>
                  )}
                  <button
                    type="button"
                    className="season-toggle"
                    aria-expanded={showPolicy}
                    onClick={() => setShowPolicy((v) => !v)}
                  >
                    入库选项
                    {policyCount > 0 && <i className="season-toggle-count">{policyCount}</i>}
                    <Icon name="down" size={14} />
                  </button>
                </span>
              </div>
              {showEpisodes && season.length > 1 && (
                <ol className="season-episodes" aria-label="各集标题与首播日期">
                  {season.map((t) => (
                    <li key={t.key}>
                      <b>{t.key}</b>
                      <span>{t.title}</span>
                      <small>{t.date}</small>
                    </li>
                  ))}
                </ol>
              )}
              {showPolicy && (
                <div className="season-policy" role="group" aria-label="入库选项">
                  <label>
                    <input
                      type="checkbox"
                      checked={preview}
                      onChange={(e) => setPreview(e.target.checked)}
                    />
                    <span>
                      入库前预览
                      <small>整理好的文件先等你确认，再放进媒体库</small>
                    </span>
                  </label>
                  <label>
                    <input
                      type="checkbox"
                      checked={strict}
                      onChange={(e) => setStrict(e.target.checked)}
                    />
                    <span>
                      仅简体中文
                      <small>不接受繁体字幕</small>
                    </span>
                  </label>
                  <label>
                    <input
                      type="checkbox"
                      checked={text}
                      onChange={(e) => setText(e.target.checked)}
                    />
                    <span>
                      仅文本字幕
                      <small>不接受图形字幕（SUP / PGS）</small>
                    </span>
                  </label>
                </div>
              )}
              <Notice tone="error">{scopes.error}</Notice>
              {overlaps.length > 0 && (
                <div className="season-overlap" role="note">
                  <Icon name="alert" size={16} />
                  <span>
                    已有片单包含{" "}
                    {overlaps
                      .map((s) => span(keys.filter((k) => s.keys.includes(k))))
                      .join("、")}
                  </span>
                  {overlaps.map((s, n) => (
                    <a key={s.id} href={"#/collections/" + s.id}>
                      查看已有片单{overlaps.length > 1 ? " " + (n + 1) : ""}
                      <Icon name="right" size={14} />
                    </a>
                  ))}
                </div>
              )}
            </>
          )}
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
        {work && kind === "tv" && (
          <div className="work-method" role="group" aria-label="获取方式">
            {methods.map((m) => (
              <button
                key={m.key}
                type="button"
                className={"work-method-card" + (effectiveSourceMode === m.key ? " chosen" : "")}
                aria-pressed={effectiveSourceMode === m.key}
                onClick={() => setSourceMode(m.key)}
              >
                <span className="work-method-icon" aria-hidden="true">
                  <Icon name={m.icon} size={20} />
                </span>
                <span className="work-method-copy">
                  <b>
                    {m.title}
                    {recommended === m.key && <em>推荐</em>}
                  </b>
                  <small>{m.note}</small>
                </span>
                <span className="work-method-check" aria-hidden="true">
                  <Icon name="check" size={14} />
                </span>
              </button>
            ))}
          </div>
        )}
      </section>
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
      {work && effectiveSourceMode === "season" && (
        <Releases
          key={JSON.stringify({
            work_ref: selection.work_ref,
            order: selection.order,
            keys: selection.keys,
            subject_id: selection.subject_id,
            multi: !!multi,
          })}
          collection={{ work, targets: season }}
          initialWeb={!multi && daysSinceAir > 14 && daysSinceAir <= 274}
          multi={!!multi}
          selection={selection}
        />
      )}
    </>
  );
}
