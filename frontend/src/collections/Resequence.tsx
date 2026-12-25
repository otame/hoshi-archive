import { useState } from "react";
import { Notice } from "../components/ui";
import type { MappingUpdate } from "./useCollectionDetail";
import type {
  IssueDecision,
  ReportRow,
  ReportTransfer,
  ReportVideo,
  Target,
} from "../api/types";

// 片单的集序就是标准：从选的那一集起把这一季排完，再接后面的正片季；
// 从特别篇开始的只在特别篇里排。后端 media/decisions.py 的 sequence_from 是同一条规则。
export function sequenceFrom(targets: Target[], start: string): string[] {
  const numbered = targets
    .filter((t) => t.season != null && t.episode != null)
    .map((t) => ({ season: t.season as number, episode: t.episode as number, key: t.key }))
    .sort((a, b) => a.season - b.season || a.episode - b.episode);
  const first = numbered.find((t) => t.key === start);
  if (!first) return [];
  return numbered
    .filter(
      (t) =>
        (t.season > first.season ||
          (t.season === first.season && t.episode >= first.episode)) &&
        (t.season === first.season || first.season > 0),
    )
    .map((t) => t.key);
}

// 单独指定了集、忽略或当作花絮的文件不占顺序；被单独指定走的集也从顺序里让出来。
const IGNORE = "ignore";
const EXTRA = "extra";
const isKey = (pick: string) => !!pick && pick !== IGNORE && pick !== EXTRA;

const byName = (a: ReportVideo, b: ReportVideo) =>
  a.relative.localeCompare(b.relative, undefined, {
    numeric: true,
    sensitivity: "base",
  });

function keyNames(keys: string[]) {
  return keys.map((key) => (key === "movie" ? "正片" : key)).join("、");
}

function standing(video: ReportVideo, update: MappingUpdate | null) {
  if (update && !update.saving && update.files.has(video.asset_id)) {
    const { mappings, keys, extras, start } = update.payload;
    const chosen = mappings?.[video.asset_id] ?? keys;
    if (!chosen) return start ? "已保存，正在按顺序匹配…" : "正在恢复自动识别…";
    if (!chosen.length) return extras?.includes(video.asset_id) ? "已指定：花絮" : "已指定：忽略";
    return "已指定：" + keyNames(chosen);
  }
  if (video.mapping === "film") return "现在：另一部电影，还没决定收不收";
  if (video.extra) return video.mapping === "manual" ? "现在：花絮（手动指定）" : "现在：花絮（自动归入）";
  if (!video.keys.length)
    return video.mapping === "manual" ? "现在：已忽略" : "现在：没对上";
  return (
    "现在：" +
    keyNames(video.keys) +
    (video.mapping === "manual"
      ? "（手动指定）"
      : video.mapping === "arc_name" || video.mapping === "arc_title"
        ? "（按篇名预排）"
        : "")
  );
}

export default function Resequence({
  videos,
  transfers,
  targets,
  rows,
  disabled: busy,
  mapping,
  send,
}: {
  videos: ReportVideo[];
  transfers: ReportTransfer[];
  targets: Target[];
  rows: ReportRow[];
  disabled: boolean;
  mapping: MappingUpdate | null;
  send: (payload: IssueDecision) => void;
}) {
  const groups = new Map<string, ReportVideo[]>();
  for (const video of videos) {
    const id = video.transfer_id || "";
    groups.set(id, [...(groups.get(id) || []), video]);
  }
  const ids = [...groups.keys()];
  // 先摆出最需要处理的那个任务：没对上的文件最多的。
  const loose = (id: string) =>
    (groups.get(id) || []).filter((v) => !v.keys.length && v.mapping !== "manual").length;
  const suggested = ids.reduce(
    (best, id) => (loose(id) > loose(best) ? id : best),
    ids[0] || "",
  );
  const [picked, setPicked] = useState<string | null>(null),
    [skipped, setSkipped] = useState<string[]>([]),
    [picks, setPicks] = useState<Record<string, string>>({}),
    [joinedKeys, setJoined] = useState<string[] | null>(null),
    [chosenStart, setStart] = useState("");
  const transfer = picked != null && groups.has(picked) ? picked : suggested;
  const files = [...(groups.get(transfer) || [])].sort(byName);
  const updating = mapping?.payload.action === "resequence" &&
    files.some((v) => mapping.files.has(v.asset_id));
  const restoring = updating && mapping.payload.files && !mapping.payload.start;
  const disabled = busy || updating;
  const numbered = targets.filter((t) => t.season != null && t.episode != null);
  // 电影没有集可以排：逐个说明哪个是正片、哪些是花絮，没选的文件不动。
  const film = !numbered.length;
  const missing = new Set(rows.filter((r) => !r.downloaded).map((r) => r.key));
  // 手动指定过的文件先照存下来的样子摆出来，直到用户另选起始集。
  const saved = (v: ReportVideo) =>
    v.mapping !== "manual"
      ? ""
      : v.extra
        ? EXTRA
        : !v.keys.length
          ? IGNORE
          : v.keys.length === 1
            ? v.keys[0]
            : "";
  const touched = (v: ReportVideo) => (picks[v.asset_id] ?? saved(v)) !== saved(v);
  const selected = files.filter((v) => (film ? touched(v) : !skipped.includes(v.asset_id)));
  const start =
    chosenStart && numbered.some((t) => t.key === chosenStart)
      ? chosenStart
      : (numbered.find((t) => selected[0] && t.key === saved(selected[0])) ||
          numbered.find((t) => (t.season as number) > 0 && missing.has(t.key)) ||
          numbered.find((t) => (t.season as number) > 0) ||
          numbered[0])?.key || "";
  const pickOf = (v: ReportVideo) => {
    const own = picks[v.asset_id];
    if (own !== undefined) return own;
    return chosenStart && isKey(saved(v)) ? "" : saved(v);
  };
  const pinned = selected.map(pickOf).filter(isKey);
  const shared = [...new Set(pinned.filter((key, i) => pinned.indexOf(key) !== i))];
  // 用户说明是同一集连续几段的，按文件名顺序写成 pt1、pt2，不算重复。
  const joined = (joinedKeys ?? files.flatMap((v) => (v.part ? v.keys : []))).filter((key) => shared.includes(key));
  const repeated = shared.filter((key) => !joined.includes(key));
  const sequence = sequenceFrom(targets, start).filter((key) => !pinned.includes(key));
  const running = film ? [] : selected.filter((v) => !pickOf(v));
  const label = (t: Target) =>
    (t.key === "movie" ? "电影" : t.key) +
    (t.title && t.title !== t.key ? " · " + t.title : "");
  const labels = new Map(targets.map((t) => [t.key, label(t)]));
  // 每个选中的文件会对到哪一集；忽略的和后面没有集可排的都不在里面。
  const assigned = new Map<string, string>();
  for (const v of selected) {
    const pick = pickOf(v),
      key = pick || sequence[running.indexOf(v)];
    if (isKey(key)) assigned.set(v.asset_id, key);
  }
  const partOf = (v: ReportVideo) => {
    const key = assigned.get(v.asset_id);
    if (!key || !joined.includes(key)) return null;
    return selected.filter((x) => assigned.get(x.asset_id) === key).indexOf(v) + 1;
  };
  const overflow = running.length > sequence.length;
  const blocked = overflow || repeated.length > 0;
  const changed = selected.some(
    (v) =>
      v.mapping !== "manual" ||
      Boolean(v.extra) !== (pickOf(v) === EXTRA) ||
      (v.part || null) !== partOf(v) ||
      v.keys.join() !== (assigned.get(v.asset_id) || ""),
  );
  // 「不动」的文件还对着原来的集，和选中的撞上时两个都入不了库。
  const taken = new Set(assigned.values());
  const clashing = files.filter(
    (v) => !selected.includes(v) && v.keys.some((key) => taken.has(key)),
  );
  // 已经按原集号进了媒体库的文件：重排只管新对应，旧集号下的那份还在。
  const published = new Map(
    rows.filter((r) => r.published && r.relative).map((r) => [r.key, r.relative]),
  );
  const stale = selected.filter((v) =>
    v.keys.some(
      (key) => key !== assigned.get(v.asset_id) && published.get(key) === v.relative,
    ),
  );
  const manual = (film ? files : selected).filter((v) => v.mapping === "manual");
  const unmatched = film
    ? files.filter((v) => !v.keys.length && !v.mapping && !picks[v.asset_id])
    : [];
  const saveLabel = film && !selected.length
    ? "没有改动"
    : changed || !selected.length
      ? `保存这 ${selected.length} 个对应`
      : "已经是这个对应";

  if (!videos.length)
    return <p className="muted">还没有下载好的正片文件，下载完成后可以在这里重排。</p>;
  const name = (id: string) =>
    transfers.find((t) => t.id === id)?.title || (id ? "下载任务 " + id : "未归属任务的文件");
  return (
    <div className="reseq">
      <p className="muted">
        {film
          ? "说明下载里的哪个文件是正片、哪些是花絮。花絮整理到 Other 文件夹，忽略的不入库，没改的保持原样。"
          : "把一个下载任务里的文件按文件名顺序，依次对到片单里从某一集开始的连续几集。整包的集号和片单对不上时用它，比如文件从 01 数起，片单里却是第 29 集起。个别文件不按顺序时，在右边单独选集，不是正片的选「花絮」或「忽略」。"}
      </p>
      <div className="inline">
        <label>
          下载任务
          <select
            value={transfer}
            disabled={busy}
            onChange={(e) => {
              setPicked(e.target.value);
              setSkipped([]);
              setPicks({});
              setJoined(null);
            }}
          >
            {ids.map((id) => (
              <option key={id} value={id}>
                {name(id)}（{groups.get(id)?.length} 个文件）
              </option>
            ))}
          </select>
        </label>
        {!film && (
          <label>
            第一个文件对应
            <select disabled={disabled} value={start} onChange={(e) => setStart(e.target.value)}>
              {numbered.map((t) => (
                <option key={t.key} value={t.key}>
                  {label(t)}
                </option>
              ))}
            </select>
          </label>
        )}
        {unmatched.length > 1 && (
          <button
            disabled={disabled}
            onClick={() =>
              setPicks({
                ...picks,
                ...Object.fromEntries(unmatched.map((v) => [v.asset_id, EXTRA])),
              })
            }
          >
            没对上的 {unmatched.length} 个都当花絮
          </button>
        )}
      </div>
      <ul className="reseq-list" aria-label={film ? "下载里的视频" : "要重排的文件"}>
        {files.map((video) => {
          const key = assigned.get(video.asset_id);
          const included = film || !skipped.includes(video.asset_id);
          const pick = pickOf(video);
          return (
            <li key={video.asset_id} className={included ? "" : "is-skipped"}>
              <label>
                {!film && (
                  <input
                    type="checkbox"
                    disabled={disabled}
                    checked={included}
                    onChange={(e) =>
                      setSkipped(
                        e.target.checked
                          ? skipped.filter((id) => id !== video.asset_id)
                          : [...skipped, video.asset_id],
                      )
                    }
                  />
                )}
                <code>{video.relative}</code>
              </label>
              {included ? (
                <select
                  className="reseq-to"
                  aria-label={video.relative + (film ? " 的用途" : " 对应的集")}
                  disabled={disabled}
                  value={pick}
                  onChange={(e) =>
                    setPicks({ ...picks, [video.asset_id]: e.target.value })
                  }
                >
                  {!(film && saved(video)) && (
                    <option value="">
                      {film
                        ? "不改"
                        : pick
                          ? "按顺序排"
                          : key
                            ? "按顺序：" + labels.get(key)
                            : "按顺序：后面没有集了"}
                    </option>
                  )}
                  <option value={EXTRA}>花絮，放进 Other</option>
                  <option value={IGNORE}>忽略，不入库</option>
                  {targets.map((t) => (
                    <option key={t.key} value={t.key}>
                      {film ? "正片" : label(t)}
                    </option>
                  ))}
                </select>
              ) : (
                <span className="reseq-to">不动</span>
              )}
              <small className="muted">
                {partOf(video) ? `第 ${partOf(video)} 段 · ` : ""}{standing(video, mapping)}
              </small>
            </li>
          );
        })}
      </ul>
      {!film && overflow && (
        <Notice tone="warn">
          从 {start} 往后能排的只有 {sequence.length} 集，按顺序排的有 {running.length}{" "}
          个文件。换一个起始集，或者在多出来的文件右边单独选集、选「花絮」或「忽略」。
        </Notice>
      )}
      {repeated.length > 0 && (
        <Notice tone="warn">
          {film
            ? "正片只能有一个，其余的请改选「花絮」或「忽略」。"
            : repeated.join("、") +
              " 指定给了不止一个文件，一集只能留一个，其余的请改选别的集或「忽略」。"}
          {!film && (
            <button disabled={disabled} onClick={() => setJoined([...joined, ...repeated])}>
              它们是同一集的连续几段
            </button>
          )}
        </Notice>
      )}
      {!blocked && clashing.length > 0 && (
        <Notice tone="warn">
          {film
            ? "还有别的文件现在也是正片，保存后会撞在一起，入不了库。请给它选「花絮」或「忽略」。"
            : `有 ${clashing.length} 个不动的文件现在也对着选中文件的集，保存后会撞在一起，那一集入不了库。不要的文件请勾上并选「忽略」。`}
        </Notice>
      )}
      {!blocked && stale.length > 0 && (
        <Notice tone="warn">
          有 {stale.length}{" "}
          个文件已经按原来的集号进了媒体库。保存后按新的对应入库，原集号下的那份不会自动撤下，需要到媒体库里手动删除。
        </Notice>
      )}
      <div className="actions" aria-live="polite">
        <button
          className="primary"
          disabled={disabled || !selected.length || blocked || !changed}
          onClick={() =>
            send(
              running.length === selected.length
                ? {
                    action: "resequence",
                    files: selected.map((v) => v.asset_id),
                    start,
                  }
                : {
                    action: "resequence",
                    mappings: Object.fromEntries(
                      selected.map((v) => {
                        const key = assigned.get(v.asset_id);
                        return [v.asset_id, key ? [key] : []];
                      }),
                    ),
                    extras: selected
                      .filter((v) => pickOf(v) === EXTRA)
                      .map((v) => v.asset_id),
                    ...(joined.length && {
                      parts: Object.fromEntries(joined.map((key) => [
                        key,
                        selected.filter((v) => assigned.get(v.asset_id) === key).map((v) => v.asset_id),
                      ])),
                    }),
                  },
            )
          }
        >
          {updating && !restoring ? (mapping.saving ? "保存中…" : "已保存，正在匹配…") : saveLabel}
        </button>
        {manual.length > 0 && (
          <button
            disabled={disabled}
            onClick={() => {
              setPicks({});
              setJoined(null);
              send({
                action: "resequence",
                files: manual.map((v) => v.asset_id),
              });
            }}
          >
            {restoring ? "正在恢复自动识别…" : `恢复自动识别（${manual.length} 个）`}
          </button>
        )}
      </div>
    </div>
  );
}
