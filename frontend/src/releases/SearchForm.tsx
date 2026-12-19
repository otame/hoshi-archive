import type { Data } from "../api/client";
import { Icon } from "../components/icons";
import type { SearchMore } from "../api/types";
import { searchSources, sourceNames, type SearchSource } from "./releaseLabels";

/** BD 搜索的条件：勾选站点，可选的自定义搜索词。改了条件，上一次的结果就不作数了。 */
export function SearchForm({ sources, setSources, query, setQuery, disabled, discard, submit }: {
  sources: SearchSource[];
  setSources: (value: SearchSource[]) => void;
  query: string;
  setQuery: (value: string) => void;
  disabled: boolean;
  discard: () => void;
  submit: () => void;
}) {
  return (
    <form
      className="release-search"
      onSubmit={(e) => {
        e.preventDefault();
        submit();
      }}
    >
      <div className="release-sources" role="group" aria-label="片源站点">
        {searchSources.map((name) => (
          <label key={name}>
            <input
              type="checkbox"
              checked={sources.includes(name)}
              onChange={(e) => {
                discard();
                setSources(
                  e.target.checked
                    ? [...sources, name]
                    : sources.filter((s) => s !== name),
                );
              }}
            />
            <span>{sourceNames[name]}</span>
          </label>
        ))}
      </div>
      <input
        aria-label="自定义搜索词"
        value={query}
        placeholder="搜索词，留空时自动使用片名和别名"
        onChange={(e) => {
          setQuery(e.target.value);
          discard();
        }}
      />
      <button className="primary" disabled={disabled || !sources.length}>
        <Icon name="search" size={16} />
        搜索片源
      </button>
    </form>
  );
}

/** 各站点这一次搜得怎么样、用了哪些搜索词，还能不能接着往下翻。 */
export function SearchSources({ result, disabled, more }: {
  result: Data;
  disabled: boolean;
  more: (source: SearchMore["source"]) => void;
}) {
  return (
    <ul className="release-origins">
      {result.sources.map((s: Data) => (
        <li key={s.source}>
          <b>{sourceNames[s.source]}</b>
          <span>
            {s.message}
            {s.status === "config_required" && s.source === "u2" && (
              <a href="#/settings?section=download&panel=prowlarr"> 前往设置</a>
            )}
            {s.queries?.length > 0 && (
              <small>搜索词　{s.queries.join(" / ")}</small>
            )}
          </span>
          {s.has_more && (
            <button
              className="textbtn"
              disabled={disabled || s.status === "searching"}
              onClick={() => more(s.source)}
            >
              {["ok", "empty", "searching"].includes(s.status)
                ? "载入更多"
                : "重试此来源"}
            </button>
          )}
        </li>
      ))}
    </ul>
  );
}
