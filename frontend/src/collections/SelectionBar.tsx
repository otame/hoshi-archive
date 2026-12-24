import type { Dispatch, SetStateAction } from "react";
import { Notice, Tone } from "../components/ui";
import { api } from "../api/client";
import { Icon } from "../components/icons";
import type { CloudBoostMany, CollectionBase } from "../api/types";
import { boostReceipt, CleanupConfirm, DeleteConfirm, hasSources } from "./downloads";
import type { LibrarySelection } from "./useLibrarySelection";

// 多选时浮在页面底部的那一条：全选，把选中的片单交给 115 加速、清理它们的源文件，或者删除片单。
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
    confirming,
    setConfirming,
    boost,
    removal,
    connected,
    boostable,
    stopSelecting,
  } = selection;
  // Only orders that are on screen are acted on, so a filter change never hides a choice.
  const picked = items.filter((c) => selected.has(c.id));
  const toClean = picked.filter(hasSources).map((c) => c.id);
  const toBoost = picked.filter(boostable).map((c) => c.id);
  const allChosen = items.length > 0 && picked.length === items.length;
  return (
    <div className="selection-bar" role="region" aria-label="多选">
      {confirming === "delete" && (picked.length > 0 || removal.busy) ? (
        <DeleteConfirm
          orders={picked}
          action={removal}
          onClose={() => setConfirming("")}
          onDone={(deleted, failed) => {
            T((v) => v + 1);
            if (!failed.length) {
              setReceipt(`已删除 ${deleted} 个片单`);
              setReceiptTone("ok");
              stopSelecting();
              return;
            }
            // 没删成的留着选中，看得到是哪几张，也可以直接再试。
            setSelected(new Set(failed.map((f) => f.order.id)));
            setConfirming("");
            const [first] = failed;
            throw new Error(
              (deleted ? `已删除 ${deleted} 个片单，` : "") +
                `${failed.length} 个没有删除完成：《${first.order.work.title}》${first.reason}`,
            );
          }}
        />
      ) : confirming === "cleanup" && toClean.length > 0 ? (
        <CleanupConfirm
          ids={toClean}
          onClose={() => setConfirming("")}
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
            {items.length ? `已选 ${picked.length} 个片单` : "当前列表没有片单"}
          </span>
          <button
            type="button"
            disabled={!items.length}
            onClick={() =>
              setSelected(
                allChosen ? new Set() : new Set(items.map((c) => c.id)),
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
              onClick={() => {
                removal.clear();
                boost.run(async () => {
                  const result = await api("/cloud-boost", "POST", {
                    ids: toBoost,
                  } satisfies CloudBoostMany);
                  const receipt = boostReceipt(result);
                  setReceipt(receipt.text);
                  setReceiptTone(receipt.tone);
                  stopSelecting();
                  T((v) => v + 1);
                });
              }}
            >
              <Icon name="download" size={15} />
              {boost.busy ? "正在提交…" : "115 加速"}
            </button>
          )}
          <button
            type="button"
            disabled={!toClean.length}
            title={picked.length && !toClean.length ? "选中的片单没有已下载完成的任务" : undefined}
            onClick={() => setConfirming("cleanup")}
          >
            <Icon name="box" size={15} />
            清理源文件
          </button>
          <button
            type="button"
            className="danger"
            disabled={!picked.length || boost.busy}
            onClick={() => setConfirming("delete")}
          >
            <Icon name="trash" size={15} />
            删除
          </button>
          <button type="button" className="quiet" onClick={stopSelecting}>
            取消
          </button>
          <Notice tone="error">{removal.message || boost.message}</Notice>
        </div>
      )}
    </div>
  );
}
