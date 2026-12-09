import React, { useEffect, useState } from "react";
import {
  api,
  Cover,
  Data,
  Empty,
  Frame,
  go,
  Icon,
  Notice,
  Pill,
  Tone,
  useAction,
  useLoad,
} from "./ui";
import { CollectionCard, groupOf, isActiveTracking } from "./collections";
import { isDone, readyCount, stageSummary, watchText } from "./readiness";
import "./collections.css";
import "./tracking.css";

// 进行中：所有还没整理好的作品都在这里，不管是每周追更还是整季下载。
// 从上到下是「等你处理 → 下载与整理中 → 本周追更」，整理好的会去片库。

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

function ScheduleCard({
  item,
  collection,
  detail,
}: {
  item: Data;
  collection?: Data;
  detail: boolean;
}) {
  const ready = collection ? readyCount(collection) : null;
  const stages = collection ? stageSummary(collection) : "";
  const watch = collection ? watchText(collection.readiness) : "";
  return (
    <a className="tracking-card" href={"#/collections/" + item.collection_id}>
      <div className="cover">
        <Cover src={item.poster} alt="" />
      </div>
      <div className="tracking-card-body">
        <strong>{item.title}</strong>
        <div className="tracking-card-meta">
          {item.subgroup && <Pill tone="muted">{item.subgroup}</Pill>}
          <span>
            {ready
              ? `${ready.label} ${ready.done} / ${ready.total} 集`
              : `已收 ${item.published} / ${item.total} 集`}
          </span>
          {detail && item.latest_key && <code>{item.latest_key}</code>}
        </div>
        {stages && <small className="tracking-stages">{stages}</small>}
        {watch && (
          <small className="tracking-watch">
            <Icon name="eye" size={13} />
            {watch}
          </small>
        )}
        {item.last_error ? (
          <small className="tracking-err">{item.last_error}</small>
        ) : (
          detail && (
            <small className="muted">最近检查：{formatShortTime(item.last_polled_at)}</small>
          )
        )}
      </div>
      <Icon name="right" size={16} />
    </a>
  );
}

const arrivalStages: Record<string, [Tone | "muted", string]> = {
  ready: ["ok", "已就绪"],
  plex: ["info", "等 Plex 扫描"],
  subtitle: ["warn", "缺字幕"],
  organizing: ["info", "整理中"],
  downloading: ["info", "下载中"],
  waiting: ["muted", "等待下载"],
};

export default function Tracking() {
  const [tick, setTick] = useState(0);
  const [selectedDay, setSelectedDay] = useState<number | "all">("all");
  const [receipt, setReceipt] = useState(
    () => new URLSearchParams(location.hash.split("?")[1]).get("notice") || "",
  );
  const [receiptTone, setReceiptTone] = useState<"ok" | "warn" | "error" | "info">("ok");
  const action = useAction();
  const refresh = () => setTick((n) => n + 1);

  useEffect(() => {
    const timer = window.setInterval(refresh, 4000);
    return () => window.clearInterval(timer);
  }, []);

  const { data, error, loading } = useLoad("/tracking/dashboard", tick);
  const library = useLoad("/collections", tick);
  const collections: Data[] = library.data?.items || [];
  const byId = new Map<string, Data>(collections.map((c) => [c.id, c]));
  const schedule: Data[] = data?.schedule || [];
  const unscheduled: Data[] = data?.unscheduled || [];
  const arrivals: Data[] = data?.recent_arrivals || [];
  const decisions: Data[] = data?.decisions_needed || [];

  const open = collections.filter((c) => !isDone(c));
  const attention = open.filter((c) => groupOf(c) === "attention");
  // 正常追更的番排在下面的周历里；其余还没整理好的是下载与整理中。
  const working = open.filter(
    (c) => groupOf(c) !== "attention" && !isActiveTracking(c),
  );
  const done = collections.length - open.length;
  const waiting = decisions.length + attention.length;

  const visibleDays =
    selectedDay === "all"
      ? schedule
      : schedule.filter((d) => d.weekday === selectedDay);
  const totalActive =
    schedule.reduce((sum, d) => sum + (d.items?.length || 0), 0) +
    unscheduled.length;
  const ready = Boolean(data && library.data);
  const idle = ready && !open.length && !totalActive && !decisions.length;
  const cardProps = {
    changed: refresh,
    removed: (message: string) => {
      setReceiptTone("ok");
      setReceipt(message);
      refresh();
    },
    notify: (text: string, tone: "ok" | "warn" | "error" | "info") => {
      setReceiptTone(tone);
      setReceipt(text);
    },
  };

  return (
    <div className="tracking-page">
      <Frame
        title="进行中"
        tag={ready && !idle ? `${open.length} 部还没就绪` : undefined}
      >
        <div className="inline">
          {totalActive > 0 && (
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
          )}
          <button type="button" onClick={() => go("/wall?view=airing")}>
            <Icon name="calendar" size={15} />
            浏览当季在播
          </button>
        </div>
      </Frame>

      <Notice
        tone={error || library.error || action.message ? "error" : receipt ? receiptTone : "info"}
      >
        {error ||
          library.error ||
          action.message ||
          receipt ||
          (loading && !data && "正在读取进行中的任务…")}
      </Notice>

      {idle && (
        <Empty>
          {done > 0
            ? `没有进行中的任务，${done} 部作品已经在片库里。去首页再挑一部？`
            : "还没有开始收任何作品。在首页挑一部，订阅追更或下载 BD，进度会显示在这里。"}
          <button className="primary" onClick={() => go("/wall")}>
            去首页挑片
          </button>
          {done > 0 && (
            <button type="button" onClick={() => go("/collections")}>
              打开片库
            </button>
          )}
        </Empty>
      )}

      {waiting > 0 && (
        <section className="progress-section" aria-label="等你处理">
          <div className="sectionline">
            <div>
              <h2>等你处理</h2>
              <p className="muted">这些作品停在了需要你决定的地方，处理后会继续往下走。</p>
            </div>
            <Pill tone="warn">{waiting} 项</Pill>
          </div>
          {decisions.length > 0 && (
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
          )}
          <div className="download-list">
            {attention.map((c) => (
              <CollectionCard key={c.id} collection={c} {...cardProps} />
            ))}
          </div>
        </section>
      )}

      {working.length > 0 && (
        <section className="progress-section" aria-label="下载与整理中">
          <div className="sectionline">
            <div>
              <h2>下载与整理中</h2>
              <p className="muted">下载、配字幕、放进媒体库，全部完成后进入片库。</p>
            </div>
            <Pill tone="info">{working.length} 部</Pill>
          </div>
          <div className="download-list">
            {working.map((c) => (
              <CollectionCard key={c.id} collection={c} {...cardProps} />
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
                          {day.items.map((item: Data) => (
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
            <section className="panel tracking-arrivals" aria-label="最近到货">
              <div className="sectionline">
                <h2>最近到货</h2>
                <small className="muted">近 7 天</small>
              </div>
              {arrivals.length > 0 ? (
                <ol className="arrival-list">
                  {arrivals.map((a, idx) => {
                    const stage = (
                      byId.get(a.collection_id)?.readiness?.episodes || []
                    ).find((e: Data) => e.key === a.target_key)?.stage;
                    const [tone, label] = arrivalStages[stage] || [];
                    return (
                      <li key={`${a.collection_id}-${a.target_key}-${idx}`}>
                        <a href={"#/collections/" + a.collection_id}>
                          <div className="arrival-head">
                            <strong>{a.title}</strong>
                            <span className="arrival-badges">
                              {a.target_key && <Pill tone="muted">{a.target_key}</Pill>}
                              {a.revision > 1 && <Pill tone="info">v{a.revision}</Pill>}
                              {label && <Pill tone={tone}>{label}</Pill>}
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
                onClick={() => go("/settings?section=tracking")}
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
