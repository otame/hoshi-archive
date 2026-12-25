import { useState } from "react";
import { api, apiForm, ApiError, fileForm } from "../api/client";
import { useAction, useLoad } from "../api/load";
import { Notice, Pill } from "../components/ui";
import { PartForm } from "./MovieParts";
import type {
  SubtitleOnlyEpisode,
  SubtitleOnlyJson,
  SubtitleOnlyOverview,
  SubtitleOnlyResult,
  SubtitleRepaired,
} from "../api/types";

function episodeLabel(ep: SubtitleOnlyEpisode) {
  const tags: string[] = [];
  if (ep.season === 0) tags.push("S00 特别篇");
  if (!ep.in_collection) tags.push("未在片单");
  if (!ep.in_plex_snapshot) tags.push("未在 Plex 快照");
  if (ep.video_relative) tags.push("有视频");
  if (ep.existing_subtitles.length) tags.push(`已有 ${ep.existing_subtitles.length} 份字幕`);
  const base = ep.key === "movie" ? "电影正片" : ep.key;
  const title = ep.title ? ` · ${ep.title}` : "";
  return `${base}${title}${tags.length ? `（${tags.join(" / ")}）` : ""}`;
}

export function SubtitleOnly({
  collectionId,
  disabled,
  onChange,
}: {
  collectionId: string;
  disabled: boolean;
  onChange: () => void;
}) {
  const [tick, setTick] = useState(0);
  const base = `/collections/${encodeURIComponent(collectionId)}/subtitle-only`;
  const { data, error } = useLoad<SubtitleOnlyOverview>(base, tick);
  const action = useAction();

  const [onlyExtra, setOnlyExtra] = useState(false);
  const [query, setQuery] = useState("");
  const [pickedKey, setPickedKey] = useState("");
  const [pickedVideo, setPickedVideo] = useState("");
  const [sourceKind, setSourceKind] = useState<"upload" | "draft">("upload");
  const [file, setFile] = useState<File | null>(null);
  const [draftItemId, setDraftItemId] = useState("");
  const [language, setLanguage] = useState<"" | "zh-Hans" | "zh-Hant" | "zh">("");
  const [replace, setReplace] = useState(false);
  const [conflictHint, setConflictHint] = useState("");
  const [result, setResult] = useState<SubtitleOnlyResult | null>(null);
  const [repaired, setRepaired] = useState<SubtitleRepaired | null>(null);

  if (error) {
    return (
      <Notice tone="error">
        {error}{" "}
        <button type="button" onClick={() => setTick((n) => n + 1)}>
          重试
        </button>
      </Notice>
    );
  }
  if (!data) return <p className="muted">正在扫描媒体库中的已有视频…</p>;

  const q = query.trim().toLowerCase();
  const filtered = data.episodes.filter((ep) => {
    if (onlyExtra && ep.season !== 0 && ep.in_collection && ep.in_plex_snapshot) return false;
    if (!q) return true;
    return `${ep.key} ${ep.title} ${ep.video_relative || ""}`.toLowerCase().includes(q);
  });

  const defaultEp =
    filtered.find((ep) => ep.key === pickedKey) ||
    filtered.find((ep) => ep.season === 0 && ep.video_path) ||
    filtered.find((ep) => ep.video_path) ||
    filtered[0];
  const activeKey = defaultEp?.key || "";
  const effectiveVideo = pickedVideo || defaultEp?.video_path || "";
  const matchedVideoObj = data.videos.find((v) => v.path === effectiveVideo);
  const effectiveSource = sourceKind === "draft" && data.has_draft ? "draft" : "upload";
  const canSubmit =
    !disabled &&
    !action.busy &&
    Boolean(activeKey) &&
    Boolean(effectiveVideo) &&
    (effectiveSource === "upload" ? Boolean(file) : Boolean(draftItemId));

  const repair = (video: string, name: string) =>
    action.run(async () => {
      setRepaired(await api<SubtitleRepaired>(`${base}/repair`, "POST", { video_path: video, name }));
      setTick((n) => n + 1);
      onChange();
    });

  const submit = () =>
    action.run(async () => {
      setConflictHint("");
      setResult(null);
      try {
        let res: SubtitleOnlyResult;
        if (effectiveSource === "upload" && file) {
          if (file.size > 36 * 1024 * 1024) {
            throw new Error("请选择小于 36 MiB 的字幕文件");
          }
          const form = fileForm(file);
          form.append("key", activeKey);
          if (effectiveVideo) form.append("video_path", effectiveVideo);
          if (language) form.append("language", language);
          if (replace) form.append("replace", "true");
          res = await apiForm<SubtitleOnlyResult>(base, form);
        } else {
          const body: SubtitleOnlyJson = {
            key: activeKey,
            video_path: effectiveVideo || undefined,
            draft_item_id: draftItemId,
            ...(language ? { language } : {}),
            replace,
          };
          res = await api<SubtitleOnlyResult>(base, "POST", body);
        }
        setResult(res);
        setFile(null);
        setReplace(false);
        setTick((n) => n + 1);
        onChange();
      } catch (err) {
        if (err instanceof ApiError && err.code === "SUBTITLE_EXISTS") {
          setConflictHint(err.message);
          return;
        }
        throw err;
      }
    });

  return (
    <div className="subtitle-only" aria-label="只补单集或特别篇字幕">
      <p className="muted">
        直接把字幕写入媒体库现有视频旁，不重新下载、不移动也不改动视频。适用于 S00 特别篇、
        或 Plex 认领快照里缺失的季和单集。
      </p>
      {data.work_folder ? (
        <p className="muted">
          作品目录：<code>{data.work_folder}</code>（发现 {data.videos.length} 个视频文件）
        </p>
      ) : (
        <Notice tone="warn">
          在媒体库目录里还没找到这部作品的文件夹。请确认视频已放在媒体库目录下。
        </Notice>
      )}
      {data.movie_parts && (
        <PartForm
          key={data.movie_parts.options.map((o) => o.id).join()}
          view={data.movie_parts}
          base={base}
          disabled={disabled}
          saved={() => {
            setTick((n) => n + 1);
            onChange();
          }}
        />
      )}
      {data.videos.flatMap((v) => v.unplayable_subtitles.map((name) => (
        <Notice key={`${v.path}/${name}`} tone="warn">
          {`${v.relative} 旁边的 ${name} 文件头损坏或是 UTF-16 编码，播放器可能打不开。`}{" "}
          <button type="button" disabled={disabled || action.busy} onClick={() => repair(v.path, name)}>
            只修文件头和编码
          </button>
        </Notice>
      )))}
      {repaired && (
        <Notice tone="ok">
          {`已修好 ${repaired.subtitle_relative}，对白和时间不变。原件存为 `}
          <code>{repaired.backup}</code>
        </Notice>
      )}
      <div className="subtitle-only-filters">
        <input
          type="search"
          aria-label="筛选集号或标题"
          placeholder="搜索集号或标题（如 S00E01）"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
        />
        <label className="subtitle-only-toggle">
          <input
            type="checkbox"
            checked={onlyExtra}
            onChange={(e) => setOnlyExtra(e.target.checked)}
          />
          只看 S00 特别篇 / 未在片单或 Plex 快照的集
        </label>
      </div>
      <div className="subtitle-only-form">
        <label>
          <span>目标集（支持 S00 特别篇与单集）</span>
          <select
            aria-label="目标集"
            disabled={disabled || action.busy}
            value={activeKey}
            onChange={(e) => {
              setPickedKey(e.target.value);
              setPickedVideo("");
              setConflictHint("");
            }}
          >
            {!filtered.length && <option value="">没有符合筛选条件的集</option>}
            {filtered.map((ep) => (
              <option key={ep.key} value={ep.key}>
                {episodeLabel(ep)}
              </option>
            ))}
          </select>
        </label>
        <label>
          <span>媒体库现有视频（只读，不改动视频）</span>
          <select
            aria-label="媒体库现有视频"
            disabled={disabled || action.busy}
            value={effectiveVideo}
            onChange={(e) => {
              setPickedVideo(e.target.value);
              setConflictHint("");
            }}
          >
            <option value="">请选择视频文件…</option>
            {data.videos.map((v) => (
              <option key={v.path} value={v.path}>
                {v.relative}
                {v.matched_key ? `（识别为 ${v.matched_key}）` : ""}
              </option>
            ))}
          </select>
        </label>
        {matchedVideoObj && (
          <div className="subtitle-only-meta">
            <Pill tone="ok">不改动视频</Pill>
            {defaultEp?.season === 0 && <Pill tone="info">S00 特别篇</Pill>}
            {defaultEp && !defaultEp.in_plex_snapshot && (
              <Pill tone="muted">未在 Plex 认领快照</Pill>
            )}
            {matchedVideoObj.existing_subtitles.length > 0 && (
              <small className="muted">
                现有外挂字幕：{matchedVideoObj.existing_subtitles.join("、")}
              </small>
            )}
          </div>
        )}
        {data.has_draft && (
          <div className="inline">
            <label>
              <input
                type="radio"
                name="sub-only-src"
                checked={effectiveSource === "upload"}
                onChange={() => setSourceKind("upload")}
              />
              上传单份字幕
            </label>
            <label>
              <input
                type="radio"
                name="sub-only-src"
                checked={effectiveSource === "draft"}
                onChange={() => setSourceKind("draft")}
              />
              从当前字幕包预览选择（{data.draft_items.length} 份）
            </label>
          </div>
        )}
        {effectiveSource === "upload" ? (
          <label className="pack-upload">
            <span>
              {file
                ? `已选字幕：${file.name}`
                : "选择单份 ASS、SSA 或 SRT 字幕文件"}
            </span>
            <input
              type="file"
              accept=".srt,.ass,.ssa"
              disabled={disabled || action.busy}
              onChange={(e) => {
                setFile(e.currentTarget.files?.[0] || null);
                setConflictHint("");
              }}
            />
          </label>
        ) : (
          <label>
            <span>选择预览包里的字幕</span>
            <select
              aria-label="预览包字幕"
              disabled={disabled || action.busy}
              value={draftItemId}
              onChange={(e) => {
                setDraftItemId(e.target.value);
                setConflictHint("");
              }}
            >
              <option value="">请选择一份字幕…</option>
              {data.draft_items.map((item) => (
                <option key={item.id} value={item.id}>
                  {item.label}（{item.language}）
                </option>
              ))}
            </select>
          </label>
        )}
        <div className="inline">
          <label>
            写入语言
            <select
              aria-label="写入语言"
              disabled={disabled || action.busy}
              value={language}
              onChange={(e) =>
                setLanguage(e.target.value as "" | "zh-Hans" | "zh-Hant" | "zh")
              }
            >
              <option value="">按字幕内容自动识别</option>
              <option value="zh-Hans">简体中文（.zh）</option>
              <option value="zh-Hant">繁体中文（.zh）</option>
              <option value="zh">中文（.zh）</option>
            </select>
          </label>
          <label className="subtitle-only-toggle">
            <input
              type="checkbox"
              disabled={disabled || action.busy}
              checked={replace}
              onChange={(e) => setReplace(e.target.checked)}
            />
            覆盖已有同名字幕，并换下片库以前写的同语言字幕
          </label>
        </div>
        {conflictHint && <Notice tone="warn">{conflictHint}</Notice>}
        <Notice tone="error">{action.message}</Notice>
        {result && (
          <Notice tone="ok">
            {result.already_present
              ? `同内容字幕已存在：${result.subtitle_relative}`
              : `已为 ${result.key} 补写字幕：${result.subtitle_relative}（视频保持原样）${
                  result.removed.length ? `，换下 ${result.removed.join("、")}` : ""}`}
            {result.converted_from
              && `。原文件是 ${result.converted_from} 编码，已按原文转成 UTF-8，对白和时间不变`}
            {result.repaired_head && "。原文件的文件头损坏，已只修文件头，对白和时间不变"}
            {result.kept.length > 0
              && `。旁边的 ${result.kept.join("、")} 是同语言、但不是片库写的，没有动，请自行决定留哪份`}
          </Notice>
        )}
        <div className="actions">
          <button
            type="button"
            className="primary"
            disabled={!canSubmit}
            onClick={submit}
          >
            {action.busy ? "写入中…" : "只补写这份字幕"}
          </button>
        </div>
      </div>
    </div>
  );
}
