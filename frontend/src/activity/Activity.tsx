import { useState } from "react";
import { Empty, Frame, Notice } from "../components/ui";
import { Icon } from "../components/icons";
import type { ActivityEvent, ActivityQuery } from "../api/types";
import { IconName } from "../components/icons";
import { ActivityPager, useActivityPage } from "./ActivityPager";
import { PendingItems, usePending } from "./Pending";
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

type Filter = NonNullable<ActivityQuery["category"]>;
type Scope = NonNullable<ActivityQuery["scope"]>;

// 类别：图标块颜色见 activity.css 的 .cat-*
const KINDS: { key: Filter; name: string; icon: IconName }[] = [
  { key: "all", name: "全部", icon: "log" },
  { key: "tracking", name: "追番", icon: "rss" },
  { key: "download", name: "下载", icon: "download" },
  { key: "subtitle", name: "字幕", icon: "captions" },
  { key: "library", name: "入库", icon: "box" },
  { key: "system", name: "系统", icon: "settings" },
];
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

export default function Activity({ pending: opened }: { pending: boolean }) {
  const [showPending, setShowPending] = useState(opened);
  const todo = usePending();
  const [scope, setScope] = useState<Scope>("key");
  const [filter, setFilter] = useState<Filter>("all");
  const { data, error, before, refresh, pager } = useActivityPage({ scope, category: filter });
  const items = data?.items || [];
  const chosen = KINDS.find((kind) => kind.key === filter)!;
  let day = "";
  return (
    <div className="activity-page">
      <aside className="activity-side">
        <Frame title="活动日志" />
        <p className="activity-summary">
          {showPending
            ? "现在等你处理的事"
            : before
              ? "更早的记录"
              : "最新记录 · 自动更新"}
        </p>
        <div className="segments activity-scope" role="group" aria-label="日志范围" hidden={showPending}>
          {(["key", "all"] as const).map((value) => (
            <button
              key={value}
              className={scope === value ? "chosen" : ""}
              aria-pressed={scope === value}
              onClick={() => {
                setScope(value);
                refresh();
              }}
            >
              {value === "key" ? "关键动态" : "全部过程"}
            </button>
          ))}
        </div>
        <div className="activity-filters" role="group" aria-label="按类别筛选">
          {KINDS.map((kind) => (
            <button
              key={kind.key}
              className={"cat-" + kind.key}
              aria-pressed={!showPending && filter === kind.key}
              onClick={() => {
                setShowPending(false);
                setFilter(kind.key);
                refresh();
              }}
            >
              <span className="activity-badge" aria-hidden="true">
                <Icon name={kind.icon} size={14} />
              </span>
              <span className="activity-filter-name">{kind.name}</span>
            </button>
          ))}
          <button
            className="cat-attention activity-filter-attention"
            aria-pressed={showPending}
            onClick={() => {
              setShowPending(true);
              todo.refresh();
            }}
          >
            <span className="activity-badge" aria-hidden="true">
              <Icon name="alert" size={14} />
            </span>
            <span className="activity-filter-name">待处理</span>
            {todo.data && <span className="activity-count">{todo.data.total}</span>}
          </button>
        </div>
        <button className="activity-refresh" onClick={showPending ? todo.refresh : refresh}>
          <Icon name="refresh" size={15} />
          {showPending ? "刷新" : "刷新日志"}
        </button>
      </aside>
      {showPending ? (
        <PendingItems {...todo} />
      ) : (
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
              {filter === "all" ? "暂无活动记录" : "暂无「" + chosen.name + "」记录"}
            </Empty>
          )}
          <ActivityPager {...pager} />
        </section>
      )}
    </div>
  );
}
