import { useEffect, useRef, useState } from "react";
import { api } from "../api/client";
import type { NamingPreviewRequest } from "../api/types";
import type { Form } from "./fields";

const NAMING = {
  tv: {
    title: "剧集",
    folderKey: "tv_folder_format",
    templateKey: "tv_episode_template",
    defaultKey: "default_episode_template",
    fileLabel: "单集文件名",
    example: "星轨档案",
    year: 2023,
    tmdb: 900001,
    hint: "须包含季集编号；季文件夹固定为 S01，扩展名自动添加。",
  },
  movie: {
    title: "电影",
    folderKey: "movie_folder_format",
    templateKey: "movie_file_template",
    defaultKey: "default_movie_template",
    fileLabel: "电影文件名",
    example: "星轨档案 剧场版",
    year: 2025,
    tmdb: 900002,
    hint: "默认仅使用作品标题，扩展名自动添加。",
  },
} as const;

export type NamingKind = keyof typeof NAMING;
type Preview = { ok: boolean; message: string; examples: string[] };

const VARIABLES = [
  ["title", "作品标题"],
  ["season_episode", "季集编号，如 S01E03", "tv"],
  ["year", "年份，没有时为空"],
  ["episode_title", "单集标题，没有时为空", "tv"],
  ["season", "季号（数字）", "tv"],
  ["episode", "集号（数字），合并集为第一集", "tv"],
  ["end_episode", "合并集的最后一集", "tv"],
  ["original_title", "原名"],
  ["tmdbid", "TMDB ID，没有时为空"],
] as const;

function useNamingPreview(kind: NamingKind, folder: string, template: string) {
  const [preview, setPreview] = useState<Preview | null>(null);
  useEffect(() => {
    const controller = new AbortController();
    const timer = window.setTimeout(async () => {
      const payload: NamingPreviewRequest = kind === "movie"
        ? { kind, movie_folder_format: folder, movie_file_template: template }
        : { tv_folder_format: folder, tv_episode_template: template };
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
  }, [kind, folder, template]);
  return preview;
}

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

function Paths({ title, preview }: { title: string; preview: Preview | null }) {
  if (!preview) return null;
  if (!preview.ok) return <p role="alert" className="probe-failed">{preview.message}</p>;
  return (
    <>
      <span>预览</span>
      <ul aria-label={title + "命名预览"}>
        {preview.examples.map((path) => (
          <li key={path}>
            <code>{path}</code>
          </li>
        ))}
      </ul>
    </>
  );
}

// 每组独立预览，折叠时也按当前草稿显示第一条路径或模板错误。
export function NamingGroup({ form, kind }: { form: Form; kind: NamingKind }) {
  const { title, folderKey, templateKey, defaultKey, fileLabel, example, year, tmdb, hint } = NAMING[kind];
  const folder: string = form.value(folderKey);
  const template: string = form.value(templateKey);
  const defaultTemplate = form.saved[defaultKey] ?? "";
  const open = form.naming.open[kind];
  const input = useRef<HTMLTextAreaElement>(null);
  const preview = useNamingPreview(kind, folder, template);

  function insert(name: string) {
    const text = `{{${name}}}`;
    const box = input.current;
    const start = box?.selectionStart ?? template.length;
    const end = box?.selectionEnd ?? template.length;
    form.edit(templateKey, template.slice(0, start) + text + template.slice(end));
    requestAnimationFrame(() => {
      box?.focus();
      box?.setSelectionRange(start + text.length, start + text.length);
    });
  }

  return (
    <div className="naming-group" role="group" aria-label={title + "命名"}>
      <div className="naming-group-head">
        <h3>{title}</h3>
        <button
          type="button"
          className="textbtn"
          aria-expanded={open}
          aria-controls={"naming-" + kind}
          aria-label={(open ? "收起" : "展开") + title + "命名"}
          onClick={() => form.naming.toggle(kind)}
        >
          {open ? "收起" : "展开"}
        </button>
      </div>
      {!open ? <Peek preview={preview} /> : (
        <div className="settings-fields" id={"naming-" + kind}>
          <div className="settings-field settings-field-top">
            <label htmlFor={"setting-" + folderKey} className="settings-field-label">
              {title}文件夹
            </label>
            <div className="naming-template">
              <select
                id={"setting-" + folderKey}
                aria-invalid={form.invalid?.field === folderKey || undefined}
                value={folder}
                onChange={(e) => form.edit(folderKey, e.target.value)}
              >
                <option value="title">只有名称（{example}）</option>
                <option value="title_year">名称 + 年份（{example} ({year})）</option>
                <option value="title_year_id">
                  名称 + 年份 + TMDB ID（{example} ({year}) {`{tmdb-${tmdb}}`}）
                </option>
              </select>
              <small>与媒体库中其他{kind === "movie" ? "电影" : "作品"}重名时，会自动加上年份或 ID 区分。</small>
            </div>
          </div>
          <div className="settings-field settings-field-top">
            <label htmlFor={"setting-" + templateKey} className="settings-field-label">
              {fileLabel}
            </label>
            <div className="naming-template">
              <textarea
                id={"setting-" + templateKey}
                aria-invalid={form.invalid?.field === templateKey || undefined}
                ref={input}
                rows={2}
                spellCheck={false}
                autoComplete="off"
                autoCapitalize="none"
                value={template}
                onChange={(e) => form.edit(templateKey, e.target.value)}
              />
              <div className="naming-tools">
                <small>Jinja2 语法，支持变量、过滤器和 if 条件。{hint}</small>
                <button
                  type="button"
                  className="textbtn"
                  aria-label={"恢复默认" + fileLabel}
                  disabled={template === defaultTemplate}
                  onClick={() => form.edit(templateKey, defaultTemplate)}
                >
                  恢复默认
                </button>
              </div>
              <ul className="naming-vars" aria-label={title + "可用变量"}>
                {VARIABLES.filter(([, , only]) => !only || only === kind).map(([name, about]) => (
                  <li key={name}>
                    <button type="button" title={"插入 " + about} onClick={() => insert(name)}>
                      <code>{`{{${name}}}`}</code>
                    </button>
                    <span>{about}</span>
                  </li>
                ))}
              </ul>
              <div className="naming-preview" aria-live="polite">
                <Paths title={title} preview={preview} />
              </div>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
