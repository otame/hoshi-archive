import React, { useEffect, useState } from "react";
import { api, Notice, PlexSection, useAction, useLoad } from "./ui";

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

export default function PlexStatus({
  revision,
  dirty,
  disabled = false,
  urlChanged = false,
  sectionTiers = {},
  onChangeSectionTiers,
}: {
  revision: number;
  dirty: boolean;
  disabled?: boolean;
  urlChanged?: boolean;
  sectionTiers?: Record<string, string>;
  onChangeSectionTiers?: (next: Record<string, string>) => void;
}) {
  const [tick, refresh] = useState(0);
  const { data, error } = useLoad("/plex/status", tick + revision);
  const action = useAction();
  useEffect(() => {
    if (!data?.syncing) return;
    const timer = setTimeout(() => refresh(n => n + 1), 1200);
    return () => clearTimeout(timer);
  }, [data]);
  // 填好 Webhook 后回到这里，不用刷新就能看到「最近一次通知」，确认它确实接通了。
  const [beat, setBeat] = useState(0);
  useEffect(() => {
    const timer = setInterval(() => setBeat(n => n + 1), 5000);
    return () => clearInterval(timer);
  }, []);
  const hook = useLoad("/plex/webhook", tick + revision + beat);
  const [copied, setCopied] = useState(false);
  if (!data || data.state === "unconfigured") return <Notice tone="error">{error}</Notice>;
  const hookUrl = hook.data?.path ? location.origin + hook.data.path : "";
  const lastEvent = hook.data?.last;
  const sections: PlexSection[] = Array.isArray(data.sections) ? data.sections : [];
  const sectionsLocked = disabled || urlChanged || action.busy || Boolean(data.syncing);

  function setSectionTier(key: string, tier: string) {
    if (!onChangeSectionTiers || sectionsLocked) return;
    const next = { ...sectionTiers };
    if (tier === "auto") {
      delete next[key];
    } else {
      next[key] = tier;
    }
    onChangeSectionTiers(next);
  }

  return (
    <div className="plex-index">
      <h3>媒体库索引</h3>
      {data.updated > 0 && (
        <p>
          上次同步 {new Date(data.updated * 1000).toLocaleString("zh-CN")} ·{" "}
          {data.counts.works} 部作品 · {data.counts.episodes} 集剧集
        </p>
      )}
      <Notice tone={error || action.message || data.state === "error" ? "error" : "info"}>
        {error || action.message || data.message}
      </Notice>
      <button
        type="button"
        disabled={dirty || disabled || action.busy || data.syncing}
        onClick={() =>
          action.run(async () => {
            await api("/plex/sync", "POST");
            window.dispatchEvent(new Event("plex-library-changed"));
            refresh(n => n + 1);
          })
        }
      >
        {data.syncing ? "正在同步…" : "同步 Plex 媒体库"}
      </button>
      {hookUrl && (
        <div className="plex-webhook" role="group" aria-label="Plex 实时通知">
          <h3>实时通知（Webhook）</h3>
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
              onClick={() =>
                action.run(async () => {
                  await api("/plex/webhook/rotate", "POST");
                  refresh(n => n + 1);
                })
              }
            >
              换一个地址
            </button>
          </div>
          <small>
            {lastEvent
              ? `最近一次通知：${new Date(lastEvent.at * 1000).toLocaleString("zh-CN")}（${lastEvent.event}）`
              : "还没有收到过通知。"}
            {" "}
            这个地址本身就是凭证，不要公开；观看进度读取的是当前令牌所属的 Plex 账户。
          </small>
        </div>
      )}
      {sections.length > 0 && onChangeSectionTiers && (
        <div className="plex-sections" aria-label="Plex 媒体库片源规则">
          <div className="plex-sections-head">
            <h4>媒体库默认片源</h4>
            <p>
              {urlChanged
                ? "检测到 Plex 服务器地址变更，请先保存并重新同步，再配置新服务器的媒体库规则。"
                : "默认按路径、压制组和媒体流特征自动区分（MKV 外挂字幕 / 无损音轨 → BD；MP4 内嵌 / MKV 内封 AAC → WEB）。若按库分开放置，可直接指定，保存后立即生效。"}
            </p>
          </div>
          <ul className="plex-section-list">
            {sections.map((sec) => {
              const current =
                sectionTiers[sec.key] === "bd" || sectionTiers[sec.key] === "web"
                  ? sectionTiers[sec.key]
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
                    value={current}
                    disabled={sectionsLocked}
                    onChange={(e) => setSectionTier(sec.key, e.target.value)}
                  >
                    <option value="auto">自动识别</option>
                    <option value="bd">默认 BD（压制源）</option>
                    <option value="web">默认 WEB（网源）</option>
                  </select>
                </li>
              );
            })}
          </ul>
        </div>
      )}
    </div>
  );
}
