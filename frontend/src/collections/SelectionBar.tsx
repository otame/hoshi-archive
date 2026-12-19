import type { Dispatch, SetStateAction } from "react";
import { Notice, Tone } from "../components/ui";
import { api } from "../api/client";
import { Icon } from "../components/icons";
import type { CloudBoostMany, CollectionBase } from "../api/types";
import { boostReceipt, CleanupConfirm, hasSources } from "./downloads";
import type { LibrarySelection } from "./useLibrarySelection";

// 多选时浮在页面底部的那一条：全选，把选中的片单交给 115 加速，或者清理它们的源文件。
export function SelectionBar({
  selection,
  items,
  setReceipt,
  setReceiptTone,
  setTick: T,
}: {
  selection: LibrarySelection;
  /** 筛选之后还在页面上的片单。 */
  items: CollectionBase[];
  setReceipt: (text: string) => void;
  setReceiptTone: (tone: Tone) => void;
  setTick: Dispatch<SetStateAction<number>>;
}) {
  const {
    selected,
    setSelected,
    confirmBatch,
    setConfirmBatch,
    boost,
    connected,
    boostable,
    pickable,
    stopSelecting,
  } = selection;
  // Only orders that are on screen are acted on, so a filter change never hides a choice.
  const selectable = items.filter(pickable);
  const picked = selectable.filter((c) => selected.has(c.id));
  const toClean = picked.filter(hasSources).map((c) => c.id);
  const toBoost = picked.filter(boostable).map((c) => c.id);
  const allChosen = selectable.length > 0 && picked.length === selectable.length;
  return (
    <div className="selection-bar" role="region" aria-label="多选">
      {confirmBatch && toClean.length > 0 ? (
        <CleanupConfirm
          ids={toClean}
          onClose={() => setConfirmBatch(false)}
          onDone={(text, tone) => {
            setReceipt(text);
            setReceiptTone(tone);
            stopSelecting();
            T((v) => v + 1);
          }}
        />
      ) : (
        <div className="actions">
          <span className="selection-count">
            {selectable.length
              ? `已选 ${picked.length} 个片单`
              : connected
                ? "当前列表没有可清理或可加速的片单"
                : "当前列表没有已下载完成、待清理的片单"}
          </span>
          <button
            type="button"
            disabled={!selectable.length}
            onClick={() =>
              setSelected(
                allChosen ? new Set() : new Set(selectable.map((c) => c.id)),
              )
            }
          >
            {allChosen ? "取消全选" : "全选"}
          </button>
          {connected && (
            <button
              type="button"
              disabled={!toBoost.length || boost.busy}
              title={picked.length && !toBoost.length ? "选中的片单没有可加速的下载任务" : undefined}
              onClick={() =>
                boost.run(async () => {
                  const result = await api("/cloud-boost", "POST", {
                    ids: toBoost,
                  } satisfies CloudBoostMany);
                  const receipt = boostReceipt(result);
                  setReceipt(receipt.text);
                  setReceiptTone(receipt.tone);
                  stopSelecting();
                  T((v) => v + 1);
                })
              }
            >
              <Icon name="download" size={15} />
              {boost.busy ? "正在提交…" : "115 加速"}
            </button>
          )}
          <button
            type="button"
            className="danger"
            disabled={!toClean.length}
            title={picked.length && !toClean.length ? "选中的片单没有已下载完成的任务" : undefined}
            onClick={() => setConfirmBatch(true)}
          >
            <Icon name="box" size={15} />
            清理源文件
          </button>
          <button type="button" className="quiet" onClick={stopSelecting}>
            取消
          </button>
          <Notice tone="error">{boost.message}</Notice>
        </div>
      )}
    </div>
  );
}
