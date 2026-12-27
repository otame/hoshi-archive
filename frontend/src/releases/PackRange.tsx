import { useRef, useState } from "react";
import { Notice } from "../components/ui";
import { ApiError } from "../api/client";
import { useAction } from "../api/load";
import type { PackCheck, PackCoverage } from "../api/types";
import { languageName } from "../collections/ConflictChoice";
import { extraKinds } from "../collections/extraKinds";
import { bytes } from "../lib/format";
import { WebOffset } from "./WebReleases";
import {
  chosenKey, coverageSummary, fileStates, joinParts, missingKeys, scopeReady, sourceNumber, subtitleSummary, targetText, unaired,
  wholeScope,  type PackScope, type ScopeTarget,
} from "./packScope";

const AUTO = "auto", IGNORE = "ignore";

export type PackScopeState = ReturnType<typeof usePackScope>;

/** 收哪几集，以及最近一次核对的结果。改过范围以后，旧结果只作参考。 */
export function usePackScope(initial: PackScope = wholeScope, known: PackCoverage | null = null) {
  const [scope, setScope] = useState(initial);
  const [check, setCheck] = useState<PackCoverage | PackCheck | null>(known);
  const [stale, setStale] = useState(false);
  const revision = useRef(0);
  const show = (result: PackCoverage | PackCheck | null) => {
    revision.current++;
    setCheck(result);
    setStale(false);
  };
  return {
    scope, check, stale, show,
    verify: async (read: () => Promise<PackCheck>) => {
      // 核对期间换了来源或下载器，迟到的旧结果和错误都不再适用。
      const mine = ++revision.current;
      try {
        const result = await read();
        if (mine === revision.current) show(result);
      } catch (error) {
        if (mine === revision.current) throw error;
      }
    },
    change: (next: Partial<PackScope>) => {
      revision.current++;
      const merged = { ...scope, ...next };
      // 不再收的集，之前指定给它的文件要重新定。
      if (next.keys)
        merged.files = Object.fromEntries(
          Object.entries(merged.files).filter(([, key]) => !key || merged.keys.includes(chosenKey(key))),
        );
      setScope(merged);
      setStale(true);
    },
    reset: (next: PackScope = wholeScope) => {
      setScope(next);
      show(null);
    },
    /** 提交时文件对不上，把后端列出的对应结果显示出来，再照常报错。 */
    attempt: async (fn: () => Promise<void>) => {
      try {
        await fn();
      } catch (e) {
        if (e instanceof ApiError && e.coverage) show(e.coverage);
        throw e;
      }
    },
  };
}

/** 外挂字幕逐个视频的覆盖情况，没有自己那份的列出来。 */
function PackSubtitles({ found }: { found: NonNullable<PackCheck["subtitle_files"]> }) {
  if (!found.videos.length) return null;
  return (
    <details>
      <summary>字幕：{subtitleSummary(found)}</summary>
      <ul className="pack-subtitles" aria-label="逐个视频的外挂字幕">
        {found.videos.map(v => (
          <li key={v.relative}>
            <code>{v.relative.split(/[\\/]/).slice(-2).join("/")}</code>{" "}
            <small>{v.languages.length
              ? "外挂 " + v.languages.map(languageName).join("、")
              : "没有外挂，内封或硬字幕待查"}</small>
          </li>
        ))}
      </ul>
    </details>
  );
}

/** 清单里的每个视频：文件里写的集号、对到哪一集、对不对得上。 */
export function PackFiles({ state, targets, disabled }: {
  state: PackScopeState;
  targets: ScopeTarget[];
  disabled: boolean;
}) {
  const { scope, check, stale, change } = state;
  if (!check) return null;
  const movie = targets.length === 1 && targets[0].key === "movie";
  const rest = check.files.filter(f =>
    ["outside", "unknown"].includes(f.state) && scope.files[f.relative] === undefined);
  const doubled = [...new Set(check.files
    .filter(f => f.state === "duplicate" && f.keys.length === 1).map(f => f.keys[0]))];
  const suggested = check.suggested_offset;
  const bonusFiles = check.bonus_files || [];
  function assign(path: string, value: string) {
    const files = { ...scope.files };
    if (value === AUTO) delete files[path];
    else files[path] = value === IGNORE ? "" : value;
    change({ files });
  }
  function keepOnlyMovie(keepPath: string) {
    if (!check) return;
    const files = { ...scope.files };
    for (const f of check.files) {
      files[f.relative] = f.relative === keepPath ? "movie" : "";
    }
    change({ files });
  }
  return (
    <div className="pack-files">
      {"title_note" in check && check.title_note && (
        <p className="muted">{check.title_note}</p>
      )}
      <p>{coverageSummary(check)}</p>
      {"sizes" in check && check.sizes && (
        <p className="muted">
          整包 {bytes(check.sizes.total)}，会下载 {bytes(check.sizes.download)}，入库视频{" "}
          {bytes(check.sizes.library)}。
          {check.sizes.unused_videos > 0 &&
            `另有 ${check.sizes.unused_videos} 个视频（${bytes(check.sizes.unused_bytes)}）不入库，` +
            (check.sizes.partial
              ? "在 qB 里设为不下载；以后改选范围可以再收回来。"
              : "115 不能只取一部分文件，会一起下载。")}
        </p>
      )}
      {"subtitle_files" in check && check.subtitle_files && <PackSubtitles found={check.subtitle_files} />}
      {suggested != null && Number(scope.offset) !== suggested && (
        <p className="inline">
          文件集号像是从 01 重新数的。
          <button type="button" disabled={disabled} onClick={() => change({ offset: String(suggested) })}>
            偏移 +{suggested}
          </button>
        </p>
      )}
      {rest.length > 0 && !stale && (
        <button type="button" disabled={disabled} onClick={() => change({
          files: { ...scope.files, ...Object.fromEntries(rest.map(f => [f.relative, ""])) },
        })}>其余 {rest.length} 个文件都不入库</button>
      )}
      {!movie && !stale && doubled.map(key => (
        <p className="inline" key={key}>
          {key} 有不止一个文件。是同一集拆开的几段时，可以按文件名顺序接成一集。
          <button type="button" disabled={disabled} onClick={() => change({
            files: { ...scope.files, ...joinParts(check.files, key) },
          })}>{key} 是连续的几段</button>
        </p>
      ))}
      {check.files.length > 0 && <div className="pack-file-list" role="list" aria-label="清单里的视频">
        {check.files.map(f => {
          const chosen = scope.files[f.relative];
          const name = f.relative.split(/[\\/]/).slice(-2).join("/");
          const meta = [sourceNumber(f), f.size_bytes ? bytes(f.size_bytes) : ""].filter(Boolean).join(" · ");
          return (
            <div role="listitem" className="pack-file" key={f.relative}>
              <span title={f.relative}><code>{name}</code><small>{meta}</small></span>
              {movie && f.state === "duplicate" ? (
                <button type="button" disabled={disabled} onClick={() => keepOnlyMovie(f.relative)}>
                  只保留此编码
                </button>
              ) : (
                <select aria-label={f.relative + " 对应集号"} disabled={disabled}
                  value={chosen === undefined ? AUTO : chosenKey(chosen) || IGNORE}
                  onChange={e => assign(f.relative, e.target.value)}>
                  <option value={AUTO}>{f.keys.length && !f.confirmed ? "按文件名 · " + f.keys.join("、") : "按文件名"}</option>
                  {targets.map(t => <option key={t.key} value={t.key}>{targetText(t)}</option>)}
                  <option value={IGNORE}>不入库</option>
                </select>
              )}
              <small className={stale ? "" : "is-" + f.state}>{stale
                ? "待重新核对"
                : f.part && f.state === "match" ? `第 ${f.part} 段` : fileStates[f.state]}</small>
            </div>
          );
        })}
      </div>}
      {bonusFiles.length > 0 && (
        <details>
          <summary>附加短片 · {bonusFiles.length} 个（不计入正片覆盖，入库后可放进 Other 或排除）</summary>
          <ul className="pack-subtitles" aria-label="电影附加短片">
            {bonusFiles.map(b => (
              <li key={b.relative}>
                <code>{b.relative.split(/[\\/]/).slice(-2).join("/")}</code>{" "}
                <small>
                  {[extraKinds[b.kind] || b.kind, b.encoding, b.size_bytes ? bytes(b.size_bytes) : ""]
                    .filter(Boolean).join(" · ")}
                </small>
              </li>
            ))}
          </ul>
        </details>
      )}
    </div>
  );
}

/** 勾选这次收哪几集。 */
export function EpisodePick({ targets, occupied, state, disabled, replace = true }: {
  targets: ScopeTarget[];
  /** 已经有着落的集和占着它的是谁。 */
  occupied: ReadonlyMap<string, string>;
  state: PackScopeState;
  disabled: boolean;
  /** 所选的集已经入库时，可以要求替换。 */
  replace?: boolean;
}) {
  const { scope, change } = state;
  const missing = missingKeys(targets, occupied);
  const held = scope.keys.filter(key => occupied.get(key) === "已入库");
  const pick = (key: string, on: boolean) => {
    const picked = new Set(scope.keys);
    if (on) picked.add(key); else picked.delete(key);
    change({ keys: targets.map(t => t.key).filter(k => picked.has(k)) });
  };
  return (
    <>
      <div className="inline">
        <span>已选 {scope.keys.length} 集</span>
        <button type="button" disabled={disabled || !missing.length}
          onClick={() => change({ keys: missing })}>选中缺的 {missing.length} 集</button>
        {scope.keys.length > 0 && <button type="button" className="textbtn" disabled={disabled}
          onClick={() => change({ keys: [] })}>清空</button>}
        <WebOffset label="集号偏移" value={scope.offset} change={value => change({ offset: value })} />
      </div>
      <div className="pack-episodes" role="group" aria-label="这次收哪几集">
        {targets.map(t => (
          <label key={t.key} title={[t.title, occupied.get(t.key)].filter(Boolean).join(" · ")}>
            <input type="checkbox" checked={scope.keys.includes(t.key)} disabled={disabled}
              onChange={e => pick(t.key, e.target.checked)} />
            <span>{t.key}{t.title && <small>{t.title}</small>}</span>
            <small>{occupied.has(t.key) ? (occupied.get(t.key) === "已入库" ? "已入库" : "已占用") : unaired(t) ? "未播" : "缺"}</small>
          </label>
        ))}
      </div>
      {replace && held.length > 0 && (
        <label className="entry-choice">
          <input type="checkbox" checked={scope.replace} disabled={disabled}
            onChange={e => change({ replace: e.target.checked })} />
          替换已入库的集
          <small>{held.join("、")} 已经在媒体库里，换之前会先让你预览</small>
        </label>
      )}
    </>
  );
}

/** 下载之前选范围、核对清单：整季，或者只收其中几集。 */
export function PackRange({ targets, occupied, state, inspect, disabled, fixed }: {
  targets: ScopeTarget[];
  occupied: ReadonlyMap<string, string>;
  state: PackScopeState;
  /** 取得种子并列出文件；还没给种子时为空。 */
  inspect: (() => Promise<PackCheck>) | null;
  disabled: boolean;
  /** 范围已经在别处选好，这里只核对文件。 */
  fixed?: boolean;
}) {
  const { scope, check, stale } = state;
  const action = useAction();
  const chosen = scope.limited ? targets.filter(t => scope.keys.includes(t.key)) : targets;
  const busy = disabled || action.busy;
  return (
    <div className="pack-range">
      <div className="inline">
        {!fixed && targets.length > 1 && <label>下载范围
          <select value={scope.limited ? "some" : "all"} disabled={busy}
            onChange={e => state.reset({ ...wholeScope, limited: e.target.value === "some" })}>
            <option value="all">全部 {targets.length} 集</option>
            <option value="some">只收其中几集</option>
          </select>
        </label>}
        <button type="button" disabled={busy || !inspect || !scopeReady(scope)}
          onClick={() => inspect && action.run(() => state.verify(inspect))}>
          {check ? "重新核对" : "核对文件清单"}
        </button>
        {check && stale && <small>改动后请重新核对</small>}
      </div>
      {scope.limited && !fixed && <EpisodePick targets={targets} occupied={occupied} state={state} disabled={busy} />}
      <Notice tone="error">{action.message}</Notice>
      {check && !stale && "message" in check && <Notice tone={check.ok ? "ok" : "warn"}>
        {check.ok ? "文件和所选的集都对得上" : check.message}
      </Notice>}
      <PackFiles state={state} targets={chosen} disabled={busy} />
    </div>
  );
}
