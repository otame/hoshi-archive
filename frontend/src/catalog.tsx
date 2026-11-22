import React, { useEffect, useRef, useState } from "react";
import {
  api,
  Cover,
  Data,
  Empty,
  Frame,
  go,
  Notice,
  params,
  useAction,
  useLoad,
} from "./ui";

import Releases from "./Releases";
import "./work.css";
export { Wall } from "./Wall";

export function Search({
  provider = "tmdb",
  search = "",
}: {
  provider?: string;
  search?: string;
}) {
  const initial = new URLSearchParams(search);
  const input = useRef<HTMLInputElement>(null);
  useEffect(() => {
    const focusSearch = (event: KeyboardEvent) => {
      if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "k") {
        event.preventDefault();
        input.current?.focus();
      }
    };
    window.addEventListener("keydown", focusSearch);
    return () => window.removeEventListener("keydown", focusSearch);
  }, []);
  const [q, Q] = useState(initial.get("q") || ""),
    [source, S] = useState(
      initial.get("provider") === "tvdb"
        ? "tvdb"
        : initial.get("provider") === "tmdb"
          ? "tmdb"
          : provider,
    ),
    [kind, K] = useState(initial.get("kind") || ""),
    [year, Y] = useState(initial.get("year") || ""),
    [page, P] = useState(1);
  const query = initial.has("q") ? search : "";
  const { data, error, loading } = useLoad(
    query ? "/works?" + query + "&page=" + page : "",
  );
  return (
    <>
      <form
        role="search"
        aria-label="搜索作品"
        className="home-search"
        onSubmit={(e) => {
          e.preventDefault();
          if (!q.trim()) return;
          const next = params({ q: q.trim(), provider: source, kind, year });
          P(1);
          go("/wall?" + next);
        }}
      >
        <div className="home-search-line">
          <svg
            aria-hidden="true"
            viewBox="0 0 24 24"
            fill="none"
            stroke="currentColor"
            strokeWidth="1.7"
          >
            <circle cx="10" cy="10" r="6.5" />
            <path d="m15 15 5 5" />
          </svg>
          <input
            ref={input}
            type="search"
            aria-label="搜索作品"
            aria-keyshortcuts="Control+K Meta+K"
            required
            placeholder="搜索动画名称、别名或条目 ID"
            value={q}
            onChange={(e) => Q(e.target.value)}
          />
          <kbd aria-hidden="true">Ctrl K</kbd>
          <select
            aria-label="来源"
            value={source}
            onChange={(e) => S(e.target.value)}
          >
            <option value="tmdb">TMDB</option>
            <option value="tvdb">TVDB</option>
          </select>
          <button type="submit" className="primary">
            搜索
          </button>
        </div>
        <details>
          <summary>搜索条件</summary>
          <div className="inline">
            <label>
              类型{" "}
              <select
                aria-label="作品类型"
                value={kind}
                onChange={(e) => K(e.target.value)}
              >
                <option value="">全部类型</option>
                <option value="tv">剧集</option>
                <option value="movie">电影</option>
              </select>
            </label>
            <label>
              首播年份{" "}
              <input
                type="number"
                placeholder="不限"
                value={year}
                onChange={(e) => Y(e.target.value)}
              />
            </label>
          </div>
        </details>
      </form>
      <Notice>{error || (query && loading && "正在搜索…")}</Notice>
      {query && data && !loading && (
        <section className="panel work-results" aria-label="搜索结果">
          <div className="sectionline">
            <h2>搜索结果</h2>
            <button
              className="textbtn"
              onClick={() => {
                Q("");
                go("/wall");
              }}
            >
              关闭结果
            </button>
          </div>
          {!data.items?.length && (
            <Empty>没有找到对应作品，可改用原名或另一来源。</Empty>
          )}
          <div className="work-result-grid">
          {data.items?.map((work: Data) => (
            <button
              className="work-result-card"
              aria-label={[work.title, work.year, work.kind === "tv" ? "剧集" : "电影", "查看片源"].filter(Boolean).join(" · ")}
              key={work.kind + work.source_id}
              onClick={() =>
                go(
                  "/work/" +
                    [work.provider, work.kind, work.source_id].join("/") +
                    "?" +
                    params({ back: query }),
                )
              }
            >
              <span className="result-cover"><Cover src={work.poster} fallback={work.poster_fallback} alt="" /></span>
              <span className="result-copy">
                <strong title={work.title}>{work.title}</strong>
                <span className="result-meta">{work.year || "年份未知"} · {work.kind === "tv" ? "剧集" : "电影"} · {work.provider.toUpperCase()}</span>
                {work.original_title && work.original_title !== work.title && <span className="result-original">{work.original_title}</span>}
                {work.overview && <span className="result-overview">{work.overview}</span>}
                <span className="result-open">查看片源 <span aria-hidden="true">→</span></span>
              </span>
            </button>
          ))}
          </div>
          <div className="pager">
            {page > 1 && <button onClick={() => P(page - 1)}>上一页</button>}
            {(data.next_page ||
              data.has_more ||
              page < (data.total_pages || 0)) && (
              <button onClick={() => P(page + 1)}>下一页</button>
            )}
          </div>
        </section>
      )}
    </>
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
  const s = useLoad("/discovery/" + id),
    [p, P] = useState(provider),
    [order, O] = useState("aired"),
    [tick, T] = useState(0),
    [q, Q] = useState(""),
    [manual, M] = useState(""),
    [kind, K] = useState("tv"),
    [query, X] = useState("");
  const matches = useLoad(
    "/discovery/" + id + "/matches?" + params({ provider: p, order }) + query,
    tick,
  );
  const action = useAction();
  const v = s.data?.subject ?? s.data;
  const workPath = (m: Data) =>
    "/work/" +
    [p, m.work.kind, m.work.source_id].join("/") +
    "?" +
    params({
      subject: id,
      order,
      keys: (["verified", "locked"].includes(m.status)
        ? m.keys || []
        : []
      ).join(","),
    });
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
      matched.length === 1
    )
      location.replace("#" + workPath(matched[0]));
  }, [matches.data, matches.loading, review, query]);
  return (
    <>
      <button className="back" onClick={() => go("/wall")}>
        ← 新番海报墙
      </button>
      <Notice>{s.error}</Notice>
      {v && (
        <div className="subjecthero">
          <div className="subjectcover">
            <Cover src={v.poster} alt={v.title} />
          </div>
          <div>
            <div className="overline">BANGUMI · {v.type}</div>
            <h1>{v.title}</h1>
            <p>{v.original_title}</p>
            <div className="facts">
              <b>★ {v.score ?? "暂无评分"}</b>　{v.votes} 人评分　 /　{" "}
              {v.date || "首播未定"}
            </div>
            <div className="actions">
              {v.url && (
                <a
                  className="link"
                  href={v.url}
                  target="_blank"
                  rel="noreferrer"
                >
                  Bangumi 条目 ↗
                </a>
              )}
            </div>
          </div>
        </div>
      )}
      {
        <section className="panel">
          <h2>{matches.loading ? "正在匹配作品" : "选择对应作品"}</h2>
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
          <Notice>
            {matches.error ||
              action.message ||
              (matches.loading && "正在核对目标来源…")}
          </Notice>
          {!matches.loading &&
            matches.data?.items?.map((m: Data, i: number) => (
              <div className="match" key={i}>
                <b>{m.work.title}</b>
                <small>
                  {m.work.original_title} · {m.work.year} · {m.work.kind} ·{" "}
                  {p.toUpperCase()} #{m.work.source_id}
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
                  <div className="notice">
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
                <div className="actions">
                  <button onClick={() => go(workPath(m))}>选季与片源</button>
                  <button
                    className="textbtn"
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
                        T((x) => x + 1);
                      })
                    }
                  >
                    排除此候选
                  </button>
                </div>
              </div>
            ))}
          {matches.data && !matches.data.items?.length && (
            <Empty>暂无可核实的候选，可输入目标库 ID。</Empty>
          )}
        </section>
      }
    </>
  );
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
  const [preview, setPreview] = useState(false),
    [strict, setStrict] = useState(false),
    [text, setText] = useState(false);
  const action = useAction();
  const [remembered, setRemembered] = useState("");
  const { data, error, loading } = useLoad(
    "/works/" +
      [provider, kind, id].join("/") +
      "/episodes?" +
      params({ order, subject_id: subject }),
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
  return (
    <>
      <button
        className="back"
        onClick={() =>
          go("/wall" + (query.get("back") ? "?" + query.get("back") : ""))
        }
      >
        ← 返回首页
      </button>
      <Frame
        title={work?.title || "作品详情"}
        tag={
          provider.toUpperCase() +
          " / " +
          (kind === "movie" ? "电影" : "剧集") +
          " · " +
          id
        }
      />
      <Notice>
        {error ||
          action.message ||
          data?.mapping_notice ||
          (loading && "正在读取季集…")}
      </Notice>
      {work && (
        <>
          <section className="panel work-choice">
            <div className="sectionline">
              <div>
                <h2>{kind === "movie" ? "电影正片" : "选择要下载的季"}</h2>
                <small>
                  {[
                    work.original_title !== work.title && work.original_title,
                    work.year,
                  ]
                    .filter(Boolean)
                    .join(" · ")}
                </small>
              </div>
              {subject && (
                <a
                  className="link"
                  href={"#/subjects/" + subject + "?review=1"}
                >
                  核对作品匹配
                </a>
              )}
            </div>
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
            <details className="scope-advanced">
              <summary>集序与入库设置</summary>
              <div className="inline">
                <label>
                  集序{" "}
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
                  />{" "}
                  入库前预览
                </label>
                <label>
                  <input
                    type="checkbox"
                    checked={strict}
                    onChange={(e) => setStrict(e.target.checked)}
                  />{" "}
                  仅简体中文
                </label>
                <label>
                  <input
                    type="checkbox"
                    checked={text}
                    onChange={(e) => setText(e.target.checked)}
                  />{" "}
                  仅文本字幕
                </label>
              </div>
              {subject && (
                <div className="actions">
                  <button
                    disabled={action.busy || !keys.length}
                    onClick={() =>
                      action.run(async () => {
                        await api("/discovery/" + subject + "/matches", "PUT", {
                          provider,
                          kind,
                          source_id: id,
                          order,
                          keys,
                          action: "confirm",
                        });
                        setRemembered("已保存 Bangumi 作品与集段对照");
                      })
                    }
                  >
                    将所选整季记为本番对应范围
                  </button>
                  <span role="status">{remembered}</span>
                </div>
              )}
              <Notice>{scopes.error}</Notice>
              {overlaps.length > 0 && (
                <div className="notice">
                  <b>与已有下载单重叠</b>
                  {overlaps.map((s) => (
                    <p key={s.id}>
                      <a href={"#/collections/" + s.id}>查看已有下载单</a>　
                      {keys.filter((k) => s.keys.includes(k)).join("、")}
                    </p>
                  ))}
                </div>
              )}
            </details>
          </section>
          <Releases
            key={JSON.stringify(selection)}
            collection={{ work }}
            selection={selection}
          />
        </>
      )}
    </>
  );
}
