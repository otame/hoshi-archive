import { useState } from "react";
import { api } from "../api/client";
import { useAction, useLoad } from "../api/load";
import { Notice, Pill } from "../components/ui";
import type {
  ArchiveExpansion,
  ArchiveOptions,
  CollectionDetail,
  IssueDecision,
  MediaReviewOverview,
  SpecialCandidate,
  SpecialTargetOption,
  Target,
  VolumeCandidate,
  VolumeConfirm,
  VolumeConfirmResult,
  VolumeTransferGroup,
} from "../api/types";

const CHECK_LABELS: Record<"match" | "none" | "mismatch", string> = {
  match: "相符",
  none: "未提供",
  mismatch: "不符",
};

function checkTone(state: "match" | "none" | "mismatch") {
  return state === "match" ? "ok" : state === "mismatch" ? "warn" : "muted";
}

function rangeLabel(keys: string[]) {
  if (!keys.length) return "";
  return keys.length === 1 ? keys[0] : `${keys[0]}–${keys[keys.length - 1]}`;
}

function consecutiveRange(targets: Target[], startKey: string, count: number): string[] {
  const regular = targets
    .filter((t) => t.season != null && t.season > 0 && t.episode != null)
    .sort((a, b) => (a.season as number) - (b.season as number) || (a.episode as number) - (b.episode as number));
  const idx = regular.findIndex((t) => t.key === startKey);
  if (idx < 0 || count < 1) return [];
  const slice = regular.slice(idx, idx + count);
  if (slice.length !== count) return [];
  const s = slice[0].season as number;
  const first = slice[0].episode as number;
  const valid = slice.every((t, i) => t.season === s && t.episode === first + i);
  return valid ? slice.map((t) => t.key) : [];
}

function VolumeGroupCard({
  cid,
  group,
  targets,
  disabled,
  changed,
}: {
  cid: string;
  group: VolumeTransferGroup;
  targets: Target[];
  disabled: boolean;
  changed: () => void;
}) {
  const action = useAction();
  const regular = targets
    .filter((t) => t.season != null && t.season > 0 && t.episode != null)
    .sort((a, b) => (a.season as number) - (b.season as number) || (a.episode as number) - (b.episode as number));
  const [checked, setChecked] = useState<Record<string, boolean>>(() =>
    Object.fromEntries(group.items.map((item) => [item.asset_id, item.status === "ready"])),
  );
  const [starts, setStarts] = useState<Record<string, string>>({});
  const [counts, setCounts] = useState<Record<string, number>>({});
  const [doneMsg, setDoneMsg] = useState("");

  function resolvedKeys(item: VolumeCandidate): string[] {
    if (item.status === "fixed") return item.keys;
    const customStart = starts[item.asset_id];
    const customCount = counts[item.asset_id] ?? item.episode_count ?? 1;
    if (customStart) {
      return consecutiveRange(regular, customStart, customCount);
    }
    return item.status === "ready" ? item.keys : [];
  }

  const chosenEntries = group.items
    .filter((item) => item.status !== "fixed" && checked[item.asset_id])
    .map((item) => [item.asset_id, resolvedKeys(item)] as const)
    .filter(([, ks]) => ks.length > 0);
  const allChosenKeys = chosenEntries.flatMap(([, ks]) => ks);
  const duplicateKeys = [
    ...new Set(allChosenKeys.filter((k, i) => allChosenKeys.indexOf(k) !== i)),
  ];

  const submitBatch = () =>
    action.run(async () => {
      const body: VolumeConfirm = {
        mappings: Object.fromEntries(chosenEntries),
      };
      const res = await api<VolumeConfirmResult>(
        `/collections/${encodeURIComponent(cid)}/media-review/volumes`,
        "POST",
        body,
      );
      setDoneMsg(`已批量确认 ${res.confirmed} 卷（共 ${res.episodes} 集），正在重新整理…`);
      changed();
    });

  return (
    <div className="review-group">
      <div className="sectionline">
        <div>
          <strong>{group.title}</strong>
          <small className="muted">
            {" "}
            · {group.items.length} 卷（{group.ready_count} 卷已生成章节候选）
          </small>
        </div>
        <button
          type="button"
          className="primary"
          disabled={disabled || action.busy || !chosenEntries.length || duplicateKeys.length > 0}
          onClick={submitBatch}
        >
          {action.busy
            ? "确认中…"
            : `批量确认所选（${chosenEntries.length} 卷 · ${allChosenKeys.length} 集）`}
        </button>
      </div>
      {duplicateKeys.length > 0 && (
        <Notice tone="warn">
          多卷选择了重复的集号（{duplicateKeys.slice(0, 6).join("、")}），请调整起始集后再确认。
        </Notice>
      )}
      <Notice tone="ok">{doneMsg}</Notice>
      <Notice tone="error">{action.message}</Notice>
      <ul className="review-list" aria-label="合并视频章节预排列表">
        {group.items.map((item) => {
          const keys = resolvedKeys(item);
          const canCheck = item.status !== "fixed";
          const manualCount = counts[item.asset_id] ?? item.episode_count ?? 1;
          const manualStart = starts[item.asset_id] ?? (item.keys[0] || "");
          return (
            <li key={item.asset_id} className={`review-item is-${item.status}`}>
              <div className="review-item-head">
                <label>
                  {canCheck && (
                    <input
                      type="checkbox"
                      disabled={disabled || action.busy || !keys.length}
                      checked={Boolean(checked[item.asset_id]) && keys.length > 0}
                      onChange={(e) =>
                        setChecked({ ...checked, [item.asset_id]: e.target.checked })
                      }
                    />
                  )}
                  <code>{item.relative}</code>
                </label>
                <div className="review-pills">
                  {item.volume_number != null && <Pill tone="muted">第 {item.volume_number} 卷</Pill>}
                  {item.duration_clock && <Pill tone="muted">{item.duration_clock}</Pill>}
                  {item.status === "ready" && (
                    <Pill tone={item.sure ? "ok" : "info"}>
                      预排 {rangeLabel(keys)}（{keys.length} 集）
                    </Pill>
                  )}
                  {item.status === "position" && (
                    <Pill tone="warn">
                      待选起始集（检测到 {item.episode_count} 集）
                    </Pill>
                  )}
                  {item.status === "pending" && <Pill tone="warn">待核</Pill>}
                  {item.status === "fixed" && (
                    <Pill tone="ok">已指定 {rangeLabel(item.keys)}</Pill>
                  )}
                </div>
              </div>
              <div className="review-item-meta">
                {item.basis && <span>依据：{item.basis}</span>}
                {item.status === "ready" && !item.sure && (
                  <span className="muted">片单缺少单集片长，请核对章节后再确认</span>
                )}
                {item.reason && <span className="review-reason">{item.reason}</span>}
              </div>
              {canCheck && (item.status === "position" || item.status === "pending") && regular.length > 0 && (
                <div className="inline review-manual">
                  <label>
                    起始集
                    <select
                      aria-label={item.relative + " 起始集"}
                      disabled={disabled || action.busy}
                      value={manualStart}
                      onChange={(e) => {
                        const nextStart = e.target.value;
                        setStarts({ ...starts, [item.asset_id]: nextStart });
                        if (nextStart) {
                          setChecked({ ...checked, [item.asset_id]: true });
                        }
                      }}
                    >
                      <option value="">手动选择起始集…</option>
                      {regular.map((t) => (
                        <option key={t.key} value={t.key}>
                          {t.key}
                          {t.title ? " · " + t.title : ""}
                        </option>
                      ))}
                    </select>
                  </label>
                  {item.status === "pending" && (
                    <label>
                      集数
                      <input
                        type="number"
                        min={1}
                        max={regular.length}
                        aria-label={item.relative + " 包含集数"}
                        disabled={disabled || action.busy}
                        value={manualCount}
                        onChange={(e) =>
                          setCounts({
                            ...counts,
                            [item.asset_id]: Math.max(1, Number(e.target.value) || 1),
                          })
                        }
                      />
                    </label>
                  )}
                  {manualStart && keys.length > 0 && (
                    <small className="muted">将映射为：{rangeLabel(keys)}（{keys.length} 集）</small>
                  )}
                  {manualStart && keys.length === 0 && (
                    <small className="review-reason">从所选起始集往后连续集数不足</small>
                  )}
                </div>
              )}
              {item.chapters.length > 0 && (
                <details className="review-chapters">
                  <summary>章节预览（{item.chapters.length} 章）</summary>
                  <ul>
                    {item.chapters.slice(0, 40).map((ch, idx) => (
                      <li key={`${ch.start}-${idx}`}>
                        <code>{ch.clock}</code>
                        <span>{ch.title || `第 ${idx + 1} 章`}</span>
                      </li>
                    ))}
                  </ul>
                </details>
              )}
            </li>
          );
        })}
      </ul>
    </div>
  );
}

function SpecialReviewCard({
  cid,
  item,
  s00Targets,
  inCollectionKeys,
  disabled,
  issueAction,
  changed,
}: {
  cid: string;
  item: SpecialCandidate;
  s00Targets: SpecialTargetOption[];
  inCollectionKeys: Set<string>;
  disabled: boolean;
  issueAction: (payload: IssueDecision) => Promise<void>;
  changed: () => void;
}) {
  const action = useAction();
  const initialPick =
    item.suggested_key &&
    !s00Targets.find((t) => t.key === item.suggested_key)?.occupied
      ? item.suggested_key
      : "";
  const [pick, setPick] = useState(initialPick);

  const confirm = () =>
    action.run(async () => {
      if (!pick) return;
      if (pick === "extra" || pick === "ignore" || !inCollectionKeys.has(pick)) {
        const opts = await api<ArchiveOptions>(`/collections/${encodeURIComponent(cid)}/archive-scope`);
        const body: ArchiveExpansion = {
          token: opts.token,
          seasons: [],
          review: { [item.asset_id]: pick },
        };
        await api(`/collections/${encodeURIComponent(cid)}/archive-scope`, "POST", body);
      } else {
        await issueAction({
          action: "map",
          relative: item.asset_id,
          keys: [pick],
        });
      }
      changed();
    });

  return (
    <li className="review-item is-pending">
      <div className="review-item-head">
        <code>{item.relative}</code>
        <div className="review-pills">
          <Pill tone="warn">待核</Pill>
          {item.duration_clock && <Pill tone="muted">{item.duration_clock}</Pill>}
          {item.detected_date && <Pill tone="muted">{item.detected_date}</Pill>}
          {item.suggested_key && <Pill tone="info">建议 {item.suggested_key}</Pill>}
        </div>
      </div>
      <div className="review-checks">
        <Pill tone={checkTone(item.checks.title)}>标题：{CHECK_LABELS[item.checks.title]}</Pill>
        <Pill tone={checkTone(item.checks.date)}>播出日期：{CHECK_LABELS[item.checks.date]}</Pill>
        <Pill tone={checkTone(item.checks.runtime)}>片长：{CHECK_LABELS[item.checks.runtime]}</Pill>
      </div>
      <div className="review-item-meta">
        {item.basis && <span>依据：{item.basis}</span>}
        {item.reason && <span className="review-reason">{item.reason}</span>}
      </div>
      <div className="inline review-manual">
        <select
          aria-label={item.relative + " 特别篇目标"}
          disabled={disabled || action.busy}
          value={pick}
          onChange={(e) => setPick(e.target.value)}
        >
          <option value="">保持待核…</option>
          <option value="extra">作为附属视频 · Other</option>
          <option value="ignore">忽略，不入库</option>
          {s00Targets.map((t) => (
            <option key={t.key} value={t.key} disabled={t.occupied}>
              {t.key} · {t.title}
              {t.date ? ` · ${t.date}` : ""}
              {t.runtime ? ` · ${t.runtime} 分钟` : ""}
              {t.occupied ? "（已有文件）" : ""}
            </option>
          ))}
        </select>
        <button
          type="button"
          className="primary"
          disabled={disabled || action.busy || !pick}
          onClick={confirm}
        >
          {action.busy ? "保存中…" : "确认特别篇"}
        </button>
      </div>
      <Notice tone="error">{action.message}</Notice>
    </li>
  );
}

export function VolumeReview({
  collection: c,
  disabled,
  issueAction,
  changed,
}: {
  collection: CollectionDetail;
  disabled: boolean;
  issueAction: (payload: IssueDecision) => Promise<void>;
  changed: () => void;
}) {
  const [tick, setTick] = useState(0);
  const path =
    c.work.kind === "tv" && !c.cancelled && c.state === "active"
      ? `/collections/${encodeURIComponent(c.id)}/media-review`
      : "";
  const { data, error } = useLoad<MediaReviewOverview>(path, tick);
  const refresh = () => {
    setTick((n) => n + 1);
    changed();
  };

  if (!path) return null;
  if (error) return <Notice tone="error">{error}</Notice>;
  if (!data) return null;
  if (!data.volumes.length && !data.specials.length) return null;

  const inCollectionKeys = new Set(c.targets.map((t) => t.key));

  return (
    <section className="panel media-review" aria-label="合并视频预排与特别篇待核">
      {data.volumes.length > 0 && (
        <div className="review-block">
          <div className="sectionline">
            <div>
              <h2>一卷多集 · 章节预排</h2>
              <p className="muted">
                按每卷自身的章节与单集片长推算候选范围；没有章节的卷保持待核，不跨卷外推。
              </p>
            </div>
            <button type="button" className="quiet" onClick={() => setTick((n) => n + 1)}>
              重新读取章节
            </button>
          </div>
          {data.volumes.map((group) => (
            <VolumeGroupCard
              key={group.transfer_id + "-" + data.token}
              cid={c.id}
              group={group}
              targets={c.targets}
              disabled={disabled}
              changed={refresh}
            />
          ))}
        </div>
      )}
      {data.specials.length > 0 && (
        <div className="review-block">
          <div className="sectionline">
            <div>
              <h2>特别篇待核（{data.specials.length}）</h2>
              <p className="muted">
                交叉核对标题、播出日期与片长后给出 S00 建议；确认前保持待核，不会占用正片集号。
              </p>
            </div>
          </div>
          <ul className="review-list" aria-label="特别篇待核队列">
            {data.specials.map((item) => (
              <SpecialReviewCard
                key={item.asset_id + "-" + data.token}
                cid={c.id}
                item={item}
                s00Targets={data.s00_targets}
                inCollectionKeys={inCollectionKeys}
                disabled={disabled}
                issueAction={issueAction}
                changed={refresh}
              />
            ))}
          </ul>
        </div>
      )}
    </section>
  );
}
