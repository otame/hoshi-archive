import type React from "react";
import { Notice } from "../components/ui";
import type { Data } from "../api/client";
import { bytes } from "../lib/format";
import type { TransferSubmit, WorkSearchDownload } from "../api/types";
import { partLabel, WebSubtitles, type Assumption } from "./WebReleases";
import { sourceNames } from "./releaseLabels";

/** 选中发行包后停在页面底部的确认栏：挑下载来源和下载方式，确认下载。 */
export function ReleaseDock({
  chosen, origin, setOrigin, useCloud, setUseCloud, connected, webPack, assumption, setAssumption,
  message, disabled, policy, dockRef, back, run, submit,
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
}) {
  const detail = chosen?.origins.find((o: Data) => o.id === origin)?.detail_url;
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
          {["uncertain", "conflict"].includes(chosen.match_level) && (
            <small className="release-match-warning">{chosen.match_reason}，请确认后再下载</small>
          )}
          <Notice tone="error">{message}</Notice>
        </div>
        <div className="release-dock-actions">
          {webPack && <WebSubtitles value={assumption} change={setAssumption} />}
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
          {connected && chosen.origins.find((o: Data) => o.id === origin)?.source !== "u2" && (
            <label>
              下载方式
              <select value={useCloud ? "115" : "qb"} onChange={e => setUseCloud(e.target.value === "115")}>
                <option value="qb">qBittorrent</option>
                <option value="115">115 云下载（消耗配额）</option>
              </select>
            </label>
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
            disabled={disabled}
            onClick={() =>
              run(() =>
                submit({
                  release_id: chosen.id,
                  origin_id: origin,
                  ...(useCloud && connected ? { downloader: "115" as const } : {}),
                  idempotency_key: "release:" + chosen.id + ":" + origin + (useCloud && connected ? ":115" : ""),
                  ...(policy ? { policy } : {}),
                }),
              )
            }
          >
            确认下载
          </button>
        </div>
      </section>
    </>
  );
}
