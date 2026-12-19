import React, { useEffect, useRef, useState } from "react";
import { api } from "../api/client";
import type { NamingPreviewRequest } from "../api/types";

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

export type NamingKind = "tv" | "movie";

/** 折叠时也看得到的当前命名：取预览的第一条，模板有错时显示错误。 */
function Peek({ preview }: { preview: Preview | null }) {
  if (!preview) return <p className="naming-peek muted">正在生成预览…</p>;
  return preview.ok ? (
    <p className="naming-peek">
      <code>{preview.examples[0]}</code>
    </p>
  ) : (
    <p className="naming-peek probe-failed">{preview.message}</p>
  );
}

function GroupHead({
  kind,
  title,
  open,
  onToggle,
}: {
  kind: NamingKind;
  title: string;
  open: boolean;
  onToggle: (kind: NamingKind) => void;
}) {
  return (
    <div className="naming-group-head">
      <h3>{title}</h3>
      <button
        type="button"
        className="textbtn"
        aria-expanded={open}
        aria-controls={"naming-" + kind}
        aria-label={(open ? "收起" : "展开") + title + "命名"}
        onClick={() => onToggle(kind)}
      >
        {open ? "收起" : "展开"}
      </button>
    </div>
  );
}

// 剧集、电影两组默认折叠，折叠时仍显示按当前草稿生成的路径预览；带 panel=naming 或命名字段出错时展开。
export default function NamingSettings({
  folderFormat,
  template,
  defaultTemplate,
  movieFolderFormat,
  movieTemplate,
  defaultMovieTemplate,
  onChange,
  open,
  onToggle,
  invalid,
}: {
  folderFormat: string;
  template: string;
  defaultTemplate: string;
  movieFolderFormat: string;
  movieTemplate: string;
  defaultMovieTemplate: string;
  onChange: (key: NamingKey, value: string) => void;
  open: Record<NamingKind, boolean>;
  onToggle: (kind: NamingKind) => void;
  /** 保存时后端指出的出错字段。 */
  invalid?: string;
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

  const bad = (key: NamingKey) => (invalid === key ? true : undefined);
  return (
    <>
      <div className="naming-group" role="group" aria-label="剧集命名">
        <GroupHead kind="tv" title="剧集" open={open.tv} onToggle={onToggle} />
        {!open.tv && <Peek preview={tvPreview} />}
        {open.tv && (
          <div className="settings-fields" id="naming-tv">
            <div className="settings-field settings-field-top">
              <label htmlFor="setting-tv_folder_format" className="settings-field-label">
                剧集文件夹
              </label>
              <div className="naming-template">
                <select
                  id="setting-tv_folder_format"
                  aria-invalid={bad("tv_folder_format")}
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
                  aria-invalid={bad("tv_episode_template")}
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
        )}
      </div>
      <div className="naming-group" role="group" aria-label="电影命名">
        <GroupHead kind="movie" title="电影" open={open.movie} onToggle={onToggle} />
        {!open.movie && <Peek preview={moviePreview} />}
        {open.movie && (
          <div className="settings-fields" id="naming-movie">
            <div className="settings-field settings-field-top">
              <label htmlFor="setting-movie_folder_format" className="settings-field-label">
                电影文件夹
              </label>
              <div className="naming-template">
                <select
                  id="setting-movie_folder_format"
                  aria-invalid={bad("movie_folder_format")}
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
                  aria-invalid={bad("movie_file_template")}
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
        )}
      </div>
    </>
  );
}
