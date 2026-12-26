import { useState } from "react";
import { Cover, Empty, Frame, Notice, Pill, Tone } from "../components/ui";
import { api } from "../api/client";
import { useAction, useLoad } from "../api/load";
import { go } from "../lib/navigation";
import { Icon } from "../components/icons";
import {
  inFlight,
  ReadyBadge,
  readyCount,
  stageLabels,
  stageSummary,
  trackingLabel,
  watchText,
} from "../components/readiness";
import type { Stage } from "../components/readiness";
import { usePolling } from "../lib/polling";
import { PosterFlag, PosterScore, PosterTileBody } from "../components/poster";
import type {
  CollectionSummary,
  TrackingCard,
  TrackingDashboard,
} from "../api/types";
import "./tracking.css";

function formatShortTime(epoch: number) {
  if (!epoch) return "尚未拉取";
  const date = new Date(epoch * 1000);
  return date.toLocaleString("zh-CN", {
    month: "numeric",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  });
}

// 本周追更里的一张：和首页「今日更新」同一个样子。海报和片名都是所订的那一季的
// （后端从 Bangumi 当季条目里找，找不到时用作品的），片名下面是评分。
// 还没全部就绪的，海报底部写「追更中 11/12」（缺字幕时圆点变橙，拉取出错时换成出错）；
// 全部就绪的，片名后面跟就绪标记。再下面一行是字幕组，配了备用字幕组的多一个「备用」标签。
// 各步骤明细、看到哪了、最新一集、最近检查时间和出错原文放在鼠标悬停的提示里。
function ScheduleCard({
  item,
  collection,
  detail,
}: {
  item: TrackingCard;
  collection?: CollectionSummary;
  detail: boolean;
}) {
  const ready = collection ? readyCount(collection) : null;
  const stages = collection ? stageSummary(collection) : "";
  const r = collection?.readiness;
  const plex = !!r?.plex && r.plex !== "off";
  const settled = !!ready && ready.total > 0 && ready.done >= ready.total && !stages;
  const done = ready ? ready.done : item.published;
  const total = ready ? ready.total : item.total;
  const counts: Record<string, number> = r?.stages || {};
  const flag: { text: string; tone: Tone } | null = item.last_error
    ? { text: "拉取出错", tone: "warn" }
    : settled
      ? null
      : { text: trackingLabel(done, total), tone: counts.subtitle ? "warn" : "info" };
  const title = item.season_title || item.title;
  const progress = ready
    ? `${ready.label} ${ready.done} / ${ready.total} 集`
    : `已收 ${item.published} / ${item.total} 集`;
  const watch = collection ? watchText(r) : "";
  const backups = (item.backup_groups || []).filter(Boolean);
  const backupLabel = backups.length === 1 ? "备用 · " + backups[0] : `备用 ${backups.length} 组`;
  const hint = [
    title,
    progress,
    stages,
    watch,
    item.latest_key && "最新一集：" + item.latest_key,
    item.subgroup && "字幕组：" + item.subgroup,
    backups.length && "备用字幕组：" + backups.join("、"),
    detail && "最近检查：" + formatShortTime(item.last_polled_at),
    item.last_error && "出错：" + item.last_error,
  ]
    .filter(Boolean)
    .join("\n");
  return (
    <a
      className="poster-tile tracking-card"
      // 订阅页点海报是来调这部番怎么追的：直接打开片单的追更规则页。
      href={"#/collections/" + item.collection_id + "?tab=tracking"}
      title={hint}
    >
      <PosterTileBody
        poster={item.poster}
        fallback={item.poster_fallback}
        overlay={flag && <PosterFlag tone={flag.tone}>{flag.text}</PosterFlag>}
        title={title}
        mark={settled && <ReadyBadge plex={plex} label={progress} />}
        sub={<PosterScore score={item.score} />}
      />
      {(item.subgroup || backups.length > 0) && (
        <span className="tracking-groups">
          {item.subgroup && <span className="tracking-group">{item.subgroup}</span>}
          {backups.length > 0 && (
            <span className="tracking-group is-backup" title={"备用字幕组：" + backups.join("、")}>
              {backupLabel}
            </span>
          )}
        </span>
      )}
    </a>
  );
}

const arrivalTones: Record<Stage, Tone | "muted"> = {
  ready: "ok",
  plex: "info",
  library: "ok",
  subtitle: "warn",
  organizing: "info",
  downloading: "info",
  waiting: "muted",
};

export default function Tracking() {
  const [tick, setTick] = useState(0);
  const [selectedDay, setSelectedDay] = useState<number | "all">("all");
  const [receipt, setReceipt] = useState("");
  const action = useAction();
  const refresh = () => setTick((n) => n + 1);

  // keep：再次打开订阅页时先画出上次的结果，后台再刷新；导航上悬停时也会先去取（main.tsx）。
  const { data, error, loading, refresh: reread } = useLoad<TrackingDashboard>(
    "/tracking/dashboard",
    tick,
    true,
  );
  // 提到的片单里有在下载、整理或等 Plex 扫描的，照 4 秒盯着；都在等下一集就放慢。
  usePolling(reread, {
    fastMs: 4000,
    active: !!error || (data?.collections || []).some(inFlight),
  });
  // 页面上提到的片单各自走到哪一步，随这一个接口一起给：不用为了这几张把整个片库读一遍。
  const byId = new Map((data?.collections || []).map((c) => [c.id, c]));
  const schedule = data?.schedule || [];
  const unscheduled = data?.unscheduled || [];
  const arrivals = data?.recent_arrivals || [];
  const decisions = data?.decisions_needed || [];

  const visibleDays =
    selectedDay === "all"
      ? schedule
      : schedule.filter((d) => d.weekday === selectedDay);
  const totalActive =
    schedule.reduce((sum, d) => sum + (d.items?.length || 0), 0) +
    unscheduled.length;
  const idle = data && !totalActive && !arrivals.length && !decisions.length;

  return (
    <div className="tracking-page">
      <Frame
        title="订阅"
        tag={totalActive ? `${totalActive} 部追更中` : undefined}
      >
        {totalActive > 0 && (
          <div className="inline">
            <button
              type="button"
              disabled={action.busy}
              onClick={() =>
                action.run(async () => {
                  setReceipt("");
                  const res = await api("/tracking/poll-all", "POST", {});
                  setReceipt(`已拉取 ${res.total || 0} 个活跃订阅`);
                  window.dispatchEvent(new Event("hoshi:tracking-changed"));
                  refresh();
                })
              }
            >
              <Icon name="refresh" size={15} />
              {action.busy ? "拉取中…" : "立即拉取全部"}
            </button>
          </div>
        )}
      </Frame>

      <Notice
        tone={error || action.message ? "error" : receipt ? "ok" : "info"}
      >
        {error ||
          action.message ||
          receipt ||
          (loading && !data && "正在读取订阅…")}
      </Notice>

      {idle && (
        <Empty>
          还没有正在追更的新番。
          <button className="primary" onClick={() => go("/wall?view=airing")}>
            浏览当季在播新番
          </button>
          {(data?.collections_total || 0) > 0 && (
            <button type="button" onClick={() => go("/collections")}>
              打开片库
            </button>
          )}
        </Empty>
      )}

      {decisions.length > 0 && (
        <section className="progress-section" aria-label="等你处理">
          <div className="sectionline">
            <div>
              <h2>等你处理</h2>
              <p className="muted">这些订阅需要检查追更规则。</p>
            </div>
            <Pill tone="warn">{decisions.length} 项</Pill>
          </div>
          <div className="tracking-decision-list">
            {decisions.map((item) => (
              <a
                key={item.id}
                className="tracking-decision-row"
                href={"#/collections/" + item.collection_id}
              >
                <div className="cover">
                  <Cover src={item.poster} alt="" />
                </div>
                <div className="tracking-decision-copy">
                  <strong>{item.title}</strong>
                  <p>{item.summary}</p>
                </div>
                <span className="tracking-decision-cta">
                  {item.action_label || "前往处理"}
                  <Icon name="right" size={14} />
                </span>
              </a>
            ))}
          </div>
        </section>
      )}

      {(totalActive > 0 || arrivals.length > 0) && (
        <div className="tracking-grid">
          <section className="panel tracking-schedule" aria-label="本周追更">
            <div className="sectionline">
              <div>
                <h2>本周追更</h2>
                <p className="muted">按放送日排布；新一集到了会自动下载、整理进媒体库。</p>
              </div>
            </div>

            <div className="segments tracking-days" role="group" aria-label="按星期筛选">
              <button
                type="button"
                className={selectedDay === "all" ? "chosen" : ""}
                aria-pressed={selectedDay === "all"}
                onClick={() => setSelectedDay("all")}
              >
                全部
                <span className="count">{totalActive}</span>
              </button>
              {schedule.map((day) => (
                <button
                  key={day.weekday}
                  type="button"
                  className={
                    (selectedDay === day.weekday ? "chosen" : "") +
                    (day.is_today ? " is-today" : "")
                  }
                  aria-pressed={selectedDay === day.weekday}
                  onClick={() => setSelectedDay(day.weekday)}
                >
                  {day.label}
                  {day.is_today && <i className="today-dot" aria-label="今日" />}
                  <span className="count">{day.items?.length || 0}</span>
                </button>
              ))}
            </div>

            {totalActive === 0 ? (
              <Empty>
                还没有正在追更的新番。从当季在播里选一部，开启 RSS 自动追更。
                <button className="primary" onClick={() => go("/wall?view=airing")}>
                  浏览当季在播新番
                </button>
              </Empty>
            ) : (
              <div className="tracking-week-list">
                {visibleDays
                  .filter((d) => selectedDay !== "all" || (d.items && d.items.length > 0))
                  .map((day) => (
                    <div
                      key={day.weekday}
                      className={"tracking-day-group" + (day.is_today ? " is-today" : "")}
                    >
                      <h3 className="tracking-day-head">
                        <span>{day.label}</span>
                        {day.is_today && <Pill tone="info">今日更新</Pill>}
                      </h3>
                      {day.items?.length ? (
                        <div className="tracking-cards">
                          {day.items.map((item) => (
                            <ScheduleCard
                              key={item.collection_id}
                              item={item}
                              collection={byId.get(item.collection_id)}
                              detail
                            />
                          ))}
                        </div>
                      ) : (
                        <p className="muted tracking-day-empty">这一天没有安排追更番剧。</p>
                      )}
                    </div>
                  ))}

                {selectedDay === "all" && unscheduled.length > 0 && (
                  <div className="tracking-day-group">
                    <h3 className="tracking-day-head">
                      <span>未指定放送日</span>
                    </h3>
                    <div className="tracking-cards">
                      {unscheduled.map((item) => (
                        <ScheduleCard
                          key={item.collection_id}
                          item={item}
                          collection={byId.get(item.collection_id)}
                          detail={false}
                        />
                      ))}
                    </div>
                  </div>
                )}
              </div>
            )}
          </section>

          <div className="tracking-side">
            <section className="panel tracking-arrivals" aria-label="最近订阅">
              <div className="sectionline">
                <h2>最近订阅</h2>
                <small className="muted">近 7 天</small>
              </div>
              {arrivals.length > 0 ? (
                <ol className="arrival-list">
                  {arrivals.map((a, idx) => {
                    const stage = (
                      byId.get(a.collection_id)?.readiness?.episodes || []
                    ).find((e) => e.key === a.target_key)?.stage as Stage | undefined;
                    const label = stage && (stage === "ready" ? "已就绪" : stageLabels[stage]);
                    return (
                      <li key={`${a.collection_id}-${a.target_key}-${idx}`}>
                        <a href={"#/collections/" + a.collection_id}>
                          <div className="arrival-head">
                            <strong>{a.title}</strong>
                            <span className="arrival-badges">
                              {a.target_key && <Pill tone="muted">{a.target_key}</Pill>}
                              {a.revision > 1 && <Pill tone="info">v{a.revision}</Pill>}
                              {stage && label && <Pill tone={arrivalTones[stage]}>{label}</Pill>}
                            </span>
                          </div>
                          <small className="muted">
                            {[a.group, formatShortTime(a.seen_at)].filter(Boolean).join(" · ")}
                          </small>
                        </a>
                      </li>
                    );
                  })}
                </ol>
              ) : (
                <p className="muted tracking-side-empty">最近 7 天还没有追到新的一集。</p>
              )}
              <button
                type="button"
                className="quiet"
                onClick={() => go("/settings?section=tracking&panel=mikan")}
              >
                追更设置
                <Icon name="right" size={14} />
              </button>
            </section>
          </div>
        </div>
      )}
    </div>
  );
}
