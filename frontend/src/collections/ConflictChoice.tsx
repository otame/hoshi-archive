import { useState } from "react";
import { Notice } from "../components/ui";
import { useLoad, type useAction } from "../api/load";
import { bytes } from "../lib/format";
import type {
  Conflict, ConflictFile, ConflictList, IssueDecision, ReportRow,
} from "../api/types";

// 目标冲突：新下载的一集要放的位置上已经有另一个文件，由用户选留哪个。
// 单集在展开的详情里对比两个文件；有好几集时，列表上面可以一次处理。

export type Choice = "replace_existing" | "keep_existing" | "replace_subtitle" | "keep_subtitle";
type Picked = Pick<Conflict, "source_identity" | "existing_identity">;
export type Settle = (choice: Choice, items: Picked[]) => void;

export const chosenText: Record<Choice, string> = {
  replace_existing: "已选择换成新下载的，正在处理…",
  keep_existing: "已选择保留库里的，正在处理…",
  replace_subtitle: "已选择换成新匹配的字幕，正在写入…",
  keep_subtitle: "已选择保留现有字幕，正在处理…",
};
const tierNames: Record<string, string> = { web: "WEB", tv: "TV", bdrip: "BDRip", remux: "Remux" };
const codecNames: Record<string, string> = { h264: "H.264", hevc: "HEVC", av1: "AV1" };
const languages = new Intl.DisplayNames("zh-CN", { type: "language", fallback: "code" });

export function languageName(code: string) {
  if (code === "und") return "未标明语言";
  if (code === "mixed") return "简繁双语";
  try {
    return languages.of(code) || code;
  } catch {
    return code;
  }
}

function fileName(path: string) {
  return path.split(/[\\/]/).pop() || path;
}

function origin(file: ConflictFile) {
  return [file.release_group, tierNames[file.tier || ""]].filter(Boolean).join(" · ") || "未知";
}

function picture(file: ConflictFile) {
  const size = file.width && file.height ? `${file.width}×${file.height}` : "";
  const codec = file.codec ? codecNames[file.codec] || file.codec.toUpperCase() : "";
  return [size, codec].filter(Boolean).join(" · ") || file.problem || "未知";
}

function frameRate(file: ConflictFile) {
  return typeof file.fps === "number" && file.fps > 0
    ? `${Number(file.fps.toFixed(3))} fps`
    : "未知";
}

function audioText(file: ConflictFile) {
  if (file.audio?.length) return file.audio.join("、");
  if (file.audio_channels?.length) return file.audio_channels.join(" / ");
  return "未知";
}

function subtitles(file: ConflictFile) {
  const list = (label: string, codes?: string[] | null) =>
    codes?.length
      ? label + codes.slice(0, 4).map(languageName).join("、") +
        (codes.length > 4 ? ` 等 ${codes.length} 种` : "")
      : "";
  return [list("内封 ", file.subtitles), list("外挂 ", file.sidecars)].filter(Boolean).join("；") ||
    (file.subtitles ? "没有找到" : "未知");
}

function names(items: Conflict[]) {
  return items.flatMap((i) => i.keys).map((k) => (k === "movie" ? "电影" : k)).join("、");
}

/** 确认删除：换成新下载的以后，旧文件找不回来。 */
function ReplaceConfirm({
  items, disabled, onCancel, onConfirm,
}: {
  items: Conflict[];
  disabled: boolean;
  onCancel: () => void;
  onConfirm: () => void;
}) {
  const files = items.flatMap((i) => i.removes);
  return (
    <div className="delete-confirm conflict-confirm" role="group" aria-label="确认换成新下载的">
      <strong>{names(items)} 换成新下载的版本？</strong>
      <p>新文件入库成功后，删除媒体库里的这 {files.length} 个旧文件，删除后不能恢复。入库失败时旧文件保持原样。</p>
      <ul>
        {files.map((f) => <li key={f}><code>{f}</code></li>)}
      </ul>
      <div className="actions">
        <button className="danger" disabled={disabled} onClick={onConfirm}>确认替换</button>
        <button disabled={disabled} onClick={onCancel}>取消</button>
      </div>
    </div>
  );
}

export function ConflictChoice({
  collection, row, chosen, disabled, settle,
}: {
  collection: string;
  row: ReportRow;
  /** 已经选过、还在等后台处理的选择。 */
  chosen: Choice | undefined;
  disabled: boolean;
  settle: Settle;
}) {
  const { data, error, loading } = useLoad<ConflictList>(
    `/collections/${collection}/conflicts?key=${encodeURIComponent(row.key)}`,
  );
  const [confirming, setConfirming] = useState(false);
  if (chosen) return <Notice>{chosenText[chosen]}</Notice>;
  const item = data?.items[0];
  if (!item)
    return (
      <Notice tone="warn">
        {error || (loading ? "正在对比两个文件…" : "文件刚刚有变化，正在重新检查。")}
      </Notice>
    );
  const { incoming, existing } = item;
  return (
    <div className="conflict">
      <Notice tone="warn">媒体库里已经有这一集的另一个版本，请选择留下哪个。</Notice>
      <table>
        <thead>
          <tr>
            <td />
            <th scope="col">新下载的</th>
            <th scope="col">媒体库里现有的</th>
          </tr>
        </thead>
        <tbody>
          <tr>
            <th scope="row">来源</th>
            <td>{origin(incoming)}</td>
            <td>{origin(existing)}{!existing.managed && "（不在片库记录里）"}</td>
          </tr>
          <tr><th scope="row">画面</th><td>{picture(incoming)}</td><td>{picture(existing)}</td></tr>
          <tr><th scope="row">帧率</th><td>{frameRate(incoming)}</td><td>{frameRate(existing)}</td></tr>
          <tr><th scope="row">大小</th><td>{bytes(incoming.size)}</td><td>{bytes(existing.size)}</td></tr>
          <tr>
            <th scope="row">音轨</th>
            <td>{audioText(incoming)}</td>
            <td>{audioText(existing)}</td>
          </tr>
          <tr>
            <th scope="row">字幕</th>
            <td>{subtitles(incoming)}</td>
            <td>{subtitles(existing)}</td>
          </tr>
          <tr>
            <th scope="row">文件</th>
            <td><code title={incoming.path}>{fileName(incoming.path)}</code></td>
            <td><code title={existing.path}>{fileName(existing.path)}</code></td>
          </tr>
        </tbody>
      </table>
      {item.replace_blocked && <p className="muted">不能替换：{item.replace_blocked}。</p>}
      {item.keep_blocked && item.keep_blocked !== item.replace_blocked && (
        <p className="muted">不能保留：{item.keep_blocked}。</p>
      )}
      {confirming ? (
        <ReplaceConfirm
          items={[item]}
          disabled={disabled}
          onCancel={() => setConfirming(false)}
          onConfirm={() => settle("replace_existing", [item])}
        />
      ) : (
        <div className="actions">
          <button disabled={disabled || !!item.replace_blocked} onClick={() => setConfirming(true)}>
            换成新下载的
          </button>
          <button disabled={disabled || !!item.keep_blocked} onClick={() => settle("keep_existing", [item])}>
            保留库里的
          </button>
        </div>
      )}
    </div>
  );
}

/** 好几集冲突时，在列表上面一次处理。先列出会动哪些文件，处理不了的集写明原因。 */
export function ConflictBatch({
  collection, count, disabled, settle,
}: {
  collection: string;
  count: number;
  disabled: boolean;
  settle: Settle;
}) {
  const [choice, setChoice] = useState<Choice | null>(null);
  const { data, error } = useLoad<ConflictList>(choice ? `/collections/${collection}/conflicts` : "");
  const reason = (i: Conflict) => (choice === "keep_existing" ? i.keep_blocked : i.replace_blocked);
  const ready = data?.items.filter((i) => !reason(i)) || [];
  const blocked = data?.items.filter(reason) || [];
  const confirm = () => {
    if (choice) settle(choice, ready);
    setChoice(null);
  };
  return (
    <div className="conflict-batch" role="group" aria-label="处理目标冲突">
      <div className="conflict-batch-line">
        <span>{count} 集在媒体库里已有其他版本</span>
        <button disabled={disabled} aria-pressed={choice === "replace_existing"}
          onClick={() => setChoice("replace_existing")}>全部换成新下载的</button>
        <button disabled={disabled} aria-pressed={choice === "keep_existing"}
          onClick={() => setChoice("keep_existing")}>全部保留库里的</button>
      </div>
      {choice && !data && <p className="muted">{error || "正在核对文件…"}</p>}
      {choice && blocked.map((i) => (
        <p className="muted" key={i.source_identity}>{names([i])} 需要单独处理：{reason(i)}。</p>
      ))}
      {choice && data && !ready.length && (
        <div className="actions">
          <span className="muted">没有可以一起处理的集。</span>
          <button onClick={() => setChoice(null)}>知道了</button>
        </div>
      )}
      {choice === "replace_existing" && ready.length > 0 && (
        <ReplaceConfirm items={ready} disabled={disabled} onCancel={() => setChoice(null)} onConfirm={confirm} />
      )}
      {choice === "keep_existing" && ready.length > 0 && (
        <div className="delete-confirm conflict-confirm" role="group" aria-label="确认保留库里的">
          <strong>{names(ready)} 保留媒体库里的版本？</strong>
          <p>现有文件原样登记到这张片单，新下载的对应文件不再入库。不删除任何文件。</p>
          <div className="actions">
            <button className="primary" disabled={disabled} onClick={confirm}>确认保留</button>
            <button disabled={disabled} onClick={() => setChoice(null)}>取消</button>
          </div>
        </div>
      )}
    </div>
  );
}

/** 选过以后到后台重新检查之间，记住每个文件（视频或字幕）的选择。 */
export function useConflictChoices(
  action: ReturnType<typeof useAction>,
  issueAction: (payload: IssueDecision) => Promise<void>,
) {
  const [chosen, setChosen] = useState<Record<string, Choice>>({});
  const settle: Settle = (choice, items) =>
    action.run(async () => {
      await issueAction({
        action: choice,
        conflicts: items.map(({ source_identity, existing_identity }) => ({
          source_identity, existing_identity,
        })),
      });
      const ids = items.map((i) => i.source_identity);
      setChosen((old) => ({ ...old, ...Object.fromEntries(ids.map((id) => [id, choice])) }));
      // 目录离线等情况会一直留着上次的报告：过一阵放开，可以重新选。
      setTimeout(
        () => setChosen((old) =>
          Object.fromEntries(Object.entries(old).filter(([id]) => !ids.includes(id)))),
        30_000,
      );
    });
  return { chosen, settle };
}
