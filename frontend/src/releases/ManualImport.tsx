import type React from "react";
import { file64 } from "../lib/format";
import type { PackCheck, TransferSubmit, WorkSearchDownload } from "../api/types";
import { WebOffset, WebSubtitles, type Assumption } from "./WebReleases";
import type { WebTarget } from "./webEpisodes";
import { DownloadMethod } from "./Cloud115";
import { PackRange, type PackScopeState } from "./PackRange";
import { scopeReady } from "./packScope";

/** 手动导入磁力或种子。WEB 可指定字幕假设，剧集可指定导入范围和集号偏移。 */
export function ManualImport({
  web, movie, draft, targets, occupied, manualKey, setManualKey, offset, setOffset, assumption, setAssumption,
  connected, manualCloud, setManualCloud, magnet, setMagnet, torrent, setTorrent, torrentInput,
  disabled, run, submit, entry, scope, inspect,
}: {
  web: boolean;
  movie: boolean;
  /** 从作品页进来、片单还没建。 */
  draft: boolean;
  targets: WebTarget[];
  occupied: ReadonlyMap<string, string>;
  manualKey: string;
  setManualKey: (value: string) => void;
  offset: string;
  setOffset: (value: string) => void;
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
  /** 这次怎样入库。 */
  entry?: React.ReactNode;
  scope: PackScopeState;
  inspect: (source: { magnet: string } | { torrent_base64: string }) => Promise<PackCheck>;
}) {
  const blocked = disabled || (!movie && !scopeReady(scope.scope));
  async function torrentData() {
    if (torrent!.size > 16 * 1024 * 1024) throw new Error("种子最大为 16 MiB");
    return { torrent_base64: await file64(torrent!) };
  }
  return (
    <section className="panel">
      <details>
        <summary>手动导入磁力或种子</summary>
        {web && <div className="inline import-row">
          {!movie && <>
            <label>导入范围
              <select value={manualKey} onChange={e => { setManualKey(e.target.value); setManualCloud(false); scope.reset(); }}>
                <option value="">整季包</option>
                {targets.map(t => <option key={t.key} value={t.key} disabled={occupied.has(t.key)}>单集 · {t.key}</option>)}
              </select>
            </label>
            <WebOffset label={manualKey ? "单集偏移" : "合集偏移"} value={offset} change={setOffset} />
          </>}
          <WebSubtitles value={assumption} change={setAssumption} />
        </div>}
        {connected && <DownloadMethod className="inline import-row" value={manualCloud}
          change={value => { setManualCloud(value); scope.show(null); }} hint="仅公开种子" />}
        {draft && !web && <p className="muted">按上方选择的范围整理。获取文件清单后，片单会提示可追加的季度和特别篇。</p>}
        {entry}
        <div className="inline import-row">
          <label>
            磁力链接
            <input
              type="text"
              placeholder="magnet:?xt=…"
              value={magnet}
              onChange={(e) => {
                setMagnet(e.target.value);
                scope.show(null);
              }}
            />
          </label>
          <button
            disabled={blocked || !magnet.trim()}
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
                scope.show(null);
              }}
            />
          </label>
          <button
            disabled={blocked || !torrent}
            onClick={() =>
              torrent &&
              run(async () => submit({ ...await torrentData(), filename: torrent.name }))
            }
          >
            提交原始种子
          </button>
        </div>
        {!movie && (
          <PackRange targets={web && manualKey ? targets.filter(t => t.key === manualKey) : targets}
            occupied={occupied} state={scope} fixed={web} disabled={disabled}
            inspect={torrent ? async () => inspect(await torrentData())
              : magnet.trim() ? () => inspect({ magnet: magnet.trim() }) : null} />
        )}
      </details>
    </section>
  );
}
