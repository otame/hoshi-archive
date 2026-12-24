import { useState } from "react";
import { Notice, Pill } from "../components/ui";
import { api, Data } from "../api/client";
import { useAction } from "../api/load";
import { Cloud115Transfer } from "./Cloud115";
import type { ManifestWait, TransferReconcile, TransferRemovalPreview } from "../api/types";
import { sourceNames, states, stateTones } from "./releaseLabels";
import { ManifestRetry, PackReview } from "./PackReview";
import type { ScopeTarget } from "./packScope";
import { heldKeys } from "./transferModel";
import type { TransferBatchState } from "./useTransferBatch";

/** 还没拿到文件清单的下载：等了多久、试过几次、卡在哪里。清单到了会自动接着处理。 */
function manifestText(wait: ManifestWait): string {
  const hours = wait.since ? (Date.now() / 1000 - wait.since) / 3600 : 0;
  const span = hours >= 48
    ? `${Math.floor(hours / 24)} 天`
    : hours >= 1 ? `${Math.floor(hours)} 小时` : `${Math.max(1, Math.round(hours * 60))} 分钟`;
  return [
    "等待文件清单" + (wait.since ? `，已等 ${span}` : ""),
    wait.attempts > 0 && `读取失败 ${wait.attempts} 次` + (wait.checked
      ? `，上次 ${new Date(wait.checked * 1000).toLocaleTimeString("zh-CN", { hour12: false, hour: "2-digit", minute: "2-digit" })}`
      : ""),
    wait.reason,
  ].filter(Boolean).join(" · ");
}

/** 单集下载改过集号时，说明发布时是哪一集、现在算哪一集；没改过就不用说。 */
function renumbered(task: Data): string {
  const asked: string[] = task.target_keys || [], held = heldKeys(task);
  if (!asked.length || asked.join() === held.join()) return "";
  const freed = asked.filter(key => !held.includes(key));
  return held.length
    ? `提交时是 ${asked.join("、")}，改后对应 ${held.join("、")}` +
      (freed.length ? `。${freed.join("、")} 已空出来，可以重新下载` : "")
    : `提交时是 ${asked.join("、")}，已改为不入库，不再占用集号`;
}

/** 移除下错的下载：移除前列明云端（115）与本地各自保留、移除哪些文件。 */
function RemoveTransfer({
  path,
  disabled,
  onRemoved,
}: {
  path: string;
  disabled: boolean;
  onRemoved: (message: string) => void;
}) {
  const action = useAction();
  const [preview, setPreview] = useState<TransferRemovalPreview | null>(null);
  const [loadingPreview, setLoadingPreview] = useState(false);

  async function loadPreview() {
    if (preview || loadingPreview) return;
    setLoadingPreview(true);
    try {
      setPreview(await api<TransferRemovalPreview>(path + "/removal-preview"));
    } catch {
      // 预览失败时保留兜底说明，仍允许继续查看错误提示。
    } finally {
      setLoadingPreview(false);
    }
  }

  return (
    <details
      onToggle={(e) => {
        if ((e.currentTarget as HTMLDetailsElement).open) void loadPreview();
      }}
    >
      <summary>移除这个下载</summary>
      {loadingPreview && <p className="muted">正在核对云端与本地保留文件…</p>}
      {preview ? (
        <div className="removal-preview">
          <p className="muted">{preview.summary}</p>
          {preview.cloud_kept.length > 0 && (
            <p className="muted">云端保留：{preview.cloud_kept.join("；")}</p>
          )}
          {preview.cloud_removed.length > 0 && (
            <p className="muted">云端取消：{preview.cloud_removed.join("；")}</p>
          )}
          {preview.local_kept.length > 0 && (
            <p className="muted">本地保留：{preview.local_kept.join("；")}</p>
          )}
          {preview.local_removed.length > 0 && (
            <p className="muted">本地移除：{preview.local_removed.join("；")}</p>
          )}
          {preview.blocked_reason && <Notice tone="warn">{preview.blocked_reason}</Notice>}
        </div>
      ) : (
        <p className="muted">
          从下载器移除这个任务（星轨独占的 qB 任务会删掉已下载的文件，115 云端与本地直下文件保留）；片库里已有的成品不受影响。
        </p>
      )}
      <Notice tone="error">{action.message}</Notice>
      <button
        type="button"
        className="danger"
        disabled={disabled || action.busy || (preview !== null && !preview.can_remove)}
        onClick={() =>
          action.run(async () => {
            const done = await api(path, "DELETE");
            onRemoved(done.message);
          })
        }
      >
        确认移除下载任务
      </button>
    </details>
  );
}

/** 下载器任务：每个下载的进度和待办（核对整季、绑定已有任务、115 操作、移除），以及多选后的批量操作。 */
export function TransferList({
  tasks, targets, occupied, removable, prefix, connected, disabled, batchState, bind, setBind, run, refreshCloud, onChange,
  setReceipt, onRemoved,
}: {
  tasks: Data[];
  targets: ScopeTarget[];
  occupied: ReadonlyMap<string, string>;
  removable: (task: Data) => boolean;
  prefix: string;
  connected: boolean;
  disabled: boolean;
  batchState: TransferBatchState;
  /** 各个下载的「下载器内的 infohash」输入框里填着什么。 */
  bind: Record<string, string>;
  setBind: (value: Record<string, string>) => void;
  run: (fn: () => Promise<void>) => Promise<void>;
  refreshCloud: () => void;
  onChange?: () => void;
  setReceipt: (value: string) => void;
  onRemoved: (task: Data, message: string) => void;
}) {
  const {
    picking, picked, setPicked, confirmIds, setConfirmIds, batchNote, setBatchNote, batch,
    selectMode, boostSelected, removeSelected,
  } = batchState;
  const selectable = tasks.filter(removable);
  const selected = selectable.filter(t => picked.has(t.id));
  const allPicked = !!selectable.length && selected.length === selectable.length;
  const toBoost = selected.filter(t => t.boostable).map(t => t.id);
  const busy = !!disabled || batch.busy;
  return (
    <section className="panel" aria-label="下载器任务">
      <div className="sectionline">
        <h2>下载器任务</h2>
        {(!!selectable.length || picking) && <button type="button" aria-pressed={picking} disabled={busy}
          onClick={() => { selectMode(!picking); setBatchNote(""); }}>{picking ? "退出多选" : "多选"}</button>}
      </div>
      <Notice tone="info">{batchNote}</Notice>
      <Notice tone="error">{batch.message}</Notice>
      {picking && <div className="transfer-selection">
        {confirmIds.length ? <>
          <p>确认移除这 {confirmIds.length} 个下载？将删除星轨独占的 qB 任务和已下载的文件，无法恢复。共享任务只从本片单移除，不影响媒体库成品。</p>
          <div className="actions">
            <button disabled={batch.busy} onClick={() => setConfirmIds([])}>取消</button>
            <button className="danger" disabled={busy} onClick={() => batch.run(removeSelected)}>确认移除 {confirmIds.length} 个下载</button>
          </div>
        </> : <div className="actions">
          <span className="selection-count">已选 {selected.length} 个任务</span>
          <button disabled={busy || !selectable.length} onClick={() => setPicked(
            allPicked ? new Set() : new Set(selectable.map(t => t.id))
          )}>{allPicked ? "取消全选" : "全选"}</button>
          {connected && !!toBoost.length && <button disabled={busy}
            onClick={() => batch.run(() => boostSelected(toBoost))}>115 加速所选（{toBoost.length} 个）</button>}
          <button className="danger" disabled={busy || !selected.length}
            onClick={() => setConfirmIds(selected.map(t => t.id))}>批量移除所选（{selected.length} 个）</button>
        </div>}
      </div>}
      {tasks.map((t) => (
        <div key={t.id} className="pathrow transfer">
          <div className="transfer-head">
            {picking && removable(t) && <input type="checkbox" aria-label={"选择下载 " + t.title}
              checked={picked.has(t.id)} disabled={busy || !!confirmIds.length}
              onChange={() => {
                const next = new Set(picked);
                if (next.has(t.id)) next.delete(t.id); else next.add(t.id);
                setPicked(next);
              }} />}
            <b>{t.title}</b>
            <Pill tone={stateTones[t.status] || "info"}>
              {states[t.status] || t.status}
            </Pill>
          </div>
          {t.cloud?.kind !== "direct" && <div className="transfer-progress">
            <progress max={1} value={t.progress || 0} />
            <span>
              {Math.round((t.progress || 0) * 100)}% ·{" "}
              {sourceNames[t.source] || t.source}
            </span>
          </div>}
          {(t.cloud?.kind !== "direct" || t.cloud?.message !== t.message) && t.message && <small>{t.message}</small>}
          {renumbered(t) && <small>{renumbered(t)}</small>}
          {t.manifest_wait && <small>{manifestText(t.manifest_wait)}</small>}
          <Cloud115Transfer task={t} disabled={busy || picking} connected={connected}
            onAction={command => run(async () => {
              await api(prefix + "/transfers/" + t.id + "/openlist", "POST", { action: command });
              refreshCloud();
              onChange?.();
            })} />
          {t.status === "metadata" && t.source !== "u2" && (
            <ManifestRetry path={prefix + "/transfers/" + t.id} disabled={!!disabled} done={message => {
              setReceipt(message);
              onChange?.();
            }} />
          )}
          {["pack_review", "pack_incomplete"].includes(t.status) && (
            <PackReview key={t.id + t.status + JSON.stringify(t.coverage ?? null)} task={t}
              path={prefix + "/transfers/" + t.id} targets={targets} occupied={occupied} disabled={!!disabled}
              done={message => {
                setReceipt(message);
                onChange?.();
              }} />
          )}
          {t.selected_keys && !["pack_review", "pack_incomplete"].includes(t.status) &&
            <small>只收 {t.selected_keys.join("、")}</small>}
          {t.status !== "retired" && t.status !== "retiring" && !t.manifest_wait && <small>
            {t.verified_keys?.length
              ? "文件清单已核对覆盖 " + t.verified_keys.join("、")
              : t.status === "ready"
                ? "文件清单中暂无已核对的目标集"
                : "等待可核对的文件清单"}
          </small>}
          {["conflict", "uncertain", "rejected"].includes(t.status) && (
            <details>
              <summary>核对已有下载</summary>
              <div className="inline">
                <label>
                  下载器内的 infohash
                  <input
                    value={bind[t.id] || ""}
                    onChange={(e) =>
                      setBind({ ...bind, [t.id]: e.target.value })
                    }
                  />
                </label>
                <button
                  disabled={disabled || !bind[t.id]?.trim()}
                  onClick={() =>
                    run(async () => {
                      await api(
                        prefix + "/transfers/" + t.id + "/reconcile",
                        "POST",
                        { remote_hash: bind[t.id].trim().toLowerCase() } satisfies TransferReconcile,
                      );
                      onChange?.();
                    })
                  }
                >
                  绑定现有任务
                </button>
                {t.status !== "conflict" && (
                  <button
                    disabled={disabled}
                    onClick={() =>
                      run(async () => {
                        await api(
                          prefix + "/transfers/" + t.id + "/reconcile",
                          "POST",
                          { confirm_resubmit: true } satisfies TransferReconcile,
                        );
                        onChange?.();
                      })
                    }
                  >
                    已核对无任务，重新提交
                  </button>
                )}
              </div>
            </details>
          )}
          {!picking && removable(t) && (
            <RemoveTransfer
              path={prefix + "/transfers/" + t.id}
              disabled={!!disabled}
              onRemoved={(message) => onRemoved(t, message)}
            />
          )}
        </div>
      ))}
    </section>
  );
}
