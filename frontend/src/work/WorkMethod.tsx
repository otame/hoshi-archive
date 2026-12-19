import { Icon } from "../components/icons";

/** 获取方式：订阅追更还是整季下载。没选过时按推荐的那种来。 */
export function WorkMethod({
  effectiveSourceMode,
  recommended,
  setSourceMode,
}: {
  effectiveSourceMode: "rss" | "season";
  recommended: "rss" | "season";
  setSourceMode: (value: "rss" | "season" | null) => void;
}) {
  const methods = [
    {
      key: "rss" as const,
      icon: "rss" as const,
      title: "订阅追更",
      note: "跟随播出，新一集发布后自动下载入库",
    },
    {
      key: "season" as const,
      icon: "box" as const,
      title: "整季下载",
      note: "收藏 BD 或一次下载完结的 WEB 版",
    },
  ];
  return (
    <div className="work-method" role="group" aria-label="获取方式">
      {methods.map((m) => (
        <button
          key={m.key}
          type="button"
          className={"work-method-card" + (effectiveSourceMode === m.key ? " chosen" : "")}
          aria-pressed={effectiveSourceMode === m.key}
          onClick={() => setSourceMode(m.key)}
        >
          <span className="work-method-icon" aria-hidden="true">
            <Icon name={m.icon} size={20} />
          </span>
          <span className="work-method-copy">
            <b>
              {m.title}
              {recommended === m.key && <em>推荐</em>}
            </b>
            <small>{m.note}</small>
          </span>
          <span className="work-method-check" aria-hidden="true">
            <Icon name="check" size={14} />
          </span>
        </button>
      ))}
    </div>
  );
}
