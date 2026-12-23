import type { Data } from "../api/client";
import { cloudSteps } from "../collections/downloads";
import { bytes } from "../lib/format";

export function DownloadMethod({ value, change, hint, className }: {
  value: boolean;
  change: (useCloud: boolean) => void;
  hint: string;
  className?: string;
}) {
  return (
    <label className={className}>
      下载方式
      <select value={value ? "115" : "qb"} onChange={e => change(e.target.value === "115")}>
        <option value="qb">qBittorrent</option>
        <option value="115">115 云下载（{hint}）</option>
      </select>
    </label>
  );
}

/** 停在哪一步、该回传多少实际回传了多少、qB 校验认了多少：离线失败和校验失败一眼分得开。 */
function failureText(f: Data): string {
  return [
    `停在「${cloudSteps[f.stage]?.[1] || f.stage}」`,
    f.expected > 0 && `应回传 ${bytes(f.expected)}，实际 ${bytes(f.actual)}`,
    f.valid != null && `校验时有效进度 ${(f.valid * 100).toFixed(1)}%`,
    f.code && `错误码 ${f.code}`,
  ].filter(Boolean).join(" · ");
}

export function Cloud115Transfer({ task, disabled, connected, onAction }: {
  task: Data; disabled: boolean; connected: boolean; onAction: (command: string) => void;
}) {
  const job = task.cloud;
  if (["retired", "retiring", "ready"].includes(task.status)) return null;
  if (!job && connected && task.boostable)
    return <div className="inline"><button disabled={disabled} onClick={() => onAction("boost")}>115 加速</button></div>;
  if (!job) return null;
  const locked = ["installing", "checking", "restoring"].includes(job.phase);
  const failed = job.phase === "failed" || job.phase === "cancelled";
  const direct = job.kind === "direct";
  return (
    <div className="cloud115-transfer">
      <div className="transfer-progress">
        <span>115 云下载</span>
        <progress aria-label="115 云下载进度" value={job.progress} max={1} />
        <span>{Math.round(job.progress * 100)}%</span>
      </div>
      {job.total > 0 && <div className="transfer-progress">
        <span>{direct ? "本地回传" : "补全文件"}</span>
        <progress aria-label="115 本地回传进度" value={job.done} max={job.total} />
        <span>{bytes(job.done)} / {bytes(job.total)}</span>
      </div>}
      <small>{job.message}</small>
      {job.failure && <small className="muted">{failureText(job.failure)}</small>}
      {!locked && job.phase !== "ready" && <div className="inline">
        {connected && failed && <button disabled={disabled} onClick={() => onAction("retry")}>重试 115</button>}
        {direct && <button disabled={disabled} onClick={() => onAction("fallback")}>切换到 qB</button>}
        {!direct && !failed &&
          <button disabled={disabled} onClick={() => onAction("cancel")}>停止加速</button>}
      </div>}
    </div>
  );
}
