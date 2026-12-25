import { useState } from "react";
import { Notice } from "../components/ui";
import { api, Data } from "../api/client";
import { Icon } from "../components/icons";
import "./tracking-panel.css";
import { SubscribeChosen } from "./SubscribeChosen";
import { SubscribePreview } from "./SubscribePreview";
import { SubscribeRules } from "./SubscribeRules";
import { SubscribeSource } from "./SubscribeSource";
import { useSubscribeRules } from "./useSubscribeRules";
import { useSubscribeSource } from "./useSubscribeSource";
import { useSubscribeSubmit } from "./useSubscribeSubmit";

export { verdictBadge } from "./subscribeModel";

type SubscribePanelProps = {
  mode: "create" | "edit";
  work: Data;
  selection?: Data;
  collectionId?: string;
  initial?: Data | null;
  suggestedOffset?: number;
  /** 所订的那一季。 */
  targetSeason?: number;
  onSaved: (collectionId: string) => void;
  onDeleted?: () => void;
};

export default function SubscribePanel({
  mode,
  work,
  selection,
  collectionId,
  initial,
  suggestedOffset = 0,
  targetSeason,
  onSaved,
  onDeleted,
}: SubscribePanelProps) {
  const [enabled, setEnabled] = useState<boolean>(initial?.enabled ?? true);

  const [statusMsg, setStatusMsg] = useState<string>("");
  const [confirmDelete, setConfirmDelete] = useState<boolean>(false);

  const source = useSubscribeSource({ mode, work, initial, setStatusMsg });
  const rules = useSubscribeRules({ mode, initial, suggestedOffset });
  const { preview, previewAction, saveAction, doPreview, doSave } = useSubscribeSubmit({
    mode,
    collectionId,
    selection,
    source,
    rules,
    enabled,
    setStatusMsg,
    onSaved,
  });
  const { feedReady } = source;
  const { searchAction } = source.mikan;

  const busy = searchAction.busy || previewAction.busy || saveAction.busy;
  const errorText =
    searchAction.message || previewAction.message || saveAction.message;
  const canSubmit =
    !busy && feedReady && Boolean(collectionId || selection?.keys?.length);

  return (
    <section
      className={"panel subscribe-panel is-" + mode}
      aria-label="新番 RSS 追更规则"
    >
      {mode === "edit" && (
        <div className="sectionline">
          <div>
            <h2>追更规则配置</h2>
            <p className="muted">保存前可先试匹配预览，不会真的下载。</p>
          </div>
          <label className="subscribe-enable-toggle">
            <input
              type="checkbox"
              checked={enabled}
              onChange={(e) => setEnabled(e.target.checked)}
            />
            <span>{enabled ? "自动轮询已开启" : "订阅已暂停"}</span>
          </label>
        </div>
      )}

      <SubscribeSource mode={mode} source={source} busy={busy} />

      <SubscribeRules
        rules={rules}
        suggestedOffset={suggestedOffset}
        targetSeason={targetSeason}
      />

      <Notice tone={errorText ? "error" : "ok"}>{errorText || statusMsg}</Notice>

      <div className="subscribe-footer">
        <SubscribeChosen source={source} />
        <div className="subscribe-actions">
          {mode === "edit" && collectionId && onDeleted && !confirmDelete && (
            <button
              type="button"
              className="quiet subscribe-remove"
              disabled={busy}
              onClick={() => setConfirmDelete(true)}
            >
              取消订阅
            </button>
          )}
          <button
            type="button"
            disabled={!canSubmit}
            onClick={() => previewAction.run(doPreview)}
          >
            <Icon name="eye" size={15} />
            {previewAction.busy ? "预览中…" : "试匹配预览"}
          </button>
          <button
            type="button"
            className="primary"
            disabled={!canSubmit}
            onClick={() => saveAction.run(doSave)}
          >
            <Icon name="rss" size={15} />
            {saveAction.busy
              ? "保存中…"
              : mode === "create"
                ? "开启追番订阅"
                : "保存追更规则"}
          </button>
        </div>
      </div>

      {confirmDelete && collectionId && onDeleted && (
        <div className="notice notice-warn subscribe-delete-confirm">
          <span>取消订阅后不再轮询 RSS，已入库的片单和媒体文件保持不变。</span>
          <div className="actions">
            <button type="button" onClick={() => setConfirmDelete(false)}>
              保留订阅
            </button>
            <button
              type="button"
              className="danger"
              disabled={busy}
              onClick={() =>
                saveAction.run(async () => {
                  await api("/collections/" + collectionId + "/subscription", "DELETE");
                  window.dispatchEvent(new Event("hoshi:tracking-changed"));
                  onDeleted();
                })
              }
            >
              确认取消订阅
            </button>
          </div>
        </div>
      )}

      {preview && <SubscribePreview preview={preview} />}
    </section>
  );
}
