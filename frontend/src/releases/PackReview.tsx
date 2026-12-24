import { Notice } from "../components/ui";
import { api, type Data } from "../api/client";
import { useAction } from "../api/load";
import { file64 } from "../lib/format";
import type { ManifestFetch, ManifestFetched, SeasonManifestConfirm } from "../api/types";
import { EpisodePick, PackFiles, usePackScope } from "./PackRange";
import { missingKeys, scopeBody, scopeReady, soleMatch, targetText, wholeScope, type ScopeTarget } from "./packScope";

/** 文件清单没通过核对的下载：确认覆盖整季，或者定下只收哪几集、哪个文件是哪一集。 */
export function PackReview({ task, path, targets, occupied, disabled, done }: {
  task: Data;
  path: string;
  targets: ScopeTarget[];
  occupied: ReadonlyMap<string, string>;
  disabled: boolean;
  done: (message: string) => void;
}) {
  const action = useAction();
  const found = task.coverage ?? null;
  const present = found ? found.keys.filter((k: string) => !found.missing.includes(k)) : [];
  const incomplete = task.status === "pack_incomplete";
  const state = usePackScope({
    ...wholeScope,
    limited: !!task.selected_keys || (incomplete && present.length > 0),
    keys: task.selected_keys ?? present,
    offset: String(found?.offset ?? 0),
  }, found);
  const { scope } = state;
  const busy = disabled || action.busy;
  const sole = soleMatch(found, targets);
  const confirm = (body: Partial<SeasonManifestConfirm>, message: string) => action.run(() =>
    state.attempt(async () => {
      await api(path + "/confirm-season", "POST", {
        confirm_season_pack: true, ...body,
      } satisfies SeasonManifestConfirm);
      done(message);
    }));

  if (sole) {
    return (
      <div className="pack-range">
        <p>清单里只有一个视频，所选也只有一集。确认后按这一集下载和入库，不用再指定集号。</p>
        <p className="pack-sole"><code>{sole.file.relative.split(/[\\/]/).pop()}</code> → <b>{targetText(sole.target)}</b></p>
        <Notice tone="error">{action.message}</Notice>
        <button disabled={busy} onClick={() => confirm(
          { files: { [sole.file.relative]: sole.target.key } }, "已确认文件，正在继续",
        )}>确认就是 {sole.target.key}</button>
      </div>
    );
  }
  const chosen = scope.limited ? targets.filter(t => scope.keys.includes(t.key)) : targets;
  return (
    <div className="pack-range">
      {found && targets.length > 1 && <div className="inline">
        <label>收哪些集
          <select value={scope.limited ? "some" : "all"} disabled={busy} onChange={e => state.change({
            limited: e.target.value === "some", files: {},
            keys: present.length ? present : missingKeys(targets, occupied),
          })}>
            <option value="all">全部 {targets.length} 集</option>
            <option value="some">只收其中几集</option>
          </select>
        </label>
      </div>}
      {scope.limited && <EpisodePick targets={targets} occupied={occupied} state={state} disabled={busy} replace={false} />}
      <PackFiles state={state} targets={chosen} disabled={busy} />
      <Notice tone="error">{action.message}</Notice>
      {(!found || scope.limited || Object.keys(scope.files).length > 0 || Number(scope.offset) !== 0) ? (
        <button disabled={busy || !scopeReady(scope)} onClick={() => confirm(
          found ? { ...scopeBody(scope), episode_offset: Number(scope.offset) } : {}, "已确认文件，正在继续",
        )}>{found ? `已核对，收这 ${chosen.length} 集` : "我已核对下载器文件清单，确认覆盖整季"}</button>
      ) : incomplete ? (
        <p className="muted">文件其实齐全、只是没认出来时，在上面逐个指定集号；确实缺集时，可以只收其中几集。</p>
      ) : (
        <button disabled={busy} onClick={() => confirm({}, "已确认整季覆盖，正在复核文件")}>
          我已核对下载器文件清单，确认覆盖整季
        </button>
      )}
    </div>
  );
}

/** 迟迟取不到元数据：从同一发行的其他入口取文件清单，或者交给它自己找到的原始种子。 */
export function ManifestRetry({ path, disabled, done }: {
  path: string;
  disabled: boolean;
  done: (message: string) => void;
}) {
  const action = useAction();
  const busy = disabled || action.busy;
  const take = (file?: File) => action.run(async () => {
    if (file && file.size > 16 * 1024 * 1024) throw new Error("种子最大为 16 MiB");
    const body: ManifestFetch = file ? { torrent_base64: await file64(file) } : {};
    const found = await api<ManifestFetched>(path + "/manifest", "POST", body);
    done(found.message);
  });
  return (
    <div className="pack-range">
      <div className="inline">
        <button type="button" disabled={busy} onClick={() => take()}>
          {action.busy ? "正在查找…" : "重新获取文件清单"}
        </button>
        <label>改用种子文件
          <input type="file" accept=".torrent,application/x-bittorrent" disabled={busy}
            onChange={e => {
              const file = e.target.files?.[0];
              e.target.value = "";
              if (file) take(file);
            }} />
        </label>
      </div>
      <small>只接受同一个种子，下载进度和已选的集不变。</small>
      <Notice tone="error">{action.message}</Notice>
    </div>
  );
}
