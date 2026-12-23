// 片单页的标签页按钮。「字幕」上的数字是已经下载、还缺字幕的集数。
export function CollectionTabs({
  tab,
  hasTrackingTab,
  unsubbed,
  open: B,
}: {
  tab: string;
  hasTrackingTab: boolean;
  unsubbed: number;
  open: (tab: string) => void;
}) {
  return (
    <div className="tabs" role="group" aria-label="片单内容">
      {[
        ["targets", "目标集"],
        ...(hasTrackingTab ? [["tracking", "追更规则"]] : []),
        ["releases", "片源与下载"],
        ["subs", "字幕"],
        ["plans", "入库预览"],
        ["duplicates", "重复版本"],
        ["order", "集序对照"],
        ["history", "记录"],
      ].map(([k, n]) => (
        <button
          key={k}
          className={tab === k ? "on" : ""}
          aria-pressed={tab === k}
          onClick={() => B(k)}
        >
          {n}
          {k === "subs" && unsubbed > 0 && (
            <span className="count count-warn" aria-hidden="true">
              {unsubbed}
            </span>
          )}
        </button>
      ))}
    </div>
  );
}
