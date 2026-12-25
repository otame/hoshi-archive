import { useEffect, useState } from "react";
import type { Data } from "../api/client";
import type { TrackingRules } from "../api/types";
import type { Resolution, SubtitleAssumption } from "./subscribeModel";

/** 过滤与集号规则的草稿；新建订阅时集号偏移和起始集数跟着建议值预填。 */
export function useSubscribeRules({
  mode,
  initial,
  suggestedOffset,
}: {
  mode: "create" | "edit";
  initial?: Data | null;
  suggestedOffset: number;
}) {
  const [includeRegex, setIncludeRegex] = useState<string>(
    initial?.rules?.include_regex || "",
  );
  const [excludeRegex, setExcludeRegex] = useState<string>(
    initial?.rules?.exclude_regex || "",
  );
  const [resolution, setResolution] = useState<Resolution>(
    initial?.rules?.resolution || "",
  );
  const [releaseGroup, setReleaseGroup] = useState<string>(
    initial?.rules?.release_group || "",
  );
  const [skipBatches, setSkipBatches] = useState<boolean>(
    initial?.rules?.skip_batches ?? true,
  );
  /** 手动指定的季号；null 表示按标题识别。 */
  const [fixedSeason, setFixedSeason] = useState<number | null>(
    initial?.rules?.season ?? null,
  );
  const [episodeOffset, setEpisodeOffset] = useState<number>(
    initial ? Number(initial.episode_offset || 0) : suggestedOffset,
  );
  const [startEpisode, setStartEpisode] = useState<number>(
    initial ? Number(initial.start_episode || 1) : suggestedOffset + 1,
  );
  const [subtitleAssumption, setSubtitleAssumption] = useState<SubtitleAssumption>(
    initial?.subtitle_assumption || "hardsub_zh_hans",
  );
  const [allowV2Replace, setAllowV2Replace] = useState<boolean>(
    Boolean(initial?.allow_v2_replace),
  );
  const [skipSpecials, setSkipSpecials] = useState<boolean>(
    initial?.skip_specials ?? true,
  );

  useEffect(() => {
    if (mode === "create" && !initial) {
      setEpisodeOffset(suggestedOffset);
      setStartEpisode(suggestedOffset + 1);
    }
  }, [suggestedOffset, mode, initial]);

  function buildRules(): TrackingRules {
    return {
      include_regex: includeRegex.trim(),
      exclude_regex: excludeRegex.trim(),
      resolution,
      release_group: releaseGroup.trim(),
      skip_batches: skipBatches,
      season: fixedSeason,
    };
  }

  return {
    includeRegex,
    setIncludeRegex,
    excludeRegex,
    setExcludeRegex,
    resolution,
    setResolution,
    releaseGroup,
    setReleaseGroup,
    skipBatches,
    setSkipBatches,
    fixedSeason,
    setFixedSeason,
    episodeOffset,
    setEpisodeOffset,
    startEpisode,
    setStartEpisode,
    subtitleAssumption,
    setSubtitleAssumption,
    allowV2Replace,
    setAllowV2Replace,
    skipSpecials,
    setSkipSpecials,
    buildRules,
  };
}

export type SubscribeRulesState = ReturnType<typeof useSubscribeRules>;
