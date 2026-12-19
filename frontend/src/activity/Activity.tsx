import React, { useState } from "react";
import { Empty, Frame, Notice } from "../components/ui";
import { useLoad } from "../api/load";
import { Icon } from "../components/icons";
import type { ActivityEvent, ActivityPage } from "../api/types";
import { IconName } from "../components/icons";
import { usePollTick } from "../lib/polling";
import "./activity.css";

const formatTime = new Intl.DateTimeFormat("zh-CN", {
  hour: "2-digit",
  minute: "2-digit",
  hour12: false,
});
const formatFullTime = new Intl.DateTimeFormat("zh-CN", {
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
  hour12: false,
});
const formatDay = new Intl.DateTimeFormat("zh-CN", {
  month: "long",
  day: "numeric",
  weekday: "long",
});

type Filter = "all" | "tracking" | "download" | "subtitle" | "library" | "system" | "attention";

// 类别：图标块颜色见 activity.css 的 .cat-*
const KINDS: { key: Filter; name: string; icon: IconName }[] = [
  { key: "all", name: "全部", icon: "log" },
  { key: "tracking", name: "追番", icon: "rss" },
  { key: "download", name: "下载", icon: "download" },
  { key: "subtitle", name: "字幕", icon: "captions" },
  { key: "library", name: "入库", icon: "box" },
  { key: "system", name: "系统", icon: "settings" },
];
const ATTENTION = { key: "attention" as Filter, name: "待处理", icon: "alert" as IconName };
const ICONS: Record<string, IconName> = Object.fromEntries(
  KINDS.map((kind) => [kind.key, kind.icon]),
);

function kindOf(entry: ActivityEvent): string {
  const category: string = entry.category;
  return ICONS[category] && category !== "all" ? category : "system";
}

function dayName(time: Date): [string, string] {
  const now = new Date();
  const todayStart = new Date(now.getFullYear(), now.getMonth(), now.getDate());
  const targetStart = new Date(time.getFullYear(), time.getMonth(), time.getDate());
  const diffDays = Math.round(
    (todayStart.getTime() - targetStart.getTime()) / 86_400_000,
  );
  const label = formatDay.format(time);
  return diffDays === 0 ? ["今天", label] : diffDays === 1 ? ["昨天", label] : [label, ""];
}

function matches(entry: ActivityEvent, filter: Filter) {
  if (filter === "all") return true;
  if (filter === "attention") return Boolean(entry.attention);
  return kindOf(entry) === filter;
}

export default function Activity() {
  const [cursors, setCursors] = useState<number[]>([]);
  const [tick, refresh] = useState(0);
  const [filter, setFilter] = useState<Filter>("all");
  const before = cursors[cursors.length - 1];
  const poll = usePollTick(5000, { enabled: !before });
  const { data, error, loading } = useLoad<ActivityPage>(
    "/activity" + (before ? "?before=" + before : ""),
    tick + poll,
  );
  const all = data?.items || [];
  const nextBefore = data?.next_before;
  const items = all.filter((entry) => matches(entry, filter));
  const chosen = [...KINDS, ATTENTION].find((kind) => kind.key === filter)!;
  let day = "";
  return (
    <div className="activity-page">
      <aside className="activity-side">
        <Frame title="活动日志" />
        <p className="activity-summary">
          {data
            ? (before ? "更早的 " : "最近 ") +
              all.length +
              " 条" +
              (before ? "" : " · 自动更新")
            : "正在读取…"}
        </p>
        <div className="activity-filters" role="group" aria-label="按类别筛选">
          {[...KINDS, ATTENTION].map((kind) => {
            const count = all.filter((entry) => matches(entry, kind.key)).length;
            return (
              <button
                key={kind.key}
                className={
                  "cat-" + kind.key + (kind.key === "attention" ? " activity-filter-attention" : "")
                }
                aria-pressed={filter === kind.key}
                onClick={() => setFilter(kind.key)}
              >
                <span className="activity-badge" aria-hidden="true">
                  <Icon name={kind.icon} size={14} />
                </span>
                <span className="activity-filter-name">{kind.name}</span>
                <span className="activity-count">{count}</span>
              </button>
            );
          })}
        </div>
        <button
          className="activity-refresh"
          onClick={() => {
            setCursors([]);
            refresh((n) => n + 1);
          }}
        >
          <Icon name="refresh" size={15} />
          刷新日志
        </button>
      </aside>
      <section className="activity-main" aria-label="日志内容">
        <Notice tone={error ? "error" : "info"}>
          {error || (!data && "正在读取日志…")}
        </Notice>
        {items.length > 0 && (
          <ol className="activity-feed" aria-label="最近活动">
            {items.map((entry) => {
              const time = new Date(entry.time);
              const [name, date] = dayName(time);
              const first = name !== day;
              day = name;
              const kind = kindOf(entry);
              return (
                <li
                  key={entry.id}
                  className={
                    "cat-" +
                    kind +
                    (entry.attention ? " needs-attention" : "") +
                    (first ? " starts-day" : "")
                  }
                >
                  {first && (
                    <h2>
                      {name}
                      {date && <small>{date}</small>}
                    </h2>
                  )}
                  <time dateTime={entry.time} title={formatFullTime.format(time)}>
                    {formatTime.format(time)}
                  </time>
                  <span className="activity-badge" aria-hidden="true">
                    <Icon name={entry.attention ? "alert" : ICONS[kind]} size={16} />
                  </span>
                  <div className="activity-entry">
                    <strong>{entry.label}</strong>
                    {entry.detail && <p>{entry.detail}</p>}
                  </div>
                  {entry.title &&
                    (entry.collection_id ? (
                      <a className="activity-work" href={"#/collections/" + entry.collection_id}>
                        <span>{entry.title}</span>
                        <Icon name="right" size={14} />
                      </a>
                    ) : (
                      <span className="activity-work">
                        <span>{entry.title}</span>
                      </span>
                    ))}
                </li>
              );
            })}
          </ol>
        )}
        {data && !items.length && (
          <Empty>
            {filter === "all" ? "暂无活动记录" : "这一页没有「" + chosen.name + "」记录"}
          </Empty>
        )}
        <div className="pager">
          {before && (
            <button
              disabled={loading}
              onClick={() => setCursors((v) => v.slice(0, -1))}
            >
              较新记录
            </button>
          )}
          {nextBefore && (
            <button
              disabled={loading}
              onClick={() => setCursors((v) => [...v, nextBefore])}
            >
              更早记录
            </button>
          )}
        </div>
      </section>
    </div>
  );
}
