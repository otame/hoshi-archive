import { keywordSources, legacyTabs, sourceTabs } from "./subscribeModel";
import type { SubscribeSourceState } from "./useSubscribeSource";

/** 底栏左侧：现在选中的订阅源和备用字幕组；还没选好时说差什么。 */
export function SubscribeChosen({ source }: { source: SubscribeSourceState }) {
  const { feedType, customUrl, keyword, activeBackups, keepingStoredSecret } = source;
  const { subgroupName, mikanUrl } = source.mikan;
  const chosenFeed =
    feedType === "mikan"
      ? subgroupName || (mikanUrl || keepingStoredSecret ? "蜜柑订阅" : "")
      : keywordSources[feedType]
        ? keyword.trim() && "关键词「" + keyword.trim() + "」"
        : customUrl.trim() || (keepingStoredSecret ? "已保存的订阅地址" : "");
  const chosenHint =
    feedType === "mikan"
      ? mikanUrl || (keepingStoredSecret ? "已保存含密钥的订阅地址，保持不变会继续沿用" : "")
      : "";
  const sourceLabel =
    sourceTabs.find(([k]) => k === feedType)?.[1] || legacyTabs[feedType] || "";
  const backupNames = activeBackups.map((f) => f.subgroup_name || "").filter(Boolean);

  return (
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
  );
}
