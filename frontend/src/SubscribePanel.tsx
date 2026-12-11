import React, { useEffect, useState } from "react";
import { api, bytes, Data, Icon, Notice, Pill, Tone, useAction } from "./ui";
import type {
  FeedSpec,
  SubscriptionPreviewRequest,
  SubscriptionUpsert,
  TrackingRules,
} from "./api/types";
import "./tracking-panel.css";

type FeedType = FeedSpec["type"];
type Resolution = NonNullable<TrackingRules["resolution"]>;
type SubtitleAssumption = NonNullable<SubscriptionUpsert["subtitle_assumption"]>;

// 新番追更只提供 WEB 更新快的 RSS 源；动漫花园 / Nyaa 偏 BD 检索，仅为旧订阅保留。
const sourceTabs: [FeedType, string][] = [
  ["mikan", "Mikan 蜜柑"],
  ["anibt", "AniBT"],
  ["animegarden", "AnimeGarden"],
  ["custom_rss", "自定义 RSS"],
];
const legacyTabs: Partial<Record<FeedType, string>> = {
  dmhy: "动漫花园（旧订阅）",
  nyaa: "Nyaa（旧订阅）",
};
const keywordSources: Partial<Record<FeedType, { label: string; hint: string }>> = {
  anibt: { label: "AniBT 检索关键词", hint: "按标题检索 anibt.net 的新番发布" },
  animegarden: {
    label: "AnimeGarden 检索关键词",
    hint: "按标题检索 animes.garden（动漫花园镜像）的新番发布",
  },
  dmhy: { label: "动漫花园检索关键词", hint: "" },
  nyaa: { label: "Nyaa 检索关键词", hint: "" },
};

type SubscribePanelProps = {
  mode: "create" | "edit";
  work: Data;
  selection?: Data;
  collectionId?: string;
  initial?: Data | null;
  suggestedOffset?: number;
  onSaved: (collectionId: string) => void;
  onDeleted?: () => void;
};

const verdictLabels: Record<string, { label: string; tone: Tone | "muted" }> = {
  submit: { label: "命中下载", tone: "ok" },
  submit_v2: { label: "v2 洗集", tone: "info" },
  skipped_regex: { label: "正则跳过", tone: "muted" },
  skipped_batch: { label: "跳过合集", tone: "muted" },
  skipped_bd_source: { label: "跳过 BD 源", tone: "muted" },
  skipped_special: { label: "跳过小数/总集篇", tone: "muted" },
  skipped_unparsed: { label: "未识别集号", tone: "warn" },
  skipped_before_start: { label: "低于起始集", tone: "muted" },
  skipped_out_of_scope: { label: "超出目标范围", tone: "muted" },
  skipped_already_bd: { label: "已有 BD", tone: "ok" },
  skipped_lower_rev: { label: "已有同版", tone: "muted" },
  skipped_v2_disabled: { label: "v2 未开启", tone: "muted" },
  skipped_in_flight: { label: "在途下载", tone: "muted" },
  skipped_duplicate: { label: "重复哈希", tone: "muted" },
  submit_error: { label: "提交失败", tone: "error" },
};

// "2026-11-28 02:31" → "11-28"（今年）或 "2025-11-28"
function releaseDay(stamp: string) {
  const day = String(stamp || "").slice(0, 10);
  return day.startsWith(new Date().getFullYear() + "-") ? day.slice(5) : day;
}

function subgroupProgress(sg: Data) {
  return [
    sg.latest_episode ? `更新至第 ${sg.latest_episode} 集` : "",
    sg.updated_at ? releaseDay(sg.updated_at) : "",
  ]
    .filter(Boolean)
    .join(" · ");
}

// 选中字幕组后列出它在蜜柑上的最近发布，方便判断更新进度和发布格式再订阅。
function MikanReleases({ group }: { group: Data }) {
  const [expanded, setExpanded] = useState(false);
  const releases: Data[] = group.releases || [];
  const shown = expanded ? releases : releases.slice(0, 5);
  return (
    <section className="mikan-releases" aria-label={`${group.name} 最近发布`}>
      <header>
        <div>
          <strong>{group.name}</strong>
          <span>
            {group.latest_episode
              ? `更新至第 ${group.latest_episode} 集`
              : "未识别到集数"}
            {group.updated_at ? ` · 最近发布 ${group.updated_at}` : ""}
          </span>
        </div>
        {(group.tags || []).length > 0 && (
          <ul className="mikan-tags" aria-label="发布格式">
            {(group.tags as string[]).map((tag) => (
              <li key={tag}>{tag}</li>
            ))}
          </ul>
        )}
      </header>
      {releases.length ? (
        <ol className="mikan-release-list" aria-label="发布记录">
          {shown.map((r, i) => (
            <li key={i + r.title}>
              <span className="mikan-release-title">{r.title}</span>
              <small>
                {[r.episode ? `第 ${r.episode} 集` : "", r.size, r.published]
                  .filter(Boolean)
                  .join(" · ")}
              </small>
            </li>
          ))}
        </ol>
      ) : (
        <p className="muted">蜜柑上暂时没有这个字幕组的发布记录。</p>
      )}
      {(releases.length > 5 || group.more) && (
        <div className="mikan-release-more">
          {releases.length > 5 && (
            <button type="button" className="textbtn" onClick={() => setExpanded((v) => !v)}>
              {expanded ? "收起" : `显示全部 ${releases.length} 条`}
            </button>
          )}
          {group.more && expanded && (
            <small className="muted">蜜柑番剧页只列出最近 {releases.length} 条</small>
          )}
        </div>
      )}
    </section>
  );
}

export function verdictBadge(verdict: string) {
  return verdictLabels[verdict] || { label: verdict || "未知", tone: "muted" as const };
}

export default function SubscribePanel({
  mode,
  work,
  selection,
  collectionId,
  initial,
  suggestedOffset = 0,
  onSaved,
  onDeleted,
}: SubscribePanelProps) {
  const firstFeed = initial?.feeds?.[0] || {};
  const [feedType, setFeedType] = useState<FeedType>(
    (firstFeed.type as FeedType) || "mikan",
  );
  const [mikanQuery, setMikanQuery] = useState<string>(work?.title || "");
  const [mikanResults, setMikanResults] = useState<Data[]>([]);
  const [selectedBangumi, setSelectedBangumi] = useState<string>(
    firstFeed.bangumi_id || "",
  );
  const [subgroups, setSubgroups] = useState<Data[]>([]);
  const [selectedSubgroup, setSelectedSubgroup] = useState<string>(
    firstFeed.subgroup_id || "",
  );
  const [subgroupName, setSubgroupName] = useState<string>(
    firstFeed.subgroup_name || "",
  );
  const [feedUrl, setFeedUrl] = useState<string>(firstFeed.url || "");
  const [keyword, setKeyword] = useState<string>(
    firstFeed.keyword || work?.title || "",
  );

  const [includeRegex, setIncludeRegex] = useState<string>(
    initial?.rules?.include_regex || "",
  );
  const [excludeRegex, setExcludeRegex] = useState<string>(
    initial?.rules?.exclude_regex || "",
  );
  const [resolution, setResolution] = useState<Resolution>(
    initial?.rules?.resolution || "",
  );
  const [releaseGroup, setReleaseGroup] = useState<string>(
    initial?.rules?.release_group || "",
  );
  const [skipBatches, setSkipBatches] = useState<boolean>(
    initial?.rules?.skip_batches ?? true,
  );
  const [episodeOffset, setEpisodeOffset] = useState<number>(
    initial ? Number(initial.episode_offset || 0) : suggestedOffset,
  );
  const [startEpisode, setStartEpisode] = useState<number>(
    initial ? Number(initial.start_episode || 1) : suggestedOffset + 1,
  );
  const [subtitleAssumption, setSubtitleAssumption] = useState<SubtitleAssumption>(
    initial?.subtitle_assumption || "hardsub_zh_hans",
  );
  const [allowV2Replace, setAllowV2Replace] = useState<boolean>(
    Boolean(initial?.allow_v2_replace),
  );
  const [skipSpecials, setSkipSpecials] = useState<boolean>(
    initial?.skip_specials ?? true,
  );
  const [enabled, setEnabled] = useState<boolean>(initial?.enabled ?? true);

  const [preview, setPreview] = useState<Data | null>(null);
  const [statusMsg, setStatusMsg] = useState<string>("");
  const [confirmDelete, setConfirmDelete] = useState<boolean>(false);
  const searchAction = useAction();
  const previewAction = useAction();
  const saveAction = useAction();

  useEffect(() => {
    if (mode === "create" && !initial) {
      setEpisodeOffset(suggestedOffset);
      setStartEpisode(suggestedOffset + 1);
    }
  }, [suggestedOffset, mode, initial]);

  function buildFeedSpec(): FeedSpec {
    if (feedType === "mikan") {
      return {
        type: "mikan",
        bangumi_id: selectedBangumi,
        subgroup_id: selectedSubgroup,
        subgroup_name: subgroupName,
        url: feedUrl,
      };
    }
    if (keywordSources[feedType]) {
      return { type: feedType, keyword: keyword.trim() };
    }
    return { type: "custom_rss", url: feedUrl.trim() };
  }

  function buildRules(): TrackingRules {
    return {
      include_regex: includeRegex.trim(),
      exclude_regex: excludeRegex.trim(),
      resolution,
      release_group: releaseGroup.trim(),
      skip_batches: skipBatches,
    };
  }

  const extraFeeds: FeedSpec[] =
    mode === "edit" && Array.isArray(initial?.feeds) ? initial.feeds.slice(1) : [];

  const hasStoredSecret = Boolean(firstFeed.has_secret);
  const keepingStoredSecret =
    mode === "edit" && hasStoredSecret && feedType === (firstFeed.type as FeedType);

  const feedReady =
    feedType === "mikan"
      ? Boolean(feedUrl || selectedBangumi || keepingStoredSecret)
      : feedType === "custom_rss"
        ? Boolean(feedUrl.trim() || keepingStoredSecret)
        : Boolean(keyword.trim());

  async function doMikanSearch() {
    const q = mikanQuery.trim();
    if (!q) return;
    setStatusMsg("");
    setPreview(null);
    setSelectedBangumi("");
    setSubgroups([]);
    setSelectedSubgroup("");
    setSubgroupName("");
    setFeedUrl("");
    const res = await api("/tracking/mikan/search?q=" + encodeURIComponent(q));
    const hits: Data[] = res.items || [];
    setMikanResults(hits);
    if (hits.length === 1) {
      await loadSubgroups(hits[0].mikan_bangumi_id);
    }
  }

  async function loadSubgroups(bangumiId: string) {
    setSelectedBangumi(bangumiId);
    setPreview(null);
    // Reset subgroup/feedUrl before loading new bangumi so stale feeds from a previous
    // selection can never leak into a newly picked bangumi.
    setSubgroups([]);
    setSelectedSubgroup("");
    setSubgroupName("");
    setFeedUrl("");
    const res = await api(
      "/tracking/mikan/" + encodeURIComponent(bangumiId) + "/subgroups",
    );
    const list: Data[] = res.items || [];
    setSubgroups(list);
    if (list.length > 0) {
      setSelectedSubgroup(list[0].subgroup_id);
      setSubgroupName(list[0].name);
      setFeedUrl(list[0].rss_url);
    }
  }

  async function doPreview() {
    setStatusMsg("");
    const payload: SubscriptionPreviewRequest = {
      feed: buildFeedSpec(),
      rules: buildRules(),
      episode_offset: episodeOffset,
      start_episode: startEpisode,
      skip_specials: skipSpecials,
      allow_v2_replace: allowV2Replace,
    };
    if (collectionId) {
      payload.collection_id = collectionId;
    } else if (selection) {
      Object.assign(payload, selection);
    }
    const res = await api("/subscriptions/preview", "POST", payload);
    setPreview(res);
  }

  async function doSave() {
    setStatusMsg("");
    const payload: SubscriptionUpsert = {
      feeds: [buildFeedSpec(), ...extraFeeds],
      rules: buildRules(),
      episode_offset: episodeOffset,
      start_episode: startEpisode,
      subtitle_assumption: subtitleAssumption,
      allow_v2_replace: allowV2Replace,
      skip_specials: skipSpecials,
      enabled,
    };
    if (collectionId) {
      await api("/collections/" + collectionId + "/subscription", "PUT", payload);
      setStatusMsg(mode === "edit" ? "已保存追更规则" : "已开启追番订阅");
      window.dispatchEvent(new Event("hoshi:tracking-changed"));
      onSaved(collectionId);
    } else {
      const res = await api("/subscriptions", "POST", {
        ...(selection || {}),
        ...payload,
      });
      window.dispatchEvent(new Event("hoshi:tracking-changed"));
      onSaved(res.collection.id);
    }
  }

  const busy = searchAction.busy || previewAction.busy || saveAction.busy;
  const errorText =
    searchAction.message || previewAction.message || saveAction.message;

  return (
    <section className="panel subscribe-panel" aria-label="新番 RSS 追更规则">
      <div className="sectionline">
        <div>
          <h2>{mode === "create" ? "订阅新番追更（RSS）" : "追更规则配置"}</h2>
          <p className="muted">
            单集自动拉取并按偏移映射入库；保存前可先试匹配预览，零副作用验证过滤规则。
          </p>
        </div>
        {mode === "edit" && (
          <label className="subscribe-enable-toggle">
            <input
              type="checkbox"
              checked={enabled}
              onChange={(e) => setEnabled(e.target.checked)}
            />
            <span>{enabled ? "自动轮询已开启" : "订阅已暂停"}</span>
          </label>
        )}
      </div>

      <div className="segments subscribe-source-tabs" role="group" aria-label="订阅片源模式">
        {[
          ...sourceTabs,
          ...(legacyTabs[firstFeed.type as FeedType]
            ? [[firstFeed.type, legacyTabs[firstFeed.type as FeedType]] as [FeedType, string]]
            : []),
        ].map(([k, label]) => (
          <button
            key={k}
            type="button"
            className={feedType === k ? "chosen" : ""}
            aria-pressed={feedType === k}
            onClick={() => {
              setFeedType(k);
              setPreview(null);
            }}
          >
            {label}
          </button>
        ))}
      </div>

      {feedType === "mikan" && (
        <div className="subscribe-source-box">
          <div className="inline">
            <label className="grow">
              搜索蜜柑计划番剧
              <input
                value={mikanQuery}
                onChange={(e) => setMikanQuery(e.target.value)}
                placeholder="输入番剧名称"
              />
            </label>
            <button
              type="button"
              disabled={busy || !mikanQuery.trim()}
              onClick={() => searchAction.run(doMikanSearch)}
            >
              <Icon name="search" size={15} />
              {searchAction.busy ? "搜索中…" : "搜索蜜柑"}
            </button>
          </div>
          {mikanResults.length > 0 && (
            <div className="mikan-results" role="group" aria-label="蜜柑搜索结果">
              {mikanResults.map((item) => (
                <button
                  key={item.mikan_bangumi_id}
                  type="button"
                  className={
                    "mikan-chip" +
                    (selectedBangumi === item.mikan_bangumi_id ? " chosen" : "")
                  }
                  onClick={() =>
                    searchAction.run(() => loadSubgroups(item.mikan_bangumi_id))
                  }
                >
                  {item.title}
                </button>
              ))}
            </div>
          )}
          {subgroups.length > 0 && (
            <div className="mikan-subgroups" role="group" aria-label="选择字幕组">
              <span className="muted">选择字幕组：</span>
              <div className="mikan-subgroup-list">
                {subgroups.map((sg) => (
                  <button
                    key={sg.subgroup_id}
                    type="button"
                    className={
                      "mikan-subgroup" +
                      (selectedSubgroup === sg.subgroup_id ? " chosen" : "")
                    }
                    aria-pressed={selectedSubgroup === sg.subgroup_id}
                    onClick={() => {
                      setSelectedSubgroup(sg.subgroup_id);
                      setSubgroupName(sg.name);
                      setFeedUrl(sg.rss_url);
                      setPreview(null);
                    }}
                  >
                    <strong>{sg.name}</strong>
                    {subgroupProgress(sg) && <small>{subgroupProgress(sg)}</small>}
                  </button>
                ))}
              </div>
              {subgroups
                .filter((sg) => sg.subgroup_id === selectedSubgroup)
                .map((sg) => (
                  <MikanReleases key={sg.subgroup_id} group={sg} />
                ))}
            </div>
          )}
          {feedUrl && (
            <p className="muted subscribe-feed-url">
              已选订阅：<code>{subgroupName ? `${subgroupName} · ` : ""}{feedUrl}</code>
            </p>
          )}
          {keepingStoredSecret && (
            <small className="muted">
              已保存含密钥的订阅地址（留空或保持不变将继续沿用）
            </small>
          )}
        </div>
      )}

      {keywordSources[feedType] && (
        <div className="subscribe-source-box">
          <label className="subscribe-field-full">
            {keywordSources[feedType]!.label}
            <input
              value={keyword}
              onChange={(e) => {
                setKeyword(e.target.value);
                setPreview(null);
              }}
              placeholder="例如：番名，或 字幕组 + 番名"
            />
          </label>
          {keywordSources[feedType]!.hint && (
            <small className="muted">
              {keywordSources[feedType]!.hint}。可先「试匹配预览」确认命中的字幕组与集号。
            </small>
          )}
        </div>
      )}

      {feedType === "custom_rss" && (
        <div className="subscribe-source-box">
          <label className="subscribe-field-full">
            自定义 HTTPS RSS 地址
            <input
              type="url"
              value={feedUrl}
              onChange={(e) => setFeedUrl(e.target.value)}
              placeholder={
                keepingStoredSecret
                  ? "已保存含密钥的订阅地址（留空或保持不变将继续沿用）"
                  : "https://example.com/rss.xml"
              }
            />
          </label>
          {keepingStoredSecret && (
            <small className="muted">
              已保存含密钥的订阅地址（留空或保持不变将继续沿用）
            </small>
          )}
          <small className="muted">
            出于安全防护，仅允许公网 HTTPS（443 端口）地址，禁止内网、回环地址或内嵌凭据。
          </small>
        </div>
      )}

      {extraFeeds.length > 0 && (
        <p className="muted">
          当前订阅另含 {extraFeeds.length} 个附加订阅源，保存此处规则时将自动保留。
        </p>
      )}

      <div className="subscribe-rules-grid">
        <label>
          包含正则（可选）
          <input
            value={includeRegex}
            onChange={(e) => setIncludeRegex(e.target.value)}
            placeholder="例如：简日|CHS"
          />
        </label>
        <label>
          排除正则（可选）
          <input
            value={excludeRegex}
            onChange={(e) => setExcludeRegex(e.target.value)}
            placeholder="例如：繁体|CHT"
          />
        </label>
        <label>
          分辨率偏好
          <select
            aria-label="分辨率偏好"
            value={resolution}
            onChange={(e) => setResolution(e.target.value as Resolution)}
          >
            <option value="">不限</option>
            <option value="2160p">2160p</option>
            <option value="1080p">1080p</option>
            <option value="720p">720p</option>
          </select>
        </label>
        <label>
          限定字幕组（可选）
          <input
            value={releaseGroup}
            onChange={(e) => setReleaseGroup(e.target.value)}
            placeholder="留空接受源内所有字幕组"
          />
        </label>
        <label>
          集号偏移
          <input
            type="number"
            aria-label="集号偏移"
            value={episodeOffset}
            onChange={(e) => setEpisodeOffset(Number(e.target.value) || 0)}
          />
          {suggestedOffset > 0 && (
            <small className="muted">
              检测到分割放送，已建议预填 +{suggestedOffset}
            </small>
          )}
        </label>
        <label>
          起始集数
          <input
            type="number"
            min={1}
            aria-label="起始集数"
            value={startEpisode}
            onChange={(e) => setStartEpisode(Math.max(1, Number(e.target.value) || 1))}
          />
        </label>
        <label className="subscribe-span-2">
          字幕形态声明
          <select
            aria-label="字幕形态声明"
            value={subtitleAssumption}
            onChange={(e) => setSubtitleAssumption(e.target.value as SubtitleAssumption)}
          >
            <option value="hardsub_zh_hans">
              内嵌 / 硬字幕简中（默认，自动满足字幕门控、不额外搜外挂字幕）
            </option>
            <option value="hardsub_zh_hant">内嵌 / 硬字幕繁中</option>
            <option value="detect">仅自动检测内封 / 外挂字幕轨</option>
          </select>
        </label>
      </div>

      <div className="checkrow subscribe-checks">
        <label>
          <input
            type="checkbox"
            checked={skipBatches}
            onChange={(e) => setSkipBatches(e.target.checked)}
          />
          跳过合集与多集范围包
        </label>
        <label>
          <input
            type="checkbox"
            checked={skipSpecials}
            onChange={(e) => setSkipSpecials(e.target.checked)}
          />
          跳过小数集与总集篇（如 07.5）
        </label>
        <label>
          <input
            type="checkbox"
            checked={allowV2Replace}
            onChange={(e) => setAllowV2Replace(e.target.checked)}
          />
          允许同组同后缀 v2 洗集（需全局开启）
        </label>
      </div>

      <Notice tone={errorText ? "error" : "ok"}>{errorText || statusMsg}</Notice>

      <div className="actions subscribe-actions">
        <button
          type="button"
          disabled={busy || !feedReady || (!collectionId && !(selection?.keys?.length))}
          onClick={() => previewAction.run(doPreview)}
        >
          <Icon name="eye" size={15} />
          {previewAction.busy ? "预览中…" : "试匹配预览"}
        </button>
        <button
          type="button"
          className="primary"
          disabled={busy || !feedReady || (!collectionId && !(selection?.keys?.length))}
          onClick={() => saveAction.run(doSave)}
        >
          <Icon name="rss" size={15} />
          {saveAction.busy
            ? "保存中…"
            : mode === "create"
              ? "开启追番订阅"
              : "保存追更规则"}
        </button>
        {mode === "edit" && collectionId && onDeleted && !confirmDelete && (
          <button
            type="button"
            className="quiet"
            disabled={busy}
            onClick={() => setConfirmDelete(true)}
          >
            取消订阅
          </button>
        )}
      </div>

      {confirmDelete && collectionId && onDeleted && (
        <div className="notice notice-warn subscribe-delete-confirm">
          <span>取消订阅后不再轮询 RSS，已入库的片单和媒体文件保持不变。</span>
          <div className="actions">
            <button type="button" onClick={() => setConfirmDelete(false)}>
              保留订阅
            </button>
            <button
              type="button"
              className="danger"
              disabled={busy}
              onClick={() =>
                saveAction.run(async () => {
                  await api("/collections/" + collectionId + "/subscription", "DELETE");
                  window.dispatchEvent(new Event("hoshi:tracking-changed"));
                  onDeleted();
                })
              }
            >
              确认取消订阅
            </button>
          </div>
        </div>
      )}

      {preview && (
        <div className="subscribe-preview" role="region" aria-label="试匹配预览结果">
          <div className="subscribe-preview-head">
            <h3>实时回放预览</h3>
            <div className="subscribe-preview-stats">
              <Pill tone="ok">命中 {preview.summary?.would_submit || 0}</Pill>
              {(preview.summary?.would_submit_v2 || 0) > 0 && (
                <Pill tone="info">v2 洗集 {preview.summary.would_submit_v2}</Pill>
              )}
              <Pill tone="muted">跳过 {preview.summary?.skipped || 0}</Pill>
            </div>
          </div>
          {preview.items?.length ? (
            <ul className="subscribe-preview-list">
              {preview.items.map((item: Data) => {
                const badge = verdictBadge(item.verdict);
                return (
                  <li key={item.guid} className={"preview-item is-" + badge.tone}>
                    <div className="preview-item-main">
                      <Pill tone={badge.tone}>{badge.label}</Pill>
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
      )}
    </section>
  );
}
