import { Pill, Tone } from "../components/ui";
import { api } from "../api/client";
import { useAction, useLoad } from "../api/load";
import { Icon } from "../components/icons";
import { stageLabels } from "../components/readiness";
import type { CollectionDetail, CollectionSibling, ReportRow, UpgradeToggle } from "../api/types";

const stateNames: Record<string, string> = {
  missing: "缺片",
  ready: "待入库",
  published: "已入库",
  mapping_conflict: "映射冲突",
  mapping_required: "待指定集号",
  subtitle_required: stageLabels.subtitle,
  subtitle_invalid: "字幕有误",
  subtitle_title_conflict: "字幕标题冲突",
  target_conflict: "目标冲突",
  target_outside: "目标路径越界",
  order_conflict: "集序冲突",
  probe_unavailable: "缺少探测程序",
  probe_failed: "文件无法识别",
  file_unavailable: "文件不可读",
  audio_file_unavailable: "外挂音频不可读",
  audio_mux_unavailable: "无法合并音轨",
  no_space: "空间不足",
  disc_unsupported: "原盘待处理",
  external_segments: "分段文件待处理",
  path_escape: "路径越界",
  invalid_name: "文件名无效",
  library_root: "媒体库目录有误",
};

export function rowState(r: ReportRow): { label: string; tone: Tone | "muted" } {
  if (r.replaced)
    return {
      label: ["web", "tv", "unknown"].includes(r.tier || "") ? "已换成其他版本" : "已换成 BD 版",
      tone: "muted",
    };
  if (r.status === "ready" && r.replaces?.length)
    return { label: "待替换旧版", tone: "info" };
  if (r.status === "target_conflict" && r.subtitle_conflicts?.length)
    return { label: "字幕冲突", tone: "warn" };
  if (r.published) return { label: "已入库", tone: "ok" };
  if (r.status === "missing") return { label: "缺片", tone: "muted" };
  if (r.status === "ready") return { label: "待入库", tone: "info" };
  return { label: stateNames[r.status ?? ""] || "待处理", tone: "warn" };
}

function selectedSubtitleLabel(r: ReportRow): string {
  // local_simplified 只表示有简中可选。分段视频的 subtitle 只代表第一段。
  const sub = r.subtitle;
  if (!sub?.source || r.parts?.length) return "字幕已满足";
  // 能选用的字幕除了内封轨，都是随片、上传或在线获取的外挂文件。
  const type = sub.source === "embedded" ? "内封" : "外挂";
  const languages = Array.isArray(sub.language) ? sub.language : [sub.language];
  const hans = languages.includes("zh-Hans");
  const hant = languages.includes("zh-Hant");
  if (hans && hant) return type + "简繁";
  if (hans) return type + "简中";
  if (hant) return type + "繁中";
  return type + (languages.includes("zh") ? "中文" : "字幕");
}

export function subtitleState(r: ReportRow): { label: string; tone: Tone | "muted" } {
  // 先定下留哪个文件，才检查它的字幕。
  if (r.conflict) return { label: "字幕未检查", tone: "muted" };
  // 匹配好了，但媒体库里有另一份同名的，还没有写入。
  if (r.subtitle_conflicts?.length) return { label: "字幕冲突", tone: "warn" };
  if (r.status === "subtitle_title_conflict") return { label: "字幕标题冲突", tone: "warn" };
  if (r.subtitle_assumed === "hardsub_zh_hans" || r.subtitle_assumption === "hardsub_zh_hans")
    return { label: "内嵌简中", tone: "ok" };
  if (r.subtitle_assumed === "hardsub_zh_hant" || r.subtitle_assumption === "hardsub_zh_hant")
    return { label: "内嵌繁中", tone: "ok" };
  if (r.published && r.subtitle_satisfied && r.subtitle_published === false && !r.waived)
    return { label: "字幕待写入", tone: "info" };
  if (r.subtitle_satisfied) return { label: selectedSubtitleLabel(r), tone: "ok" };
  if (r.waived) return { label: "不再补字幕", tone: "muted" };
  // 文件还没来，谈不上缺字幕。
  if (!r.downloaded && !r.published) return { label: "字幕未检查", tone: "muted" };
  // 正片有字幕，只是片尾之后还有几条要看一眼，不算缺字幕。
  if (r.subtitle_review) return { label: "片外字幕待核对", tone: "warn" };
  // 找到了可能的字幕，只差确认语言、用途或对应关系：和一份都没找到的分开。
  if (r.subtitle_pending) return { label: "字幕待确认", tone: "warn" };
  return { label: stageLabels.subtitle, tone: r.downloaded ? "warn" : "muted" };
}

/** 库里还是追更 WEB 版的一集，BD 走到了哪一步：没下就是「BD 未下载」，下了就接着
 *  这一行自己的状态（待入库、待替换旧版……）。 */
export function BdStep({ row }: { row: ReportRow }) {
  if (!row.downloaded) return <Pill tone="muted">BD 未下载</Pill>;
  const step = rowState(row);
  return <Pill tone={step.tone}>BD {step.label}</Pill>;
}

export function tierBadge(r: ReportRow): string {
  const tier = String(r.tier || "").toLowerCase();
  const rev = Number(r.revision || 1);
  if (tier === "web") return rev > 1 ? `WEB v${rev}` : "WEB";
  if (tier === "bdrip") return "BDRip";
  if (tier === "remux") return "Remux";
  if (tier === "tv") return "TV";
  return "";
}

const lifecycleSteps = [
  { key: "tracking", label: "追更" },
  { key: "aired", label: "完结" },
] as const;

function lifecycleStepIndex(lifecycle: string): number {
  switch (lifecycle) {
    case "tracking":
      return 0;
    case "aired":
    case "archived":
      return 1;
    default:
      return -1;
  }
}

/** stopped：没收齐就不再追了，第二步不能写「完结」。 */
export function LifecycleBar({ lifecycle, stopped }: { lifecycle: string; stopped: boolean }) {
  const idx = lifecycleStepIndex(lifecycle);
  if (idx < 0) return null;
  return (
    <ol className="lifecycle-bar" aria-label="追更状态">
      {lifecycleSteps.map((step, i) => (
        <li
          key={step.key}
          className={i < idx ? "is-done" : i === idx ? "is-current" : ""}
        >
          <span>{stopped && step.key === "aired" ? "已停止追更" : step.label}</span>
        </li>
      ))}
    </ol>
  );
}

/* Says what this order is waiting for and goes straight to the place that settles it. */
export function NextStep({
  collection: c,
  rows,
  open,
}: {
  collection: CollectionDetail;
  rows: ReportRow[];
  open: (tab: string) => void;
}) {
  if (c.cancelled || c.state !== "active") return null;
  const missing = rows.filter((r) => !r.downloaded);
  const blocked = rows.filter((r) => (r.downloaded || r.subtitle_conflicts?.length) && r.issues?.length);
  const unsubbed = rows.filter(
    (r) => r.downloaded && !r.subtitle_satisfied && !r.waived && !r.conflict,
  );
  const ready = rows.filter((r) => r.status === "ready" && !r.published);
  // 自动清理中止的下载也是 blocked，但成品已入库，页面上另有清理说明，不用在这里催着核对。
  const packIssues = (c.report?.transfers || []).filter(
    (t) =>
      ["pack_review", "pack_incomplete", "conflict", "uncertain", "rejected", "blocked"].includes(
        t.status,
      ) && !(t.status === "blocked" && t.message === c.report?.source_cleanup?.message),
  );
  const collectionIssues = (c.report?.issues || []).filter((i) => !i.key);
  const name = (list: ReportRow[]) =>
    list
      .slice(0, 3)
      .map((r) => (r.key === "movie" ? "正片" : r.key))
      .join("、") + (list.length > 3 ? " 等 " + list.length + " 集" : "");
  const step =
    c.subscription?.last_error
      ? { text: "追更订阅拉取异常：" + c.subscription.last_error, to: "tracking", label: "查看追更规则" }
      : missing.length === rows.length && !c.download_progress?.count && c.kind !== "tracking"
        ? { text: "还没有片源，先搜索并选一个发行包。", to: "releases", label: "去选片源" }
        : packIssues.length
          ? { text: "下载任务需要核对文件清单或状态。", to: "releases", label: "查看下载任务" }
          : blocked.length
            ? { text: name(blocked) + (blocked.every((r) => r.conflict)
                ? " 在媒体库里已有其他版本，请选择留下哪个。"
                : blocked.every((r) => r.subtitle_conflicts?.length)
                  ? " 的字幕已匹配但没有写入，媒体库里有同名字幕，请选择留下哪份。"
                  : blocked.every((r) => r.status === "subtitle_title_conflict")
                    ? " 的字幕文件名与目标集标题冲突，展开该集核对。"
                    : " 需要处理，展开该集可看原因。"), to: "targets", label: "查看逐集状态" }
            : collectionIssues.length
              ? { text: collectionIssues[0].message || "片单有待处理项，请查看目标集提示。", to: "targets", label: "查看目标集" }
              : c.entry?.preview && ready.length && !c.staging
                ? { text: c.entry.once
                    ? "这次下载选了先预览，核对后再写入媒体库。"
                    : "已开启入库前预览，核对后再写入媒体库。", to: "plans", label: "去核对入库" }
                : unsubbed.length
                  ? { text: name(unsubbed) + " 还缺中文对白字幕。", to: "subs", label: "去补字幕" }
                  : c.failure
                    ? { text: "后台处理遇到错误，请查看记录或重试。", to: "history", label: "查看记录" }
                    : null;
  return step ? (
    <div className="next-step">
      <Icon name="alert" size={18} />
      <span>{step.text}</span>
      <button onClick={() => open(step.to)}>
        {step.label}
        <Icon name="right" size={14} />
      </button>
    </div>
  ) : null;
}

/** 认领片单的扫描状态：区分「已建立片单」与「库存文件已识别」，提供仅刷新当前条目入口。 */
export function AdoptionStrip({
  collection: c,
  changed,
}: {
  collection: CollectionDetail;
  changed: () => void;
}) {
  const info = c.adoption_state;
  const action = useAction();
  if (!info || info.phase === "ready") return null;
  return (
    <div className="upgrade-strip" role="group" aria-label="库存认领扫描">
      <Pill tone="info">已建立片单 · 待识别库存</Pill>
      <span className="upgrade-strip-text">
        {info.message}（{info.next_step}）
      </span>
      <button
        type="button"
        disabled={action.busy}
        onClick={() =>
          action.run(async () => {
            await api("/collections/" + c.id + "/refresh", "POST");
            changed();
          })
        }
      >
        {action.busy ? "正在刷新…" : "仅刷新当前条目"}
      </button>
    </div>
  );
}

/** 保存了新的集号、后台还没核对完：下面的数字仍是上一次的，不是被清空了。 */
export function MappingStrip({ progress }: { progress: CollectionDetail["mapping_progress"] }) {
  if (!progress?.updating) return null;
  return (
    <div className="upgrade-strip" role="group" aria-label="集号更新">
      <Pill tone="info">正在更新</Pill>
      <span className="upgrade-strip-text">
        {progress.saved
          ? `已保存 ${progress.saved} 项集号，已核对 ${progress.checked} 项。`
          : "已改回自动识别，正在重新核对。"}
        核对完成前，下面显示的仍是上一次的结果。
      </span>
    </div>
  );
}

function elapsed(since: string): string {
  const minutes = Math.floor((Date.now() - Date.parse(since)) / 60000);
  if (!(minutes >= 1)) return "不到 1 分钟";
  return minutes < 60 ? `${minutes} 分钟` : `${Math.floor(minutes / 60)} 小时 ${minutes % 60} 分钟`;
}

/** 分开展示下载、等待整理、识别分集、可选字幕、可入库及整理资源占用。 */
export function OrganizeStrip({ progress }: { progress: CollectionDetail["organize_progress"] }) {
  if (!progress || progress.stage === "idle" || progress.stage === "archived") return null;
  const active =
    progress.stage === "waiting_organize" ||
    progress.stage === "identifying" ||
    progress.held_by_other ||
    Boolean(progress.active_plan_task);
  if (!active) return null;
  const parts = [
    progress.stage_label,
    progress.pending_files > 0 ? `待处理 ${progress.pending_files} 项` : "",
    progress.waiting_since ? `已等 ${elapsed(progress.waiting_since)}` : "",
    progress.held_by_other
      ? `整理资源正被${progress.holder_title ? `「${progress.holder_title}」` : "其他任务"}占用` +
        (progress.holder_since ? `（已 ${elapsed(progress.holder_since)}` +
          (progress.holder_pending ? `，还剩 ${progress.holder_pending} 项）` : "）") : "")
      : "",
    progress.active_plan_task
      ? progress.active_plan_task.state === "queued"
        ? `${progress.active_plan_task.kind === "apply" ? "入库确认" : "入库预览"}排队第 ${progress.active_plan_task.position} 位`
        : progress.active_plan_task.kind === "apply" ? "正在核对入库计划" : "入库预览生成中"
      : "",
    progress.last_progress_at
      ? `上次进展 ${new Date(progress.last_progress_at).toLocaleTimeString("zh-CN", { hour12: false })}`
      : "",
    progress.retry_after ? `建议 ${progress.retry_after} 秒后再查` : "",
  ].filter(Boolean);
  return (
    <div className="upgrade-strip" role="status" aria-label="后台整理进度">
      <Pill tone={progress.held_by_other ? "warn" : "info"}>整理状态</Pill>
      <span className="upgrade-strip-text">{parts.join(" · ")}</span>
    </div>
  );
}

// 跨盘复制在后台进行，写到第几集在这里看。能硬链接的一步就好，不会出现。
export function StagingStrip({ staging }: { staging: CollectionDetail["staging"] }) {
  if (!staging) return null;
  const { state, done, total, item, percent } = staging;
  const unit = staging.episodes ? "集" : "个文件";
  const name = !item || item === "movie" ? "正片" : item.startsWith("extra:") ? "特典" : item;
  const text =
    state === "scheduled"
      ? "已安排，稍后开始写入媒体库。"
      : state === "writing"
        ? `正在写入 ${name}，第 ${done + 1} ${unit}，共 ${total} ${unit}，当前文件 ${percent ?? 0}%。`
        : (state === "retrying" ? "写入出错，稍后自动重试。" : "排队等待写入。") +
          `已入库 ${done} ${unit}，共 ${total} ${unit}。`;
  return (
    <div className="upgrade-strip" role="group" aria-label="入库进度">
      <Pill tone={state === "retrying" ? "warn" : "info"}>入库进度</Pill>
      <span className="upgrade-strip-text">{text}</span>
    </div>
  );
}

// 自动洗版在这张片单上的状态：在等什么、正在下什么，或者为什么不洗。
export function UpgradeStrip({
  collection: c,
  changed,
}: {
  collection: CollectionDetail;
  changed: () => void;
}) {
  const info = c.upgrade_watch;
  const action = useAction();
  if (!info?.enabled) return null;
  const call = (path: string, method: string, body?: UpgradeToggle) =>
    action.run(async () => {
      await api("/collections/" + c.id + path, method, body);
      changed();
    });
  return (
    <div className="upgrade-strip" role="group" aria-label="自动洗版">
      <Pill tone={info.attention ? "warn" : info.busy ? "info" : info.rule ? "ok" : "muted"}>
        自动洗版
      </Pill>
      <span className="upgrade-strip-text">{action.message || info.text}</span>
      {!info.disabled && (info.rule || info.state === "partial") && !info.busy && (
        <button
          className="textbtn"
          disabled={action.busy || info.state === "queued"}
          onClick={() => call("/upgrade/check", "POST")}
        >
          立即检查
        </button>
      )}
      <button
        className="textbtn"
        disabled={action.busy}
        onClick={() => call("/upgrade", "PUT", { disabled: !info.disabled })}
      >
        {info.disabled ? "恢复洗版" : "这部不洗"}
      </button>
      <a className="textbtn" href="#/settings?section=release&panel=upgrade">
        洗版规则
      </a>
    </div>
  );
}

export function replacedText(s: CollectionSibling): string {
  return `已换成 BD ${s.replaced ?? 0}/${s.episodes} 集`;
}

type HistoryItem = Pick<CollectionDetail["history"][number], "time" | "label" | "message">;

export function HistoryList({ entries }: { entries?: HistoryItem[] }) {
  return (
    <ol className="history">
      {entries?.map((v, i) => (
        <li key={i}>
          <time dateTime={v.time}>
            {new Date(v.time).toLocaleString("zh-CN", { hour12: false })}
          </time>
          <div>
            <b>{v.label}</b>
            {v.message && <p>{v.message}</p>}
          </div>
        </li>
      ))}
    </ol>
  );
}

/** BD 片单页「记录」里的追更记录：并进来的追更片单当时的订阅、下载和入库记录，
 *  打开「记录」时才去读。要看它的逐集状态、追更规则，点开追更片单本身。 */
export function TrackingRecord({ sibling }: { sibling: CollectionSibling }) {
  const { data } = useLoad<CollectionDetail>("/collections/" + sibling.id);
  return (
    <section className="panel" aria-label="追更记录">
      <div className="sectionline">
        <h2>追更记录</h2>
        <a className="textbtn" href={"#/collections/" + sibling.id + "?record=1"}>
          打开追更片单 →
        </a>
      </div>
      <p className="muted">
        这一季先追更收了 {sibling.episodes} 集 WEB 版，收 BD 以后并到这一页，
        {replacedText(sibling)}。
      </p>
      <HistoryList entries={data?.history} />
    </section>
  );
}
