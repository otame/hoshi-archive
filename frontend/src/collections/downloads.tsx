import { useCallback, useEffect, useState } from "react";
import { Notice, Tone } from "../components/ui";
import { api, Data } from "../api/client";
import { forgetKept, useAction } from "../api/load";
import { useOpenListConnected } from "../api/useOpenListConnected";
import { bytes } from "../lib/format";
import { Icon } from "../components/icons";
import type {
  CloudBoostMany,
  CollectionBase,
  SourceCleanupPreview,
  SourceCleanupRun,
} from "../api/types";
import { fontStates } from "./FontNotes";
import { scopeName, scopeOf } from "./scope";
import { controlNames } from "./status";

export function DownloadProgress({ collection: c }: { collection: CollectionBase }) {
  const p = c.download_progress;
  if (!p?.count || c.report?.complete) return null;
  const percent =
    typeof p.fraction === "number" ? Math.round(p.fraction * 1000) / 10 : null;
  const cloud = cloudView(c);
  return (
    <div className="download-progress">
      <progress aria-label="下载进度" max={100} value={percent ?? undefined} />
      <div>
        <span>
          {p.known > 0
            ? bytes(p.completed_bytes) + " / " + bytes(p.total_bytes)
            : "等待下载大小"}
          {p.known > 0 && p.known < p.count && " · 部分任务大小待定"}
        </span>
        {percent !== null && <b>{percent}%</b>}
      </div>
      {cloud && (
        <>
          <progress
            className={"cloud-bar" + (cloud.failed ? " is-failed" : "")}
            aria-label="115 进度"
            max={100}
            value={cloud.failed ? 0 : (cloud.percent ?? undefined)}
          />
          <div>
            <span>
              {cloud.label}
              {cloud.amount && " · " + cloud.amount}
            </span>
            {cloud.percent !== null && <b>{cloud.percent}%</b>}
          </div>
          {cloud.message && (
            <small className={"cloud-note" + (cloud.failed ? " cloud-failed" : "")}>{cloud.message}</small>
          )}
        </>
      )}
      {c.control_note && <small>{c.control_note}</small>}
    </div>
  );
}

// At least one download has every byte and still holds its files. Downloads in
// progress are left alone; the preview lists them as skipped.
export function hasSources(c: CollectionBase): boolean {
  return (c.download_progress?.finished || 0) > 0 && c.state !== "deleting";
}

// 和后端的 runnable 条件一致，暂停、取消的片单即使 qB 仍在下载也不能加速。
function canBoost(c: CollectionBase): boolean {
  return c.state === "active" && !c.cancelled && (c.download_progress?.accelerable || 0) > 0;
}

// 页面上有可加速任务时共享连接状态。
export function useBoostAvailability(items: CollectionBase[]) {
  const connected = useOpenListConnected(items.some(canBoost));
  const boostable = useCallback((c: CollectionBase) => connected && canBoost(c), [connected]);
  return { connected, boostable };
}

// 115 任务走到哪一步：海报角标用短的，进度区用长的。
export const cloudSteps: Record<string, [string, string]> = {
  queued: ["115 排队", "等待提交"],
  cloud: ["115 云下载", "云端下载"],
  review: ["115 核对", "核对文件清单"],
  sync: ["115 回传", "回传到本地"],
  installing: ["115 交接", "交接文件"],
  checking: ["115 校验", "等待 qB 校验"],
  restoring: ["115 恢复", "恢复原文件"],
};

type CloudView = {
  short: string;
  label: string;
  percent: number | null;
  amount: string;
  message: string;
  failed: boolean;
};

// 片单里进行中（没有就是失败了）的 115 任务；海报和进度区都按它来写。
export function cloudView(c: CollectionBase): CloudView | null {
  const j = c.download_progress?.cloud;
  if (!j) return null;
  const name = j.kind === "direct" ? "115 云下载" : "115 加速";
  if (j.phase === "failed") {
    const stopped = j.failure && cloudSteps[j.failure.stage]?.[1];
    return {
      short: "",
      label: name + "未完成" + (stopped ? `，停在「${stopped}」` : ""),
      percent: null,
      amount: "",
      message: j.message,
      failed: true,
    };
  }
  const [short, step] = cloudSteps[j.phase] || ["115", j.phase];
  const syncing = j.phase === "sync" && j.total > 0;
  const fraction = j.phase === "cloud" ? j.progress : syncing ? j.done / j.total : null;
  return {
    short,
    // 任务自己的说明更具体（比如在等 qB 移文件、第几次重试），有就用它。
    label: name + " · " + (j.message || step) + (j.count > 1 ? `（${j.count} 个任务）` : ""),
    percent: fraction === null ? null : Math.round(fraction * 1000) / 10,
    amount: syncing ? bytes(j.done) + " / " + bytes(j.total) : "",
    message: "",
    failed: false,
  };
}

export function boostReceipt(result: Data): { text: string; tone: Tone } {
  const skipped: Data[] = result.skipped || [];
  const parts: string[] = [];
  if (result.boosted) parts.push(`已开始用 115 加速 ${result.boosted} 个下载任务`);
  if (skipped.length) {
    const first = skipped[0];
    parts.push(
      `${skipped.length} 个任务未加速：${first.title ? `《${first.title}》` : ""}${first.reason}`,
    );
  }
  return {
    text: parts.join("；") || "没有可加速的下载任务",
    tone: result.boosted && !skipped.length ? "ok" : "warn",
  };
}

function cleanupReceipt(result: Data): { text: string; tone: Tone } {
  const items: Data[] = result.items || [];
  const kept = items.flatMap((i) => i.kept || []);
  const errors = items.flatMap((i) => i.errors || []);
  const parts: string[] = [];
  if (result.transfers || result.files) {
    parts.push(
      (result.repeated ? "这次清理之前已经完成：" : "") +
        `已清理 ${result.files} 个下载源文件（${bytes(result.bytes)}）` +
        (result.free_bytes < result.bytes ? `，释放 ${bytes(result.free_bytes)}` : ""),
    );
  }
  if (kept.length) parts.push(`保留 ${kept.length} 个文件：${kept[0].reason}`);
  if (errors.length) {
    parts.push(`${result.failed} 个下载任务未能清理：${errors[0].reason}`);
  }
  return {
    text: parts.join("；") || "没有清理任何文件",
    tone: errors.length ? "warn" : "ok",
  };
}

export function CleanupConfirm({
  ids: available,
  title,
  onClose,
  onDone,
}: {
  ids: string[];
  title?: string;
  onClose: () => void;
  onDone: (text: string, tone: Tone) => void;
}) {
  const [preview, setPreview] = useState<Data | null>(null);
  const [error, setError] = useState("");
  const [keep, setKeep] = useState<string[]>([]);
  const action = useAction();
  // 确认期间轮询可能改变可清理的片单。令牌和「保留」选择都只属于打开时的范围。
  const [ids] = useState(available);
  const current = new Set(available);
  const missing = ids.some((id) => !current.has(id));
  useEffect(() => {
    const abort = new AbortController();
    api("/source-cleanup/preview", "POST", { ids } satisfies SourceCleanupPreview, abort.signal)
      .then(setPreview)
      .catch((e) => {
        if (!abort.signal.aborted) setError((e as Error).message);
      });
    return () => abort.abort();
  }, [ids]);
  const items: Data[] = preview?.items || [];
  const several = ids.length > 1;
  const ready = !!preview && preview.transfers > 0;
  const packages: Data[] = items.flatMap((i) => i.font_packages || []);
  const heldFonts = packages.filter((p) => p.status === "failed");
  const goingFonts = packages.length - heldFonts.length;
  // One line per order and reason, so twelve episodes with the same reason read as one.
  const skipped = new Map<string, number>();
  for (const item of items) {
    for (const s of item.skipped || []) {
      const line = (several ? `《${item.title}》` : "") + s.reason;
      skipped.set(line, (skipped.get(line) || 0) + 1);
    }
  }
  const skippedLines = [...skipped.entries()];
  const guarded = items.flatMap((i) =>
    (i.protected || []).map((f: Data) => ({ ...f, order: several ? i.title : "", list: i.id })));
  const onlyCopies = guarded.filter((f) => f.only && !keep.includes(f.id));
  return (
    <div
      className="delete-confirm cleanup-confirm"
      role="group"
      aria-label="确认清理源文件"
    >
      <strong>
        {several
          ? `清理 ${ids.length} 个片单的下载源文件？`
          : `清理《${title || items[0]?.title || ""}》的下载源文件？`}
      </strong>
      {!preview && !error && <p>正在核对下载器任务和源文件…</p>}
      {preview && ready && (
        <p>
          将从下载器移除 {preview.transfers} 个任务并停止做种，删除其中{" "}
          {preview.files} 个下载文件，共 {bytes(preview.bytes)}
          。媒体库里的文件不受影响。预计释放 {bytes(preview.free_bytes)}
          {preview.shared_bytes > 0 &&
            `，另外 ${bytes(preview.shared_bytes)} 还有其他硬链接（例如媒体库里的成品），删除后不会释放`}
          。
        </p>
      )}
      {preview && !several && items.map((i) => (
        <p className="cleanup-state" key={i.id}>
          {[
            i.published?.total > 0 && `已入库 ${i.published.done}/${i.published.total}`,
            i.ready > 0 && `待清理 ${i.ready} 个下载任务`,
            i.ready > 0 && (i.seeding ? `${i.seeding} 个还在做种` : "都已停止做种"),
            i.clean > 0 && `已清理 ${i.clean} 个`,
          ].filter(Boolean).join(" · ")}
        </p>
      ))}
      {preview && !ready && <p>没有可清理的源文件。</p>}
      {ready &&
        items
          .filter((i) => i.unlinked_count > 0)
          .map((i) => (
            <p className="cleanup-warn" key={i.id}>
              {several && `《${i.title}》`}有 {i.unlinked_count}{" "}
              个视频没有入库记录（{i.unlinked.slice(0, 3).join("、")}
              {i.unlinked_count > 3 ? " 等" : ""}
              ），删除后需要重新下载。
            </p>
          ))}
      {guarded.length > 0 && (
        <details className="cleanup-files">
          <summary>
            没有入库或会保留的文件（{guarded.length}）
            {onlyCopies.length > 0 &&
              `，其中 ${onlyCopies.length} 个只有这一份，共 ${bytes(onlyCopies.reduce((sum, f) => sum + f.bytes, 0))}`}
          </summary>
          <ul>
            {guarded.map((f) => (
              <li key={f.list + f.name + f.reason}>
                {f.order && `《${f.order}》`}
                <code>{f.name}</code>
                {f.bytes != null && ` ${bytes(f.bytes)}`} · {f.reason}
                {ready && f.id && (
                  <label className="cleanup-keep">
                    <input type="checkbox" aria-label={`保留 ${f.name}`} disabled={action.busy}
                      checked={keep.includes(f.id)}
                      onChange={() => setKeep((old) =>
                        old.includes(f.id) ? old.filter((id) => id !== f.id) : [...old, f.id])} />
                    保留
                  </label>
                )}
              </li>
            ))}
          </ul>
        </details>
      )}
      {ready && goingFonts > 0 && (
        <p>{goingFonts} 个字体文件或字体包会先确认收进字体目录，再删除。</p>
      )}
      {ready && heldFonts.length > 0 && (
        <>
          <p className="cleanup-warn">
            {heldFonts.length} 个字体包没能收集，会保留在下载目录
            {!preview.font_root && (
              <>。可在 <a href="#/settings?section=library&panel=roots">设置 → 目录与入库</a> 中设置字体目录</>
            )}
            ：
          </p>
          <ul className="cleanup-skipped" aria-label="保留的字体包">
            {heldFonts.map((p) => (
              <li key={p.title + p.name}>
                <code>{p.name}</code> · {fontStates.failed}{p.reason && "：" + p.reason}
              </li>
            ))}
          </ul>
        </>
      )}
      {action.busy && (
        <Notice>
          正在依次核对源文件{goingFonts > 0 && "、收集字体"}、停止做种、删除文件，完成后会显示结果。
        </Notice>
      )}
      {skippedLines.length > 0 && (
        <>
          <p>以下下载任务不会清理：</p>
          <ul className="cleanup-skipped">
            {skippedLines.slice(0, 6).map(([line, count]) => (
              <li key={line}>
                {line}
                {count > 1 && `（${count} 个任务）`}
              </li>
            ))}
            {skippedLines.length > 6 && <li>另有 {skippedLines.length - 6} 项</li>}
          </ul>
        </>
      )}
      <Notice tone="error">{error || action.message}</Notice>
      {!action.busy && (missing ? (
        <Notice tone="warn">预览中的片单已不在当前可清理列表，请关闭后重新核对。</Notice>
      ) : current.size > ids.length && (
        <Notice tone="warn">新增的可清理片单不在本次清理范围。要一起清理，请取消后重新预览。</Notice>
      ))}
      <div className="actions">
        <button disabled={action.busy} onClick={onClose}>
          {ready && !missing ? "取消" : "关闭"}
        </button>
        {ready && (
          <button
            className="danger"
            disabled={action.busy || missing}
            onClick={() =>
              action.run(async () => {
                const result = await api("/source-cleanup", "POST", {
                  ids,
                  token: preview.token,
                  ...(keep.length > 0 && { keep }),
                } satisfies SourceCleanupRun);
                const receipt = cleanupReceipt(result);
                onDone(receipt.text, receipt.tone);
              })
            }
          >
            {action.busy ? "正在清理…" : "确认清理"}
          </button>
        )}
      </div>
    </div>
  );
}

/** 删除一张片单，返回下载任务怎么处理的说明。 */
async function removeCollection(id: string): Promise<string> {
  const result = await api("/collections/" + id, "DELETE");
  // 返回片库或后退到详情时，都不要再画出已删除的片单。
  forgetKept("/collections");
  forgetKept("/collections/" + id);
  return result.note || "";
}

/** 多选删除前的确认：列出每一张片单，确认后逐个删除。 */
export function DeleteConfirm({
  orders,
  action,
  onClose,
  onDone,
}: {
  orders: CollectionBase[];
  action: ReturnType<typeof useAction>;
  onClose: () => void;
  /** 全部处理完：failed 是没有删成的片单和原因。 */
  onDone: (deleted: number, failed: { order: CollectionBase; reason: string }[]) => void;
}) {
  // 删除期间列表会刷新，删掉的片单不再传进来；确认框一直按点下确认时的那几张来写。
  const [running, setRunning] = useState<{ orders: CollectionBase[]; done: number } | null>(null);
  const shown = running?.orders || orders;
  async function run() {
    const failed: { order: CollectionBase; reason: string }[] = [];
    // 一张一张来：几张片单共用的下载任务，要等最后一张删除时才会从下载器移除。
    for (const [done, order] of orders.entries()) {
      setRunning({ orders, done });
      try {
        await removeCollection(order.id);
      } catch (e) {
        failed.push({ order, reason: (e as Error).message });
      }
    }
    onDone(orders.length - failed.length, failed);
  }
  return (
    <div className="delete-confirm cleanup-confirm" role="group" aria-label="确认删除片单">
      <strong>删除选中的 {shown.length} 个片单？</strong>
      <p>
        星轨会从下载器移除只属于这些片单的任务，包括正在下载的任务。外部任务和未选中的片单也在用的任务会保留。媒体库和下载目录中的文件不会删除。
      </p>
      <div className="cleanup-files">
        <ul aria-label="将删除的片单">
          {shown.map((c) => (
            <li key={c.id}>
              《{c.work.title}》{scopeName(scopeOf(c))}
            </li>
          ))}
        </ul>
      </div>
      {running && action.busy && (
        <Notice>
          正在删除第 {running.done + 1} 个，共 {shown.length} 个。完成前请不要关闭或刷新页面。
        </Notice>
      )}
      <div className="actions">
        <button type="button" disabled={action.busy} onClick={onClose}>
          取消
        </button>
        <button
          type="button"
          className="danger"
          disabled={action.busy}
          onClick={() => action.run(run)}
        >
          {action.busy ? "正在删除…" : "确认删除"}
        </button>
      </div>
    </div>
  );
}

export function DownloadActions({
  collection: c,
  boostable,
  changed,
  removed,
  notify,
}: {
  collection: CollectionBase;
  boostable: boolean;
  changed: () => void;
  removed: (message: string) => void;
  notify?: (text: string, tone: Tone) => void;
}) {
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [confirmCleanup, setConfirmCleanup] = useState(false);
  const [cleaned, setCleaned] = useState<{ text: string; tone: Tone } | null>(
    null,
  );
  const action = useAction();
  const deleting = c.state === "deleting";
  const resume =
    c.cancelled || c.state === "paused" || c.state === "resuming";
  async function control(name: string) {
    try {
      if (name === "delete") {
        const note = await removeCollection(c.id);
        removed(["已删除片单", note].filter(Boolean).join("。"));
      } else {
        await api("/collections/" + c.id + "/" + name, "POST");
        changed();
      }
    } catch (error) {
      changed();
      throw error;
    }
  }
  return (
    <div className="download-actions">
      {!confirmDelete && !confirmCleanup && (
        <div className="actions">
          {boostable && (
            <button
              disabled={action.busy}
              onClick={() =>
                action.run(async () => {
                  const result = await api("/cloud-boost", "POST", {
                    ids: [c.id],
                  } satisfies CloudBoostMany);
                  changed();
                  if (!result.boosted) {
                    throw new Error(result.skipped?.[0]?.reason || "没有可加速的下载任务");
                  }
                })
              }
            >
              <Icon name="download" size={15} />
              115 加速
            </button>
          )}
          {hasSources(c) && (
            <button
              disabled={action.busy}
              onClick={() => {
                setCleaned(null);
                setConfirmCleanup(true);
              }}
            >
              <Icon name="box" size={15} />
              清理源文件
            </button>
          )}
          {!deleting && (c.cancelled || !c.report?.complete) && (
            <button
              disabled={action.busy}
              onClick={() =>
                action.run(() => control(resume ? "resume" : "pause"))
              }
            >
              <Icon name={resume ? "play" : "pause"} size={15} />
              {c.cancelled
                ? "恢复跟踪"
                : resume
                  ? "继续"
                  : c.state === "pausing"
                    ? "重试暂停"
                    : "暂停"}
            </button>
          )}
          <button
            className="quiet"
            disabled={action.busy}
            onClick={() => setConfirmDelete(true)}
          >
            <Icon name="trash" size={15} />
            {deleting ? "重试删除" : "删除"}
          </button>
        </div>
      )}
      {confirmDelete && (
        <div
          className="delete-confirm"
          role="group"
          aria-label="确认删除片单"
        >
          <strong>删除《{c.work.title}》的片单？</strong>
          <p>
            星轨会从下载器移除本片单独占的任务，包括正在下载的任务。外部任务和其他片单共用的任务会保留。媒体库和下载目录中的文件不会删除。
          </p>
          <div className="actions">
            <button
              disabled={action.busy}
              onClick={() => setConfirmDelete(false)}
            >
              取消
            </button>
            <button
              className="danger"
              disabled={action.busy}
              onClick={() => action.run(() => control("delete"))}
            >
              确认删除
            </button>
          </div>
        </div>
      )}
      {confirmCleanup && (
        <CleanupConfirm
          ids={[c.id]}
          title={c.work.title}
          onClose={() => setConfirmCleanup(false)}
          onDone={(text, tone) => {
            setConfirmCleanup(false);
            if (notify) notify(text, tone);
            else setCleaned({ text, tone });
            changed();
          }}
        />
      )}
      <Notice tone={action.message ? "error" : "warn"}>
        {action.message || (c.failure && controlNames[c.state] && c.failure)}
      </Notice>
      {cleaned && <Notice tone={cleaned.tone}>{cleaned.text}</Notice>}
    </div>
  );
}
