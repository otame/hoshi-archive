import { useState } from "react";
import { useLoad } from "../api/load";
import type { CollectionDetail, IssueDecision, OtherFilms, ReportRow } from "../api/types";
import { Notice } from "../components/ui";
import { duration } from "./extraKinds";
import { Film, type Received } from "./OtherFilm";
import type { MappingUpdate } from "./useCollectionDetail";

/** 电影片单只剩一个没对上的正片候选：摆出片名、年份、片长和来源，核对后一次确认。
 *  候选不止一个、或者像是拆开的分段时只说明情况，不给一键确认。 */
export function OnlyFilm({
  collection: c,
  rows,
  disabled: busy,
  mapping,
  changed,
  send,
}: {
  collection: CollectionDetail;
  rows: ReportRow[];
  disabled: boolean;
  mapping: MappingUpdate | null;
  changed: () => void;
  send: (payload: IssueDecision) => void;
}) {
  const [other, setOther] = useState(false);
  const [moved, setMoved] = useState<Received | null>(null);
  const videos = c.report?.videos || [];
  const settled = c.cancelled || c.state !== "active" ||
    rows.some((r) => r.downloaded) || videos.some((v) => v.keys.length > 0);
  const loose = settled ? [] : videos.filter((v) => !v.mapping && !v.extra);
  const { data, error } = useLoad<OtherFilms>(
    other && loose.length === 1 ? "/collections/" + c.id + "/films" : "",
  );
  if (moved)
    return (
      <Notice tone="ok">
        已收进《{moved.title}》，它会从同一个下载里取自己的正片。{" "}
        <a href={"#/collections/" + moved.id}>打开那张片单</a>
      </Notice>
    );
  if (!loose.length) return null;
  const parts = loose.filter((v) => v.segment);
  if (loose.length > 1 || parts.length)
    return (
      <section className="panel archive-scope" aria-label="确认电影正片">
        <b>{parts.length ? "正片像是拆成了几段" : `有 ${loose.length} 个文件可能是正片`}</b>
        <p className="muted">
          {parts.length
            ? `${parts.map((v) => v.relative.split("/").pop()).join("、")} 只是一部电影的一段，单独入库会缺内容。建议换一个完整的发行包；确定这一个就是全片时，再到「目标集」里手动指定。`
            : "请到「目标集 → 正片和花絮」里说明哪个是正片，其余的选花絮或忽略。"}
        </p>
      </section>
    );
  const video = loose[0];
  // 确认以后要等后台重新核对，期间不能再点一次。
  const updating = Boolean(mapping?.files.has(video.asset_id));
  const disabled = busy || updating;
  const film = data?.items.find((f) => f.asset_id === video.asset_id);
  const known = c.targets[0]?.runtime || c.work.runtime;
  const actual = video.duration_seconds;
  const apart = known && actual ? Math.abs(actual / 60 - known) > Math.max(5, known * 0.1) : false;
  const bonus = videos.filter((v) => v.extra).length;
  return (
    <section className="panel archive-scope" aria-label="确认电影正片">
      <b>这个下载里只有一个文件可能是正片，请核对</b>
      <dl className="only-film">
        <dt>片单里的电影</dt>
        <dd>
          《{c.work.title}》{c.work.year ? `（${c.work.year}）` : ""}
          {known ? ` · ${known} 分钟` : " · 元数据没有片长"}
        </dd>
        <dt>下载的文件</dt>
        <dd>
          <code>{video.relative}</code>
          {actual ? ` · ${duration(actual)}` : " · 读不出片长"}
        </dd>
      </dl>
      {apart && (
        <Notice tone="warn">片长差得比较多，可能是另一部电影、别的剪辑版或花絮，请确认后再选。</Notice>
      )}
      {bonus > 0 && <p className="muted">另有 {bonus} 个附加视频会放进 Other，不受这里影响。</p>}
      {!other && (
        <div className="scope-tools">
          <button
            className="primary"
            disabled={disabled}
            onClick={() =>
              send({ action: "resequence", mappings: { [video.asset_id]: ["movie"] }, extras: [] })
            }
          >
            {!updating ? "确认就是这部电影" : mapping?.saving ? "正在确认…" : "已确认，正在更新…"}
          </button>
          <button disabled={disabled} onClick={() => setOther(true)}>不是这部</button>
        </div>
      )}
      {other && (
        <>
          <Notice tone="error">{error}</Notice>
          {!film && !error && <p className="muted">{data ? "这个文件已经处理过，页面正在更新。" : "正在读取…"}</p>}
          {film && (
            <Film
              film={film}
              collection={c}
              disabled={disabled}
              send={send}
              received={(next) => {
                setMoved(next);
                changed();
              }}
            />
          )}
          <div className="scope-tools">
            <button onClick={() => setOther(false)}>返回核对</button>
          </div>
        </>
      )}
    </section>
  );
}
