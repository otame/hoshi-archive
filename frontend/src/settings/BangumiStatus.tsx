import { Notice } from "../components/ui";
import { api, Data } from "../api/client";
import { useAction } from "../api/load";
import { BANGUMI_LABELS, BangumiMark } from "../lib/bangumi";

// 已连接的 Bangumi 账号：收藏同步到了哪里，以及「立即同步收藏」。
// /bangumi/status 由设置页统一读取（侧栏的异常标记、观看进度回写一栏也要用）。
export default function BangumiStatus({
  data,
  error,
  blocked,
  disabled = false,
  onChanged,
}: {
  data: Data | null;
  error: string;
  blocked: string;
  disabled?: boolean;
  onChanged: () => void;
}) {
  const action = useAction();
  if (!data) return error ? <Notice tone="error">{error}</Notice> : null;
  if (!data.configured) return null;
  const counts = (data.counts || {}) as Record<BangumiMark, number>;
  const summary = (Object.keys(BANGUMI_LABELS) as BangumiMark[])
    .filter((k) => counts[k])
    .map((k) => `${BANGUMI_LABELS[k]} ${counts[k]}`)
    .join(" · ");
  return (
    <div className="plex-index bangumi-index">
      <h3>收藏同步</h3>
      {data.account ? (
        <p>
          已连接 {data.account.nickname}（@{data.account.username}）
          {data.synced > 0 &&
            ` · 上次同步 ${new Date(data.synced * 1000).toLocaleString("zh-CN")}`}
          {summary && <> · 动画 {summary}</>}
        </p>
      ) : (
        <p>{data.syncing ? "正在读取 Bangumi 收藏…" : "保存令牌后会读取一次收藏。"}</p>
      )}
      <Notice tone={error || action.message || data.error ? "error" : "info"}>
        {error || action.message || data.error}
      </Notice>
      <div className="settings-action">
        <button
          type="button"
          disabled={Boolean(blocked) || disabled || action.busy || data.syncing}
          title={blocked || undefined}
          onClick={() =>
            action.run(async () => {
              await api("/bangumi/sync", "POST");
              onChanged();
            })
          }
        >
          {data.syncing ? "正在同步…" : "立即同步收藏"}
        </button>
        {blocked && <small className="settings-blocked">{blocked}</small>}
      </div>
    </div>
  );
}
