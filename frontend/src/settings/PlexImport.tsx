import { useCallback, useEffect, useMemo, useState } from "react";
import { Notice } from "../components/ui";
import { api, type Data } from "../api/client";
import { useAction } from "../api/load";
import { pollTimeout } from "../lib/polling";
import type {
  InventoryPairingApplyResult,
  InventoryPairingOverview,
  InventoryPairingPreview,
  InventoryReorgUndoResult,
  PlexImportJob,
  PlexImportOverview,
  PlexImportRefresh,
  PlexImportUnit,
  SeasonRemapApplyResult,
  SeasonRemapPreview,
} from "../api/types";

// 把 Plex 里早就有的作品收进片库：每一季（含 S00 特别篇）或一部电影建一张片单，
// 支持按作品分页、优先返回带更新时间的最近快照、刷新时单列进度与各阶段耗时，
// 以及错季改号预览（H43）和特别篇视频/字幕分开改名配对与整组撤销（H44）。

const TIER_LABELS: Record<string, string> = { bd: "BD", dvd: "DVD", web: "WEB", mixed: "BD+WEB" };

function unitName(unit: { title: string; season: number | null }) {
  if (unit.season === 0) return `${unit.title} · 特别篇（S00）`;
  return unit.season != null ? `${unit.title} · 第 ${unit.season} 季` : unit.title;
}

function fmtSeconds(value: number | null | undefined): string {
  if (value == null) return "未知";
  const mins = Math.floor(value / 60);
  const secs = Math.round(value % 60);
  return `${mins}分${String(secs).padStart(2, "0")}秒（${Math.round(value)}s）`;
}

function fmtUpdated(ts: number | undefined): string {
  if (!ts) return "";
  return new Date(ts * 1000).toLocaleTimeString("zh-CN", {
    hour12: false,
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
}

/** H43：错季改号预览与确认面板。 */
function SeasonRemapPanel({
  unit,
  onApplied,
  onClose,
}: {
  unit: PlexImportUnit;
  onApplied: () => void;
  onClose: () => void;
}) {
  const [targetSeason, setTargetSeason] = useState(String((unit.season ?? 1) + 1));
  const [firstEpisode, setFirstEpisode] = useState("");
  const [watchPolicy, setWatchPolicy] = useState<
    "keep_on_old_season" | "manual_in_plex" | "recheck_after_scan"
  >("keep_on_old_season");
  const [preview, setPreview] = useState<SeasonRemapPreview | null>(null);
  const [result, setResult] = useState<SeasonRemapApplyResult | null>(null);
  const action = useAction();

  return (
    <div className="plex-import-tool" role="region" aria-label="错季改号预览">
      <div className="inline">
        <strong>错季改号预览：{unitName(unit)}</strong>
        <label>
          目标季号
          <input
            type="number"
            min={0}
            value={targetSeason}
            onChange={(e) => {
              setTargetSeason(e.target.value);
              setPreview(null);
            }}
          />
        </label>
        <label>
          目标首集
          <input
            type="number"
            min={1}
            placeholder="自动"
            value={firstEpisode}
            onChange={(e) => {
              setFirstEpisode(e.target.value);
              setPreview(null);
            }}
          />
        </label>
        <label>
          原播放记录处理
          <select
            value={watchPolicy}
            onChange={(e) =>
              setWatchPolicy(
                e.target.value as
                  | "keep_on_old_season"
                  | "manual_in_plex"
                  | "recheck_after_scan",
              )
            }
          >
            <option value="keep_on_old_season">保留原季播放记录</option>
            <option value="manual_in_plex">Plex 刷新后手动核对</option>
            <option value="recheck_after_scan">重扫后核对缺集进度</option>
          </select>
        </label>
        <button
          type="button"
          disabled={action.busy}
          onClick={() =>
            action.run(async () => {
              setResult(null);
              setPreview(
                await api<SeasonRemapPreview>("/plex/import/season-remap/preview", "POST", {
                  unit_id: unit.id,
                  target_season: Number(targetSeason),
                  first_episode: firstEpisode ? Number(firstEpisode) : null,
                  watch_policy: watchPolicy,
                }),
              );
            })
          }
        >
          {action.busy ? "生成预览…" : "生成错季预览"}
        </button>
        <button type="button" className="quiet" onClick={onClose}>
          关闭
        </button>
      </div>
      <Notice tone="error">{action.message}</Notice>
      {result && <Notice tone="ok">{result.message}</Notice>}
      {preview && (
        <div className="plex-import-preview">
          <p>
            Plex 第 {preview.plex_season} 季（{preview.source_season_date || "日期未定"}）→ 目标第{" "}
            {preview.target_season} 季（{preview.target_season_title || "目标季"}，
            {preview.target_season_date || "日期未定"}）
          </p>
          <p className="muted">
            视频 {preview.videos.length} 个 · 同名字幕 {preview.subtitles.length} 份 · 原季保留
            Other/附加文件 {preview.kept_others.length} 个（不动）· 目标季剩余缺集{" "}
            {preview.target_missing.length} 集 · 原季待补缺集 {preview.source_missing.length} 集
          </p>
          <p className="muted">
            原播放记录：{preview.watch_history.note}（{preview.watch_history.summary}）
          </p>
          <ul>
            {preview.videos.map((v) => (
              <li key={v.from_path}>
                {v.from_key} → <strong>{v.to_key}</strong>
                {v.title ? ` · ${v.title}` : ""}
                {v.date && <small className="muted"> · {v.date}</small>}
              </li>
            ))}
          </ul>
          {preview.numbering_note && <Notice>{preview.numbering_note}</Notice>}
          {preview.conflicts.length > 0 && (
            <Notice tone="warn">{preview.conflicts.join("；")}</Notice>
          )}
          <div className="actions">
            <button
              type="button"
              className="primary"
              disabled={action.busy || !preview.can_apply}
              onClick={() =>
                action.run(async () => {
                  const done = await api<SeasonRemapApplyResult>(
                    "/plex/import/season-remap/apply",
                    "POST",
                    {
                      unit_id: unit.id,
                      target_season: preview.target_season,
                      first_episode: firstEpisode ? Number(firstEpisode) : null,
                      watch_policy: watchPolicy,
                      preview_token: preview.preview_token,
                      confirm: true,
                    },
                  );
                  setResult(done);
                  onApplied();
                })
              }
            >
              确认执行错季改号（原季 Other 保持不动）
            </button>
          </div>
        </div>
      )}
    </div>
  );
}

/** H44：特别篇/剧集视频与字幕分开改名及重新配对，支持双时间轴预览与整组撤销。 */
function PairingPanel({
  unit,
  onChanged,
  onClose,
}: {
  unit: PlexImportUnit;
  onChanged: () => void;
  onClose: () => void;
}) {
  const [info, setInfo] = useState<InventoryPairingOverview | null>(null);
  const [mode, setMode] = useState<"rename_only" | "re_pair">("re_pair");
  const [videoMap, setVideoMap] = useState<Record<string, string>>({});
  const [subMap, setSubMap] = useState<Record<string, string>>({});
  const [preview, setPreview] = useState<InventoryPairingPreview | null>(null);
  const [applied, setApplied] = useState<InventoryPairingApplyResult | null>(null);
  const [undoMsg, setUndoMsg] = useState("");
  const [allowUnpaired, setAllowUnpaired] = useState(false);
  const unpaired = preview?.unpaired_subtitles || [];
  const action = useAction();
  // 只记用户单独改过的字幕：仅改名时，其余同名字幕跟着视频走。
  const subTarget = (s: InventoryPairingOverview["subtitles"][number]) => {
    const video = info?.videos.find((v) => v.name === s.video_name);
    return (
      subMap[s.path] ||
      (mode === "rename_only" && video && videoMap[video.path]) ||
      s.current_key
    );
  };
  const subAssignments = () =>
    Object.fromEntries((info?.subtitles || []).map((s) => [s.path, subTarget(s)]));

  useEffect(() => {
    void action.run(async () => {
      const data = await api<InventoryPairingOverview>(
        `/plex/import/pairing?unit_id=${encodeURIComponent(unit.id)}`,
      );
      setInfo(data);
      setVideoMap(Object.fromEntries(data.videos.map((v) => [v.path, v.current_key])));
      setSubMap({});
    });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [unit.id]);

  return (
    <div className="plex-import-tool" role="region" aria-label="视频与字幕配对">
      <div className="inline">
        <strong>视频与字幕分开纠正：{unitName(unit)}</strong>
        <label>
          方式
          <select
            value={mode}
            onChange={(e) => {
              setMode(e.target.value as "rename_only" | "re_pair");
              setPreview(null);
            }}
          >
            <option value="re_pair">重新配对并改名（不改字幕正文）</option>
            <option value="rename_only">仅改名（保留原字幕主干）</option>
          </select>
        </label>
        <button type="button" className="quiet" onClick={onClose}>
          关闭
        </button>
      </div>
      <Notice tone="error">{action.message}</Notice>
      {applied && <Notice tone="ok">{applied.message}</Notice>}
      {undoMsg && <Notice tone="info">{undoMsg}</Notice>}
      {info && (
        <>
          <div className="pairing-columns">
            <div>
              <b>视频文件（独立指定集号）</b>
              <ul>
                {info.videos.map((v) => (
                  <li key={v.path}>
                    <code>{v.name}</code>{" "}
                    <small className="muted">片长 {fmtSeconds(v.duration)}</small>
                    <select
                      aria-label={`视频 ${v.name} 目标集号`}
                      value={videoMap[v.path] || v.current_key}
                      onChange={(e) => {
                        setVideoMap((old) => ({ ...old, [v.path]: e.target.value }));
                        setPreview(null);
                      }}
                    >
                      {info.available_keys.map((k) => (
                        <option key={k.key} value={k.key}>
                          {k.key}
                          {k.title ? ` · ${k.title}` : ""}
                        </option>
                      ))}
                    </select>
                  </li>
                ))}
              </ul>
            </div>
            <div>
              <b>外挂字幕（独立指定集号）</b>
              <ul>
                {info.subtitles.map((s) => (
                  <li key={s.path}>
                    <code>{s.name}</code>{" "}
                    <small className="muted">
                      尾秒 {fmtSeconds(s.end_seconds)} · {s.language}
                    </small>
                    <select
                      aria-label={`字幕 ${s.name} 目标集号`}
                      value={subTarget(s)}
                      onChange={(e) => {
                        setSubMap((old) => ({ ...old, [s.path]: e.target.value }));
                        setPreview(null);
                      }}
                    >
                      {info.available_keys.map((k) => (
                        <option key={k.key} value={k.key}>
                          {k.key}
                          {k.title ? ` · ${k.title}` : ""}
                        </option>
                      ))}
                    </select>
                  </li>
                ))}
              </ul>
            </div>
          </div>
          <div className="actions">
            <button
              type="button"
              disabled={action.busy}
              onClick={() =>
                action.run(async () => {
                  setApplied(null);
                  setUndoMsg("");
                  setAllowUnpaired(false);
                  setPreview(
                    await api<InventoryPairingPreview>("/plex/import/pairing/preview", "POST", {
                      unit_id: unit.id,
                      mode,
                      video_assignments: videoMap,
                      subtitle_assignments: subAssignments(),
                    }),
                  );
                })
              }
            >
              预览双时间轴
            </button>
            {applied?.batch_id && (
              <button
                type="button"
                disabled={action.busy}
                onClick={() =>
                  action.run(async () => {
                    const undone = await api<InventoryReorgUndoResult>(
                      "/plex/import/pairing/undo",
                      "POST",
                      { batch_id: applied.batch_id },
                    );
                    setUndoMsg(undone.message);
                    setApplied(null);
                    onChanged();
                  })
                }
              >
                撤销整组变更
              </button>
            )}
          </div>
          {preview && (
            <div className="plex-import-preview">
              <b>双时间轴对照预览（不改动字幕正文）</b>
              <ul>
                {preview.timelines.map((t) => (
                  <li key={t.key}>
                    <strong>{t.key}</strong>
                    {t.title ? ` · ${t.title}` : ""}：视频 {t.video_name || "无"}（
                    {fmtSeconds(t.video_duration)}） ↔ 字幕 {t.subtitle_name || "无"}（尾秒{" "}
                    {fmtSeconds(t.subtitle_end_seconds)}）
                    {t.sample_lines.length > 0 && (
                      <small className="muted">
                        {" "}
                        · 对白样本：{t.sample_lines[0].start}s「{t.sample_lines[0].text}」
                      </small>
                    )}
                  </li>
                ))}
              </ul>
              {preview.collection_id && (
                <Notice>
                  这一季已经认领。确认后，片单里的集号、入库记录和字幕选择会跟着文件一起改，撤销时一起改回。
                </Notice>
              )}
              {preview.watch_note && <Notice>{preview.watch_note}</Notice>}
              {preview.conflicts.length > 0 && (
                <Notice tone="warn">{preview.conflicts.join("；")}</Notice>
              )}
              {unpaired.length > 0 && (
                <Notice tone="warn">
                  有 {unpaired.length} 份字幕改名后不再和任何视频同名：
                  {unpaired.join("、")}
                  <label>
                    <input
                      type="checkbox"
                      checked={allowUnpaired}
                      onChange={(e) => setAllowUnpaired(e.target.checked)}
                    />
                    仍要这样改
                  </label>
                </Notice>
              )}
              <button
                type="button"
                className="primary"
                disabled={
                  action.busy ||
                  !preview.can_apply ||
                  (unpaired.length > 0 && !allowUnpaired)
                }
                onClick={() =>
                  action.run(async () => {
                    const res = await api<InventoryPairingApplyResult>(
                      "/plex/import/pairing/apply",
                      "POST",
                      {
                        unit_id: unit.id,
                        mode,
                        video_assignments: videoMap,
                        subtitle_assignments: subAssignments(),
                        preview_token: preview.preview_token,
                        confirm: true,
                        confirm_unpaired: allowUnpaired,
                      },
                    );
                    setApplied(res);
                    onChanged();
                  })
                }
              >
                确认应用配对（保留原件防冲突，可整组撤销）
              </button>
            </div>
          )}
        </>
      )}
    </div>
  );
}

const scanStages: Record<string, string> = {
  plex: "正在查找这部作品的文件",
  chapters: "正在核对正片引用的章节片段",
  listing: "正在列出附加目录",
  videos: "正在读取附加视频的片长、音轨和字幕",
};

/** H69/H70：扫描剧集或电影 Other 目录中的独立电影/独立剧集，支持预览、移动与一键撤销。 */
function OtherExtractPanel({
  unit,
  onChanged,
  onClose,
}: {
  unit: PlexImportUnit;
  onChanged: () => void;
  onClose: () => void;
}) {
  const [overview, setOverview] = useState<Data | null>(null);
  const [scan, setScan] = useState<Data | null>(null);
  // 每次打开或「重新扫描」是一个新的编号；取消以后为 0，不再去取进度。
  const [attempt, setAttempt] = useState(1);
  const [rows, setRows] = useState<
    Record<
      string,
      {
        selected: boolean;
        target_kind: "movie" | "tv";
        provider: "tmdb" | "tvdb";
        source_id: string;
        target_key: string;
        normalize_subtitle_lang: boolean;
      }
    >
  >({});
  const [preview, setPreview] = useState<Data | null>(null);
  const [applied, setApplied] = useState<Data | null>(null);
  const [undone, setUndone] = useState<InventoryReorgUndoResult | null>(null);
  const action = useAction();

  useEffect(() => {
    if (!attempt) return;
    const path = `/plex/import/other-videos?unit_id=${encodeURIComponent(unit.id)}`;
    let open = true;
    let running = false;
    void action.run(async () => {
      // 目录大或在网络盘上时要读一阵：服务器先返回进度，这里隔一会儿再取。
      let data = await api<Data>(path);
      while (open && data.state === "running") {
        running = true;
        setScan(data);
        await new Promise((next) => setTimeout(next, 1000));
        if (open) data = await api<Data>(path);
      }
      running = false;
      if (!open) return;
      setScan(null);
      setOverview(data);
      const init: typeof rows = {};
      for (const c of (data.candidates as Data[]) || []) {
        init[c.path] = {
          selected: false,
          target_kind: unit.kind === "movie" ? "tv" : "movie",
          provider: "tmdb",
          source_id: "",
          target_key: unit.kind === "movie" ? "S01E01" : "movie",
          normalize_subtitle_lang: true,
        };
      }
      setRows(init);
    });
    return () => {
      open = false;
      setScan(null);
      if (running) void api(path, "DELETE").catch(() => {});
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [unit.id, attempt]);

  const selectedItems = Object.entries(rows)
    .filter(([, cfg]) => cfg.selected && cfg.source_id.trim())
    .map(([source_path, cfg]) => ({
      source_path,
      target_kind: cfg.target_kind,
      provider: cfg.provider,
      source_id: cfg.source_id.trim(),
      target_key: cfg.target_kind === "movie" ? "movie" : cfg.target_key.trim(),
      normalize_subtitle_lang: cfg.normalize_subtitle_lang,
    }));

  return (
    <div className="panel plex-import-tool" role="region" aria-label="Other 独立影片/剧集跨库转移">
      <div className="sectionline">
        <h4>Other 目录独立影片 / 剧集转移 · {unitName(unit)}</h4>
        <button type="button" className="quiet" onClick={onClose}>
          关闭
        </button>
      </div>
      {action.message && <Notice tone="error">{action.message}</Notice>}
      {scan && (
        <p className="muted" role="status">
          {scanStages[scan.stage] || "正在扫描"}
          {scan.total > 0 && `（${scan.done} / ${scan.total}）`}，已等 {Math.round(scan.elapsed)} 秒。只读，不改动文件。{" "}
          <button type="button" className="textbtn" onClick={() => setAttempt(0)}>取消扫描</button>
        </p>
      )}
      {!overview && (!attempt || (!!action.message && !action.busy)) && (
        <p className="muted">
          {!attempt && "已取消扫描，没有改动任何文件。"}{" "}
          <button type="button" onClick={() => setAttempt(attempt + 1)}>重新扫描</button>
        </p>
      )}
      {undone && <Notice tone="ok">{undone.message}</Notice>}
      {applied && !undone && (
        <Notice tone="ok">
          {applied.message}
          {applied.batch_id && (
            <>
              {" "}
              <button
                type="button"
                className="textbtn"
                disabled={action.busy}
                onClick={() =>
                  action.run(async () => {
                    const res = await api<InventoryReorgUndoResult>(
                      "/plex/import/pairing/undo",
                      "POST",
                      { batch_id: applied.batch_id },
                    );
                    setUndone(res);
                    onChanged();
                  })
                }
              >
                撤销整组移动
              </button>
            </>
          )}
        </Notice>
      )}
      {overview && (
        <>
          <p className="muted">
            扫描到 {overview.candidates?.length || 0} 个可转入目标库的独立视频，
            {overview.excluded?.length || 0} 个受保护附加片段（片尾/章节关联/解说版将保留原位）。
          </p>
          {overview.candidates?.length > 0 ? (
            <ul className="muted">
              {(overview.candidates as Data[]).map((c) => {
                const cfg = rows[c.path];
                if (!cfg) return null;
                return (
                  <li key={c.path}>
                    <label className="inline">
                      <input
                        type="checkbox"
                        checked={cfg.selected}
                        onChange={(e) =>
                          setRows((prev) => ({
                            ...prev,
                            [c.path]: { ...prev[c.path], selected: e.target.checked },
                          }))
                        }
                      />
                      <strong>{c.name}</strong>
                      <span>（{fmtSeconds(c.duration)} · {c.subtitles?.length || 0} 份外挂字幕）</span>
                    </label>
                    {c.subtitles?.some((s: Data) => s.plex_language_warning) && (
                      <small className="is-warn">
                        {(c.subtitles as Data[])
                          .map((s) => s.plex_language_warning)
                          .filter(Boolean)
                          .join("；")}
                      </small>
                    )}
                    {cfg.selected && (
                      <div className="inline">
                        <select
                          aria-label="目标类型"
                          value={cfg.target_kind}
                          onChange={(e) =>
                            setRows((prev) => ({
                              ...prev,
                              [c.path]: {
                                ...prev[c.path],
                                target_kind: e.target.value as "movie" | "tv",
                                target_key: e.target.value === "movie" ? "movie" : "S01E01",
                              },
                            }))
                          }
                        >
                          <option value="movie">转入电影库</option>
                          <option value="tv">转入剧集库</option>
                        </select>
                        <input
                          type="text"
                          placeholder="TMDB ID"
                          value={cfg.source_id}
                          onChange={(e) =>
                            setRows((prev) => ({
                              ...prev,
                              [c.path]: { ...prev[c.path], source_id: e.target.value },
                            }))
                          }
                        />
                        {cfg.target_kind === "tv" && (
                          <input
                            type="text"
                            placeholder="集号如 S01E01"
                            value={cfg.target_key}
                            onChange={(e) =>
                              setRows((prev) => ({
                                ...prev,
                                [c.path]: { ...prev[c.path], target_key: e.target.value },
                              }))
                            }
                          />
                        )}
                        <label>
                          <input
                            type="checkbox"
                            checked={cfg.normalize_subtitle_lang}
                            onChange={(e) =>
                              setRows((prev) => ({
                                ...prev,
                                [c.path]: {
                                  ...prev[c.path],
                                  normalize_subtitle_lang: e.target.checked,
                                },
                              }))
                            }
                          />
                          规范字幕后缀为 .zh/.chi
                        </label>
                      </div>
                    )}
                  </li>
                );
              })}
            </ul>
          ) : (
            <p className="muted">当前条目的 Other 目录中没有待移出的独立视频。</p>
          )}
          {overview.excluded?.length > 0 && (
            <details>
              <summary>保留原位的附加片段（{overview.excluded.length}）</summary>
              <ul className="muted">
                {(overview.excluded as Data[]).map((ex) => (
                  <li key={ex.path}>
                    {ex.name} · {ex.exclude_reason}
                  </li>
                ))}
              </ul>
            </details>
          )}
          <div className="actions">
            <button
              type="button"
              disabled={action.busy || selectedItems.length === 0}
              onClick={() =>
                action.run(async () => {
                  const res = await api<Data>("/plex/import/other-videos/preview", "POST", {
                    unit_id: unit.id,
                    items: selectedItems,
                  });
                  setPreview(res);
                })
              }
            >
              生成跨库转移预览（{selectedItems.length}）
            </button>
          </div>
          {preview && (
            <div className="panel">
              <p className="muted">
                将移动 {preview.items?.length || 0} 个视频（含外挂共 {preview.moves?.length || 0} 个文件），
                原目录其余 {preview.kept_count} 个文件保持不变，可一键撤销还原。
              </p>
              {preview.conflicts?.length > 0 && (
                <Notice tone="warn">
                  {(preview.conflicts as Data[]).map((c) => `${c.path}：${c.reason}`).join("；")}
                </Notice>
              )}
              <button
                type="button"
                className="primary"
                disabled={action.busy || !preview.can_apply}
                onClick={() =>
                  action.run(async () => {
                    const res = await api<Data>("/plex/import/other-videos/apply", "POST", {
                      unit_id: unit.id,
                      items: selectedItems,
                      preview_token: preview.preview_token,
                      confirm: true,
                    });
                    setApplied(res);
                    onChanged();
                  })
                }
              >
                确认移入目标库
              </button>
            </div>
          )}
        </>
      )}
    </div>
  );
}

/** disabled：相关设置还没保存或正在保存；reason 写明为什么暂时不能认领。 */
export default function PlexImport({
  disabled = false,
  reason = "",
}: {
  disabled?: boolean;
  reason?: string;
}) {
  const [data, setData] = useState<PlexImportOverview | null>(null);
  const [job, setJob] = useState<PlexImportJob | null>(null);
  const [picked, setPicked] = useState<Set<string>>(new Set());
  const [open, setOpen] = useState<Set<string>>(new Set());
  const [hold, setHold] = useState(false);
  const [query, setQuery] = useState("");
  const [page, setPage] = useState(1);
  const [activeTool, setActiveTool] = useState<{
    kind: "remap" | "pairing" | "other";
    unit: PlexImportUnit;
  } | null>(null);
  const action = useAction();

  const load = useCallback(
    async (
      select: boolean,
      opts?: { page?: number; q?: string; refresh?: boolean },
    ) => {
      const nextPage = opts?.page ?? page;
      const nextQ = opts?.q ?? query;
      const qs = new URLSearchParams({ page: String(nextPage), page_size: "50" });
      if (nextQ.trim()) qs.set("q", nextQ.trim());
      if (opts?.refresh) qs.set("refresh", "true");
      const next = await api<PlexImportOverview>(`/plex/import?${qs.toString()}`);
      setData(next);
      setJob(next.job);
      setPage(next.pagination.page);
      const ready = next.units.filter((u) => u.status === "ready").map((u) => u.id);
      // 第一次打开默认全选当前页可认领项；刷新或翻页时保留已选且仍可认领的。
      setPicked((old) => new Set(select ? ready : ready.filter((id) => old.has(id))));
    },
    [page, query],
  );

  const running = job?.state === "running";
  const refreshing = data?.refresh?.state === "running";
  useEffect(() => {
    if (!running) return;
    return pollTimeout(async () => {
      try {
        const next = await api<PlexImportJob>("/plex/import/job");
        if (next.state === "running") setJob(next);
        else {
          await load(false);
          setJob(next);
          window.dispatchEvent(new Event("plex-library-changed"));
        }
      } catch {
        setJob((old) => (old ? { ...old } : old));
      }
    }, 1000);
  }, [running, job, load]);

  useEffect(() => {
    if (!refreshing) return;
    return pollTimeout(async () => {
      try {
        await load(false);
      } catch {
        // 下次轮询重试。
      }
    }, 1200);
  }, [refreshing, load]);

  const groups = useMemo(() => {
    const found = new Map<string, { key: string; title: string; units: PlexImportUnit[] }>();
    for (const unit of data?.units ?? []) {
      const group = found.get(unit.section_key) ?? {
        key: unit.section_key,
        title: unit.section_title || "未命名媒体库",
        units: [],
      };
      group.units.push(unit);
      found.set(unit.section_key, group);
    }
    return [...found.values()];
  }, [data]);

  function toggle(ids: string[], on: boolean) {
    setPicked((old) => {
      const next = new Set(old);
      for (const id of ids) {
        if (on) next.add(id);
        else next.delete(id);
      }
      return next;
    });
  }

  const locked = disabled || action.busy || running;
  const skipped = job?.state === "done" ? (job.skipped ?? []) : [];
  const created = job?.state === "done" ? (job.collections ?? []) : [];
  const timings = data?.timings;

  return (
    <div className="plex-import" role="group" aria-label="从 Plex 认领">
      <p>
        给 Plex 里已经有的每一季（含 S00 特别篇）、每部电影建一张片单，现有文件原样登记：
        不移动、不改名、不删除。优先展示最近快照并按作品分页，提交前自动重新核对文件。
      </p>
      {action.message && <Notice tone="error">{action.message}</Notice>}
      {reason && <small className="settings-blocked">{reason}</small>}
      {!data && (
        <button type="button" disabled={locked} onClick={() => action.run(() => load(true, { page: 1 }))}>
          {action.busy ? "正在读取…" : "查看可以认领的作品"}
        </button>
      )}
      {data && (
        <div className="plex-import-bar">
          <div className="inline">
            <input
              type="search"
              aria-label="按片名或编号检索认领清单"
              placeholder="单项检索（Plex 慢时仍可用）"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter") {
                  void action.run(() => load(false, { page: 1, q: query }));
                }
              }}
            />
            <button
              type="button"
              disabled={locked}
              onClick={() => action.run(() => load(false, { page: 1, q: query }))}
            >
              检索
            </button>
            <button
              type="button"
              className="quiet"
              disabled={locked}
              onClick={() =>
                action.run(async () => {
                  await api<PlexImportRefresh>("/plex/import/refresh", "POST");
                  await load(false, { page: 1 });
                })
              }
            >
              {refreshing
                ? `刷新快照中（${data.refresh.checked}/${data.refresh.total || "…"}）`
                : "后台刷新快照"}
            </button>
          </div>
          {(data.snapshot_updated ?? 0) > 0 && (
            <small className="muted">
              {data.from_cache ? "已优先返回最近快照" : "已更新快照"}（
              {fmtUpdated(data.snapshot_updated)}）
              {timings &&
                ` · 排队 ${timings.queue_ms}ms / Plex ${timings.plex_ms}ms / 路径核对 ${timings.path_check_ms}ms / 组装 ${timings.assemble_ms}ms`}
            </small>
          )}
          {refreshing && (
            <Notice tone="info">
              正在刷新完整认领快照：阶段 {data.refresh.stage}，已核对 {data.refresh.checked} /{" "}
              {data.refresh.total || "…"} 项。
            </Notice>
          )}
          {data.refresh?.state === "error" && (data.snapshot_updated ?? 0) > 0 && (
            <Notice tone="error">
              上次刷新没有完成，下面仍是之前的清单。请确认 Plex 能连上、媒体库已同步，再点「后台刷新快照」。
            </Notice>
          )}
        </div>
      )}
      {data && data.plex.state !== "ready" && (
        <Notice tone="info">{data.plex.message || "Plex 媒体库还没有同步好，同步完成后再来。"}</Notice>
      )}
      {data && data.plex.state === "ready" && groups.length === 0 && (
        <Notice tone="info">
          {query.trim() ? "没有找到匹配的认领条目。" : "Plex 里没有可以认领的作品。"}
        </Notice>
      )}
      {data && groups.length > 0 && (
        <>
          {data.upgrade_enabled && (
            <>
              <Notice tone="warn">
                自动洗版已开启：认领后几分钟内就会按你的规则搜索更好的版本，找到就下载并替换现有文件。
                改过名的文件认不出压制组，开着「BD 换成指定压制组」时会被当成别的组重新下载。
              </Notice>
              <label className="plex-import-hold">
                <input
                  type="checkbox"
                  checked={hold}
                  disabled={locked}
                  onChange={(e) => setHold(e.target.checked)}
                />
                <span>
                  这一批先不洗版
                  <small>片单标成「这部不洗」，之后可以在片单页逐张「恢复洗版」。</small>
                </span>
              </label>
            </>
          )}
          <ul className="plex-import-groups">
            {groups.map((group) => {
              const ready = group.units.filter((u) => u.status === "ready").map((u) => u.id);
              const chosen = ready.filter((id) => picked.has(id)).length;
              const exists = group.units.filter((u) => u.status === "exists").length;
              const blocked = group.units.length - ready.length - exists;
              const expanded = open.has(group.key);
              return (
                <li key={group.key} className="plex-import-group">
                  <div className="plex-import-group-head">
                    <label>
                      <input
                        type="checkbox"
                        aria-label={`全选 ${group.title}`}
                        disabled={locked || ready.length === 0}
                        checked={ready.length > 0 && chosen === ready.length}
                        ref={(box) => {
                          if (box) box.indeterminate = chosen > 0 && chosen < ready.length;
                        }}
                        onChange={(e) => toggle(ready, e.target.checked)}
                      />
                      <strong>{group.title}</strong>
                    </label>
                    <small>
                      {ready.length > 0 ? `已选 ${chosen} / ${ready.length}` : "没有可认领的"}
                      {exists > 0 && ` · ${exists} 个已在片库`}
                      {blocked > 0 && ` · ${blocked} 个不能认领`}
                    </small>
                    <button
                      type="button"
                      className="quiet"
                      aria-expanded={expanded}
                      onClick={() =>
                        setOpen((old) => {
                          const next = new Set(old);
                          if (expanded) next.delete(group.key);
                          else next.add(group.key);
                          return next;
                        })
                      }
                    >
                      {expanded ? "收起" : "展开"}
                    </button>
                  </div>
                  {expanded && (
                    <ul className="plex-import-units">
                      {group.units.map((unit) => (
                        <li key={unit.id} className={unit.status === "ready" ? "" : "is-off"}>
                          <label>
                            <input
                              type="checkbox"
                              disabled={locked || unit.status !== "ready"}
                              checked={unit.status === "ready" && picked.has(unit.id)}
                              onChange={(e) => toggle([unit.id], e.target.checked)}
                            />
                            <span>{unitName(unit)}</span>
                          </label>
                          <small>
                            {unit.status === "ready"
                              ? [
                                  unit.kind === "movie" ? "电影" : `${unit.count} 集`,
                                  TIER_LABELS[unit.tier],
                                  unit.order?.startsWith("group:")
                                    ? `Plex 剧集组（${unit.order}）`
                                    : "",
                                  unit.specials_group_note || "",
                                ]
                                  .filter(Boolean)
                                  .join(" · ")
                              : unit.reason}
                          </small>
                          {unit.status === "exists" && unit.kind === "tv" && (
                            <span className="inline">
                              <button
                                type="button"
                                className="quiet"
                                disabled={locked}
                                onClick={() => setActiveTool({ kind: "pairing", unit })}
                              >
                                视频与字幕配对
                              </button>
                            </span>
                          )}
                          {unit.status === "ready" && (
                            <span className="inline">
                              {unit.kind === "tv" && (
                                <>
                                  <button
                                    type="button"
                                    className="quiet"
                                    disabled={locked}
                                    onClick={() => setActiveTool({ kind: "remap", unit })}
                                  >
                                    错季改号预览
                                  </button>
                                  <button
                                    type="button"
                                    className="quiet"
                                    disabled={locked}
                                    onClick={() => setActiveTool({ kind: "pairing", unit })}
                                  >
                                    视频与字幕配对
                                  </button>
                                </>
                              )}
                              <button
                                type="button"
                                className="quiet"
                                disabled={locked}
                                onClick={() => setActiveTool({ kind: "other", unit })}
                              >
                                Other 独立内容转移
                              </button>
                            </span>
                          )}
                        </li>
                      ))}
                    </ul>
                  )}
                </li>
              );
            })}
          </ul>
          {activeTool?.kind === "remap" && (
            <SeasonRemapPanel
              unit={activeTool.unit}
              onApplied={() => void load(false, { refresh: true })}
              onClose={() => setActiveTool(null)}
            />
          )}
          {activeTool?.kind === "pairing" && (
            <PairingPanel
              unit={activeTool.unit}
              onChanged={() => void load(false, { refresh: true })}
              onClose={() => setActiveTool(null)}
            />
          )}
          {activeTool?.kind === "other" && (
            <OtherExtractPanel
              unit={activeTool.unit}
              onChanged={() => void load(false, { refresh: true })}
              onClose={() => setActiveTool(null)}
            />
          )}
          {data.pagination.total_pages > 1 && (
            <div className="inline plex-import-paging" aria-label="认领清单分页">
              <button
                type="button"
                className="quiet"
                disabled={locked || data.pagination.page <= 1}
                onClick={() => action.run(() => load(false, { page: data.pagination.page - 1 }))}
              >
                上一页
              </button>
              <small>
                第 {data.pagination.page} / {data.pagination.total_pages} 页（共{" "}
                {data.pagination.total_works} 部作品 · {data.pagination.total_units} 个单位）
              </small>
              <button
                type="button"
                className="quiet"
                disabled={locked || !data.pagination.has_more}
                onClick={() => action.run(() => load(false, { page: data.pagination.page + 1 }))}
              >
                下一页
              </button>
            </div>
          )}
          <div className="plex-import-actions">
            <button
              type="button"
              disabled={locked || picked.size === 0}
              onClick={() =>
                action.run(async () => {
                  setJob(
                    await api<PlexImportJob>("/plex/import", "POST", {
                      ids: [...picked],
                      hold_upgrade: Boolean(data.upgrade_enabled && hold),
                      snapshot_id: data.snapshot_id || undefined,
                    }),
                  );
                })
              }
            >
              {running
                ? `正在认领 ${job?.done ?? 0} / ${job?.total ?? 0}…`
                : `认领所选（${picked.size}）`}
            </button>
            <button
              type="button"
              className="quiet"
              disabled={locked}
              onClick={() => action.run(() => load(false, { refresh: true }))}
            >
              刷新清单
            </button>
          </div>
        </>
      )}
      {job?.state === "done" && (
        <div className="plex-import-result">
          <Notice tone={job.imported ? "ok" : "info"}>
            {job.imported
              ? `认领了 ${job.imported} 张片单、${job.episodes ?? 0} 集，已经在片库里（库存文件正在后台识别，无需重复认领）。`
              : "这一批没有认领任何作品。"}
            {skipped.length > 0 && ` 跳过 ${skipped.length} 个：`}
          </Notice>
          {created.length > 0 && (
            <ul className="plex-import-created">
              {created.map((item) => (
                <li key={item.id}>
                  <a href={`#/collections/${item.id}`}>{unitName(item)}</a>
                  <small className="muted">
                    {" "}
                    · 已建立片单（{item.episodes} 集，可进入详情查看或刷新）
                  </small>
                </li>
              ))}
            </ul>
          )}
          {skipped.length > 0 && (
            <ul className="plex-import-skipped">
              {skipped.map((item) => (
                <li key={item.id}>
                  <span>{unitName(item)}</span>
                  <small>{item.reason}</small>
                </li>
              ))}
            </ul>
          )}
        </div>
      )}
    </div>
  );
}
