import type React from "react";
import { file64 } from "../lib/format";
import type { TransferSubmit, WorkSearchDownload } from "../api/types";
import { WebSubtitles, type Assumption, type WebTarget } from "./WebReleases";

/** 手动导入磁力或种子。WEB 可指定字幕假设，剧集可指定导入范围和集号偏移。 */
export function ManualImport({
  web, movie, draft, targets, occupied, manualKey, setManualKey, offset, setOffset, assumption, setAssumption,
  connected, manualCloud, setManualCloud, magnet, setMagnet, torrent, setTorrent, torrentInput,
  disabled, run, submit,
}: {
  web: boolean;
  movie: boolean;
  /** 从作品页进来、片单还没建。 */
  draft: boolean;
  targets: WebTarget[];
  occupied: Set<string>;
  manualKey: string;
  setManualKey: (value: string) => void;
  offset: number;
  setOffset: (value: number) => void;
  assumption: Assumption;
  setAssumption: (value: Assumption) => void;
  connected: boolean;
  manualCloud: boolean;
  setManualCloud: (value: boolean) => void;
  magnet: string;
  setMagnet: (value: string) => void;
  torrent: File | null;
  setTorrent: (value: File | null) => void;
  torrentInput: React.RefObject<HTMLInputElement | null>;
  disabled: boolean;
  run: (fn: () => Promise<void>) => Promise<void>;
  submit: (payload: TransferSubmit & WorkSearchDownload) => Promise<void>;
}) {
  return (
    <section className="panel">
      <details>
        <summary>手动导入磁力或种子</summary>
        {web && <div className="inline import-row">
          {!movie && <>
            <label>导入范围
              <select value={manualKey} onChange={e => { setManualKey(e.target.value); setManualCloud(false); }}>
                <option value="">整季包</option>
                {targets.map(t => <option key={t.key} value={t.key} disabled={occupied.has(t.key)}>单集 · {t.key}</option>)}
              </select>
            </label>
            <label>{manualKey ? "单集偏移" : "合集偏移"}<input type="number" min={-999} max={999} value={offset}
              onChange={e => setOffset(Number(e.target.value))} /></label>
          </>}
          <WebSubtitles value={assumption} change={setAssumption} />
        </div>}
        {connected && !manualKey && <label className="inline import-row">
          下载方式
          <select value={manualCloud ? "115" : "qb"} onChange={e => setManualCloud(e.target.value === "115")}>
            <option value="qb">qBittorrent</option>
            <option value="115">115 云下载（仅公开种子）</option>
          </select>
        </label>}
        {draft && !web && <p className="muted">按上方选择的范围整理。获取文件清单后，片单会提示可追加的季度和特别篇。</p>}
        <div className="inline import-row">
          <label>
            磁力链接
            <input
              type="text"
              placeholder="magnet:?xt=…"
              value={magnet}
              onChange={(e) => {
                setMagnet(e.target.value);
              }}
            />
          </label>
          <button
            disabled={disabled || !magnet.trim()}
            onClick={() =>
              run(() =>
                submit({
                  magnet: magnet.trim(),
                }),
              )
            }
          >
            提交磁力
          </button>
        </div>
        <div className="inline import-row">
          <label>
            原始种子
            <input
              type="file"
              ref={torrentInput}
              accept=".torrent,application/x-bittorrent"
              onChange={(e) => {
                setTorrent(e.target.files?.[0] || null);
              }}
            />
          </label>
          <button
            disabled={disabled || !torrent}
            onClick={() =>
              torrent &&
              run(async () => {
                if (torrent.size > 16 * 1024 * 1024)
                  throw new Error("种子最大为 16 MiB");
                await submit({
                  torrent_base64: await file64(torrent),
                  filename: torrent.name,
                });
              })
            }
          >
            提交原始种子
          </button>
        </div>
      </details>
    </section>
  );
}
