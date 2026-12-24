import type React from "react";
import { Notice } from "../components/ui";
import type { Data } from "../api/client";
import { bytes } from "../lib/format";
import type { PackCheck, TransferSubmit, WorkSearchDownload } from "../api/types";
import { partLabel, WebSubtitles, type Assumption } from "./WebReleases";
import { sourceNames } from "./releaseLabels";
import { DownloadMethod } from "./Cloud115";
import { PackRange, type PackScopeState } from "./PackRange";
import { isScoped, scopeReady, type ScopeTarget } from "./packScope";

/** 选中发行包后停在页面底部的确认栏：挑下载来源和下载方式，确认下载。 */
export function ReleaseDock({
  chosen, origin, setOrigin, useCloud, setUseCloud, connected, webPack, assumption, setAssumption,
  message, disabled, policy, dockRef, back, run, submit, entry, range,
}: {
  chosen: Data;
  origin: string;
  setOrigin: (value: string) => void;
  useCloud: boolean;
  setUseCloud: (value: boolean) => void;
  connected: boolean;
  webPack: boolean;
  assumption: Assumption;
  setAssumption: (value: Assumption) => void;
  message: string;
  disabled: boolean;
  /** 从作品页起下载时选好的整理策略。 */
  policy?: WorkSearchDownload["policy"];
  dockRef: React.RefObject<HTMLElement | null>;
  back: () => void;
  run: (fn: () => Promise<void>) => Promise<void>;
  submit: (payload: TransferSubmit & WorkSearchDownload) => Promise<void>;
  /** 这次怎样入库；从作品页起下载时在那边选，这里不显示。 */
  entry?: React.ReactNode;
  /** 这次收哪几集；电影用于核对清单内容与多编码。 */
  range?: {
    state: PackScopeState;
    targets: ScopeTarget[];
    occupied: ReadonlyMap<string, string>;
    inspect: (source: { release_id: string; origin_id: string }) => Promise<PackCheck>;
    fixed?: boolean;
  };
}) {
  const scoped = !!range && isScoped(range.state.scope);
  const selected = chosen.origins.find((o: Data) => o.id === origin);
  const detail = selected?.detail_url;
  const canUseCloud = connected && selected && selected.source !== "u2";
  const cloud = canUseCloud && useCloud;
  return (
    <>
      <div className="dock-spacer" />
      <section
        className="dock release-dock"
        aria-label="确认发行包"
        tabIndex={-1}
        ref={dockRef}
      >
        <div className="release-dock-copy">
          <h3>确认整包下载 · {bytes(chosen.size_bytes)}</h3>
          {chosen.pack_part && <b className="web-range">{partLabel(chosen.pack_part)}</b>}
          <p title={chosen.title}>{chosen.title}</p>
          {selected?.source === "u2" && <small>U2 私种仅使用 qBittorrent 下载</small>}
          {["uncertain", "conflict"].includes(chosen.match_level) && (
            <small className="release-match-warning">{chosen.match_reason}，请确认后再下载</small>
          )}
          {chosen.type === "cam" && (
            <small className="release-match-warning">影院拍摄版本，非正式网络版或影碟版，请确认后再下载</small>
          )}
          {chosen.type === "audio" && (
            <small className="release-match-warning">原声或主题曲音频包，不含电影正片，请确认后再下载</small>
          )}
          {range && (
            <PackRange targets={range.targets} occupied={range.occupied} state={range.state} disabled={disabled}
              fixed={range.fixed}
              inspect={() => range.inspect({ release_id: chosen.id, origin_id: origin })} />
          )}
          {entry}
          <Notice tone="error">{message}</Notice>
        </div>
        <div className="release-dock-actions">
          {webPack && !scoped && <WebSubtitles value={assumption} change={setAssumption} />}
          <label>
            下载来源
            <select
              value={origin}
              onChange={(e) => { setOrigin(e.target.value); setUseCloud(false); }}
            >
              {chosen.origins.map((o: Data) => (
                <option key={o.id} value={o.id}>
                  {sourceNames[o.source]}
                </option>
              ))}
            </select>
          </label>
          {canUseCloud && (
            <DownloadMethod value={useCloud} change={setUseCloud} hint="消耗配额" />
          )}
          {detail && (
            <a
              className="link"
              target="_blank"
              rel="noreferrer"
              href={detail}
            >
              查看来源帖 ↗
            </a>
          )}
          <button
            className="quiet"
            onClick={back}
          >
            返回比较
          </button>
          <button
            className="primary"
            disabled={disabled || (!!range && !scopeReady(range.state.scope))}
            onClick={() =>
              run(() =>
                submit({
                  release_id: chosen.id,
                  origin_id: origin,
                  ...(cloud ? { downloader: "115" as const } : {}),
                  idempotency_key: "release:" + chosen.id + ":" + origin + (cloud ? ":115" : ""),
                  ...(policy ? { policy } : {}),
                }),
              )
            }
          >
            {range?.state.scope.limited ? `下载这 ${range.state.scope.keys.length} 集` : "确认下载"}
          </button>
        </div>
      </section>
    </>
  );
}
