import { useState } from "react";
import { Notice } from "../components/ui";
import { api, Data } from "../api/client";
import type { useAction } from "../api/load";
import type { CollectionDetail, IssueDecision, PlanApply } from "../api/types";
import { PlanOverview } from "./PlanSummary";
import type { usePlan } from "./usePlan";

// 「入库预览」标签页：先生成一份入库计划，核对后再执行。
// 生成的计划由片单页拿着：切到别的标签页再回来还在，整理范围改了以后由片单页清掉。
export function PlansTab({
  collection: c,
  preview,
  disabled,
  action,
  issueAction,
  changed: change,
}: {
  collection: CollectionDetail;
  preview: ReturnType<typeof usePlan>;
  disabled: boolean;
  action: ReturnType<typeof useAction>;
  issueAction: (payload: IssueDecision) => Promise<void>;
  changed: () => void;
}) {
  const [outcome, setOutcome] = useState("");
  const { plan, task } = preview;
  return (
    <section className="panel">
      <div className="sectionline">
        <div>
          <h2>入库预览</h2>
          <p className="muted">
            媒体库目录　<code>{c.library_root}</code>
          </p>
        </div>
        <div className="inline">
          <button
            disabled={disabled || !!task}
            onClick={() =>
              action.run(async () => {
                setOutcome("");
                await preview.create();
              })
            }
          >
            生成预览
          </button>
          {plan && (
            <button
              className="primary"
              disabled={
                disabled ||
                !(
                  plan.files?.length ||
                  plan.swaps?.length ||
                  plan.layout_changes?.length
                )
              }
              onClick={() =>
                action.run(async () => {
                  const { scheduled } = await api<{ scheduled: boolean }>(
                    "/plans/" + plan.id + "/apply",
                    "POST",
                    { plan_version: plan.plan_version } satisfies PlanApply,
                  );
                  setOutcome(
                    scheduled ? "已安排入库，后台会依次写入，进度显示在页面上方。" : "已更新文件命名。",
                  );
                  preview.clear();
                  change();
                })
              }
            >
              执行此计划
            </button>
          )}
        </div>
      </div>
      <Notice>
        {task
          ? task.state === "queued"
            ? `后台正在整理其他文件，这份预览排在第 ${task.position ?? 1} 个，轮到后自动显示在这里。`
            : "正在生成预览…"
          : outcome}
      </Notice>
      <Notice tone="error">{preview.error}</Notice>
      {c.work.kind === "movie" &&
        c.work.provider === "tvdb" &&
        !(c.work.external_ids?.tmdb || c.work.external_ids?.imdb) && (
          <Notice tone="warn">
            该电影缺少可核实的 TMDB 或 IMDb 标识，无法附加 ID 标签。请在
            Plex 中核对匹配结果。
          </Notice>
        )}
      {plan && (
        <div className="plan">
          {plan.summary && (
            <PlanOverview
              collection={c.id}
              summary={plan.summary}
              disabled={disabled}
              settle={(payload) =>
                action.run(async () => {
                  await issueAction(payload);
                  await preview.create();
                })
              }
              settleExtras={(keep, remove) =>
                action.run(async () => {
                  if (keep.length) await issueAction({ action: "keep_extras", files: keep });
                  if (remove.length) await issueAction({ action: "remove_extras", files: remove });
                  await preview.create();
                })
              }
            />
          )}
          {plan.layout_changes?.length ? (
            <p>更新 {plan.layout_changes.length} 个已入库文件的命名</p>
          ) : (
            <p>
              {plan.files?.length || 0} 个文件
              {plan.swaps?.length ? ` · ${plan.swaps.length} 集 v2 替换` : ""} · 预计写入{" "}
              {(Number(plan.required_bytes || 0) / 1048576).toFixed(1)} MiB
            </p>
          )}
          {plan.layout_changes?.map((file: Data) => (
            <div className="pathrow" key={file.old}>
              <code>{file.old}</code>
              <code>→ {file.new}</code>
            </div>
          ))}
          {plan.issues?.map((i: Data, n: number) => (
            <Notice key={n} tone="warn">
              {i.key} {i.message}
            </Notice>
          ))}
          {plan.files?.map((f: Data, n: number) => (
            <div className="pathrow" key={n}>
              <div className="plan-kind">
                {!String(f.key).startsWith("extra:") && (
                  <b>{f.key === "movie" ? "电影" : f.key}</b>
                )}
                <span className="tag">
                  {f.kind === "extra" ? "附加视频" : f.kind === "video" ? "视频" : "字幕"}
                </span>
                <span className="tag tag-type">
                  {{ hardlink: "硬链接", copy: "复制", mux: "无损合并音轨", existing: "已有文件" }[
                    String(f.mode)
                  ] || f.mode}
                </span>
              </div>
              <code>{f.source}</code>
              {f.audio?.map((audio: Data) => <code key={audio.path}>＋ {audio.relative}</code>)}
              <code className="plan-to">→ {f.destination}</code>
            </div>
          ))}
          {plan.swaps?.map((s: Data, n: number) => (
            <div className="pathrow" key={"swap-" + n}>
              <div className="plan-kind">
                <b>{s.key === "movie" ? "电影" : s.key}</b>
                <span className="tag">v{s.new_revision || s.revision || 2} 洗集</span>
                <span className="tag tag-type">原子替换</span>
              </div>
              <code>{s.source}</code>
              <code className="plan-to">→ {s.destination}</code>
            </div>
          ))}
        </div>
      )}
    </section>
  );
}
