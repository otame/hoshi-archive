import type { Data } from "../api/client";

// 「下载季」的两种选法：下拉选一季，或者勾几季凑成多季合集。

export function SeasonPick({
  picked,
  chosen,
  partial,
  verified,
  seasons,
  seasonLabel,
  forSeason,
  keys,
  season,
  staleScope,
  seasonHint,
  setChosen,
  setRemembered,
  setBatch,
  setSourceMode,
}: {
  picked: string;
  /** 用户自己选过季之后才不是 null；还是默认选择时，旁边写上为什么选它（seasonHint）。 */
  chosen: string | null;
  partial: boolean;
  verified: string[];
  seasons: number[];
  seasonLabel: (s: number) => string;
  forSeason: (season: number) => string[];
  keys: string[];
  season: Data[];
  staleScope: boolean | "" | null;
  seasonHint: string;
  setChosen: (value: string | null) => void;
  setRemembered: (value: string) => void;
  setBatch: (value: number[] | null) => void;
  setSourceMode: (value: "rss" | "season" | null) => void;
}) {
  const dates = season
    .map((t) => String(t.date || ""))
    .filter(Boolean)
    .sort();
  const airRange =
    dates.length === 0
      ? ""
      : dates[0] === dates[dates.length - 1]
        ? dates[0]
        : dates[0] + " – " + dates[dates.length - 1];
  return (
    <>
      <label className="season-pick">
        <span>下载季</span>
        <select
          aria-label="下载季"
          value={picked}
          onChange={(e) => {
            setChosen(e.target.value);
            setRemembered("");
          }}
        >
          <option value="" disabled>
            请选择一季
          </option>
          {partial && (
            <option value="mapped">
              本番完整播出季 · {verified[0]}–
              {verified[verified.length - 1]}
            </option>
          )}
          {seasons.map((s) => (
            <option value={s} key={s}>
              {seasonLabel(s)} · {forSeason(s).length} 集
            </option>
          ))}
        </select>
      </label>
      {seasons.length > 1 && (
        <button type="button" className="season-toggle" onClick={() => {
          setBatch(picked && picked !== "mapped" ? [Number(picked)] : []);
          setRemembered("");
          setSourceMode("season");
        }}>多季合集</button>
      )}
      <span className="season-facts">
        <span>
          {keys.length
            ? (picked === "0" && keys.length < forSeason(0).length ? "已选 " : "整季 ") + keys.length + " 集"
            : staleScope
              ? "原集段无法核实，请重新选季"
              : "请选择要搜索的整季"}
        </span>
        {airRange && <span>{airRange}</span>}
        {chosen === null && seasonHint && <span>{seasonHint}</span>}
      </span>
    </>
  );
}

/** 特别篇各自独立：全收，或者只下其中几集。 */
export function SpecialPick({ specials, keys, change }: {
  specials: Data[];
  keys: string[];
  change: (keys: string[]) => void;
}) {
  return (
    <div className="archive-picker" role="group" aria-label="下载哪几集特别篇">
      <div className="sectionline">
        <b>特别篇 · 已选 {keys.length}/{specials.length} 集</b>
        <button className="textbtn" onClick={() => change(
          keys.length === specials.length ? [] : specials.map((t) => t.key),
        )}>
          {keys.length === specials.length ? "清空" : "全选"}
        </button>
      </div>
      <div className="archive-choices">
        {specials.map((t) => (
          <label key={t.key}>
            <input type="checkbox" checked={keys.includes(t.key)}
              onChange={(e) => change(specials.map((s) => s.key).filter((k) =>
                k === t.key ? e.target.checked : keys.includes(k)))} />
            <span>{t.key}{t.title && " · " + t.title}</span>
            <small>{t.date}</small>
          </label>
        ))}
      </div>
    </div>
  );
}

export function MultiSeasonPick({
  multi,
  seasons,
  keys,
  seasonLabel,
  forSeason,
  setBatch,
  setChosen,
}: {
  multi: number[];
  seasons: number[];
  keys: string[];
  seasonLabel: (s: number) => string;
  forSeason: (season: number) => string[];
  setBatch: (value: number[] | null) => void;
  setChosen: (value: string | null) => void;
}) {
  return (
    <div className="archive-picker" role="group" aria-label="下载季">
      <div className="sectionline">
        <b>下载季 · 已选 {multi.length} 季，共 {keys.length} 集</b>
        <div className="inline">
          <button className="textbtn" onClick={() => setBatch(
            multi.length === seasons.length ? [] : seasons
          )}>
            {multi.length === seasons.length ? "清空" : "全选"}
          </button>
          <button className="textbtn" onClick={() => {
            if (multi.length) setChosen(String(multi.find((s) => s > 0) ?? multi[0]));
            setBatch(null);
          }}>单季选择</button>
        </div>
      </div>
      <div className="archive-choices">
        {[...seasons].sort((a, b) => Number(!a) - Number(!b)).map((s) => (
          <label key={s}>
            <input type="checkbox" checked={multi.includes(s)}
              onChange={(e) => setBatch(e.target.checked
                ? [...multi, s] : multi.filter((n) => n !== s))} />
            {seasonLabel(s)}
            <small>{forSeason(s).length} 集</small>
          </label>
        ))}
      </div>
      <small>选择包含这些季度的同一发行包，整包下载一次，按季整理。RSS 追番和自动洗版沿用单季模式。</small>
    </div>
  );
}
