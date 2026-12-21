import type { ReactNode } from "react";
import type { Data } from "../api/client";
import { Icon } from "../components/icons";
import type { SearchMore } from "../api/types";
import { searchSources, sourceNames, type SearchSource } from "./releaseLabels";

/** BD 和 WEB 共用站点勾选和搜索框。蜜柑按作品和字幕组查询，其他站点按关键词查询。 */
export function SearchForm({
  sites = searchSources, sources, setSources, query, setQuery, disabled, discard, submit,
  placeholder = "搜索词，留空时自动使用片名和别名", ready = true, extraQuery, children,
}: {
  sites?: SearchSource[];
  sources: SearchSource[];
  setSources: (value: SearchSource[]) => void;
  query?: string;
  setQuery: (value: string) => void;
  disabled: boolean;
  discard: () => void;
  submit: () => void;
  placeholder?: string;
  ready?: boolean;
  extraQuery?: ReactNode;
  children?: ReactNode;
}) {
  const canSearch = !disabled && sources.length > 0 && ready;
  return (
    <div className="release-search">
      <div className="release-sources" role="group" aria-label="片源站点">
        {sites.map((name) => (
          <label key={name}>
            <input
              type="checkbox"
              disabled={disabled}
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
      <form className="release-query" onSubmit={e => {
        e.preventDefault();
        if (canSearch) submit();
      }}>
        {extraQuery}
        {query !== undefined && (
          <input
            aria-label="自定义搜索词"
            value={query}
            placeholder={placeholder}
            disabled={disabled}
            maxLength={200}
            onChange={e => {
              setQuery(e.target.value);
              discard();
            }}
          />
        )}
        <button className="primary" disabled={!canSearch}>
          <Icon name="search" size={16} />
          搜索片源
        </button>
      </form>
      {children}
    </div>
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
            {s.source === "u2" && ["config_required", "auth_required"].includes(s.status) && (
              <a href="#/settings?section=download&panel=prowlarr">
                {s.status === "auth_required" ? " 重新登录 U2" : " 前往设置"}
              </a>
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
