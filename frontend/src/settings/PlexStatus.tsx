import { useState } from "react";
import { Notice } from "../components/ui";
import { api } from "../api/client";
import { useAction, useLoad } from "../api/load";
import { usePollTick } from "../lib/polling";
import type { PlexStatus as PlexState } from "../api/types";

// 设置 →「媒体服务器」里依赖 Plex 状态的三张卡：媒体库索引与同步、Webhook、媒体库片源识别。
// /plex/status 由设置页统一读取（侧栏的异常标记也要用），这里只负责展示和操作。

// 浏览器只在 HTTPS 或 localhost 下提供 navigator.clipboard；局域网里用 http://NAS地址 打开时
// 它不存在，所以退回到选中输入框再执行复制。
async function copyText(text: string, field?: HTMLInputElement | null) {
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // 权限被拒时也走下面的老办法。
  }
  if (!field) return false;
  field.focus();
  field.select();
  try {
    return document.execCommand("copy");
  } catch {
    return false;
  }
}

/** 媒体库索引：上次同步的时间和数量，以及「同步 Plex 媒体库」。blocked 是先要保存的原因。 */
export function PlexIndex({
  data,
  error,
  blocked,
  disabled = false,
  onChanged,
}: {
  data: PlexState | null;
  error: string;
  blocked: string;
  disabled?: boolean;
  onChanged: () => void;
}) {
  const action = useAction();
  if (!data) return <Notice tone={error ? "error" : "info"}>{error || "正在读取媒体库索引…"}</Notice>;
  const updated = data.updated ?? 0;
  return (
    <div className="plex-index">
      {updated > 0 && (
        <p>
          上次同步 {new Date(updated * 1000).toLocaleString("zh-CN")} ·{" "}
          {data.counts?.works} 部作品 · {data.counts?.episodes} 集剧集
        </p>
      )}
      <Notice tone={error || action.message || data.state === "error" ? "error" : "info"}>
        {error || action.message || data.message}
      </Notice>
      <div className="settings-action">
        <button
          type="button"
          disabled={Boolean(blocked) || disabled || action.busy || Boolean(data.syncing)}
          title={blocked || undefined}
          onClick={() =>
            action.run(async () => {
              await api("/plex/sync", "POST");
              window.dispatchEvent(new Event("plex-library-changed"));
              onChanged();
            })
          }
        >
          {data.syncing ? "正在同步…" : "同步 Plex 媒体库"}
        </button>
        {blocked && <small className="settings-blocked">{blocked}</small>}
      </div>
    </div>
  );
}

/** Webhook 地址：复制到 Plex；换地址前确认，旧地址会立刻失效。 */
export function PlexWebhook({ revision }: { revision: number }) {
  const [tick, refresh] = useState(0);
  // 填好 Webhook 后回到这里，不用刷新就能看到「最近一次通知」，确认它确实接通了。
  const beat = usePollTick(5000);
  const hook = useLoad("/plex/webhook", tick + revision + beat);
  const action = useAction();
  const [copied, setCopied] = useState(false);
  const hookUrl = hook.data?.path ? location.origin + hook.data.path : "";
  const lastEvent = hook.data?.last;
  if (!hookUrl)
    return <Notice tone={hook.error ? "error" : "info"}>{hook.error || "正在读取 Webhook 地址…"}</Notice>;
  return (
    <div className="plex-webhook" role="group" aria-label="Plex 实时通知">
      <p>
        把下面的地址填到 Plex 的「设置 → Webhooks」里（需要 Plex Pass）。之后新文件被
        Plex 扫到、或者你看完一集，这里几秒内就会更新；不填的话每 15 分钟同步一次。
      </p>
      <div className="plex-webhook-url">
        <input
          type="text"
          readOnly
          aria-label="Webhook 地址"
          value={hookUrl}
          onFocus={(e) => e.currentTarget.select()}
        />
        <button
          type="button"
          onClick={async (e) => {
            const field = e.currentTarget.parentElement?.querySelector("input");
            if (await copyText(hookUrl, field)) {
              setCopied(true);
              setTimeout(() => setCopied(false), 1600);
            }
          }}
        >
          {copied ? "已复制" : "复制"}
        </button>
        <button
          type="button"
          className="quiet"
          disabled={action.busy}
          title="旧地址会立刻失效，需要到 Plex 里换成新的"
          onClick={() => {
            if (!window.confirm("换一个 Webhook 地址？旧地址会立刻失效，需要到 Plex 里换成新的。"))
              return;
            action.run(async () => {
              await api("/plex/webhook/rotate", "POST");
              refresh((n) => n + 1);
            });
          }}
        >
          换一个地址
        </button>
      </div>
      {action.message && <Notice tone="error">{action.message}</Notice>}
      <small>
        {lastEvent
          ? `最近一次通知：${new Date(lastEvent.at * 1000).toLocaleString("zh-CN")}（${lastEvent.event}）`
          : "还没有收到过通知。"}{" "}
        这个地址本身就是凭证，不要公开；观看进度读取的是当前令牌所属的 Plex 账户。
      </small>
    </div>
  );
}

/** 媒体库片源识别：按库指定默认 BD / WEB，存进设置草稿，随底部「保存设置」一起保存。 */
export function PlexSectionRules({
  data,
  urlChanged,
  disabled,
  tiers,
  onChange,
  invalid,
}: {
  data: PlexState | null;
  urlChanged: boolean;
  disabled: boolean;
  tiers: Record<string, string>;
  onChange: (next: Record<string, string>) => void;
  invalid?: boolean;
}) {
  const sections = Array.isArray(data?.sections) ? data.sections : [];
  const locked = disabled || urlChanged || Boolean(data?.syncing);
  function choose(key: string, tier: string) {
    if (locked) return;
    const next = { ...tiers };
    if (tier === "auto") delete next[key];
    else next[key] = tier;
    onChange(next);
  }
  return (
    <div className="plex-sections" aria-label="Plex 媒体库片源规则" data-field="plex_section_tiers">
      <p className="plex-sections-about">
        {urlChanged
          ? "检测到 Plex 服务器地址变更，请先保存并重新同步，再配置新服务器的媒体库规则。"
          : "默认按路径、压制组和媒体流特征自动区分（MKV 外挂字幕 / 无损音轨 → BD；MP4 内嵌 / MKV 内封 AAC → WEB）。若按库分开放置，可直接指定，保存后立即生效。"}
      </p>
      {sections.length > 0 ? (
        <ul className="plex-section-list">
          {sections.map((sec) => {
            const current =
              tiers[sec.key] === "bd" || tiers[sec.key] === "dvd" || tiers[sec.key] === "web"
                ? tiers[sec.key]
                : "auto";
            return (
              <li key={sec.key} className="plex-section-row">
                <div className="plex-section-meta">
                  <strong>
                    {sec.title}
                    <span className="plex-section-kind">
                      {sec.type === "movie" ? "电影库" : "剧集库"}
                    </span>
                  </strong>
                  {sec.locations && sec.locations.length > 0 && (
                    <small>{sec.locations.join(" · ")}</small>
                  )}
                </div>
                <select
                  aria-label={`${sec.title} 默认片源`}
                  aria-invalid={invalid || undefined}
                  value={current}
                  disabled={locked}
                  onChange={(e) => choose(sec.key, e.target.value)}
                >
                  <option value="auto">自动识别</option>
                  <option value="bd">默认 BD（压制源）</option>
                  <option value="dvd">默认 DVD（影碟源）</option>
                  <option value="web">默认 WEB（网源）</option>
                </select>
              </li>
            );
          })}
        </ul>
      ) : (
        <p className="muted">同步 Plex 媒体库后，这里列出各个电影库和剧集库。</p>
      )}
    </div>
  );
}
