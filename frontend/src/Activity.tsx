import React, { useEffect, useState } from "react";
import { Data, Empty, Frame, Icon, Notice, useLoad } from "./ui";
import "./activity.css";

const formatTime = new Intl.DateTimeFormat("zh-CN", {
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

function dayName(time: Date) {
  const now = new Date();
  const todayStart = new Date(now.getFullYear(), now.getMonth(), now.getDate());
  const targetStart = new Date(time.getFullYear(), time.getMonth(), time.getDate());
  const diffDays = Math.round(
    (todayStart.getTime() - targetStart.getTime()) / 86_400_000,
  );
  const label = formatDay.format(time);
  return diffDays === 0 ? "今天 · " + label : diffDays === 1 ? "昨天 · " + label : label;
}

export default function Activity() {
  const [cursors, setCursors] = useState<number[]>([]);
  const [tick, refresh] = useState(0);
  const [attention, setAttention] = useState(false);
  const before = cursors[cursors.length - 1];
  const { data, error, loading } = useLoad(
    "/activity" + (before ? "?before=" + before : ""),
    tick,
  );
  useEffect(() => {
    if (before) return;
    const timer = window.setInterval(() => refresh((n) => n + 1), 5000);
    return () => window.clearInterval(timer);
  }, [before]);
  const all: Data[] = data?.items || [];
  const items = attention ? all.filter((entry) => entry.attention) : all;
  let day = "";
  return (
    <div className="activity-page">
      <Frame title="活动日志">
        <div className="inline">
          <label className="activity-only">
            <input
              type="checkbox"
              checked={attention}
              onChange={(e) => setAttention(e.target.checked)}
            />
            只看待处理
          </label>
          <button
            onClick={() => {
              setCursors([]);
              refresh((n) => n + 1);
            }}
          >
            <Icon name="refresh" size={15} />
            刷新日志
          </button>
        </div>
      </Frame>
      <Notice tone={error ? "error" : "info"}>
        {error || (!data && "正在读取日志…")}
      </Notice>
      {items.length > 0 && (
        <ol className="activity-feed" aria-label="最近活动">
          {items.map((entry) => {
            const time = new Date(entry.time);
            const today = dayName(time);
            const first = today !== day;
            day = today;
            return (
              <li
                key={entry.id}
                className={
                  (entry.attention ? "needs-attention" : "") +
                  (first ? " starts-day" : "")
                }
              >
                {first && <h2>{today}</h2>}
                <time dateTime={entry.time}>{formatTime.format(time)}</time>
                <div className="activity-entry">
                  <strong>{entry.label}</strong>
                  {entry.title &&
                    (entry.collection_id ? (
                      <a href={"#/collections/" + entry.collection_id}>
                        {entry.title}
                      </a>
                    ) : (
                      <span>{entry.title}</span>
                    ))}
                  {entry.detail && <p>{entry.detail}</p>}
                </div>
              </li>
            );
          })}
        </ol>
      )}
      {data && !items.length && (
        <Empty>{attention ? "这一页没有待处理的记录" : "暂无活动记录"}</Empty>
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
        {data?.next_before && (
          <button
            disabled={loading}
            onClick={() => setCursors((v) => [...v, data.next_before])}
          >
            更早记录
          </button>
        )}
      </div>
    </div>
  );
}
