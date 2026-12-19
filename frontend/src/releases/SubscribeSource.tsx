import type { Data } from "../api/client";
import { keywordSources, legacyTabs, sourceTabs, type FeedType } from "./subscribeModel";
import { SubscribeMikan } from "./SubscribeMikan";
import type { SubscribeSourceState } from "./useSubscribeSource";

/** 「订阅源」一节：选来源，再按来源搜蜜柑、填检索关键词或 RSS 地址。 */
export function SubscribeSource({
  mode,
  source,
  busy,
  setPreview,
}: {
  mode: "create" | "edit";
  source: SubscribeSourceState;
  /** 搜索、试匹配、保存里有一个在跑。 */
  busy: boolean;
  setPreview: (preview: Data | null) => void;
}) {
  const {
    firstFeed,
    feedType,
    setFeedType,
    customUrl,
    setCustomUrl,
    keyword,
    setKeyword,
    mikan,
    extraFeeds,
    keepingStoredSecret,
  } = source;
  const { selectedSubgroup, subgroupName, backups } = mikan;
  const switchedPrimary =
    mode === "edit" &&
    feedType === "mikan" &&
    firstFeed.type === "mikan" &&
    Boolean(firstFeed.subgroup_id && selectedSubgroup) &&
    selectedSubgroup !== firstFeed.subgroup_id;

  return (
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

      {feedType === "mikan" && <SubscribeMikan mode={mode} mikan={mikan} busy={busy} />}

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
            value={customUrl}
            onChange={(e) => setCustomUrl(e.target.value)}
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
  );
}
