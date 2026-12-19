import { Empty } from "../components/ui";
import type { Data } from "../api/client";
import { bytes } from "../lib/format";
import { Icon } from "../components/icons";
import { foldedMatches, matchLabels } from "../lib/searchMatch";
import { partLabel } from "./WebReleases";
import { orders, sourceNames, typeNames } from "./releaseLabels";

type Choose = (item: Data, button: HTMLButtonElement) => void;

function ReleaseRow({ item: r, selected, disabled, choose }: {
  item: Data;
  selected: boolean;
  disabled: boolean;
  choose: Choose;
}) {
  return (
    <article
      className={
        "pathrow release" + (selected ? " is-chosen" : "")
      }
    >
      <div className="release-main">
        <strong>{r.title}</strong>
        <div className="release-tags">
          {r.match_level && (
            <span className={`tag release-match is-${r.match_level}`}>{matchLabels[r.match_level]}</span>
          )}
          <span className="tag tag-type">
            {typeNames[r.type] || r.type}
          </span>
          {[
            r.group,
            r.resolution,
            r.codec,
            r.bit_depth && r.bit_depth + "bit",
            r.pack_part
              ? partLabel(r.pack_part)
              : r.pack_status === "season" && "整季包",
          ]
            .filter(Boolean)
            .map((t, idx) => (
              <span className="tag" key={idx + ":" + t}>
                {t}
              </span>
            ))}
        </div>
        <small>
          {[
            r.match_reason,
            r.coverage &&
              "预计覆盖 " +
                r.coverage +
                "（含 " +
                r.estimated_targets +
                " 个目标集）",
            r.pack_status === "review" && "将按文件清单核对集数",
            r.sources
              .map((s: string) => sourceNames[s] || s)
              .join(" / "),
            r.published?.slice(0, 10),
          ]
            .filter(Boolean)
            .join(" · ")}
        </small>
        {r.preference_matches?.length > 0 && (
          <small className="release-pref">
            <Icon name="check" size={13} />
            符合偏好：{r.preference_matches.join("、")}
          </small>
        )}
      </div>
      <dl className="release-numbers">
        <div>
          <dt>体积</dt>
          <dd>{bytes(r.size_bytes)}</dd>
        </div>
        <div className={r.seeders === 0 ? "is-low" : ""}>
          <dt>做种</dt>
          <dd>{r.seeders == null ? "未知" : r.seeders}</dd>
        </div>
      </dl>
      <button
        disabled={disabled}
        aria-pressed={selected}
        onClick={event => choose(r, event.currentTarget)}
      >
        选择发行包
      </button>
    </article>
  );
}

/** BD 搜索结果：按类型筛选、排序，把拿不准的匹配折叠在后面。 */
export function ReleaseList({ result, filter, setFilter, order, setOrder, chosen, setChosen, disabled, choose }: {
  result: Data;
  filter: string;
  setFilter: (value: string) => void;
  order: string;
  setOrder: (value: string) => void;
  chosen: Data | null;
  setChosen: (item: Data | null) => void;
  disabled: boolean;
  choose: Choose;
}) {
  const candidates: Data[] = (result?.items || []).filter(
    (r: Data) =>
      filter === "all" ||
      (filter === "bd"
        ? ["bdrip", "remux"].includes(r.type)
        : r.type === filter),
  );
  const compare = orders[order];
  if (compare) candidates.sort(compare);
  const recommended = candidates.filter(r => !Object.hasOwn(foldedMatches, r.match_level));
  const renderRelease = (item: Data) => (
    <ReleaseRow key={item.id} item={item} selected={chosen?.id === item.id}
      disabled={!!disabled} choose={choose} />
  );
  return (
    <>
    <div className="sectionline release-tools">
      <h3>
        发行包 <span>{recommended.length}{recommended.length !== candidates.length && ` / ${candidates.length}`}</span>
      </h3>
      <div className="inline">
        <label>
          片源类型
          <select
            value={filter}
            onChange={(e) => {
              const next = e.target.value;
              setFilter(next);
              if (
                chosen &&
                next !== "all" &&
                !(next === "bd"
                  ? ["bdrip", "remux"].includes(chosen.type)
                  : chosen.type === next)
              ) {
                setChosen(null);
              }
            }}
          >
            <option value="bd">蓝光压制 / Remux</option>
            <option value="all">全部</option>
            {Object.entries(typeNames).map(([k, v]) => (
              <option value={k} key={k}>
                {v}
              </option>
            ))}
          </select>
        </label>
        <label>
          发行包排序
          <select
            value={order}
            onChange={(e) => setOrder(e.target.value)}
          >
            <option value="">推荐</option>
            <option value="seeders">做种数</option>
            <option value="large">体积从大到小</option>
            <option value="small">体积从小到大</option>
            <option value="newest">最近发布</option>
          </select>
        </label>
      </div>
    </div>
    {candidates.length === 0 && filter === "bd" && result.items.some((r: Data) => r.type === "web") ? (
      <div className="inline">
        暂无符合条件的 BD，找到了 WEB 发行包。
        <button onClick={() => setFilter("web")}>查看 WEB 发行包</button>
      </div>
    ) : candidates.length === 0 && (
      <Empty>
        {result.status === "searching"
          ? "正在搜索所选来源…"
          : "当前范围内没有符合筛选条件的发行包。"}
      </Empty>
    )}
    {!recommended.some(r => r.match_level === "exact") && candidates.length > recommended.length && (
      <p className="muted release-match-note">
        {recommended.length ? "暂未找到高度匹配的发行包。" : "暂无可确认的发行包。"}
        另有 {candidates.length - recommended.length} 个结果，可展开核对。
      </p>
    )}
    {recommended.map(renderRelease)}
    {Object.entries(foldedMatches).map(([level, label]) => {
      const rows = candidates.filter(r => r.match_level === level);
      return rows.length > 0 && (
        <details className="release-fold" key={result.id + level}
          onToggle={event => {
            if (!event.currentTarget.open && chosen?.match_level === level) setChosen(null);
          }}>
          <summary>
            {label}（{rows.length}）
          </summary>
          {rows.map(renderRelease)}
        </details>
      );
    })}
    </>
  );
}
