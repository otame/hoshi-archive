import { Pill } from "../components/ui";
import type { Data } from "../api/client";
import { bytes } from "../lib/format";
import { verdictBadge } from "./subscribeModel";

/** 试匹配预览的结果：命中与跳过的数目、读不到的订阅源、每一条的判定。 */
export function SubscribePreview({ preview }: { preview: Data }) {
  return (
    <div className="subscribe-preview" role="region" aria-label="试匹配预览结果">
      <div className="subscribe-preview-head">
        <h3>试匹配预览</h3>
        <div className="subscribe-preview-stats">
          <Pill tone="ok">命中 {preview.summary?.would_submit || 0}</Pill>
          {(preview.summary?.would_submit_v2 || 0) > 0 && (
            <Pill tone="info">v2 洗集 {preview.summary.would_submit_v2}</Pill>
          )}
          {(preview.summary?.would_submit_primary || 0) > 0 && (
            <Pill tone="info">主组洗版 {preview.summary.would_submit_primary}</Pill>
          )}
          <Pill tone="muted">跳过 {preview.summary?.skipped || 0}</Pill>
        </div>
      </div>
      {(preview.feed_errors || []).map((e: Data) => (
        <p key={e.feed} className="subscribe-preview-feed-error" role="alert">
          {e.feed} 的订阅源读取失败：{e.message}
        </p>
      ))}
      {preview.items?.length ? (
        <ul className="subscribe-preview-list">
          {preview.items.map((item: Data, i: number) => {
            const badge = verdictBadge(item.verdict);
            return (
              <li key={i + ":" + item.guid} className={"preview-item is-" + badge.tone}>
                <div className="preview-item-main">
                  <Pill tone={badge.tone}>{badge.label}</Pill>
                  {item.backup && (
                    <span className="preview-backup" title={item.feed}>
                      备用 · {item.feed}
                    </span>
                  )}
                  {item.parsed?.target_key && (
                    <code className="preview-key">
                      {item.parsed.target_key}
                      {item.parsed.revision > 1 ? ` v${item.parsed.revision}` : ""}
                    </code>
                  )}
                  <span className="preview-title">{item.title}</span>
                </div>
                <div className="preview-item-meta">
                  <small>{item.reason}</small>
                  {item.size_bytes != null && <small>{bytes(item.size_bytes)}</small>}
                </div>
              </li>
            );
          })}
        </ul>
      ) : (
        <p className="muted">当前订阅源暂无条目。</p>
      )}
    </div>
  );
}
