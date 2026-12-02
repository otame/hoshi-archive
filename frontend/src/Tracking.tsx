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
  useAction,
  useLoad,
} from "./ui";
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

const lifecycleLabels: Record<string, string> = {
  tracking: "追更中",
  aired: "待出蓝光",
  watching_bd: "蓝光追踪中",
  acquiring: "蓝光下载中",
  gated: "等待蓝光字幕",
  upgrading: "待洗版确认",
  archived: "已归档",
  collecting: "收集中",
};

export default function Tracking() {
  const [tick, setTick] = useState(0);
  const [selectedDay, setSelectedDay] = useState<number | "all">("all");
  const [pollNotice, setPollNotice] = useState("");
  const action = useAction();

  useEffect(() => {
    const timer = window.setInterval(() => setTick((n) => n + 1), 8000);
    return () => window.clearInterval(timer);
  }, []);

  const { data, error, loading } = useLoad("/tracking/dashboard", tick);
  const schedule: Data[] = data?.schedule || [];
  const unscheduled: Data[] = data?.unscheduled || [];
  const arrivals: Data[] = data?.recent_arrivals || [];
  const decisions: Data[] = data?.decisions_needed || [];
  const radar: Data = data?.bd_radar || {};

  const visibleDays =
    selectedDay === "all"
      ? schedule
      : schedule.filter((d) => d.weekday === selectedDay);
  const totalActive =
    schedule.reduce((sum, d) => sum + (d.items?.length || 0), 0) +
    unscheduled.length;

  return (
    <div className="tracking-page">
      <Frame title="追番" tag={totalActive ? `正在追更 ${totalActive} 部` : undefined}>
        <div className="inline">
          <button
            type="button"
            disabled={action.busy}
            onClick={() =>
              action.run(async () => {
                setPollNotice("");
                const res = await api("/tracking/poll-all", "POST", {});
                setPollNotice(`已拉取 ${res.total || 0} 个活跃订阅`);
                window.dispatchEvent(new Event("hoshi:tracking-changed"));
                setTick((n) => n + 1);
              })
            }
          >
            <Icon name="refresh" size={15} />
            {action.busy ? "拉取中…" : "立即拉取全部"}
          </button>
        </div>
      </Frame>

      <Notice tone={error || action.message ? "error" : pollNotice ? "ok" : "info"}>
        {error || action.message || pollNotice || (loading && !data && "正在读取追番仪表盘…")}
      </Notice>

      {decisions.length > 0 && (
        <section className="panel tracking-decisions" aria-label="待拍板决策">
          <div className="sectionline">
            <div>
              <h2>待拍板决策</h2>
              <p className="muted">需要你确认或调整规则的订阅项，点击进入唯一季档案处理。</p>
            </div>
            <Pill tone="warn">{decisions.length} 项待处理</Pill>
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

      <div className="tracking-grid">
        <section className="panel tracking-schedule" aria-label="本周我的追更">
          <div className="sectionline">
            <div>
              <h2>本周我的追更</h2>
              <p className="muted">按放送日排布，点击任意番剧进入季档案调整规则与查看审计。</p>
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

          {data && totalActive === 0 ? (
            <Empty>
              还没有正在追更的新番。前往首页海报墙选择当季动画，开启 RSS 自动追更。
              <button className="primary" onClick={() => go("/wall")}>
                浏览新番海报墙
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
                          <a
                            key={item.collection_id}
                            className="tracking-card"
                            href={"#/collections/" + item.collection_id}
                          >
                            <div className="cover">
                              <Cover src={item.poster} alt="" />
                            </div>
                            <div className="tracking-card-body">
                              <strong>{item.title}</strong>
                              <div className="tracking-card-meta">
                                {item.subgroup && <Pill tone="muted">{item.subgroup}</Pill>}
                                <span>
                                  已收 {item.published} / {item.total} 集
                                </span>
                                {item.latest_key && <code>{item.latest_key}</code>}
                              </div>
                              {item.last_error ? (
                                <small className="tracking-err">{item.last_error}</small>
                              ) : (
                                <small className="muted">
                                  最近检查：{formatShortTime(item.last_polled_at)}
                                </small>
                              )}
                            </div>
                            <Icon name="right" size={16} />
                          </a>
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
                      <a
                        key={item.collection_id}
                        className="tracking-card"
                        href={"#/collections/" + item.collection_id}
                      >
                        <div className="cover">
                          <Cover src={item.poster} alt="" />
                        </div>
                        <div className="tracking-card-body">
                          <strong>{item.title}</strong>
                          <div className="tracking-card-meta">
                            {item.subgroup && <Pill tone="muted">{item.subgroup}</Pill>}
                            <span>
                              已收 {item.published} / {item.total} 集
                            </span>
                          </div>
                        </div>
                        <Icon name="right" size={16} />
                      </a>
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
                {arrivals.map((a, idx) => (
                  <li key={`${a.collection_id}-${a.target_key}-${idx}`}>
                    <a href={"#/collections/" + a.collection_id}>
                      <div className="arrival-head">
                        <strong>{a.title}</strong>
                        <span className="arrival-badges">
                          {a.target_key && <Pill tone="ok">{a.target_key}</Pill>}
                          {a.revision > 1 && <Pill tone="info">v{a.revision}</Pill>}
                        </span>
                      </div>
                      <small className="muted">
                        {[a.group, formatShortTime(a.seen_at)].filter(Boolean).join(" · ")}
                      </small>
                    </a>
                  </li>
                ))}
              </ol>
            ) : (
              <p className="muted tracking-side-empty">最近 7 天暂无自动命中入库的新集。</p>
            )}
          </section>

          <section className="panel tracking-radar" aria-label="蓝光雷达">
            <div className="sectionline">
              <div>
                <h2>蓝光雷达</h2>
                <small className="muted">完结后自动停订 WEB 并衔接蓝光洗版</small>
              </div>
              <Pill tone={radar.bd_tracking_enabled ? "ok" : "muted"}>
                {radar.bd_tracking_enabled ? "追踪已开启" : "追踪未开启"}
              </Pill>
            </div>
            <div className="radar-stats">
              <div>
                <b>{radar.tracking_count || 0}</b>
                <span>追更中</span>
              </div>
              <div>
                <b>{radar.aired_waiting_count || 0}</b>
                <span>待出蓝光</span>
              </div>
              <div>
                <b>{radar.watching_bd_count || 0}</b>
                <span>蓝光处理中</span>
              </div>
              <div>
                <b>{radar.archived_count || 0}</b>
                <span>已归档</span>
              </div>
            </div>
            {radar.items?.length > 0 && (
              <ul className="radar-list">
                {radar.items.map((item: Data) => (
                  <li key={item.collection_id}>
                    <a href={"#/collections/" + item.collection_id}>
                      <span>{item.title}</span>
                      <Pill tone="muted">
                        {lifecycleLabels[item.lifecycle] || item.lifecycle}
                      </Pill>
                    </a>
                  </li>
                ))}
              </ul>
            )}
            <div className="actions">
              <button type="button" onClick={() => go("/settings?section=tracking")}>
                前往「追番与洗版」设置
              </button>
            </div>
          </section>
        </div>
      </div>
    </div>
  );
}
