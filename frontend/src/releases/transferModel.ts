import type { Data } from "../api/client";

/** 下载器任务的全貌：刚提交的、片单报告里的，再叠上轮询到的 115 进度，去掉刚移除的。 */
export function mergeTransfers(local: Data[], reported: Data[], latest: Data[], removed: string[]) {
  const transfers = new Map<string, Data>();
  [...local, ...reported].forEach((t) =>
    transfers.set(t.id, t),
  );
  for (const fresh of latest) {
    const known = transfers.get(fresh.id);
    const status = ["pack_review", "pack_incomplete"].includes(known?.status) && fresh.cloud?.phase === "review"
      ? known?.status : fresh.status;
    if (fresh.cloud || known?.cloud || fresh.boostable || known?.boostable)
      transfers.set(fresh.id, { ...known, ...fresh, status, cloud: fresh.cloud });
  }
  for (const id of removed) transfers.delete(id);
  return transfers;
}

/** 单集下载现在实际占着的集：改过集号以改过的为准，不再占着原来那一集。 */
export function heldKeys(task: Data): string[] {
  return task.effective_keys ?? task.target_keys ?? [];
}

/** 已经有着落的目标集，和占着它的是谁：入库了的、作品页草稿里占着的、还有效的下载认领了的。 */
export function occupants(rows: Data[], draft: string[], transfers: Iterable<Data>) {
  const held = new Map<string, string>();
  for (const key of draft) held.set(key, "已入库或已提交");
  for (const task of transfers) {
    if (!["rejected", "retired"].includes(task.status))
      for (const key of heldKeys(task))
        held.set(key, `已由「${task.title}」占用，移除那个下载或改掉它的集号后可以重新选`);
  }
  for (const row of rows) if (row.published) held.set(row.key, "已入库");
  return held;
}

/** 已经有文件入库的下载。 */
export function publishedTransfers(rows: Data[]) {
  return new Set(
    rows
      .filter((r: Data) => r.published && r.transfer_id)
      .map((r: Data) => r.transfer_id),
  );
}
