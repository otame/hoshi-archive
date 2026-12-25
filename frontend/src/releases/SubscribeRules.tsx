import { subtitleLabels, type Resolution, type SubtitleAssumption } from "./subscribeModel";
import type { SubscribeRulesState } from "./useSubscribeRules";

/** 折叠着的「过滤与集号规则」：筛选、集号、跳过与替换三组。 */
export function SubscribeRules({
  rules,
  suggestedOffset,
  targetSeason,
}: {
  rules: SubscribeRulesState;
  suggestedOffset: number;
  targetSeason?: number;
}) {
  const {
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
  } = rules;

  const season = targetSeason ?? fixedSeason ?? undefined;

  // 折叠起来的「过滤与集号规则」在标题旁用一行字说明当前生效的规则，不用展开也知道。
  const rulesSummary = [
    resolution || "不限分辨率",
    releaseGroup.trim() && "限定 " + releaseGroup.trim(),
    includeRegex.trim() && "包含规则",
    excludeRegex.trim() && "排除规则",
    fixedSeason !== null && "固定第 " + fixedSeason + " 季",
    episodeOffset !== 0 && "集号偏移 " + (episodeOffset > 0 ? "+" : "") + episodeOffset,
    startEpisode > 1 && "从第 " + startEpisode + " 集起",
    skipBatches && "跳过合集",
    skipSpecials && "跳过总集篇",
    allowV2Replace && "v2 洗集",
    subtitleLabels[subtitleAssumption],
  ].filter(Boolean) as string[];

  return (
    <details className="subscribe-advanced">
      <summary>
        <span className="subscribe-advanced-title">过滤与集号规则</span>
        <span className="subscribe-advanced-summary">{rulesSummary.join(" · ")}</span>
      </summary>
      <div className="subscribe-rule-groups">
        <fieldset>
          <legend>筛选</legend>
          <div className="subscribe-rules-grid">
            <label>
              包含正则
              <input
                value={includeRegex}
                onChange={(e) => setIncludeRegex(e.target.value)}
                placeholder="例如：简日|CHS"
              />
            </label>
            <label>
              排除正则
              <input
                value={excludeRegex}
                onChange={(e) => setExcludeRegex(e.target.value)}
                placeholder="例如：繁体|CHT"
              />
            </label>
            <label>
              分辨率
              <select
                aria-label="分辨率偏好"
                value={resolution}
                onChange={(e) => setResolution(e.target.value as Resolution)}
              >
                <option value="">不限</option>
                <option value="2160p">2160p</option>
                <option value="1080p">1080p</option>
                <option value="720p">720p</option>
              </select>
            </label>
            <label>
              限定字幕组
              <input
                value={releaseGroup}
                onChange={(e) => setReleaseGroup(e.target.value)}
                placeholder="留空接受主订阅源内所有字幕组"
              />
            </label>
          </div>
        </fieldset>
        <fieldset>
          <legend>季号与集号</legend>
          <div className="subscribe-rules-grid">
            {season !== undefined && (
              <label>
                季号
                <select
                  aria-label="季号"
                  value={fixedSeason ?? ""}
                  onChange={(e) =>
                    setFixedSeason(e.target.value === "" ? null : Number(e.target.value))
                  }
                >
                  <option value="">按标题识别</option>
                  <option value={season}>固定为第 {season} 季</option>
                </select>
                <small className="muted">
                  标题标的季号和所订的季对不上时（如 TMDB 没有分季），选固定
                </small>
              </label>
            )}
            <label>
              集号偏移
              <input
                type="number"
                aria-label="集号偏移"
                value={episodeOffset}
                onChange={(e) => setEpisodeOffset(Number(e.target.value) || 0)}
              />
              {suggestedOffset > 0 && (
                <small className="muted">
                  检测到分割放送，已建议预填 +{suggestedOffset}
                </small>
              )}
            </label>
            <label>
              起始集数
              <input
                type="number"
                min={1}
                aria-label="起始集数"
                value={startEpisode}
                onChange={(e) => setStartEpisode(Math.max(1, Number(e.target.value) || 1))}
              />
            </label>
            <label className="subscribe-span-2">
              字幕形态
              <select
                aria-label="字幕形态声明"
                value={subtitleAssumption}
                onChange={(e) => setSubtitleAssumption(e.target.value as SubtitleAssumption)}
              >
                <option value="hardsub_zh_hans">
                  内嵌 / 硬字幕简中（默认，不再另找外挂字幕）
                </option>
                <option value="hardsub_zh_hant">内嵌 / 硬字幕繁中</option>
                <option value="detect">仅自动检测内封 / 外挂字幕轨</option>
              </select>
            </label>
          </div>
        </fieldset>
        <fieldset className="subscribe-checks">
          <legend>跳过与替换</legend>
          <label>
            <input
              type="checkbox"
              checked={skipBatches}
              onChange={(e) => setSkipBatches(e.target.checked)}
            />
            跳过合集与多集范围包
          </label>
          <label>
            <input
              type="checkbox"
              checked={skipSpecials}
              onChange={(e) => setSkipSpecials(e.target.checked)}
            />
            跳过小数集与总集篇（如 07.5）
          </label>
          <label>
            <input
              type="checkbox"
              checked={allowV2Replace}
              onChange={(e) => setAllowV2Replace(e.target.checked)}
            />
            允许自动替换修订集（v2/v3）
          </label>
          <small className="muted">
            需要先在{" "}
            <a href="#/settings?section=tracking&panel=revisions">设置 → 新番追更</a>{" "}
            打开总开关；只替换同字幕组、同 WEB 档次、同扩展名的修订集。
          </small>
        </fieldset>
      </div>
    </details>
  );
}
