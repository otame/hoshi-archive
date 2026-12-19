import { api, type Data } from "../api/client";
import { useAction } from "../api/load";
import type { SubscriptionPreviewRequest, SubscriptionUpsert } from "../api/types";
import type { SubscribeRulesState } from "./useSubscribeRules";
import type { SubscribeSourceState } from "./useSubscribeSource";

/** 试匹配预览与保存：把订阅源和规则的草稿拼成请求发出去。 */
export function useSubscribeSubmit({
  mode,
  collectionId,
  selection,
  source,
  rules,
  enabled,
  setPreview,
  setStatusMsg,
  onSaved,
}: {
  mode: "create" | "edit";
  collectionId?: string;
  selection?: Data;
  source: SubscribeSourceState;
  rules: SubscribeRulesState;
  enabled: boolean;
  setPreview: (preview: Data | null) => void;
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
  const previewAction = useAction();
  const saveAction = useAction();

  async function doPreview() {
    setStatusMsg("");
    const payload: SubscriptionPreviewRequest = {
      // 主字幕组和备用字幕组一起试拉，看得出哪集下哪组的。
      feeds: allFeeds(),
      rules: buildRules(),
      episode_offset: episodeOffset,
      start_episode: startEpisode,
      skip_specials: skipSpecials,
      allow_v2_replace: allowV2Replace,
    };
    if (collectionId) {
      payload.collection_id = collectionId;
    } else if (selection) {
      Object.assign(payload, selection);
    }
    const res = await api("/subscriptions/preview", "POST", payload);
    setPreview(res);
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

  return { previewAction, saveAction, doPreview, doSave };
}
