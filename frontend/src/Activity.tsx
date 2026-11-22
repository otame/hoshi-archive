import React, { useEffect, useState } from "react";
import { Data, Empty, Frame, Notice, useLoad } from "./ui";
import "./activity.css";

const formatTime = new Intl.DateTimeFormat("zh-CN", {
  month: "2-digit",
  day: "2-digit",
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
  hour12: false,
});

export default function Activity() {
  const [cursors, setCursors] = useState<number[]>([]);
  const [tick, refresh] = useState(0);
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
  return (
    <>
      <Frame title="活动日志">
        <button
          onClick={() => {
            setCursors([]);
            refresh((n) => n + 1);
          }}
        >
          刷新日志
        </button>
      </Frame>
      <Notice>{error || (!data && "正在读取日志…")}</Notice>
      {!!data?.items.length && (
        <ol className="activity-feed" aria-label="最近活动">
          {data.items.map((entry: Data) => (
            <li
              key={entry.id}
              className={entry.attention ? "needs-attention" : ""}
            >
              <time dateTime={entry.time}>
                {formatTime.format(new Date(entry.time))}
              </time>
              <div>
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
          ))}
        </ol>
      )}
      {data && !data.items.length && <Empty>暂无活动记录</Empty>}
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
    </>
  );
}
