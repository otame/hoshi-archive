import React, { useEffect, useState } from "react";
import { Back, Cover, Notice, Pill } from "../components/ui";
import { api, Data } from "../api/client";
import { useAction, useLoad } from "../api/load";
import { go } from "../lib/navigation";
import { Icon } from "../components/icons";
import Releases from "../releases/Releases";
import { ArchiveScope, SeasonProgress, unresolvedPackFiles } from "./ArchiveScope";
import Subtitles from "./Subtitles";
import Resequence from "./Resequence";
import OtherFilm from "./OtherFilm";
import { DetailPlaceholder, useReveal, useWorkArt, WorkBanner } from "../work/artwork";
import { ReadyBadge, ReadyMeter } from "../components/readiness";
import { usePollTick } from "../lib/polling";
import type { CollectionDetail, IssueDecision, PlanApply } from "../api/types";
import { OrderDiff, orderName } from "./OrderDiff";
import { listedSiblings, ownSeason, SeasonSwitch } from "./SeasonSwitch";
import { TrackingTab } from "./TrackingTab";
import {
  BdStep,
  HistoryList,
  LifecycleBar,
  NextStep,
  replacedText,
  rowState,
  subtitleState,
  tierBadge,
  TrackingRecord,
  UpgradeStrip,
} from "./detailParts";
import { DownloadActions, DownloadProgress } from "./downloads";
import { collected, scopeName, scopeOf } from "./scope";
import {
  Counts,
  isSettled,
  reportRows,
  settledLabel,
  SourceTierBadge,
  StatusPill,
  viaPlex,
} from "./status";

// opening：从地址 ?tab= 带进来的标签页，比如订阅页点海报进来时是 tracking（追更规则）。
export function Collection({
  id,
  opening,
  record = false,
}: {
  id: string;
  opening?: string | null;
  /** 从 BD 片单的「记录」点进来，要看的就是并进去的这张追更片单：不换成 BD 那一页。 */
  record?: boolean;
}) {
  const [tick, T] = useState(0),
    [chosenTab, B] = useState(opening || "targets"),
    [plan, V] = useState<Data | null>(null),
    [confirmCancel, CC] = useState(false);
  const [rel, R] = useState(""),
    [mapKeys, M] = useState(""),
    [expand, E] = useState("");
  const poll = usePollTick(2500, { restartOn: id });
  // keep：在片库或首页片架的卡片上悬停时已经预取过（prefetchCollection），点进来直接用。
  const { data: c, error } = useLoad<CollectionDetail>("/collections/" + id, tick + poll, true);
  // 并进 BD 收藏片单的追更片单只是记录：从订阅页、日志、首页这些地方点进来，直接换成 BD 那一页。
  // replace：按后退回到原来的页面，不会又被带回这里。地址里带的标签页照旧带过去。
  const host = record ? null : c?.siblings?.find((s) => s.id === id)?.merged_into;
  useEffect(() => {
    if (host)
      location.replace(
        "#/collections/" + host + (opening ? "?tab=" + encodeURIComponent(opening) : ""),
      );
  }, [host, opening]);
  const action = useAction(),
    change = () => T((v) => v + 1);
  const issueAction = async (payload: IssueDecision) => {
    await api("/issues/" + id + ".manual/resolve", "POST", payload);
    change();
  };
  // 同一部作品有几张片单时，只收一季的片单用那一季自己的海报，Logo 和横幅也可以单独选；
  // 只有一张片单时和片库的海报保持一致，用整部作品的。
  const siblings = listedSiblings(c?.siblings || [], id);
  const season = c ? ownSeason(c.work.kind, siblings, scopeOf(c).seasons, c.order) : null;
  const artRef = c?.work?.source_id
    ? { provider: c.work.provider, kind: c.work.kind, source_id: c.work.source_id, season }
    : null;
  const art = useWorkArt(artRef);
  const shown = useReveal(Boolean(c), art.ready);
  if (!c && error) return <Notice tone="error">{error}</Notice>;
  if (!c || host) return <DetailPlaceholder back={null} />;
  // 这一季有自己的海报就用它；那张图坏了再退回整部作品的。
  const seasonPoster = art.art?.poster || null;
  const poster = seasonPoster || c.work.poster;
  const posterFallback = seasonPoster ? c.work.poster : c.work.poster_fallback;
  const banner = (
    <WorkBanner
      back={shown ? <Back href="/collections">片库</Back> : null}
      work={artRef}
      art={art.art}
      onArt={art.setArt}
      shown={shown}
      title={c.work.title}
      poster={poster}
      posterFallback={posterFallback}
      facts={[
        c.work.original_title && c.work.original_title !== c.work.title
          ? c.work.original_title
          : "",
        c.work.year ? String(c.work.year) : "",
        c.work.kind === "movie" ? "电影" : "剧集",
        c.work.provider.toUpperCase() + " " + c.work.source_id,
      ].filter(Boolean)}
      overview={c.work.overview}
    />
  );
  if (!shown) return <DetailPlaceholder banner={banner} />;
  const report = c.report || {},
    rows = reportRows(c),
    disabled = c.cancelled || c.state !== "active" || action.busy;
  const hasTrackingTab = c.kind === "tracking" || Boolean(c.subscription);
  // 订阅已经删掉时，地址里带的追更规则页没有了，退回逐集状态。
  const tab = chosenTab === "tracking" && !hasTrackingTab ? "targets" : chosenTab;
  const canExpand = c.work.kind === "tv" && !hasTrackingTab && !c.cancelled && c.state === "active" &&
    report.transfers?.some((t) => !["retiring", "retired"].includes(t.status) && t.target_keys == null);
  const unassigned = canExpand
    ? unresolvedPackFiles(c).map((v) => v.asset_id)
    : [];
  const localSimplified = rows.filter((r) => r.local_simplified);
  const unsubbed = rows.filter(
    (r) => r.downloaded && !r.subtitle_satisfied && !r.waived,
  ).length;
  // 并进这张 BD 片单的追更片单（同一季先追更收的 WEB 版），和正在看的这张若就是被并进去的那张。
  const absorbed = (c.siblings || []).filter((s) => s.merged_into === c.id);
  const recordOf = (c.siblings || []).find((s) => s.id === c.id && s.merged_into);
  // BD 还没换到、在库里仍是追更 WEB 版的集：逐集状态照 WEB 版本身的片源、字幕和
  // 入库情况显示（这几集现在就能看），BD 走到哪一步另外标一个。
  const webByKey = new Map(
    absorbed.flatMap((s) => s.web_episodes || []).map((w) => [w.key, w] as const),
  );
  const later = new Set(report.later || []);
  const laterSpan = c.targets.filter((t) => later.has(t.key)).map((t) => t.episode);
  const notes: string[] = [
    later.size > 0 &&
      `第 ${laterSpan[0]}–${laterSpan[laterSpan.length - 1]} 集是这一季后面单独播出的一段，还没开始收，不影响这张片单完成。以后在「片源与下载」里下载，会接着入库`,
    // BD 还没收齐时，没换掉的集在媒体库里仍是追更的 WEB 版，照样能看。
    ...(isSettled(c)
      ? []
      : absorbed
          .filter((s) => (s.replaced ?? 0) < s.episodes)
          .map((s) => `追更时收的 WEB 版${replacedText(s)}，其余的等 BD 入库后换掉`)),
    localSimplified.length > 0 &&
      `源文件自带简中字幕 · ${localSimplified.length}/${rows.length} 集` +
        (localSimplified.every((r) => r.subtitle_satisfied)
          ? "，这些集无需另外下载字幕"
          : ""),
    report.source_cleanup?.message,
    report.fonts && report.fonts.files > 0 && `${report.fonts.files} 个字体已在字体目录中`,
  ].filter((note): note is string => Boolean(note));
  return (
    <>
      {banner}
      <SeasonSwitch current={c.id} siblings={siblings} work={c.work} />
      {recordOf && (
        <Notice>
          这一季已经有 BD 收藏片单，平时打开的是 BD 那一页，这里留着追更时的记录。{" "}
          <a href={"#/collections/" + recordOf.merged_into}>回到 BD 片单</a>
        </Notice>
      )}
      <section className="hero collection-hero">
        <div className="cover">
          <Cover src={poster} fallback={posterFallback} alt={c.work.title} />
        </div>
        <div className="hero-body">
          <div className="hero-title">
            <div>
              <div className="hero-meta">
                {/* 这一页的片名在上面的横幅里（常常是一张标题图），就绪标记就带着字放在状态行开头。 */}
                {isSettled(c) && (
                  <span className="ready-line">
                    <ReadyBadge plex={viaPlex(c)} quiet />
                    {settledLabel(c)}
                  </span>
                )}
                <StatusPill collection={c} />
                <SourceTierBadge collection={c} />
                {/* 集数和集序是一组：放不下时整组换行，不会在行尾或行首挂一个分隔点 */}
                <span className="hero-facts">
                  {/* 收的是哪一季写在集数前面：没有别的季可切换时，这里是唯一说明。 */}
                  {(c.work.kind === "movie"
                    ? "电影"
                    : [scopeName(scopeOf(c)), collected(c.progress.total, later.size)]
                        .filter(Boolean)
                        .join(" · ")) +
                    " · " +
                    c.work.provider.toUpperCase() +
                    " " +
                    orderName(c.order)}
                </span>
              </div>
              {hasTrackingTab && <LifecycleBar lifecycle={c.lifecycle || "tracking"} />}
            </div>
            <DownloadActions
              collection={c}
              changed={change}
              removed={(message) => go("/collections?notice=" + encodeURIComponent(message))}
            />
          </div>
        </div>
        <div className="collection-progress">
          <div className="collection-ready">
            <ReadyMeter collection={c} link />
          </div>
          <Counts collection={c} />
          <DownloadProgress collection={c} />
        </div>
      </section>
      <SeasonProgress collection={c} rows={rows} />
      {canExpand && (
          <ArchiveScope key={JSON.stringify([id, c.targets.length, report.scope_candidates, unassigned, report.transfers?.map((t) => t.id)])}
            collection={c} changed={() => { V(null); change(); }} />
        )}
      {c.work.kind === "movie" && (
        <OtherFilm collection={c} disabled={disabled} changed={change}
          send={(payload) => action.run(() => issueAction(payload))} />
      )}
      <NextStep collection={c} rows={rows} open={B} />
      <UpgradeStrip collection={c} changed={change} />
      {notes.length > 0 && (
        <ul className="collection-notes">
          {notes.map((note) => (
            <li key={note}>{note}</li>
          ))}
        </ul>
      )}
      {report.fonts?.problems?.map((problem: string, i: number) => (
        <Notice key={i} tone="warn">
          {problem}
        </Notice>
      ))}
      <Notice tone="error">
        {error ||
          action.message ||
          (c.failure && "后台任务待重试：" + c.failure)}
      </Notice>
      <div className="tabs" role="group" aria-label="片单内容">
        {[
          ["targets", "目标集"],
          ...(hasTrackingTab ? [["tracking", "追更规则"]] : []),
          ["releases", "片源与下载"],
          ["subs", "字幕"],
          ["plans", "入库预览"],
          ["order", "集序对照"],
          ["history", "记录"],
        ].map(([k, n]) => (
          <button
            key={k}
            className={tab === k ? "on" : ""}
            aria-pressed={tab === k}
            onClick={() => B(k)}
          >
            {n}
            {k === "subs" && unsubbed > 0 && (
              <span className="count count-warn" aria-hidden="true">
                {unsubbed}
              </span>
            )}
          </button>
        ))}
      </div>
      {tab === "tracking" && hasTrackingTab && (
        <TrackingTab collection={c} onChange={change} />
      )}
      {tab === "releases" && <Releases key={c.id} collection={c} onChange={change} />}
      {tab === "subs" && <Subtitles collection={c} onChange={change} />}
      {tab === "targets" && (
        <section className="panel">
          <div className="sectionline">
            <h2>逐集状态</h2>
            <button
              className={rows.some((r) => !r.downloaded && !later.has(r.key)) ? "primary" : ""}
              disabled={disabled}
              onClick={() => B("releases")}
            >
              选择片源 →
            </button>
          </div>
          {unassigned.length > 0 && <button onClick={() =>
            document.getElementById("archive-scope")?.scrollIntoView({ block: "center" })}>
            核对 {unassigned.length} 个未匹配文件，可跨季指定特别篇 ↑
          </button>}
          {report.issues
            ?.filter((i) => !i.key && i.code !== "OTHER_FILM" && !(i.asset_id && unassigned.includes(i.asset_id)
              && (i.code === "MAPPING_REQUIRED" || i.code === "MAPPING_CONFLICT")))
            .map((i) => (
              <Notice key={i.id} tone="warn">
                {i.message || i.code}
                {i.relative && " · " + i.relative}
                {i.code === "MAPPING_REQUIRED" && i.relative &&
                  c.targets.some((t) => t.season === 0) && (
                    <div className="inline">
                      <label>特别篇对应集号
                        <select value="" disabled={disabled}
                          onChange={(e) => {
                            const key = e.target.value;
                            if (key) action.run(() => issueAction({
                              action: "map", relative: i.asset_id || i.relative, keys: [key],
                            }));
                          }}>
                          <option value="">核对后指定…</option>
                          {c.targets.filter((t) => t.season === 0).map((t) =>
                            <option key={t.key} value={t.key}>{t.key} · {t.title}</option>)}
                        </select>
                      </label>
                    </div>
                  )}
              </Notice>
            ))}
          <div className="ep-list">
            {rows.map((r) => {
              const open = expand === r.key;
              const web = r.published ? undefined : webByKey.get(r.key);
              const sub = subtitleState(web || r);
              const state = later.has(r.key) && !web
                ? { label: "以后再收", tone: "muted" as const }
                : rowState(web || r);
              const seen = (c.readiness?.episodes || []).find(
                (e) => e.key === r.key,
              );
              return (
                <div className={"ep" + (open ? " is-open" : "")} key={r.key}>
                  <button
                    className="ep-row"
                    aria-expanded={open}
                    title={open ? "收起详情" : "查看详情"}
                    onClick={() => E(open ? "" : r.key)}
                  >
                    <b className="ep-key">{r.key === "movie" ? "电影" : r.key}</b>
                    <span className="ep-title">{r.title}</span>
                    <span className="ep-states">
                      {web ? (
                        <Pill tone="info">追更 {tierBadge(web) || "WEB"}</Pill>
                      ) : (
                        <>
                          {tierBadge(r) && (
                            <Pill tone={r.tier === "bdrip" || r.tier === "remux" ? "ok" : "info"}>
                              {tierBadge(r)}
                            </Pill>
                          )}
                          <Pill tone={r.downloaded ? "ok" : "muted"}>
                            {r.downloaded ? "已下载" : "未下载"}
                          </Pill>
                        </>
                      )}
                      <Pill tone={sub.tone}>{sub.label}</Pill>
                      <Pill tone={state.tone}>{state.label}</Pill>
                      {web && <BdStep row={r} />}
                      {seen?.stage === "plex" && <Pill tone="info">等 Plex 扫描</Pill>}
                      {seen?.watched ? (
                        <Pill tone="muted">已看</Pill>
                      ) : seen && seen.progress > 0 ? (
                        <Pill tone="muted">看到 {Math.round(seen.progress * 100)}%</Pill>
                      ) : null}
                    </span>
                    <Icon name="down" size={16} />
                  </button>
                  {open && (
                    <div className="ep-detail">
                      {r.issues?.map((i, n) => (
                        <Notice key={n} tone="warn">
                          {i.message}
                        </Notice>
                      ))}
                      <dl>
                        {r.source && (
                          <>
                            <dt>下载文件</dt>
                            <dd>
                              <code>{r.source}</code>
                            </dd>
                          </>
                        )}
                        {r.destination && (
                          <>
                            <dt>媒体库</dt>
                            <dd>
                              <code>{r.destination}</code>
                            </dd>
                          </>
                        )}
                        {web?.destination && (
                          <>
                            <dt>追更 WEB 版</dt>
                            <dd>
                              <code>{web.destination}</code>
                            </dd>
                          </>
                        )}
                        {r.external_audio?.map((name: string) => (
                          <React.Fragment key={name}>
                            <dt>外挂音频</dt>
                            <dd>
                              <code>{name}</code>
                            </dd>
                          </React.Fragment>
                        ))}
                        {r.audio_mux && (
                          <>
                            <dt>音轨</dt>
                            <dd>
                              已合入 {r.audio_mux.added} 条音轨，默认播放第 {r.audio_mux.track} 条音轨（{r.audio_mux.channels} 声道）。
                            </dd>
                          </>
                        )}
                        {r.subtitle && (
                          <>
                            <dt>字幕</dt>
                            <dd>
                              {r.subtitle.label ||
                                r.subtitle.name ||
                                r.subtitle.id}
                            </dd>
                          </>
                        )}
                      </dl>
                      {!r.source &&
                        !r.destination &&
                        !r.issues?.length && (
                          <p className="muted">还没有对应这一集的文件。</p>
                        )}
                      {((r.candidates?.length ?? 0) > 0 ||
                        (!r.subtitle_satisfied && r.downloaded)) && (
                        <div className="actions">
                          {r.candidates?.map((s) => (
                            <button
                              key={s.id}
                              disabled={disabled}
                              onClick={() =>
                                action.run(() =>
                                  issueAction({
                                    action: "subtitle",
                                    key: r.key,
                                    candidate_id: s.id,
                                  }),
                                )
                              }
                            >
                              {s.label || s.name || s.id} · 选用
                            </button>
                          ))}
                          {!r.subtitle_satisfied && r.downloaded && (
                            <>
                              <button
                                disabled={disabled}
                                onClick={() =>
                                  action.run(() =>
                                    issueAction({
                                      action: "waive",
                                      key: r.key,
                                    }),
                                  )
                                }
                              >
                                不再为此集补字幕
                              </button>
                              <button
                                disabled={disabled}
                                onClick={() =>
                                  action.run(() =>
                                    issueAction({
                                      action: "hard_sub",
                                      key: r.key,
                                      source_identity: r.source_identity,
                                    }),
                                  )
                                }
                              >
                                确认含目标硬字幕
                              </button>
                            </>
                          )}
                        </div>
                      )}
                    </div>
                  )}
                </div>
              );
            })}
          </div>
          <details>
            <summary>修正文件与目标集的对应</summary>
            <h4 className="map-title">
              {c.work.kind === "movie" ? "正片和花絮" : "整包按顺序重排"}
            </h4>
            <Resequence
              videos={report.videos || []}
              transfers={report.transfers || []}
              targets={c.targets}
              rows={rows}
              disabled={disabled}
              send={(payload) => action.run(() => issueAction(payload))}
            />
            <h4 className="map-title">单个文件</h4>
            <div className="inline map-form">
              <label>
                下载文件相对路径
                <input
                  value={rel}
                  onChange={(e) => R(e.target.value)}
                  list="asset-paths"
                />
              </label>
              <datalist id="asset-paths">
                {[
                  ...new Set(
                    [
                      ...rows.map((r) => r.relative),
                      ...(report.issues || []).flatMap((i) => [
                        i.relative,
                        ...(i.assets || []).map((a) => a.relative),
                      ]),
                      ...(report.extras || []).map((a) => a.relative),
                    ].filter((x): x is string => Boolean(x)),
                  ),
                ].map((x) => (
                  <option key={x} value={x} />
                ))}
              </datalist>
              <label>
                对应集号（逗号分隔）
                <input
                  value={mapKeys}
                  placeholder={c.work.kind === "movie" ? "movie" : "S01E01,S01E02"}
                  onChange={(e) => M(e.target.value)}
                />
              </label>
              <button
                disabled={disabled || !rel}
                onClick={() =>
                  action.run(() =>
                    issueAction({
                      action: "map",
                      relative: rel,
                      keys: mapKeys.split(/[,， ]+/).filter(Boolean),
                    }),
                  )
                }
              >
                保存映射
              </button>
            </div>
          </details>
          {report.extras && report.extras.length > 0 && (
            <details>
              <summary>附属文件（{report.extras.length}）</summary>
              {report.extras.map((x, i) => (
                <div className="pathrow" key={i}>
                  <code>{x.relative}</code>
                  <small>
                    {{ extra: "附加视频", auxiliary: "附属文件" }[
                      String(x.type)
                    ] || x.type}
                    {x.destination &&
                      " · " + (x.published ? "已整理" : "待整理") + "　" + x.destination}
                  </small>
                </div>
              ))}
            </details>
          )}
        </section>
      )}
      {tab === "order" && <OrderDiff collection={c} />}
      {tab === "plans" && (
        <section className="panel">
          <div className="sectionline">
            <div>
              <h2>入库预览</h2>
              <p className="muted">
                媒体库目录　<code>{c.library_root}</code>
              </p>
            </div>
            <div className="inline">
              <button
                disabled={disabled}
                onClick={() =>
                  action.run(async () =>
                    V(await api("/collections/" + id + "/plans", "POST", {})),
                  )
                }
              >
                生成预览
              </button>
              {plan && (
                <button
                  className="primary"
                  disabled={
                    disabled ||
                    !(
                      plan.files?.length ||
                      plan.swaps?.length ||
                      plan.layout_changes?.length
                    )
                  }
                  onClick={() =>
                    action.run(async () => {
                      await api("/plans/" + plan.id + "/apply", "POST", {
                        plan_version: plan.plan_version,
                      } satisfies PlanApply);
                      V(null);
                      change();
                    })
                  }
                >
                  执行此计划
                </button>
              )}
            </div>
          </div>
          {c.work.kind === "movie" &&
            c.work.provider === "tvdb" &&
            !(c.work.external_ids?.tmdb || c.work.external_ids?.imdb) && (
              <Notice tone="warn">
                该电影缺少可核实的 TMDB 或 IMDb 标识，无法附加 ID 标签。请在
                Plex 中核对匹配结果。
              </Notice>
            )}
          {plan && (
            <div className="plan">
              {plan.layout_changes?.length ? (
                <p>更新 {plan.layout_changes.length} 个已入库文件的命名</p>
              ) : (
                <p>
                  {plan.files?.length || 0} 个文件
                  {plan.swaps?.length ? ` · ${plan.swaps.length} 集 v2 替换` : ""} · 预计写入{" "}
                  {(Number(plan.required_bytes || 0) / 1048576).toFixed(1)} MiB
                </p>
              )}
              {plan.layout_changes?.map((file: Data) => (
                <div className="pathrow" key={file.old}>
                  <code>{file.old}</code>
                  <code>→ {file.new}</code>
                </div>
              ))}
              {plan.issues?.map((i: Data, n: number) => (
                <Notice key={n} tone="warn">
                  {i.key} {i.message}
                </Notice>
              ))}
              {plan.files?.map((f: Data, n: number) => (
                <div className="pathrow" key={n}>
                  <div className="plan-kind">
                    {!String(f.key).startsWith("extra:") && (
                      <b>{f.key === "movie" ? "电影" : f.key}</b>
                    )}
                    <span className="tag">
                      {f.kind === "extra" ? "附加视频" : f.kind === "video" ? "视频" : "字幕"}
                    </span>
                    <span className="tag tag-type">
                      {{ hardlink: "硬链接", copy: "复制", mux: "无损合并音轨", existing: "已有文件" }[
                        String(f.mode)
                      ] || f.mode}
                    </span>
                  </div>
                  <code>{f.source}</code>
                  {f.audio?.map((audio: Data) => <code key={audio.path}>＋ {audio.relative}</code>)}
                  <code className="plan-to">→ {f.destination}</code>
                </div>
              ))}
              {plan.swaps?.map((s: Data, n: number) => (
                <div className="pathrow" key={"swap-" + n}>
                  <div className="plan-kind">
                    <b>{s.key === "movie" ? "电影" : s.key}</b>
                    <span className="tag">v{s.new_revision || s.revision || 2} 洗集</span>
                    <span className="tag tag-type">原子替换</span>
                  </div>
                  <code>{s.source}</code>
                  <code className="plan-to">→ {s.destination}</code>
                </div>
              ))}
            </div>
          )}
        </section>
      )}
      {tab === "history" && (
        <section className="panel">
          <div className="sectionline">
            <h2>任务记录</h2>
            <div className="inline">
              <button
                disabled={disabled}
                onClick={() =>
                  action.run(async () => {
                    await api("/collections/" + id + "/retry", "POST", {});
                    change();
                  })
                }
              >
                <Icon name="refresh" size={15} />
                重试当前阶段
              </button>
              <button
                className="quiet"
                disabled={disabled}
                onClick={() => CC(!confirmCancel)}
              >
                停止跟踪
              </button>
            </div>
          </div>
          {confirmCancel && (
            <div className="notice notice-warn stop-confirm">
              <span>
                停止后，该片单将结束自动整理和清理，之后可在页面顶部恢复跟踪。
              </span>
              <button
                className="danger"
                disabled={disabled}
                onClick={() =>
                  action.run(async () => {
                    await api("/collections/" + id + "/cancel", "POST", {});
                    CC(false);
                    change();
                  })
                }
              >
                确认停止
              </button>
            </div>
          )}
          <HistoryList entries={c.history} />
        </section>
      )}
      {tab === "history" && absorbed.map((s) => <TrackingRecord key={s.id} sibling={s} />)}
      {c.progress.published > 0 && (
        <div className="footnote">
          文件已入库，待 Plex 扫描
          {(c.progress.waived ?? 0) > 0 && ` · ${c.progress.waived} 集不再补字幕`}
        </div>
      )}
    </>
  );
}
