import React, { useEffect, useRef, useState } from "react";
import { Notice, Pill, Tone } from "../components/ui";
import { api, Data } from "../api/client";
import { useAction } from "../api/load";
import { bytes } from "../lib/format";
import { Icon } from "../components/icons";
import type {
  FeedSpec,
  SubscriptionPreviewRequest,
  SubscriptionUpsert,
  TrackingRules,
} from "../api/types";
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

const subtitleLabels: Record<SubtitleAssumption, string> = {
  hardsub_zh_hans: "内嵌简中",
  hardsub_zh_hant: "内嵌繁中",
  detect: "自动检测字幕轨",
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
  submit_primary: { label: "主组洗版", tone: "info" },
  deferred_primary: { label: "等备用入库", tone: "info" },
  skipped_backup: { label: "备用不需要", tone: "muted" },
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

// 一个字幕组的最近发布：选中时才去蜜柑读（每组约 3 秒），读完留着，再点回来不用重读。
type ReleaseState = { data?: Data; error?: string };

function subgroupProgress(sg: Data, detail?: Data) {
  return [
    detail?.latest_episode ? `更新至第 ${detail.latest_episode} 集` : "",
    sg.updated_at ? releaseDay(sg.updated_at) : "",
  ]
    .filter(Boolean)
    .join(" · ");
}

type SubgroupRole = "primary" | "backup" | null;

// 一个字幕组：点卡片设为主字幕组；右上角勾「备用」，主字幕组还没更新时先下它的。
function SubgroupCard({
  sg,
  progress,
  role,
  onPrimary,
  onBackup,
}: {
  sg: Data;
  progress: string;
  role: SubgroupRole;
  onPrimary: () => void;
  onBackup: (on: boolean) => void;
}) {
  return (
    <div className={"mikan-subgroup-card" + (role ? " is-" + role : "")}>
      <button
        type="button"
        className={"mikan-subgroup" + (role === "primary" ? " chosen" : "")}
        aria-pressed={role === "primary"}
        onClick={onPrimary}
      >
        <strong>{sg.name}</strong>
        {progress && <small>{progress}</small>}
      </button>
      {role === "primary" ? (
        <span className="mikan-role">主字幕组</span>
      ) : (
        <label
          className="mikan-role mikan-backup-toggle"
          title="主字幕组还没更新时先下这一组的；主字幕组出了就换掉它，没下完超过 1 小时的直接删掉改下主字幕组的"
        >
          <input
            type="checkbox"
            checked={role === "backup"}
            aria-label={sg.name + " 设为备用字幕组"}
            onChange={(e) => onBackup(e.target.checked)}
          />
          <span aria-hidden="true">{role === "backup" ? "✓ 备用" : "+ 备用"}</span>
        </label>
      )}
    </div>
  );
}

// 选中字幕组后列出它在蜜柑上的最近发布，方便判断更新进度和发布格式再订阅。
function MikanReleases({
  name,
  role,
  state,
  onRetry,
}: {
  name: string;
  role?: SubgroupRole;
  state?: ReleaseState;
  onRetry: () => void;
}) {
  const [expanded, setExpanded] = useState(false);
  const group = state?.data;
  const roleTag = role && (
    <span className={"mikan-releases-role is-" + role}>
      {role === "primary" ? "主字幕组" : "备用字幕组"}
    </span>
  );
  if (!group) {
    return (
      <section
        className="mikan-releases"
        aria-label={`${name} 最近发布`}
        aria-busy={!state?.error}
      >
        <header>
          <div>
            <strong>{name}</strong>
            {roleTag}
          </div>
        </header>
        {state?.error ? (
          <div className="mikan-release-more">
            <span className="mikan-release-error" role="alert">
              读取最近发布失败：{state.error}
            </span>
            <button type="button" className="textbtn" onClick={onRetry}>
              重试
            </button>
          </div>
        ) : (
          <p className="muted">正在读取蜜柑上的最近发布…</p>
        )}
      </section>
    );
  }
  const releases: Data[] = group.releases || [];
  const shown = expanded ? releases : releases.slice(0, 5);
  return (
    <section className="mikan-releases" aria-label={`${name} 最近发布`}>
      <header>
        <div>
          <strong>{name}</strong>
          {roleTag}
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
            <small className="muted">只列出最近 {releases.length} 条，蜜柑上还有更早的发布</small>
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
  // 已存的源：第一个主订阅源在这里编辑，蜜柑的备用字幕组在字幕组卡片上勾选，其余原样保留。
  const storedFeeds: Data[] = Array.isArray(initial?.feeds) ? initial.feeds : [];
  const firstFeed: Data = storedFeeds.find((f) => !f.backup) || storedFeeds[0] || {};
  const storedBackups = storedFeeds.filter((f) => f.backup && f.type === "mikan");
  const [feedType, setFeedType] = useState<FeedType>(
    (firstFeed.type as FeedType) || "mikan",
  );
  const [mikanQuery, setMikanQuery] = useState<string>(work?.title || "");
  const [mikanResults, setMikanResults] = useState<Data[]>([]);
  const [selectedBangumi, setSelectedBangumi] = useState<string>(
    firstFeed.bangumi_id || "",
  );
  const [subgroups, setSubgroups] = useState<Data[]>([]);
  // 键是「番剧 ID:字幕组 ID」：换了番剧后，上一部晚到的回复不会算到同号字幕组头上。
  const [releases, setReleases] = useState<Record<string, ReleaseState>>({});
  const releaseJobs = useRef(new Set<string>());
  const [selectedSubgroup, setSelectedSubgroup] = useState<string>(
    firstFeed.subgroup_id || "",
  );
  const [subgroupName, setSubgroupName] = useState<string>(
    firstFeed.subgroup_name || "",
  );
  // 备用字幕组（同一部番的其他蜜柑字幕组），按勾选先后排。
  const [backups, setBackups] = useState<FeedSpec[]>(
    storedBackups.map((f) => ({ ...f, backup: true }) as FeedSpec),
  );
  // 下面列出哪一组的最近发布：最近点过或勾过的那组，没有就是主字幕组。
  const [focused, setFocused] = useState<string>("");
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
    mode === "edit"
      ? (storedFeeds.filter(
          (f) => f !== firstFeed && !storedBackups.includes(f),
        ) as FeedSpec[])
      : [];
  // 备用字幕组跟着蜜柑主订阅源走；换成关键词或自定义 RSS 时不发。
  const activeBackups = feedType === "mikan" ? backups : [];

  function allFeeds(): FeedSpec[] {
    return [buildFeedSpec(), ...activeBackups];
  }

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
    setSubgroups([]);
    const res = await api("/tracking/mikan/search?q=" + encodeURIComponent(q));
    const hits: Data[] = res.items || [];
    setMikanResults(hits);
    if (hits.length === 1) {
      await loadSubgroups(hits[0].mikan_bangumi_id);
    }
  }

  async function loadSubgroups(bangumiId: string) {
    // 还是已选的那部番（例如修改订阅时重新搜索）：保留已选的主字幕组和备用字幕组。
    // 换了番剧就全部清空，上一部的字幕组不会混进新选的番剧。
    const sameBangumi = bangumiId === selectedBangumi;
    const keepPrimary = sameBangumi ? selectedSubgroup : "";
    setSelectedBangumi(bangumiId);
    setPreview(null);
    setSubgroups([]);
    setFocused("");
    if (!sameBangumi) {
      setSelectedSubgroup("");
      setSubgroupName("");
      setFeedUrl("");
      setBackups([]);
    }
    // 这一步只读番剧页侧栏的字幕组名单和最后更新日期；每组的发布记录等选中了再读。
    const res = await api(
      "/tracking/mikan/" + encodeURIComponent(bangumiId) + "/subgroups",
    );
    const list: Data[] = res.items || [];
    setSubgroups(list);
    const kept = keepPrimary && list.find((sg) => sg.subgroup_id === keepPrimary);
    if (kept) {
      loadReleases(bangumiId, kept.subgroup_id);
    } else if (list.length > 0) {
      // 默认选最近更新的那组（蜜柑按更新时间排在最前），和以前一样。
      pickSubgroup(bangumiId, list[0]);
    }
  }

  function pickSubgroup(bangumiId: string, sg: Data) {
    setSelectedSubgroup(sg.subgroup_id);
    setSubgroupName(sg.name);
    setFeedUrl(sg.rss_url);
    // 原来是备用的设成主字幕组后就不再算备用；原来的主字幕组不自动变成备用。
    setBackups((old) => old.filter((f) => f.subgroup_id !== sg.subgroup_id));
    setFocused(sg.subgroup_id);
    setPreview(null);
    loadReleases(bangumiId, sg.subgroup_id);
  }

  function toggleBackup(bangumiId: string, sg: Data, on: boolean) {
    setBackups((old) => {
      const rest = old.filter((f) => f.subgroup_id !== sg.subgroup_id);
      if (!on) return rest;
      return [
        ...rest,
        {
          type: "mikan",
          bangumi_id: bangumiId,
          subgroup_id: sg.subgroup_id,
          subgroup_name: sg.name,
          url: sg.rss_url,
          backup: true,
        },
      ];
    });
    setFocused(on ? sg.subgroup_id : selectedSubgroup);
    setPreview(null);
    if (on) loadReleases(bangumiId, sg.subgroup_id);
  }

  function roleOf(subgroupId: string): SubgroupRole {
    if (subgroupId === selectedSubgroup) return "primary";
    return backups.some((f) => f.subgroup_id === subgroupId) ? "backup" : null;
  }

  // 不占用搜索按钮：读发布记录的时候也能改选别的字幕组、试匹配或直接订阅。
  // 读到了或正在读的不再重复请求；读失败的会从 releaseJobs 里拿掉，再点一次就重读。
  function loadReleases(bangumiId: string, subgroupId: string) {
    const key = bangumiId + ":" + subgroupId;
    if (releaseJobs.current.has(key)) return;
    releaseJobs.current.add(key);
    setReleases((old) => ({ ...old, [key]: {} }));
    api(
      "/tracking/mikan/" +
        encodeURIComponent(bangumiId) +
        "/subgroups/" +
        encodeURIComponent(subgroupId),
    ).then(
      (data) => setReleases((old) => ({ ...old, [key]: { data } })),
      (e) => {
        releaseJobs.current.delete(key);
        setReleases((old) => ({ ...old, [key]: { error: (e as Error).message } }));
      },
    );
  }

  async function doPreview() {
    setStatusMsg("");
    const payload: SubscriptionPreviewRequest = {
      // 主字幕组和备用字幕组一起试拉，看得出哪集下哪组的。
      feeds: allFeeds(),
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
      feeds: [...allFeeds(), ...extraFeeds],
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
  const canSubmit =
    !busy && feedReady && Boolean(collectionId || selection?.keys?.length);

  // 折叠起来的「过滤与集号规则」在标题旁用一行字说明当前生效的规则，不用展开也知道。
  const rulesSummary = [
    resolution || "不限分辨率",
    releaseGroup.trim() && "限定 " + releaseGroup.trim(),
    includeRegex.trim() && "包含规则",
    excludeRegex.trim() && "排除规则",
    episodeOffset !== 0 && "集号偏移 " + (episodeOffset > 0 ? "+" : "") + episodeOffset,
    startEpisode > 1 && "从第 " + startEpisode + " 集起",
    skipBatches && "跳过合集",
    skipSpecials && "跳过总集篇",
    allowV2Replace && "v2 洗集",
    subtitleLabels[subtitleAssumption],
  ].filter(Boolean) as string[];

  const chosenFeed =
    feedType === "mikan"
      ? subgroupName || (feedUrl || keepingStoredSecret ? "蜜柑订阅" : "")
      : keywordSources[feedType]
        ? keyword.trim() && "关键词「" + keyword.trim() + "」"
        : feedUrl.trim() || (keepingStoredSecret ? "已保存的订阅地址" : "");
  const chosenHint =
    feedType === "mikan"
      ? feedUrl || (keepingStoredSecret ? "已保存含密钥的订阅地址，保持不变会继续沿用" : "")
      : "";
  const sourceLabel =
    sourceTabs.find(([k]) => k === feedType)?.[1] || legacyTabs[feedType] || "";
  const backupNames = activeBackups.map((f) => f.subgroup_name || "").filter(Boolean);
  const switchedPrimary =
    mode === "edit" &&
    feedType === "mikan" &&
    firstFeed.type === "mikan" &&
    Boolean(firstFeed.subgroup_id && selectedSubgroup) &&
    selectedSubgroup !== firstFeed.subgroup_id;

  return (
    <section
      className={"panel subscribe-panel is-" + mode}
      aria-label="新番 RSS 追更规则"
    >
      {mode === "edit" && (
        <div className="sectionline">
          <div>
            <h2>追更规则配置</h2>
            <p className="muted">保存前可先试匹配预览，不会真的下载。</p>
          </div>
          <label className="subscribe-enable-toggle">
            <input
              type="checkbox"
              checked={enabled}
              onChange={(e) => setEnabled(e.target.checked)}
            />
            <span>{enabled ? "自动轮询已开启" : "订阅已暂停"}</span>
          </label>
        </div>
      )}

      <div className="subscribe-section">
        <div className="subscribe-section-head">
          <h3>订阅源</h3>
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
        </div>

        {feedType === "mikan" && (
          <>
            <form
              className="subscribe-search"
              onSubmit={(e) => {
                e.preventDefault();
                if (!busy && mikanQuery.trim()) searchAction.run(doMikanSearch);
              }}
            >
              <label className="subscribe-search-field">
                <Icon name="search" size={16} />
                <input
                  aria-label="搜索蜜柑计划番剧"
                  value={mikanQuery}
                  onChange={(e) => setMikanQuery(e.target.value)}
                  placeholder="输入番剧名称"
                />
              </label>
              <button type="submit" disabled={busy || !mikanQuery.trim()}>
                {searchAction.busy ? "搜索中…" : "搜索蜜柑"}
              </button>
            </form>
            {mikanResults.length > 0 && (
              <div className="subscribe-pick">
                <span className="subscribe-pick-label">番剧</span>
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
              </div>
            )}
            {subgroups.length > 0 && (
              <div className="subscribe-pick mikan-subgroups" role="group" aria-label="选择字幕组">
                <div className="subscribe-pick-head">
                  <span className="subscribe-pick-label">字幕组</span>
                  <small className="muted">
                    点卡片选主字幕组；勾上「备用」的组在主字幕组还没更新时先下，主字幕组出了再自动换成主字幕组的版本。
                  </small>
                </div>
                <div className="mikan-subgroup-list">
                  {subgroups.map((sg) => (
                    <SubgroupCard
                      key={sg.subgroup_id}
                      sg={sg}
                      progress={subgroupProgress(
                        sg,
                        releases[selectedBangumi + ":" + sg.subgroup_id]?.data,
                      )}
                      role={roleOf(sg.subgroup_id)}
                      onPrimary={() => pickSubgroup(selectedBangumi, sg)}
                      onBackup={(on) => toggleBackup(selectedBangumi, sg, on)}
                    />
                  ))}
                </div>
                {subgroups
                  .filter((sg) => sg.subgroup_id === (focused || selectedSubgroup))
                  .map((sg) => (
                    <MikanReleases
                      key={sg.subgroup_id}
                      name={sg.name}
                      role={backups.length > 0 ? roleOf(sg.subgroup_id) : null}
                      state={releases[selectedBangumi + ":" + sg.subgroup_id]}
                      onRetry={() => loadReleases(selectedBangumi, sg.subgroup_id)}
                    />
                  ))}
              </div>
            )}
            {subgroups.length === 0 && mode === "edit" && selectedBangumi && (
              <div className="subscribe-current-groups">
                <span>
                  <small>主字幕组</small>
                  <b>{subgroupName || "蜜柑订阅"}</b>
                </span>
                <span>
                  <small>备用字幕组</small>
                  <b>{backups.map((f) => f.subgroup_name).join("、") || "无"}</b>
                </span>
                <button
                  type="button"
                  className="textbtn"
                  disabled={busy}
                  onClick={() => searchAction.run(() => loadSubgroups(selectedBangumi))}
                >
                  {searchAction.busy ? "读取中…" : "调整字幕组"}
                </button>
              </div>
            )}
          </>
        )}

        {keywordSources[feedType] && (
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
            {keywordSources[feedType]!.hint && (
              <small className="muted">
                {keywordSources[feedType]!.hint}。可先「试匹配预览」确认命中的字幕组与集号。
              </small>
            )}
          </label>
        )}

        {feedType === "custom_rss" && (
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
            <small className="muted">
              {keepingStoredSecret && "已保存含密钥的订阅地址，留空或保持不变将继续沿用。"}
              仅允许公网 HTTPS（443 端口）地址，不能是内网、回环地址或带账号密码的地址。
            </small>
          </label>
        )}

        {switchedPrimary && (
          <p className="muted subscribe-extra-feeds">
            换了主字幕组：保存后，之前从其他字幕组下的集会在 {subgroupName} 发布同一集时换成它的版本。
          </p>
        )}

        {feedType !== "mikan" && backups.length > 0 && (
          <p className="muted subscribe-extra-feeds">
            备用字幕组只配合蜜柑订阅源使用，用这个来源保存后不再保留备用字幕组。
          </p>
        )}

        {extraFeeds.length > 0 && (
          <p className="muted subscribe-extra-feeds">
            当前订阅另含 {extraFeeds.length} 个附加订阅源，保存此处规则时将自动保留。
          </p>
        )}
      </div>

      <details className="subscribe-advanced">
        <summary>
          <span className="subscribe-advanced-title">过滤与集号规则</span>
          <span className="subscribe-advanced-summary">{rulesSummary.join(" · ")}</span>
        </summary>
        <div className="subscribe-rule-groups">
          <fieldset>
            <legend>筛选</legend>
            <div className="subscribe-rules-grid">
              <label>
                包含正则
                <input
                  value={includeRegex}
                  onChange={(e) => setIncludeRegex(e.target.value)}
                  placeholder="例如：简日|CHS"
                />
              </label>
              <label>
                排除正则
                <input
                  value={excludeRegex}
                  onChange={(e) => setExcludeRegex(e.target.value)}
                  placeholder="例如：繁体|CHT"
                />
              </label>
              <label>
                分辨率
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
                限定字幕组
                <input
                  value={releaseGroup}
                  onChange={(e) => setReleaseGroup(e.target.value)}
                  placeholder="留空接受主订阅源内所有字幕组"
                />
              </label>
            </div>
          </fieldset>
          <fieldset>
            <legend>集号</legend>
            <div className="subscribe-rules-grid">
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
                字幕形态
                <select
                  aria-label="字幕形态声明"
                  value={subtitleAssumption}
                  onChange={(e) => setSubtitleAssumption(e.target.value as SubtitleAssumption)}
                >
                  <option value="hardsub_zh_hans">
                    内嵌 / 硬字幕简中（默认，不再另找外挂字幕）
                  </option>
                  <option value="hardsub_zh_hant">内嵌 / 硬字幕繁中</option>
                  <option value="detect">仅自动检测内封 / 外挂字幕轨</option>
                </select>
              </label>
            </div>
          </fieldset>
          <fieldset className="subscribe-checks">
            <legend>跳过与替换</legend>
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
              允许自动替换修订集（v2/v3）
            </label>
            <small className="muted">
              需要先在{" "}
              <a href="#/settings?section=tracking&panel=revisions">设置 → 新番追更</a>{" "}
              打开总开关；只替换同字幕组、同 WEB 档次、同扩展名的修订集。
            </small>
          </fieldset>
        </div>
      </details>

      <Notice tone={errorText ? "error" : "ok"}>{errorText || statusMsg}</Notice>

      <div className="subscribe-footer">
        <div className="subscribe-chosen">
          {chosenFeed ? (
            <>
              <span>
                <small>{sourceLabel}</small>
                <b>{chosenFeed}</b>
              </span>
              {backupNames.length > 0 && (
                <span className="subscribe-chosen-backups">
                  <small>备用</small>
                  <b title={backupNames.join("、")}>{backupNames.join("、")}</b>
                </span>
              )}
              {chosenHint && <code title={chosenHint}>{chosenHint}</code>}
            </>
          ) : (
            <span className="muted">
              {feedType === "mikan"
                ? "搜索番剧并选一个字幕组"
                : feedType === "custom_rss"
                  ? "填写 RSS 地址"
                  : "填写检索关键词"}
            </span>
          )}
        </div>
        <div className="subscribe-actions">
          {mode === "edit" && collectionId && onDeleted && !confirmDelete && (
            <button
              type="button"
              className="quiet subscribe-remove"
              disabled={busy}
              onClick={() => setConfirmDelete(true)}
            >
              取消订阅
            </button>
          )}
          <button
            type="button"
            disabled={!canSubmit}
            onClick={() => previewAction.run(doPreview)}
          >
            <Icon name="eye" size={15} />
            {previewAction.busy ? "预览中…" : "试匹配预览"}
          </button>
          <button
            type="button"
            className="primary"
            disabled={!canSubmit}
            onClick={() => saveAction.run(doSave)}
          >
            <Icon name="rss" size={15} />
            {saveAction.busy
              ? "保存中…"
              : mode === "create"
                ? "开启追番订阅"
                : "保存追更规则"}
          </button>
        </div>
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
      )}
    </section>
  );
}
