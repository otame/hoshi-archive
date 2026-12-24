import React, { useState } from "react";
import { Notice, Pill } from "../components/ui";
import { api } from "../api/client";
import { useAction } from "../api/load";
import { Icon } from "../components/icons";
import type {
  CollectionDetail,
  EpisodeRelinkOverview,
  EpisodeRelinkResult,
  IssueDecision,
  ReportRow,
  SubtitleCandidate,
} from "../api/types";
import { AudioTracks } from "./AudioTracks";
import { ConflictChoice, type useConflictChoices } from "./ConflictChoice";
import { duration, extraKinds } from "./extraKinds";
import { BdStep, rowState, subtitleState, tierBadge } from "./detailParts";
import { SubtitleChoice, SubtitleOptions } from "./SubtitleChoice";
import { stageLabels } from "../components/readiness";

// 逐集状态里的一集：一行说这一集走到哪一步，点开看文件和字幕。
export function EpisodeRow({
  row: r,
  collection: c,
  later,
  webByKey,
  expand,
  setExpand: E,
  disabled,
  action,
  issueAction,
  conflicts,
}: {
  row: ReportRow;
  collection: CollectionDetail;
  later: Set<string>;
  webByKey: Map<string, ReportRow>;
  /** 展开着的那一集的集号，都收着时是空字符串。 */
  expand: string;
  setExpand: (key: string) => void;
  disabled: boolean;
  action: ReturnType<typeof useAction>;
  issueAction: (payload: IssueDecision) => Promise<void>;
  conflicts: ReturnType<typeof useConflictChoices>;
}) {
  const open = expand === r.key;
  const web = r.published ? undefined : webByKey.get(r.key);
  const sub = subtitleState(web || r);
  const state = later.has(r.key) && !web
    ? { label: "以后再收", tone: "muted" as const }
    : rowState(web || r);
  const seen = (c.readiness?.episodes || []).find(
    (e) => e.key === r.key,
  );
  // 这张片单没有收，Plex 里原本就有：不是缺片，也不用再下载。
  const had = seen?.stage === "library";
  return (
    <div className={"ep" + (open ? " is-open" : "")}>
      <button
        className="ep-row"
        aria-expanded={open}
        title={open ? "收起详情" : "查看详情"}
        onClick={() => E(open ? "" : r.key)}
      >
        <b className="ep-key">{r.key === "movie" ? "电影" : r.key}</b>
        <span className="ep-title">{r.title}</span>
        <span className="ep-states">
          {had ? (
            <Pill tone="ok">{stageLabels.library}</Pill>
          ) : web ? (
            <Pill tone="info">追更 {tierBadge(web) || "WEB"}</Pill>
          ) : (
            <>
              {tierBadge(r) && (
                <Pill tone={r.tier === "bdrip" || r.tier === "remux" ? "ok" : "info"}>
                  {tierBadge(r)}
                </Pill>
              )}
              {/* 已入库的一定下载过，不用再说一遍。 */}
              {!r.published && (
                <Pill tone={r.downloaded ? "ok" : "muted"}>
                  {r.downloaded ? "已下载" : "未下载"}
                </Pill>
              )}
            </>
          )}
          {!had && sub.label !== state.label && <Pill tone={sub.tone}>{sub.label}</Pill>}
          {!had && <Pill tone={state.tone}>{state.label}</Pill>}
          {web && <BdStep row={r} />}
          {seen?.stage === "plex" && <Pill tone="info">等 Plex 扫描</Pill>}
          {seen?.watched ? (
            <Pill tone="muted">已看</Pill>
          ) : seen && seen.progress > 0 ? (
            <Pill tone="muted">看到 {Math.round(seen.progress * 100)}%</Pill>
          ) : null}
        </span>
        <Icon name="down" size={16} />
      </button>
      {open && r.conflict && (
        <div className="ep-detail">
          <ConflictChoice
            key={r.source_identity + r.conflict}
            collection={c.id}
            row={r}
            chosen={conflicts.chosen[r.source_identity || ""]}
            disabled={disabled}
            settle={conflicts.settle}
          />
        </div>
      )}
      {open && !r.conflict && (
        <EpisodeDetail
          collection={c.id}
          sharedCandidates={c.report?.subtitle_candidates || undefined}
          row={r}
          web={web}
          had={had}
          canLeaveOut={
            c.work.kind === "tv" && c.targets.length > 1 && !had && !web &&
            !r.source && !r.destination && !r.downloaded && !r.published
          }
          disabled={disabled}
          action={action}
          issueAction={issueAction}
          conflicts={conflicts}
        />
      )}
    </div>
  );
}

// 点开一集看到的：下载文件和它在媒体库里的位置、用的字幕，还缺字幕时能做的几个决定。
function EpisodeDetail({
  collection,
  sharedCandidates,
  row: r,
  web,
  had,
  canLeaveOut,
  disabled,
  action,
  issueAction,
  conflicts,
}: {
  collection: string;
  sharedCandidates?: Record<string, SubtitleCandidate>;
  row: ReportRow;
  /** 这一集在库里还是追更的 WEB 版时，那一版的情况。 */
  web: ReportRow | undefined;
  /** 这张片单没有收，Plex 里原本就有。 */
  had: boolean;
  /** 还没有文件的剧集正片，可以标为不计入。 */
  canLeaveOut: boolean;
  disabled: boolean;
  action: ReturnType<typeof useAction>;
  issueAction: (payload: IssueDecision) => Promise<void>;
  conflicts: ReturnType<typeof useConflictChoices>;
}) {
  return (
    <div className="ep-detail">
      {/* 同名字幕的说明写在下面的对比里，不重复提示。 */}
      {r.issues?.filter((i) => !(i.code === "TARGET_CONFLICT" && r.subtitle_conflicts?.length)).map((i, n) => (
        <React.Fragment key={n}>
          <Notice tone="warn">{i.message}</Notice>
          {i.code === "MAPPING_CONFLICT" && (
            <ClashingFiles
              issue={i}
              disabled={disabled}
              send={(payload) => action.run(() => issueAction(payload))}
            />
          )}
        </React.Fragment>
      ))}
      {r.subtitle_conflicts?.map((s) => (
        <SubtitleChoice
          key={s.source_identity + s.existing_identity}
          conflict={s}
          chosen={conflicts.chosen[s.source_identity]}
          disabled={disabled}
          settle={conflicts.settle}
        />
      ))}
      <dl>
        {r.source && (
          <>
            <dt>下载文件</dt>
            <dd>
              <code>{r.source}</code>
            </dd>
          </>
        )}
        {r.destination && (
          <>
            <dt>媒体库</dt>
            <dd>
              <code>{r.destination}</code>
            </dd>
          </>
        )}
        {web?.destination && (
          <>
            <dt>追更 WEB 版</dt>
            <dd>
              <code>{web.destination}</code>
            </dd>
          </>
        )}
        {r.external_audio?.map((name: string) => (
          <React.Fragment key={name}>
            <dt>外挂音频</dt>
            <dd>
              <code>{name}</code>
            </dd>
          </React.Fragment>
        ))}
        {r.audio_mux && (
          <>
            <dt>音轨</dt>
            <dd>
              已合入 {r.audio_mux.added} 条音轨，默认播放第 {r.audio_mux.track} 条音轨（{r.audio_mux.channels} 声道）。
            </dd>
          </>
        )}
        {!!r.parts?.length && (
          <>
            <dt>分段</dt>
            <dd>
              {r.parts.map((p, i) => (
                <div key={p.name}>
                  第 {i + 1} 段 <code>{p.relative || p.name}</code>{" "}
                  <small className="muted">
                    {[p.duration ? "片长 " + duration(p.duration) : "", p.subtitle ? "字幕 " + p.subtitle : p.satisfied ? "已有字幕" : "缺字幕"]
                      .filter(Boolean).join(" · ")}
                  </small>
                </div>
              ))}
              {r.key === "movie" && "在「字幕」页给各段配字幕"}
            </dd>
          </>
        )}
        {r.subtitle && (
          <>
            <dt>字幕</dt>
            <dd>
              {r.subtitle.label ||
                r.subtitle.name ||
                r.subtitle.id}
            </dd>
          </>
        )}
      </dl>
      {!r.source &&
        !r.destination &&
        !r.issues?.length && (
          <p className="muted">
            {had
              ? "Plex 里已经有这一集，这张片单没有收，也不会改动它。"
              : "还没有对应这一集的文件。"}
          </p>
        )}
      {canLeaveOut && (
        <div className="actions">
          <button
            disabled={disabled}
            title="元数据站多列了、实际没有播出的集。之后可以在逐集状态下面加回来"
            onClick={() => action.run(() => issueAction({ action: "leave_out", key: r.key }))}
          >
            没有这一集，不计入片单
          </button>
        </div>
      )}
      {(r.source || r.destination) && (
        <>
          {!!r.audio_unmarked && (
            <p className="muted">有 {r.audio_unmarked} 条音轨没标语言，播放器可能显示成别的语言。</p>
          )}
          <AudioTracks collection={collection} episode={r.key} disabled={disabled} />
        </>
      )}
      <SubtitleOptions
        collectionId={collection}
        row={r}
        sharedCandidates={sharedCandidates}
        disabled={disabled}
        pick={(candidate_id, language) =>
          action.run(() =>
            issueAction({ action: "subtitle", key: r.key, candidate_id, ...(language ? { language } : {}) }),
          )
        }
      />
      <EpisodeRelink
        collection={collection}
        episodeKey={r.key}
        disabled={disabled}
        onRelinked={() => {
          window.dispatchEvent(new Event("plex-library-changed"));
        }}
      />
      {!r.subtitle_satisfied && r.downloaded && (
        <div className="actions">
          <button
            disabled={disabled}
            onClick={() =>
              action.run(() =>
                issueAction({
                  action: "waive",
                  key: r.key,
                }),
              )
            }
          >
            不再为此集补字幕
          </button>
          <button
            disabled={disabled}
            onClick={() =>
              action.run(() =>
                issueAction({
                  action: "hard_sub",
                  key: r.key,
                  source_identity: r.source_identity,
                }),
              )
            }
          >
            确认含目标硬字幕
          </button>
        </div>
      )}
    </div>
  );
}

/** H18：更换容器或手动换片后按集重新关联新成品，先核对差异并单独确认画面字幕。 */
function EpisodeRelink({
  collection,
  episodeKey,
  disabled,
  onRelinked,
}: {
  collection: string;
  episodeKey: string;
  disabled: boolean;
  onRelinked: () => void;
}) {
  const [data, setData] = useState<EpisodeRelinkOverview | null>(null);
  const [picked, setPicked] = useState("");
  const [confirmSame, setConfirmSame] = useState(false);
  const [confirmHardsub, setConfirmHardsub] = useState(false);
  const [doneMsg, setDoneMsg] = useState("");
  const action = useAction();

  async function inspect() {
    setDoneMsg("");
    const res = await api<EpisodeRelinkOverview>(
      `/collections/${collection}/episodes/${encodeURIComponent(episodeKey)}/relink`,
    );
    setData(res);
    setPicked(res.candidates.length === 1 ? res.candidates[0].path : "");
    setConfirmSame(false);
    setConfirmHardsub(false);
  }

  return (
    <details
      onToggle={(e) => {
        if ((e.currentTarget as HTMLDetailsElement).open && !data) {
          void action.run(inspect);
        }
      }}
    >
      <summary>按集重新关联成品（更换容器）</summary>
      <div className="relink-box">
        <Notice tone="error">{action.message}</Notice>
        {doneMsg && <Notice tone="ok">{doneMsg}</Notice>}
        {data && (
          <>
            <p className="muted">{data.message}</p>
            <dl>
              <dt>原登记路径</dt>
              <dd>
                <code>{data.current.path || "无"}</code>
                {data.current.path && (
                  <small className="muted">
                    {" "}
                    · {data.current.exists ? "文件仍在" : "文件已不在原路径"}
                    {data.current.resolution ? ` · ${data.current.resolution}` : ""}
                    {data.current.duration != null ? ` · ${duration(data.current.duration)}` : ""}
                    {data.current.audio.length ? ` · 音轨 ${data.current.audio.join("、")}` : ""}
                  </small>
                )}
              </dd>
            </dl>
            {data.candidates.length > 0 && (
              <ul className="relink-candidates" aria-label="可重新关联的成品候选">
                {data.candidates.map((cand) => (
                  <li key={cand.path}>
                    <label>
                      <input
                        type="radio"
                        name={`relink-${collection}-${episodeKey}`}
                        checked={picked === cand.path}
                        disabled={disabled || action.busy}
                        onChange={() => setPicked(cand.path)}
                      />
                      <code>{cand.path}</code>
                    </label>
                    <small className="muted">
                      {[
                        cand.container ? cand.container.toUpperCase() : "",
                        cand.resolution,
                        cand.duration != null ? duration(cand.duration) : "",
                        cand.audio.length ? "音轨：" + cand.audio.join("、") : "",
                        cand.subtitles.length ? "内封字幕：" + cand.subtitles.join("、") : "无内封字幕",
                        cand.via_plex ? "Plex 可见" : "",
                      ]
                        .filter(Boolean)
                        .join(" · ")}
                    </small>
                  </li>
                ))}
              </ul>
            )}
            {data.candidates.length > 0 && (
              <div className="relink-confirm">
                <label>
                  <input
                    type="checkbox"
                    checked={confirmSame}
                    disabled={disabled || action.busy}
                    onChange={(e) => setConfirmSame(e.target.checked)}
                  />
                  <span>确认同作品、同集号且与本集内容一致（多个候选时会保留其余文件）</span>
                </label>
                <label>
                  <input
                    type="checkbox"
                    checked={confirmHardsub}
                    disabled={disabled || action.busy}
                    onChange={(e) => setConfirmHardsub(e.target.checked)}
                  />
                  <span>单独确认此新成品带有画面字幕（硬字幕）</span>
                </label>
                <div className="actions">
                  <button
                    type="button"
                    className="primary"
                    disabled={disabled || action.busy || !picked || !confirmSame}
                    onClick={() =>
                      action.run(async () => {
                        const res = await api<EpisodeRelinkResult>(
                          `/collections/${collection}/episodes/${encodeURIComponent(episodeKey)}/relink`,
                          "POST",
                          {
                            path: picked,
                            confirm_same_content: confirmSame,
                            confirm_hardsub: confirmHardsub,
                          },
                        );
                        setDoneMsg(res.message);
                        onRelinked();
                      })
                    }
                  >
                    确认更新登记
                  </button>
                  <button
                    type="button"
                    className="quiet"
                    disabled={disabled || action.busy}
                    onClick={() => action.run(inspect)}
                  >
                    重新检查候选
                  </button>
                </div>
              </div>
            )}
          </>
        )}
      </div>
    </details>
  );
}

// 几个文件抢同一集：把各自的目录、类别、片长和片长相近的特别篇摆出来，直接决定哪个不是这一集。
function ClashingFiles({
  issue,
  disabled,
  send,
}: {
  issue: NonNullable<ReportRow["issues"]>[number];
  disabled: boolean;
  send: (payload: IssueDecision) => void;
}) {
  const settle = (id: string, keys: string[], extra = false) =>
    send({ action: "resequence", mappings: { [id]: keys }, extras: extra ? [id] : [] });
  // 老 DVD 常把一集拆成两个文件：按文件名顺序当作连续的几段，入库时写成 pt1、pt2。
  const key = issue.key;
  const parts = (issue.assets || [])
    .slice()
    .sort((a, b) => a.relative.localeCompare(b.relative, undefined, { numeric: true, sensitivity: "base" }))
    .flatMap((a) => (a.asset_id ? [a.asset_id] : []));
  const joinable = !!key && key !== "movie" && parts.length > 1 && parts.length === issue.assets?.length;
  return (
    <>
    {joinable && (
      <div className="inline">
        <button
          disabled={disabled}
          onClick={() => send({
            action: "resequence",
            mappings: Object.fromEntries(parts.map((id) => [id, [key]])),
            extras: [],
            parts: { [key]: parts },
          })}
        >
          这些是同一集的连续 {parts.length} 段
        </button>
        <small className="muted">按文件名顺序写成 pt1、pt2，一起入库；只是不同版本时不要选</small>
      </div>
    )}
    <ul className="clash-files" aria-label="对应同一集的文件">
      {issue.assets?.map((a) => {
        const at = a.relative.lastIndexOf("/");
        const id = a.asset_id;
        return (
          <li key={id || a.relative}>
            <code>{a.relative.slice(at + 1)}</code>
            <small className="muted">
              {[
                at > 0 ? "目录 " + a.relative.slice(0, at) : "",
                a.kind ? "看起来是" + extraKinds[a.kind] : "",
                a.duration_seconds ? "片长 " + duration(a.duration_seconds) : "",
                a.specials?.length ? "片长与 " + a.specials.join("、") + " 相近" : "",
              ].filter(Boolean).join(" · ")}
            </small>
            {id && (
              <div className="actions">
                {a.specials?.map((key) => (
                  <button key={key} disabled={disabled} onClick={() => settle(id, [key])}>
                    改成 {key}
                  </button>
                ))}
                <button disabled={disabled} onClick={() => settle(id, [], true)}>放进 Other</button>
                <button disabled={disabled} onClick={() => settle(id, [])}>忽略</button>
              </div>
            )}
          </li>
        );
      })}
    </ul>
    </>
  );
}
