import type { Dispatch, SetStateAction } from "react";
import type { Data } from "../api/client";
import { Icon } from "../components/icons";

// 选季那一行右边的两个开关（分集列表、入库选项），和它们各自展开的内容。

export function SeasonToggles({
  season,
  showEpisodes,
  setShowEpisodes,
  showPolicy,
  setShowPolicy,
  policyCount,
}: {
  season: Data[];
  showEpisodes: boolean;
  setShowEpisodes: Dispatch<SetStateAction<boolean>>;
  showPolicy: boolean;
  setShowPolicy: Dispatch<SetStateAction<boolean>>;
  policyCount: number;
}) {
  return (
    <span className="season-toggles">
      {season.length > 1 && (
        <button
          type="button"
          className="season-toggle"
          aria-expanded={showEpisodes}
          onClick={() => setShowEpisodes((v) => !v)}
        >
          分集列表
          <Icon name="down" size={14} />
        </button>
      )}
      <button
        type="button"
        className="season-toggle"
        aria-expanded={showPolicy}
        onClick={() => setShowPolicy((v) => !v)}
      >
        入库选项
        {policyCount > 0 && <i className="season-toggle-count">{policyCount}</i>}
        <Icon name="down" size={14} />
      </button>
    </span>
  );
}

export function SeasonEpisodes({ season }: { season: Data[] }) {
  return (
    <ol className="season-episodes" aria-label="各集标题与首播日期">
      {season.map((t) => (
        <li key={t.key}>
          <b>{t.key}</b>
          <span>{t.title}</span>
          <small>{t.date}</small>
        </li>
      ))}
    </ol>
  );
}

export function SeasonPolicy({
  preview,
  setPreview,
  strict,
  setStrict,
  text,
  setText,
}: {
  preview: boolean;
  setPreview: (value: boolean) => void;
  strict: boolean;
  setStrict: (value: boolean) => void;
  text: boolean;
  setText: (value: boolean) => void;
}) {
  return (
    <div className="season-policy" role="group" aria-label="入库选项">
      <label>
        <input
          type="checkbox"
          checked={preview}
          onChange={(e) => setPreview(e.target.checked)}
        />
        <span>
          入库前预览
          <small>整理好的文件先等你确认，再放进媒体库</small>
        </span>
      </label>
      <label>
        <input
          type="checkbox"
          checked={strict}
          onChange={(e) => setStrict(e.target.checked)}
        />
        <span>
          仅简体中文
          <small>不接受繁体字幕</small>
        </span>
      </label>
      <label>
        <input
          type="checkbox"
          checked={text}
          onChange={(e) => setText(e.target.checked)}
        />
        <span>
          仅文本字幕
          <small>不接受图形字幕（SUP / PGS）</small>
        </span>
      </label>
    </div>
  );
}
