import React, { useEffect, useRef, useState } from "react";
import { api } from "./ui";
import type { NamingPreviewRequest } from "./api/types";

const TV_FOLDER_FORMATS = [
  { value: "title", label: "只有名称", example: "星轨档案" },
  { value: "title_year", label: "名称 + 年份", example: "星轨档案 (2023)" },
  {
    value: "title_year_id",
    label: "名称 + 年份 + TMDB ID",
    example: "星轨档案 (2023) {tmdb-900001}",
  },
];

const MOVIE_FOLDER_FORMATS = [
  { value: "title", label: "只有名称", example: "星轨档案 剧场版" },
  { value: "title_year", label: "名称 + 年份", example: "星轨档案 剧场版 (2025)" },
  {
    value: "title_year_id",
    label: "名称 + 年份 + TMDB ID",
    example: "星轨档案 剧场版 (2025) {tmdb-900002}",
  },
];

const TV_VARIABLES: [string, string][] = [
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

const MOVIE_VARIABLES: [string, string][] = [
  ["title", "作品标题"],
  ["year", "年份，没有时为空"],
  ["original_title", "原名"],
  ["tmdbid", "TMDB ID，没有时为空"],
];

type Preview = { ok: boolean; message: string; examples: string[] };
type NamingKey =
  | "tv_folder_format"
  | "tv_episode_template"
  | "movie_folder_format"
  | "movie_file_template";

function useNamingPreview(payload: NamingPreviewRequest, deps: unknown[]) {
  const [preview, setPreview] = useState<Preview | null>(null);
  useEffect(() => {
    const controller = new AbortController();
    const timer = window.setTimeout(async () => {
      try {
        const result = await api<Preview>(
          "/settings/naming-preview",
          "POST",
          payload,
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
  }, deps);
  return preview;
}

export default function NamingSettings({
  folderFormat,
  template,
  defaultTemplate,
  movieFolderFormat,
  movieTemplate,
  defaultMovieTemplate,
  onChange,
}: {
  folderFormat: string;
  template: string;
  defaultTemplate: string;
  movieFolderFormat: string;
  movieTemplate: string;
  defaultMovieTemplate: string;
  onChange: (key: NamingKey, value: string) => void;
}) {
  const tvInput = useRef<HTMLTextAreaElement | null>(null);
  const movieInput = useRef<HTMLTextAreaElement | null>(null);

  const tvPreview = useNamingPreview(
    { tv_folder_format: folderFormat, tv_episode_template: template },
    [folderFormat, template],
  );
  const moviePreview = useNamingPreview(
    {
      kind: "movie",
      movie_folder_format: movieFolderFormat,
      movie_file_template: movieTemplate,
    },
    [movieFolderFormat, movieTemplate],
  );

  function insert(
    key: "tv_episode_template" | "movie_file_template",
    current: string,
    ref: React.RefObject<HTMLTextAreaElement | null>,
    name: string,
  ) {
    const text = `{{${name}}}`;
    const box = ref.current;
    const start = box?.selectionStart ?? current.length;
    const end = box?.selectionEnd ?? current.length;
    onChange(key, current.slice(0, start) + text + current.slice(end));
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
            剧集与电影入库时的文件夹和文件名，只对之后整理的作品生效：已入库的文件保留原名，同一部作品的新文件继续放进原来的文件夹。
          </small>
        </div>
      </header>
      <div className="naming-group" aria-label="剧集命名">
        <h3 className="naming-group-head">剧集</h3>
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
                {TV_FOLDER_FORMATS.map((f) => (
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
                ref={tvInput}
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
                  aria-label="恢复默认单集文件名"
                  disabled={template === defaultTemplate}
                  onClick={() => onChange("tv_episode_template", defaultTemplate)}
                >
                  恢复默认
                </button>
              </div>
              <ul className="naming-vars" aria-label="剧集可用变量">
                {TV_VARIABLES.map(([name, about]) => (
                  <li key={name}>
                    <button
                      type="button"
                      title={"插入 " + about}
                      onClick={() => insert("tv_episode_template", template, tvInput, name)}
                    >
                      <code>{`{{${name}}}`}</code>
                    </button>
                    <span>{about}</span>
                  </li>
                ))}
              </ul>
              <div className="naming-preview" aria-live="polite">
                {tvPreview &&
                  (tvPreview.ok ? (
                    <>
                      <span>预览</span>
                      <ul aria-label="剧集命名预览">
                        {tvPreview.examples.map((path) => (
                          <li key={path}>
                            <code>{path}</code>
                          </li>
                        ))}
                      </ul>
                    </>
                  ) : (
                    <p role="alert" className="probe-failed">
                      {tvPreview.message}
                    </p>
                  ))}
              </div>
            </div>
          </div>
        </div>
      </div>
      <div className="naming-group" aria-label="电影命名">
        <h3 className="naming-group-head">电影</h3>
        <div className="settings-fields">
          <div className="settings-field settings-field-top">
            <label htmlFor="setting-movie_folder_format" className="settings-field-label">
              电影文件夹
            </label>
            <div className="naming-template">
              <select
                id="setting-movie_folder_format"
                value={movieFolderFormat}
                onChange={(e) => onChange("movie_folder_format", e.target.value)}
              >
                {MOVIE_FOLDER_FORMATS.map((f) => (
                  <option key={f.value} value={f.value}>
                    {f.label}（{f.example}）
                  </option>
                ))}
              </select>
              <small>与媒体库中其他电影重名时，会自动加上年份或 ID 区分。</small>
            </div>
          </div>
          <div className="settings-field settings-field-top">
            <label htmlFor="setting-movie_file_template" className="settings-field-label">
              电影文件名
            </label>
            <div className="naming-template">
              <textarea
                id="setting-movie_file_template"
                ref={movieInput}
                rows={2}
                spellCheck={false}
                autoComplete="off"
                autoCapitalize="none"
                value={movieTemplate}
                onChange={(e) => onChange("movie_file_template", e.target.value)}
              />
              <div className="naming-tools">
                <small>
                  Jinja2 语法，支持变量、过滤器和 if 条件。默认仅使用作品标题，扩展名自动添加。
                </small>
                <button
                  type="button"
                  className="textbtn"
                  aria-label="恢复默认电影文件名"
                  disabled={movieTemplate === defaultMovieTemplate}
                  onClick={() => onChange("movie_file_template", defaultMovieTemplate)}
                >
                  恢复默认
                </button>
              </div>
              <ul className="naming-vars" aria-label="电影可用变量">
                {MOVIE_VARIABLES.map(([name, about]) => (
                  <li key={name}>
                    <button
                      type="button"
                      title={"插入 " + about}
                      onClick={() =>
                        insert("movie_file_template", movieTemplate, movieInput, name)
                      }
                    >
                      <code>{`{{${name}}}`}</code>
                    </button>
                    <span>{about}</span>
                  </li>
                ))}
              </ul>
              <div className="naming-preview" aria-live="polite">
                {moviePreview &&
                  (moviePreview.ok ? (
                    <>
                      <span>预览</span>
                      <ul aria-label="电影命名预览">
                        {moviePreview.examples.map((path) => (
                          <li key={path}>
                            <code>{path}</code>
                          </li>
                        ))}
                      </ul>
                    </>
                  ) : (
                    <p role="alert" className="probe-failed">
                      {moviePreview.message}
                    </p>
                  ))}
              </div>
            </div>
          </div>
        </div>
      </div>
    </section>
  );
}
