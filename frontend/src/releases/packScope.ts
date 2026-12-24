import type { PackCheck, PackCoverage } from "../api/types";
import { validOffset } from "./webEpisodes";

// 一个发行包这次收哪几集、发布集号差多少、哪个文件是哪一集。下载前和取得文件清单后用同一份。

export type ScopeTarget = { key: string; season?: number | null; episode?: number | null; title?: string | null; date?: string | null };
export type PackScope = {
  /** 只收 keys 里的集；false 是整张片单都收。 */
  limited: boolean;
  keys: string[];
  offset: string;
  /** 逐个文件定下的集号，空字符串表示不入库。没有的按文件名认。 */
  files: Record<string, string>;
  /** 所选的集已经入库时，仍然下载并在入库前预览。 */
  replace: boolean;
};

export const wholeScope: PackScope = { limited: false, keys: [], offset: "0", files: {}, replace: false };

/** 请求里要带的范围；整张片单都收、又没改过对应时什么都不带。 */
export function scopeBody(scope: PackScope) {
  return {
    ...(scope.limited && { target_keys: scope.keys }),
    ...(Number(scope.offset) && { episode_offset: Number(scope.offset) }),
    ...(Object.keys(scope.files).length && { files: scope.files }),
    ...(scope.limited && scope.replace && { replace_published: true }),
  };
}

export function scopeReady(scope: PackScope) {
  return validOffset(scope.offset) && (!scope.limited || scope.keys.length > 0);
}

export function isScoped(scope: PackScope) {
  return Object.keys(scopeBody(scope)).length > 0;
}

export function unaired(target: ScopeTarget) {
  return !!target.date && target.date > new Date().toLocaleDateString("sv-SE");
}

/** 还没有着落、已经播出的集。 */
export function missingKeys(targets: ScopeTarget[], occupied: Pick<ReadonlySet<string>, "has">) {
  return targets.filter(t => !occupied.has(t.key) && !unaired(t)).map(t => t.key);
}

export function targetText(target: ScopeTarget) {
  return [target.key, target.title, target.date].filter(Boolean).join(" · ");
}

type PackFile = PackCoverage["files"][number];

/** 集号后面带「#1」的是这一集的第 1 段。 */
export function chosenKey(value: string) {
  return value.split("#")[0];
}

/** 对到同一集的几个文件，按清单里的文件名顺序当作连续的几段。 */
export function joinParts(files: PackFile[], key: string) {
  return Object.fromEntries(files
    .filter(f => f.state === "duplicate" && f.keys.length === 1 && f.keys[0] === key)
    .map(f => f.relative)
    .sort((a, b) => a.localeCompare(b, undefined, { numeric: true, sensitivity: "base" }))
    .map((path, i) => [path, `${key}#${i + 1}`]));
}

export const fileStates: Record<PackFile["state"], string> = {
  match: "已对应",
  outside: "不在所选的集里",
  duplicate: "同一集有多个文件",
  unknown: "认不出是哪一集",
  conflict: "与文件名不符",
  ignored: "不入库",
};

export function sourceNumber(file: PackFile) {
  if (file.recap) return "小数集或总集篇";
  if (!file.numbers.length) {
    return file.encoding || "没有集号";
  }
  const numbers = file.numbers.map(n => String(n).padStart(2, "0")).join("、");
  const running = file.running?.length ? `（累计 ${file.running.join("、")}）` : "";
  return (file.special ? "SP " : file.season != null ? "第 " + file.season + " 季 " : "") + numbers + running;
}

/** 目标和正片各只有一项时，确认这一个文件就够了。 */
export function soleMatch(coverage: PackCoverage | null | undefined, targets: ScopeTarget[]) {
  if (!coverage || targets.length !== 1 || coverage.files.length !== 1) return null;
  const file = coverage.files[0];
  return ["unknown", "match"].includes(file.state) ? { file, target: targets[0] } : null;
}

export function coverageSummary(check: PackCoverage | PackCheck) {
  const movie = check.keys.length === 1 && check.keys[0] === "movie";
  const matched = check.keys.length - check.missing.length;
  const bonusCount = check.bonus_files?.length || 0;
  const publishedCount = check.already_published?.length || 0;
  return [
    movie
      ? check.files.length > 1
        ? `正片候选 ${check.files.length} 个（互为编码备选）`
        : matched > 0 ? "正片已对应" : "未找到正片"
      : `所选 ${check.keys.length} 集，已对应 ${matched} 集`,
    !movie && check.missing.length > 0 && "缺 " + check.missing.join("、"),
    publishedCount > 0 && `其中 ${publishedCount} 集已在媒体库（重复）`,
    bonusCount > 0 && `附加短片 ${bonusCount} 个（不计入正片覆盖）`,
    "subtitles" in check && check.subtitles > 0 && `外挂字幕 ${check.subtitles} 个`,
  ].filter(Boolean).join(" · ");
}

/** 清单里的外挂字幕实际盖住了哪些视频。标题里的「简繁」只说明整包，不代表每个文件都有。 */
export function subtitleSummary(found: NonNullable<PackCheck["subtitle_files"]>) {
  const count = (list: typeof found.videos) =>
    [...new Set(list.map(v => v.languages.length))].filter(Boolean)
      .map(n => `${list.filter(v => v.languages.length === n).length} 个各有 ${n} 份`).join("，");
  const main = count(found.videos.filter(v => !v.bonus));
  const bonus = count(found.videos.filter(v => v.bonus));
  const bare = found.videos.filter(v => !v.languages.length).length;
  return [
    found.claim && `标题写「${found.claim}」`,
    main && `正片 ${main}`,
    bonus && `附加视频和 NC 版 ${bonus}`,
    bare > 0 && `${bare} 个视频没有外挂字幕，内封或硬字幕要下载后核实`,
    found.unmatched.length > 0 && `${found.unmatched.length} 份字幕对不上视频`,
  ].filter(Boolean).join("；");
}

export function keySpan(keys: string[]) {
  return keys.length > 1 ? keys[0] + "–" + keys[keys.length - 1] : keys[0];
}
