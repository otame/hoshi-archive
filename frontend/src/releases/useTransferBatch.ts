import { useState } from "react";
import { api } from "../api/client";
import { useAction } from "../api/load";
import type { TransferBatch, TransferBoost, TransferRemoval } from "../api/types";

/** 下载器任务的多选：勾了哪些、移除前的二次确认，以及批量加速和批量移除。 */
export function useTransferBatch({ prefix, onRemoved, onDone }: {
  prefix: string;
  onRemoved: (ids: string[]) => void;
  /** 一批操作做完：任务状态变了，该重新读一遍。 */
  onDone: () => void;
}) {
  const [picking, setPicking] = useState(false);
  const [picked, setPicked] = useState(new Set<string>());
  const [confirmIds, setConfirmIds] = useState<string[]>([]);
  const [batchNote, setBatchNote] = useState("");
  const batch = useAction();

  function selectMode(value: boolean) {
    setPicking(value);
    setPicked(new Set());
    setConfirmIds([]);
    batch.clear();
  }

  function finishBatch(note: string) {
    setBatchNote(note);
    selectMode(false);
    onDone();
  }

  async function boostSelected(toBoost: string[]) {
    const result = await api<TransferBoost>(prefix + "/transfers/boost", "POST", { ids: toBoost } satisfies TransferBatch);
    const skipped = result.skipped.length ? `，跳过 ${result.skipped.length} 个，${result.skipped[0].reason}` : "";
    finishBatch(`已发起 115 加速 ${result.boosted} 个${skipped}`);
  }

  async function removeSelected() {
    const result = await api<TransferRemoval>(prefix + "/transfers/remove", "POST", { ids: confirmIds } satisfies TransferBatch);
    onRemoved(result.removed);
    finishBatch(result.message);
  }

  return {
    picking, picked, setPicked, confirmIds, setConfirmIds, batchNote, setBatchNote, batch,
    selectMode, boostSelected, removeSelected,
  };
}

export type TransferBatchState = ReturnType<typeof useTransferBatch>;
