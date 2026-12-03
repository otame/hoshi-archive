import React, { useEffect, useRef, useState } from "react";
import { api } from "./ui";

const FOLDER_FORMATS = [
  { value: "title", label: "只有名称", example: "星轨档案" },
  { value: "title_year", label: "名称 + 年份", example: "星轨档案 (2023)" },
  {
    value: "title_year_id",
    label: "名称 + 年份 + TMDB ID",
    example: "星轨档案 (2023) {tmdb-900001}",
  },
];

const VARIABLES: [string, string][] = [
  ["title", "作品标题"],
  ["season_episode", "季集编号，如 S01E03"],
  ["year", "年份，没有时为空"],
  ["episode_title", "单集标题，没有时为空"],
  ["season", "季号（数字）"],
  ["episode", "集号（数字），合并集为第一集"],
  ["end_episode", "合并集的最后一集"],
  ["original_title", "原名"],
  ["tmdbid", "TMDB ID，没有时为空"],
];

type Preview = { ok: boolean; message: string; examples: string[] };

export default function NamingSettings({
  folderFormat,
  template,
  defaultTemplate,
  onChange,
}: {
  folderFormat: string;
  template: string;
  defaultTemplate: string;
  onChange: (key: "tv_folder_format" | "tv_episode_template", value: string) => void;
}) {
  const [preview, setPreview] = useState<Preview | null>(null);
  const input = useRef<HTMLTextAreaElement | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    const timer = window.setTimeout(async () => {
      try {
        const result = await api<Preview>(
          "/settings/naming-preview",
          "POST",
          { tv_folder_format: folderFormat, tv_episode_template: template },
          controller.signal,
        );
        setPreview(result);
      } catch (error) {
        if (!controller.signal.aborted)
          setPreview({ ok: false, message: (error as Error).message, examples: [] });
      }
    }, 300);
    return () => {
      clearTimeout(timer);
      controller.abort();
    };
  }, [folderFormat, template]);

  function insert(name: string) {
    const text = `{{${name}}}`;
    const box = input.current;
    const start = box?.selectionStart ?? template.length;
    const end = box?.selectionEnd ?? template.length;
    onChange("tv_episode_template", template.slice(0, start) + text + template.slice(end));
    requestAnimationFrame(() => {
      box?.focus();
      box?.setSelectionRange(start + text.length, start + text.length);
    });
  }

  return (
    <section className="panel settings-panel">
      <header className="settings-head">
        <div>
          <h2>整理命名</h2>
          <small>
            剧集入库时的文件夹和文件名，只对之后整理的剧集生效：已入库的集保留原名，同一部剧的新集继续放进原来的文件夹。电影命名不变。
          </small>
        </div>
      </header>
      <div className="settings-fields">
        <div className="settings-field settings-field-top">
          <label htmlFor="setting-tv_folder_format" className="settings-field-label">
            剧集文件夹
          </label>
          <div className="naming-template">
            <select
              id="setting-tv_folder_format"
              value={folderFormat}
              onChange={(e) => onChange("tv_folder_format", e.target.value)}
            >
              {FOLDER_FORMATS.map((f) => (
                <option key={f.value} value={f.value}>
                  {f.label}（{f.example}）
                </option>
              ))}
            </select>
            <small>与媒体库中其他作品重名时，会自动加上年份或 ID 区分。</small>
          </div>
        </div>
        <div className="settings-field settings-field-top">
          <label htmlFor="setting-tv_episode_template" className="settings-field-label">
            单集文件名
          </label>
          <div className="naming-template">
            <textarea
              id="setting-tv_episode_template"
              ref={input}
              rows={2}
              spellCheck={false}
              autoComplete="off"
              autoCapitalize="none"
              value={template}
              onChange={(e) => onChange("tv_episode_template", e.target.value)}
            />
            <div className="naming-tools">
              <small>
                Jinja2 语法，支持变量、过滤器和 if 条件。须包含季集编号；季文件夹固定为 S01，扩展名自动添加。
              </small>
              <button
                type="button"
                className="textbtn"
                disabled={template === defaultTemplate}
                onClick={() => onChange("tv_episode_template", defaultTemplate)}
              >
                恢复默认
              </button>
            </div>
            <ul className="naming-vars" aria-label="可用变量">
              {VARIABLES.map(([name, about]) => (
                <li key={name}>
                  <button
                    type="button"
                    title={"插入 " + about}
                    onClick={() => insert(name)}
                  >
                    <code>{`{{${name}}}`}</code>
                  </button>
                  <span>{about}</span>
                </li>
              ))}
            </ul>
            <div className="naming-preview" aria-live="polite">
              {preview &&
                (preview.ok ? (
                  <>
                    <span>预览</span>
                    <ul aria-label="命名预览">
                      {preview.examples.map((path) => (
                        <li key={path}>
                          <code>{path}</code>
                        </li>
                      ))}
                    </ul>
                  </>
                ) : (
                  <p role="alert" className="probe-failed">
                    {preview.message}
                  </p>
                ))}
            </div>
          </div>
        </div>
      </div>
    </section>
  );
}
