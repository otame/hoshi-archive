import { Icon } from "../components/icons";
import type { CollectionList } from "../api/types";
import {
  kindFilters,
  matchesKindFilter,
  matchesSourceFilter,
  matchesWatchFilter,
  sourceFilters,
  watchFilters,
} from "./filters";
import type { LibraryFilterState } from "./useLibraryFilters";
import type { LibrarySelection } from "./useLibrarySelection";

// 片库顶上的一行：左边几排筛选按钮，右边是海报和列表的切换、多选和按片名查找。
export function LibraryFilters({
  filters,
  selection,
  all,
}: {
  filters: LibraryFilterState;
  selection: LibrarySelection;
  /** 片库里全部的片单，筛选之前的。 */
  all: CollectionList["items"];
}) {
  const {
    view,
    show,
    kinds,
    kindFilter,
    showKind,
    watchKnown,
    watchFilter,
    setWatchFilter,
    sourceFilter,
    setSourceFilter,
    name,
    setName,
    kindCountBase,
    watchCountBase,
    sourceCountBase,
    favorites,
    favoriteOnly,
    setFavoriteOnly,
    tally,
  } = filters;
  const { selecting, setSelecting, stopSelecting } = selection;
  return (
    <div className="collections-filters">
      {kinds.size > 1 && (
        <div className="segments" role="group" aria-label="按类型筛选">
          {kindFilters
            .filter(([key]) => key === "all" || kinds.has(key))
            .map(([key, label]) => (
              <button
                key={key}
                className={kindFilter === key ? "chosen" : ""}
                aria-pressed={kindFilter === key}
                onClick={() => showKind(key)}
              >
                {label}
                <span className="count">
                  {tally(kindCountBase.filter((c) => matchesKindFilter(c, key)))}
                </span>
              </button>
            ))}
        </div>
      )}
      {watchKnown && (
        <div className="segments" role="group" aria-label="按观看进度筛选">
          {watchFilters.map(([key, label]) => (
            <button
              key={key}
              className={watchFilter === key ? "chosen" : ""}
              aria-pressed={watchFilter === key}
              onClick={() => setWatchFilter(key)}
            >
              {label}
              <span className="count">
                {tally(watchCountBase.filter((c) => matchesWatchFilter(c, key)))}
              </span>
            </button>
          ))}
        </div>
      )}
      <div className="segments" role="group" aria-label="按片源筛选">
        {sourceFilters.map(([key, label]) => (
          <button
            key={key}
            className={sourceFilter === key ? "chosen" : ""}
            aria-pressed={sourceFilter === key}
            onClick={() => setSourceFilter(key)}
          >
            {label}
            <span className="count">
              {tally(sourceCountBase.filter((c) => matchesSourceFilter(c, key)))}
            </span>
          </button>
        ))}
      </div>
      <div className="segments">
        <button
          type="button"
          className={"favorite-filter" + (favoriteOnly ? " chosen" : "")}
          aria-pressed={favoriteOnly}
          onClick={() => setFavoriteOnly(!favoriteOnly)}
        >
          <Icon name="bookmark" size={16} filled={favoriteOnly} />
          仅看收藏
          <span className="count">{tally(favorites)}</span>
        </button>
      </div>
      {/* 多选和查找跟筛选放在同一行、靠右，和左边的分段控件上下对齐。 */}
      <div className="collections-tools">
        <div className="segments view-switch" role="group" aria-label="片库的看法">
          {(
            [
              ["posters", "海报", "grid"],
              ["list", "列表", "rows"],
            ] as const
          ).map(([key, label, icon]) => (
            <button
              key={key}
              type="button"
              className={view === key ? "chosen" : ""}
              aria-pressed={view === key}
              aria-label={label}
              title={label}
              onClick={() => show(key)}
            >
              <Icon name={icon} size={16} />
            </button>
          ))}
        </div>
        <button
          type="button"
          aria-pressed={selecting}
          onClick={() => (selecting ? stopSelecting() : setSelecting(true))}
        >
          <Icon name={selecting ? "close" : "check"} size={15} />
          {selecting ? "退出多选" : "多选"}
        </button>
        {(all.length > 6 || name.trim() !== "") && (
          <input
            type="search"
            className="collections-find"
            aria-label="按片名查找"
            placeholder="按片名查找"
            value={name}
            onChange={(e) => setName(e.target.value)}
          />
        )}
      </div>
    </div>
  );
}
