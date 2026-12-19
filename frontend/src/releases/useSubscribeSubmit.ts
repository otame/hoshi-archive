import { useEffect, useState } from "react";
import { api, type Data } from "../api/client";
import { useAction } from "../api/load";
import type { SubscriptionPreviewRequest, SubscriptionUpsert } from "../api/types";
import type { SubscribeRulesState } from "./useSubscribeRules";
import type { SubscribeSourceState } from "./useSubscribeSource";
import { useLatestRead } from "./useLatestRead";

/** 试匹配预览与保存：把订阅源和规则的草稿拼成请求发出去。 */
export function useSubscribeSubmit({
  mode,
  collectionId,
  selection,
  source,
  rules,
  enabled,
  setStatusMsg,
  onSaved,
}: {
  mode: "create" | "edit";
  collectionId?: string;
  selection?: Data;
  source: SubscribeSourceState;
  rules: SubscribeRulesState;
  enabled: boolean;
  setStatusMsg: (message: string) => void;
  onSaved: (collectionId: string) => void;
}) {
  const { allFeeds, extraFeeds } = source;
  const {
    buildRules,
    episodeOffset,
    startEpisode,
    subtitleAssumption,
    allowV2Replace,
    skipSpecials,
  } = rules;
  const [preview, setPreview] = useState<Data | null>(null);
  const previewAction = useLatestRead();
  const { cancel: cancelPreview } = previewAction;
  const saveAction = useAction();

  // 主字幕组和备用字幕组一起试拉，看得出哪集下哪组的。
  const previewPayload: SubscriptionPreviewRequest = {
    ...(collectionId ? { collection_id: collectionId } : selection),
    feeds: allFeeds(),
    rules: buildRules(),
    episode_offset: episodeOffset,
    start_episode: startEpisode,
    skip_specials: skipSpecials,
    allow_v2_replace: allowV2Replace,
  };
  // 父页面轮询会重建对象，按内容判断草稿是否变了。字幕形态只在保存时发送。
  const previewKey = JSON.stringify([previewPayload, subtitleAssumption]);
  useEffect(() => {
    cancelPreview();
    setPreview(null);
  }, [previewKey, cancelPreview]);

  async function doPreview(signal: AbortSignal) {
    setStatusMsg("");
    const res = await api("/subscriptions/preview", "POST", previewPayload, signal);
    if (!signal.aborted) setPreview(res);
  }

  async function doSave() {
    setStatusMsg("");
    const payload: SubscriptionUpsert = {
      feeds: [...allFeeds(), ...extraFeeds],
      rules: buildRules(),
      episode_offset: episodeOffset,
      start_episode: startEpisode,
      subtitle_assumption: subtitleAssumption,
      allow_v2_replace: allowV2Replace,
      skip_specials: skipSpecials,
      enabled,
    };
    if (collectionId) {
      await api("/collections/" + collectionId + "/subscription", "PUT", payload);
      setStatusMsg(mode === "edit" ? "已保存追更规则" : "已开启追番订阅");
      window.dispatchEvent(new Event("hoshi:tracking-changed"));
      onSaved(collectionId);
    } else {
      const res = await api("/subscriptions", "POST", {
        ...(selection || {}),
        ...payload,
      });
      window.dispatchEvent(new Event("hoshi:tracking-changed"));
      onSaved(res.collection.id);
    }
  }

  return { preview, previewAction, saveAction, doPreview, doSave };
}
