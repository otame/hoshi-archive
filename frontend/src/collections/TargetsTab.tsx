import { Notice } from "../components/ui";
import type { useAction } from "../api/load";
import type { CollectionDetail, IssueDecision, ReportRow } from "../api/types";
import { ArcMappingList } from "./ArcMappings";
import { ConflictBatch, useConflictChoices } from "./ConflictChoice";
import { EpisodeRow } from "./EpisodeRow";
import { MediaCheckPanel, useMediaCheck } from "./MediaCheck";
import { SubtitleBatch } from "./SubtitleChoice";
import { MappingFix } from "./MappingFix";
import type { MappingUpdate } from "./useCollectionDetail";

// 「目标集」标签页：逐集状态，下面折叠着修正文件对应和附属文件。
// 展开的是哪一集、映射表单里填的内容由片单页拿着：切到别的标签页这里整块卸掉，切回来要还在。
export function TargetsTab({
  collection: c,
  rows,
  later,
  webByKey,
  unassigned,
  disabled,
  action,
  issueAction,
  mapping,
  open: B,
  openSubtitleOnly,
  expand,
  setExpand,
  rel,
  setRel,
  mapKeys,
  setMapKeys,
}: {
  collection: CollectionDetail;
  rows: ReportRow[];
  /** 这一季后面单独播出、还没开始收的那几集。 */
  later: Set<string>;
  /** 库里还是追更 WEB 版的集，按集号找。 */
  webByKey: Map<string, ReportRow>;
  /** 整包里还没对上集的文件，在上面的整理范围里核对。 */
  unassigned: string[];
  disabled: boolean;
  action: ReturnType<typeof useAction>;
  issueAction: (payload: IssueDecision) => Promise<void>;
  mapping: MappingUpdate | null;
  open: (tab: string) => void;
  openSubtitleOnly: () => void;
  expand: string;
  setExpand: (key: string) => void;
  rel: string;
  setRel: (relative: string) => void;
  mapKeys: string;
  setMapKeys: (keys: string) => void;
}) {
  const report = c.report || {};
  const conflicts = useConflictChoices(action, issueAction);
  const mediaCheck = useMediaCheck(c.id);
  const hasLocalFiles = rows.some((r) => Boolean(r.published || r.downloaded));
  const undecided = rows.filter((r) => r.conflict && !conflicts.chosen[r.source_identity || ""]);
  const sameName = rows.filter((r) =>
    r.subtitle_conflicts?.some((s) => !conflicts.chosen[s.source_identity]));
  // 一批文件都对不上，多半是整包编号不同：先给整包重排，不用逐集点开改。
  const clashing = c.work.kind === "tv"
    ? rows.filter((r) => r.status === "mapping_conflict" || r.status === "mapping_required").length +
      (report.issues || []).filter((i) => !i.key && i.code === "MAPPING_REQUIRED").length
    : 0;
  const resequence = () => {
    const form = document.getElementById("mapping-fix") as HTMLDetailsElement | null;
    if (!form) return;
    form.open = true;
    form.scrollIntoView({ block: "start" });
  };
  // Plex 里原本就有的集不用再选片源。
  const had = new Set(c.readiness?.episodes?.filter((e) => e.stage === "library").map((e) => e.key));
  return (
    <section className="panel">
      <div className="sectionline">
        <h2>逐集状态</h2>
        <div className="actions">
          {hasLocalFiles && (
            <button
              disabled={disabled || mediaCheck.busyKey !== null}
              onClick={() => mediaCheck.run("light")}
            >
              {mediaCheck.busyKey === "light" ? "正在轻量检查…" : "轻量媒体检查"}
            </button>
          )}
          <button
            type="button"
            className="quiet"
            disabled={disabled}
            onClick={openSubtitleOnly}
          >
            只补单集 / S00 字幕
          </button>
          <button
            className={rows.some((r) => !r.downloaded && !later.has(r.key) && !had.has(r.key)) ? "primary" : ""}
            disabled={disabled}
            onClick={() => B("releases")}
          >
            选择片源 →
          </button>
        </div>
      </div>
      <MediaCheckPanel state={mediaCheck} disabled={disabled} />
      {unassigned.length > 0 && <button onClick={() =>
        document.getElementById("archive-scope")?.scrollIntoView({ block: "center" })}>
        核对 {unassigned.length} 个未匹配文件，可跨季指定特别篇 ↑
      </button>}
      {clashing > 2 && !c.mapping_progress?.updating && (
        <Notice tone="warn">
          <span className="clash-batch">
            {clashing} 处集号有冲突或没对上。如果是整包的编号不一样，可以按顺序一次排好，不用逐个改。
            <button disabled={disabled} onClick={resequence}>整包按顺序排</button>
          </span>
        </Notice>
      )}
      {report.issues
        ?.filter((i) => !i.key && i.code !== "OTHER_FILM" && !(i.asset_id && unassigned.includes(i.asset_id)
          && (i.code === "MAPPING_REQUIRED" || i.code === "MAPPING_CONFLICT")))
        .map((i) => (
          <Notice key={i.id} tone="warn">
            {i.message || i.code}
            {i.relative && " · " + i.relative}
            {i.code === "MAPPING_REQUIRED" && i.relative &&
              c.targets.some((t) => t.season === 0) && (
                <div className="inline">
                  <label>特别篇对应集号
                    <select value="" disabled={disabled}
                      onChange={(e) => {
                        const key = e.target.value;
                        if (key) action.run(() => issueAction({
                          action: "map", relative: i.asset_id || i.relative, keys: [key],
                        }));
                      }}>
                      <option value="">核对后指定…</option>
                      {c.targets.filter((t) => t.season === 0).map((t) =>
                        <option key={t.key} value={t.key}>{t.key} · {t.title}</option>)}
                    </select>
                  </label>
                </div>
              )}
          </Notice>
        ))}
      {undecided.length > 1 && (
        <ConflictBatch collection={c.id} count={undecided.length} disabled={disabled}
          settle={conflicts.settle} />
      )}
      {sameName.length > 1 && (
        <SubtitleBatch rows={sameName} disabled={disabled} settle={conflicts.settle} />
      )}
      {report.arc_mappings && report.arc_mappings.length > 0 && (
        <ArcMappingList arcs={report.arc_mappings} compact />
      )}
      <div className="ep-list">
        {rows.map((r) => (
          <EpisodeRow
            key={r.key}
            row={r}
            collection={c}
            later={later}
            webByKey={webByKey}
            expand={expand}
            setExpand={setExpand}
            disabled={disabled}
            action={action}
            issueAction={issueAction}
            conflicts={conflicts}
          />
        ))}
      </div>
      <LeftOut collection={c} disabled={disabled}
        restore={(key) => action.run(() => issueAction({ action: "restore", key }))} />
      <MappingFix
        collection={c}
        rows={rows}
        disabled={disabled}
        issueAction={issueAction}
        mapping={mapping}
        rel={rel}
        setRel={setRel}
        mapKeys={mapKeys}
        setMapKeys={setMapKeys}
      />
      {report.extras && report.extras.length > 0 && (
        <details>
          <summary>附属文件（{report.extras.length}）</summary>
          {report.extras.map((x, i) => (
            <div className="pathrow" key={i}>
              <code>{x.relative}</code>
              <small>
                {{ extra: "附加视频", auxiliary: "附属文件" }[
                  String(x.type)
                ] || x.type}
                {x.destination &&
                  " · " + (x.published ? "已整理" : "待整理") + "　" + x.destination}
              </small>
            </div>
          ))}
        </details>
      )}
    </section>
  );
}

type LeftOutEntry = { target?: { title?: string | null }; by?: string };

// 移出目标集的集：元数据站多列的占位集，或者自己标的。随时可以加回来。
function LeftOut({
  collection: c,
  disabled,
  restore,
}: {
  collection: CollectionDetail;
  disabled: boolean;
  restore: (key: string) => void;
}) {
  const entries = Object.entries((c.decisions?.uncounted || {}) as Record<string, LeftOutEntry>);
  if (!entries.length) return null;
  return (
    <ul className="left-out" aria-label="不计入片单的集">
      {entries.sort(([a], [b]) => a.localeCompare(b)).map(([key, entry]) => (
        <li key={key}>
          <b className="ep-key">{key}</b>
          <span className="muted">
            {entry.by === "auto"
              ? "不计入：TMDB 标出的季终已经播出，这一集没有播出日期"
              : "已标为不计入"}
          </span>
          <button className="textbtn" disabled={disabled} aria-label={`重新计入 ${key}`}
            onClick={() => restore(key)}>
            重新计入
          </button>
        </li>
      ))}
    </ul>
  );
}
