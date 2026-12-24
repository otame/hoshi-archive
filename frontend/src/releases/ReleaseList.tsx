import { Empty, Notice } from "../components/ui";
import type { Data } from "../api/client";
import type { ReleaseItem } from "../api/types";
import { bytes } from "../lib/format";
import { Icon } from "../components/icons";
import { foldedMatches, matchLabels } from "../lib/searchMatch";
import { partLabel, SkippedReleases } from "./WebReleases";
import { keySpan } from "./packScope";
import { orders, sourceNames, typeNames } from "./releaseLabels";

type Choose = (item: Data, button: HTMLButtonElement) => void;
const movieTypeNames: Record<string, string> = { ...typeNames, web: "正式 WEB" };
const foldedSourceTypes: Record<string, string> = {
  cam: "影院拍摄，未达到影碟目标",
  audio: "原声或音乐，不含正片",
};

function ReleaseRow({ item: r, movie, selected, disabled, choose }: {
  item: Data;
  movie: boolean;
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
            {(movie ? movieTypeNames : typeNames)[r.type] || r.type}
          </span>
          {[
            r.release_revision && `修订版 ${r.release_revision}`,
            r.group,
            r.resolution,
            r.codec,
            r.bit_depth && r.bit_depth + "bit",
            r.pack_part
              ? partLabel(r.pack_part)
              : r.pack_status === "season" ? "整季包"
                : r.pack_status === "partial" && r.partial_keys && "只含 " + keySpan(r.partial_keys),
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
            r.match_fragment && `命中「${r.match_fragment}」`,
            r.match_fields?.length && r.match_fields.join(" / "),
            r.pack_note,
            !movie && r.coverage &&
              "预计覆盖 " +
                r.coverage +
                "（含 " +
                r.estimated_targets +
                " 个目标集）",
            r.pack_status === "review" && "将按文件清单核对集数",
            r.pack_status === "partial" && "不够整季，选中后只收这几集",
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
      {/* 只有音乐的包不能当片源下载；确实想要的，用「手动导入磁力或种子」。 */}
      {r.type === "audio" ? <span className="muted">不含正片</span> : (
        <button
          disabled={disabled}
          aria-pressed={selected}
          onClick={event => choose(r, event.currentTarget)}
        >
          选择发行包
        </button>
      )}
    </article>
  );
}

/** BD 和 WEB 电影的发行包：按类型筛选、排序，把拿不准的匹配折叠在后面。 */
export function ReleaseList({ result, movie, filter, setFilter, order, setOrder, chosen, setChosen, disabled, choose }: {
  result: Data;
  movie: boolean;
  filter: string;
  setFilter: (value: string) => void;
  order: string;
  setOrder: (value: string) => void;
  chosen: Data | null;
  setChosen: (item: Data | null) => void;
  disabled: boolean;
  choose: Choose;
}) {
  const webMovie = movie && result.target === "web";
  const items: ReleaseItem[] = result.items;
  const skipped = webMovie ? items.filter(r => r.web_role !== "pack") : [];
  const candidates = items.filter(r => {
    if (webMovie) return r.web_role === "pack";
    if (filter === "bd") return ["bdrip", "remux"].includes(r.type);
    return filter === "all" || r.type === filter;
  });
  const compare = orders[order];
  if (compare) candidates.sort(compare);
  const foldLowSource = !webMovie && (filter === "all" || filter === "bd");
  const recommended = candidates.filter(r =>
    (!r.match_level || !Object.hasOwn(foldedMatches, r.match_level))
    && (!foldLowSource || !Object.hasOwn(foldedSourceTypes, r.type)),
  );
  // 「蓝光压制 / Remux」里不混进枪版和音乐，但仍折叠列在下面，免得以为什么都没搜到。
  const bdFolded = !webMovie && filter === "bd" ? items.filter(r => Object.hasOwn(foldedSourceTypes, r.type)) : [];
  const music = items.filter(r => r.type === "audio").length;
  const renderRelease = (item: Data) => (
    <ReleaseRow key={item.id} item={item} movie={movie} selected={chosen?.id === item.id}
      disabled={!!disabled} choose={choose} />
  );
  return (
    <>
    {result.cross_type && (
      <Notice tone={result.cross_type.already_collected ? "warn" : "info"}>
        {result.cross_type.hint}
        {result.cross_type.existing_files?.length > 0 && (
          <small>
            {" · 已有文件：" + result.cross_type.existing_files.slice(0, 3).join("；")}
          </small>
        )}
      </Notice>
    )}
    <div className="sectionline release-tools">
      <h3>
        发行包 <span>{recommended.length}{recommended.length !== candidates.length && ` / ${candidates.length}`}</span>
      </h3>
      <div className="inline">
        {!webMovie && <label>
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
            {Object.entries(movie ? movieTypeNames : typeNames).map(([k, v]) => (
              <option value={k} key={k}>
                {v}
              </option>
            ))}
          </select>
        </label>}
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
    {!webMovie && candidates.length === 0 && filter === "bd" && items.some(r => r.type === "web") ? (
      <div className="inline">
        暂无符合条件的 BD，找到了 WEB 发行包。
        <button onClick={() => setFilter("web")}>查看 WEB 发行包</button>
      </div>
    ) : candidates.length === 0 && (
      <Empty>
        {result.status === "searching"
          ? "正在搜索所选来源…"
          : music > 0 && music === items.length
            ? `没有搜到正片：${music} 个结果都是主题曲或原声音乐，不含视频。可以改用别名再搜，或等正片发布。`
            : "当前范围内没有符合筛选条件的发行包。"}
      </Empty>
    )}
    {!recommended.length && candidates.length > 0 && music === items.length && (
      <Empty>{`没有搜到正片：${music} 个结果都是主题曲或原声音乐，不含视频。可以改用别名再搜，或等正片发布。`}</Empty>
    )}
    {!recommended.some(r => r.match_level === "exact") && candidates.length > recommended.length && music < items.length && (
      <p className="muted release-match-note">
        {recommended.length ? "暂未找到高度匹配的发行包。" : "暂无可确认的发行包。"}
        另有 {candidates.length - recommended.length} 个结果，可展开核对。
      </p>
    )}
    {recommended.map(renderRelease)}
    {Object.entries(foldedMatches).map(([level, label]) => {
      const rows = candidates.filter(
        r => r.match_level === level && (!foldLowSource || !Object.hasOwn(foldedSourceTypes, r.type)),
      );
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
    {foldLowSource && Object.entries(foldedSourceTypes).map(([kind, label]) => {
      const rows = filter === "bd"
        ? bdFolded.filter(r => r.type === kind)
        : candidates.filter(r => r.type === kind);
      return rows.length > 0 && (
        <details className="release-fold" key={result.id + ":type:" + kind}
          onToggle={event => {
            if (!event.currentTarget.open && chosen?.type === kind) setChosen(null);
          }}>
          <summary>
            {label}（{rows.length}）
          </summary>
          {rows.map(renderRelease)}
        </details>
      );
    })}
    <SkippedReleases items={skipped} />
    {result.omitted?.length > 0 && (
      <details className="release-fold" key={result.id + ":omitted"}>
        <summary>已按当前范围过滤（{result.omitted.length}）</summary>
        <ul className="muted">
          {(result.omitted as Data[]).map((item) => (
            <li key={item.id}>
              <strong>{item.title}</strong> · {item.reason}
              {item.raw_episodes?.length > 0 && `（原始集号：${item.raw_episodes.join("、")}）`}
            </li>
          ))}
        </ul>
      </details>
    )}
    </>
  );
}
