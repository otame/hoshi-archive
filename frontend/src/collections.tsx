import React, { useState, useEffect } from "react";
import {
  api,
  Back,
  Backdrop,
  bytes,
  Cover,
  Data,
  Empty,
  EpisodeMeter,
  Frame,
  go,
  Icon,
  Notice,
  Pill,
  Tone,
  useAction,
  useLoad,
} from "./ui";
import Releases from "./Releases";
import Subtitles from "./Subtitles";
import "./collections.css";

const stages = [
  ["downloaded", "下载"],
  ["subtitle_satisfied", "字幕"],
  ["published", "入库"],
] as const;

function reportRows(c: Data): Data[] {
  return (
    c.report?.rows ||
    c.targets.map((t: Data) => ({ ...t, status: "missing" }))
  );
}

function Counts({ collection: c }: { collection: Data }) {
  const p = c.progress;
  const rows = reportRows(c);
  return (
    <div className="counts">
      {stages.map(([key, label]) => (
        <EpisodeMeter
          key={key}
          label={label}
          done={p[key === "subtitle_satisfied" ? "subtitled" : key] || 0}
          total={p.total || 0}
          cells={rows.map((r) => ({
            ok: !!r[key],
            note: (r.key === "movie" ? "电影" : r.key) + " " + (r.title || ""),
          }))}
        />
      ))}
    </div>
  );
}

const controlNames: Record<string, string> = {
  paused: "已暂停",
  pausing: "正在暂停",
  resuming: "正在继续",
  deleting: "正在删除",
};

// "入库前预览" holds finished files back until they are looked at.
function awaitsPreview(c: Data) {
  return (
    !!c.policy?.preview &&
    reportRows(c).some((r) => r.status === "ready" && !r.published)
  );
}

function downloadStatus(c: Data) {
  if (controlNames[c.state]) return controlNames[c.state];
  if (c.cancelled) return "已停止跟踪";
  if (c.report?.complete) {
    if (c.report.source_cleanup?.status === "completed") return "已入库，源文件已清理";
    if (c.report.source_cleanup?.status === "pending") return "已入库，待清理源文件";
    if (c.report.source_cleanup?.status === "protected") return "已入库（保留源文件）";
    return "已入库";
  }
  const p = c.download_progress;
  if (!p?.count) return "等待选择片源";
  if (awaitsPreview(c)) return "待核对入库";
  if (c.failure || c.report?.issues?.length) return "待处理";
  if (p.fraction === 1) return "下载完成";
  if (p.statuses.includes("downloading")) return "下载中";
  if (p.statuses.includes("checking")) return "校验中";
  if (p.statuses.includes("paused_remote")) return "下载器已暂停";
  if (p.statuses.includes("metadata")) return "等待种子元数据";
  return "等待下载";
}

type Group = "active" | "attention" | "done";
function groupOf(c: Data): Group {
  if (c.report?.complete) return "done";
  if (controlNames[c.state] && c.failure) return "attention";
  if (controlNames[c.state] || c.cancelled) return "active";
  if (
    !c.download_progress?.count ||
    c.failure ||
    c.report?.issues?.length ||
    awaitsPreview(c)
  )
    return "attention";
  return "active";
}

function StatusPill({ collection: c }: { collection: Data }) {
  const controlFailed = Boolean(controlNames[c.state] && c.failure);
  const idle = !controlFailed && (c.cancelled || controlNames[c.state]);
  const group = groupOf(c);
  const tone: Tone | "muted" = idle
    ? "muted"
    : group === "done"
      ? "ok"
      : group === "attention"
        ? "warn"
        : "info";
  return <Pill tone={tone}>{downloadStatus(c)}</Pill>;
}

function DownloadProgress({ collection: c }: { collection: Data }) {
  const p = c.download_progress;
  if (!p?.count || c.report?.complete) return null;
  const percent =
    typeof p.fraction === "number" ? Math.round(p.fraction * 1000) / 10 : null;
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
      {c.control_note && <small>{c.control_note}</small>}
    </div>
  );
}

function DownloadActions({
  collection: c,
  changed,
  removed,
}: {
  collection: Data;
  changed: () => void;
  removed: (message: string) => void;
}) {
  const [confirmDelete, setConfirmDelete] = useState(false);
  const action = useAction();
  const deleting = c.state === "deleting";
  const resume =
    c.cancelled || c.state === "paused" || c.state === "resuming";
  async function control(name: string) {
    try {
      const result = await api(
        "/collections/" + c.id + (name === "delete" ? "" : "/" + name),
        name === "delete" ? "DELETE" : "POST",
      );
      if (name === "delete") {
        removed(
          ["已删除下载单", result.note]
            .filter(Boolean)
            .join("。"),
        );
      } else {
        changed();
      }
    } catch (error) {
      changed();
      throw error;
    }
  }
  return (
    <div className="download-actions">
      {!confirmDelete && (
        <div className="actions">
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
          aria-label="确认删除下载单"
        >
          <strong>删除《{c.work.title}》的下载单？</strong>
          <p>
            媒体库文件和当前仍在下载目录中的文件会保留。外部任务和其他下载单共用的任务继续由下载器管理。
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
      <Notice tone={action.message ? "error" : "warn"}>
        {action.message || (c.failure && controlNames[c.state] && c.failure)}
      </Notice>
    </div>
  );
}

const groups: [Group | "all", string][] = [
  ["all", "全部"],
  ["active", "进行中"],
  ["attention", "待处理"],
  ["done", "已入库"],
];

export function Collections() {
  const [tick, T] = useState(0);
  const [receipt, setReceipt] = useState(
    () => new URLSearchParams(location.hash.split("?")[1]).get("notice") || "",
  );
  const [group, setGroup] = useState<Group | "all">("all");
  const [name, setName] = useState("");
  useEffect(() => {
    const t = setInterval(() => T((v) => v + 1), 3500);
    return () => clearInterval(t);
  }, []);
  const { data, error } = useLoad("/collections", tick);
  const all: Data[] = data?.items || [];
  const needle = name.trim().toLowerCase();
  const items = all.filter(
    (c) =>
      (group === "all" || groupOf(c) === group) &&
      (!needle ||
        [c.work.title, c.work.original_title, ...(c.work.aliases || [])]
          .join("\n")
          .toLowerCase()
          .includes(needle)),
  );
  return (
    <>
      <Frame title="下载单">
        {(all.length > 6 || name.trim() !== "") && (
          <input
            type="search"
            className="collections-find"
            aria-label="按片名查找下载单"
            placeholder="按片名查找"
            value={name}
            onChange={(e) => setName(e.target.value)}
          />
        )}
      </Frame>
      {all.length > 0 && (
        <div className="segments" role="group" aria-label="按状态筛选">
          {groups.map(([key, label]) => (
            <button
              key={key}
              className={group === key ? "chosen" : ""}
              aria-pressed={group === key}
              onClick={() => setGroup(key)}
            >
              {label}
              <span className="count">
                {key === "all"
                  ? all.length
                  : all.filter((c) => groupOf(c) === key).length}
              </span>
            </button>
          ))}
        </div>
      )}
      <Notice tone={error ? "error" : "ok"}>{error || receipt}</Notice>
      {data && !all.length && (
        <Empty>
          还没有下载单。在首页选择作品、季和发行包，确认下载后会显示在这里。
          <button className="primary" onClick={() => go("/wall")}>
            浏览海报墙
          </button>
        </Empty>
      )}
      {all.length > 0 && !items.length && <Empty>这里没有符合条件的下载单。</Empty>}
      <div className="download-list">
        {items.map((c) => (
          <article key={c.id} className="download-card">
            <div className="cover">
              <Cover
                src={c.work.poster}
                fallback={c.work.poster_fallback}
                alt=""
              />
            </div>
            <div className="download-card-title">
              <h2>
                <a href={"#/collections/" + c.id}>{c.work.title}</a>
              </h2>
              <small>
                {c.work.year} · {c.work.kind === "movie" ? "电影" : c.progress.total + " 集"}{" "}
                · {c.work.provider.toUpperCase()}
              </small>
              <StatusPill collection={c} />
            </div>
            <div className="download-card-state">
              <Counts collection={c} />
              <DownloadProgress collection={c} />
            </div>
            <DownloadActions
              collection={c}
              changed={() => T((v) => v + 1)}
              removed={(message) => {
                setReceipt(message);
                T((v) => v + 1);
              }}
            />
          </article>
        ))}
      </div>
    </>
  );
}

const stateNames: Record<string, string> = {
  missing: "缺片",
  ready: "待入库",
  published: "已入库",
  mapping_conflict: "映射冲突",
  mapping_required: "待指定集号",
  subtitle_required: "待补字幕",
  subtitle_invalid: "字幕有误",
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

function rowState(r: Data): { label: string; tone: Tone | "muted" } {
  if (r.published) return { label: "已入库", tone: "ok" };
  if (r.status === "missing") return { label: "缺片", tone: "muted" };
  if (r.status === "ready") return { label: "待入库", tone: "info" };
  return { label: stateNames[r.status] || "待处理", tone: "warn" };
}

function subtitleState(r: Data): { label: string; tone: Tone | "muted" } {
  if (r.local_simplified && r.subtitle_satisfied)
    return { label: "自带简中", tone: "ok" };
  if (r.subtitle_satisfied) return { label: "字幕已满足", tone: "ok" };
  if (r.waived) return { label: "不再补字幕", tone: "muted" };
  return { label: "字幕待补", tone: r.downloaded ? "warn" : "muted" };
}

function OrderDiff({ collection: c }: { collection: Data }) {
  const [provider, P] = useState(c.work.provider as string),
    [id, I] = useState(String(c.work.source_id)),
    [order, O] = useState(String(c.order));
  const [difference, D] = useState<Data | null>(null),
    action = useAction();
  return (
    <section className="panel">
      <h2>集序对照</h2>
      <p className="muted">
        对照旧集号、目标集号与已入库文件，可按新范围另建下载单。
      </p>
      <div className="inline">
        <label>
          目标库
          <select
            value={provider}
            onChange={(e) => {
              P(e.target.value);
              I(
                e.target.value === c.work.provider
                  ? c.work.source_id
                  : c.work.external_ids?.[e.target.value] || "",
              );
              D(null);
              O("aired");
            }}
          >
            <option value="tmdb">TMDB</option>
            <option value="tvdb">TVDB</option>
          </select>
        </label>
        <label>
          目标作品 ID
          <input
            value={id}
            onChange={(e) => {
              I(e.target.value);
              D(null);
            }}
          />
        </label>
        <label>
          目标集序
          <select
            value={order}
            onChange={(e) => {
              O(e.target.value);
              D(null);
            }}
          >
            <option value="aired">Aired</option>
            {provider === "tvdb" && c.work.kind === "tv" && (
              <option value="dvd">DVD</option>
            )}
          </select>
        </label>
        <button
          disabled={!id || action.busy}
          onClick={() =>
            action.run(async () =>
              D(
                await api("/collections/" + c.id + "/compare-order", "POST", {
                  provider,
                  source_id: id,
                  order,
                }),
              ),
            )
          }
        >
          查看差异
        </button>
      </div>
      <Notice tone="error">{action.message}</Notice>
      {difference && (
        <>
          <div className="tablewrap">
            <table>
              <thead>
                <tr>
                  <th>原集号</th>
                  <th>目标集号</th>
                  <th>依据</th>
                  <th>既有文件</th>
                </tr>
              </thead>
              <tbody>
                {difference.changes.map((r: Data) => (
                  <tr key={r.from}>
                    <td>{r.from}</td>
                    <td>{r.to || "待匹配"}</td>
                    <td>{r.evidence}</td>
                    <td>
                      <code>{r.existing_path || "—"}</code>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <div className="actions">
            <button
              onClick={() =>
                go(
                  "/work/" +
                    [provider, c.work.kind, id].join("/") +
                    "?order=" +
                    encodeURIComponent(order) +
                    "&keys=" +
                    encodeURIComponent(difference.verified_keys.join(",")),
                )
              }
            >
              按新集序选择下载季
            </button>
          </div>
        </>
      )}
    </section>
  );
}

/* Says what this order is waiting for and goes straight to the place that settles it. */
function NextStep({
  collection: c,
  rows,
  open,
}: {
  collection: Data;
  rows: Data[];
  open: (tab: string) => void;
}) {
  if (c.cancelled || c.state !== "active") return null;
  const missing = rows.filter((r) => !r.downloaded);
  const blocked = rows.filter((r) => r.downloaded && r.issues?.length);
  const unsubbed = rows.filter(
    (r) => r.downloaded && !r.subtitle_satisfied && !r.waived,
  );
  const ready = rows.filter((r) => r.status === "ready" && !r.published);
  const packIssues = (c.report?.transfers || []).filter((t: Data) =>
    ["pack_review", "pack_incomplete", "conflict", "uncertain", "rejected", "blocked"].includes(
      t.status,
    ),
  );
  const collectionIssues = (c.report?.issues || []).filter((i: Data) => !i.key);
  const name = (list: Data[]) =>
    list
      .slice(0, 3)
      .map((r) => (r.key === "movie" ? "正片" : r.key))
      .join("、") + (list.length > 3 ? " 等 " + list.length + " 集" : "");
  const step =
    missing.length === rows.length && !c.download_progress?.count
      ? { text: "还没有片源，先搜索并选一个发行包。", to: "releases", label: "去选片源" }
      : packIssues.length
        ? { text: "下载任务需要核对文件清单或状态。", to: "releases", label: "查看下载任务" }
        : blocked.length
          ? { text: name(blocked) + " 需要处理，展开该集可看原因。", to: "targets", label: "查看逐集状态" }
          : collectionIssues.length
            ? { text: collectionIssues[0].message || "下载单有待处理项，请查看目标集提示。", to: "targets", label: "查看目标集" }
            : c.policy?.preview && ready.length
              ? { text: "已开启入库前预览，核对后再写入媒体库。", to: "plans", label: "去核对入库" }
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

export function Collection({ id }: { id: string }) {
  const [tick, T] = useState(0),
    [tab, B] = useState("targets"),
    [plan, V] = useState<Data | null>(null),
    [confirmCancel, CC] = useState(false);
  const [rel, R] = useState(""),
    [mapKeys, M] = useState(""),
    [expand, E] = useState("");
  useEffect(() => {
    const t = setInterval(() => T((x) => x + 1), 2500);
    return () => clearInterval(t);
  }, [id]);
  const { data: c, error } = useLoad("/collections/" + id, tick);
  const action = useAction(),
    change = () => T((v) => v + 1);
  const issueAction = async (payload: Data) => {
    await api("/issues/" + id + ".manual/resolve", "POST", payload);
    change();
  };
  if (!c)
    return (
      <Notice tone={error ? "error" : "info"}>
        {error || "正在读取下载单…"}
      </Notice>
    );
  const report = c.report || {},
    rows = reportRows(c),
    disabled = c.cancelled || c.state !== "active" || action.busy;
  const localSimplified = rows.filter((r) => r.local_simplified);
  const unsubbed = rows.filter(
    (r) => r.downloaded && !r.subtitle_satisfied && !r.waived,
  ).length;
  const notes: string[] = [
    localSimplified.length > 0 &&
      `源文件自带简中字幕 · ${localSimplified.length}/${rows.length} 集` +
        (localSimplified.every((r) => r.subtitle_satisfied)
          ? "，这些集无需另外下载字幕"
          : ""),
    report.source_cleanup?.message,
    report.fonts?.files > 0 && `${report.fonts.files} 个字体已在字体目录中`,
  ].filter(Boolean);
  return (
    <>
      <Back href="/collections">下载单</Back>
      <section className="hero collection-hero">
        <Backdrop src={c.work.poster} fallback={c.work.poster_fallback} />
        <div className="cover">
          <Cover
            src={c.work.poster}
            fallback={c.work.poster_fallback}
            alt={c.work.title}
          />
        </div>
        <div className="hero-body">
          <div className="hero-title">
            <div>
              <h1>{c.work.title}</h1>
              <div className="hero-meta">
                <StatusPill collection={c} />
                {[
                  c.work.year,
                  c.work.kind === "movie" ? "电影" : c.progress.total + " 集",
                  c.work.provider.toUpperCase() + " " + c.order.toUpperCase(),
                ]
                  .filter(Boolean)
                  .map((part) => (
                    <span key={part}>{part}</span>
                  ))}
              </div>
            </div>
            <DownloadActions
              collection={c}
              changed={change}
              removed={(message) =>
                go("/collections?notice=" + encodeURIComponent(message))
              }
            />
          </div>
        </div>
        <div className="collection-progress">
          <Counts collection={c} />
          <DownloadProgress collection={c} />
        </div>
      </section>
      <NextStep collection={c} rows={rows} open={B} />
      {notes.length > 0 && (
        <ul className="collection-notes">
          {notes.map((note) => (
            <li key={note}>{note}</li>
          ))}
        </ul>
      )}
      {report.fonts?.problems?.map((problem: string, i: number) => (
        <Notice key={i} tone="warn">
          {problem}
        </Notice>
      ))}
      <Notice tone="error">
        {error ||
          action.message ||
          (c.failure && "后台任务待重试：" + c.failure)}
      </Notice>
      <div className="tabs" role="group" aria-label="下载单内容">
        {[
          ["targets", "目标集"],
          ["releases", "片源与下载"],
          ["subs", "字幕"],
          ["plans", "入库预览"],
          ["order", "集序对照"],
          ["history", "记录"],
        ].map(([k, n]) => (
          <button
            key={k}
            className={tab === k ? "on" : ""}
            aria-pressed={tab === k}
            onClick={() => B(k)}
          >
            {n}
            {k === "subs" && unsubbed > 0 && (
              <span className="count count-warn" aria-hidden="true">
                {unsubbed}
              </span>
            )}
          </button>
        ))}
      </div>
      {tab === "releases" && <Releases collection={c} onChange={change} />}
      {tab === "subs" && <Subtitles collection={c} onChange={change} />}
      {tab === "targets" && (
        <section className="panel">
          <div className="sectionline">
            <h2>逐集状态</h2>
            <button
              className={rows.some((r) => !r.downloaded) ? "primary" : ""}
              disabled={disabled}
              onClick={() => B("releases")}
            >
              选择片源 →
            </button>
          </div>
          {report.issues
            ?.filter((i: Data) => !i.key)
            .map((i: Data) => (
              <Notice key={i.id} tone="warn">
                {i.message || i.code}
                {i.relative && " · " + i.relative}
              </Notice>
            ))}
          <div className="ep-list">
            {rows.map((r) => {
              const open = expand === r.key;
              const sub = subtitleState(r);
              const state = rowState(r);
              return (
                <div className={"ep" + (open ? " is-open" : "")} key={r.key}>
                  <button
                    className="ep-row"
                    aria-expanded={open}
                    title={open ? "收起详情" : "查看详情"}
                    onClick={() => E(open ? "" : r.key)}
                  >
                    <b className="ep-key">{r.key === "movie" ? "电影" : r.key}</b>
                    <span className="ep-title">{r.title}</span>
                    <span className="ep-states">
                      <Pill tone={r.downloaded ? "ok" : "muted"}>
                        {r.downloaded ? "已下载" : "未下载"}
                      </Pill>
                      <Pill tone={sub.tone}>{sub.label}</Pill>
                      <Pill tone={state.tone}>{state.label}</Pill>
                    </span>
                    <Icon name="down" size={16} />
                  </button>
                  {open && (
                    <div className="ep-detail">
                      {r.issues?.map((i: Data, n: number) => (
                        <Notice key={n} tone="warn">
                          {i.message}
                        </Notice>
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
                          <p className="muted">还没有对应这一集的文件。</p>
                        )}
                      {(r.candidates?.length > 0 ||
                        (!r.subtitle_satisfied && r.downloaded)) && (
                        <div className="actions">
                          {r.candidates?.map((s: Data) => (
                            <button
                              key={s.id}
                              disabled={disabled}
                              onClick={() =>
                                action.run(() =>
                                  issueAction({
                                    action: "subtitle",
                                    key: r.key,
                                    candidate_id: s.id,
                                  }),
                                )
                              }
                            >
                              {s.label || s.name || s.id} · 选用
                            </button>
                          ))}
                          {!r.subtitle_satisfied && r.downloaded && (
                            <>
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
                            </>
                          )}
                        </div>
                      )}
                    </div>
                  )}
                </div>
              );
            })}
          </div>
          <details>
            <summary>修正文件与目标集的对应</summary>
            <div className="inline map-form">
              <label>
                下载文件相对路径
                <input
                  value={rel}
                  onChange={(e) => R(e.target.value)}
                  list="asset-paths"
                />
              </label>
              <datalist id="asset-paths">
                {[
                  ...new Set(
                    [
                      ...rows.map((r) => r.relative),
                      ...(report.issues || []).flatMap((i: Data) => [
                        i.relative,
                        ...(i.assets || []).map((a: Data) => a.relative),
                      ]),
                      ...(report.extras || []).map((a: Data) => a.relative),
                    ].filter(Boolean),
                  ),
                ].map((x: any) => (
                  <option key={x} value={x} />
                ))}
              </datalist>
              <label>
                对应集号（逗号分隔）
                <input
                  value={mapKeys}
                  placeholder="S01E01,S01E02"
                  onChange={(e) => M(e.target.value)}
                />
              </label>
              <button
                disabled={disabled || !rel}
                onClick={() =>
                  action.run(() =>
                    issueAction({
                      action: "map",
                      relative: rel,
                      keys: mapKeys.split(/[,， ]+/).filter(Boolean),
                    }),
                  )
                }
              >
                保存映射
              </button>
            </div>
          </details>
          {report.extras?.length > 0 && (
            <details>
              <summary>附属文件（{report.extras.length}）</summary>
              {report.extras.map((x: Data, i: number) => (
                <div className="pathrow" key={i}>
                  <code>{x.relative}</code>
                  <small>
                    {{ extra: "附加视频", auxiliary: "附属文件" }[
                      String(x.type)
                    ] ||
                      x.type ||
                      x.kind}
                    {x.destination &&
                      " · " + (x.published ? "已整理" : "待整理") + "　" + x.destination}
                  </small>
                </div>
              ))}
            </details>
          )}
        </section>
      )}
      {tab === "order" && <OrderDiff collection={c} />}
      {tab === "plans" && (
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
                disabled={disabled}
                onClick={() =>
                  action.run(async () =>
                    V(await api("/collections/" + id + "/plans", "POST", {})),
                  )
                }
              >
                生成预览
              </button>
              {plan && (
                <button
                  className="primary"
                  disabled={disabled || !(plan.files?.length || plan.layout_changes?.length)}
                  onClick={() =>
                    action.run(async () => {
                      await api("/plans/" + plan.id + "/apply", "POST", {
                        plan_version: plan.plan_version,
                      });
                      V(null);
                      change();
                    })
                  }
                >
                  执行此计划
                </button>
              )}
            </div>
          </div>
          {c.work.kind === "movie" &&
            c.work.provider === "tvdb" &&
            !(c.work.external_ids?.tmdb || c.work.external_ids?.imdb) && (
              <Notice tone="warn">
                该电影缺少可核实的 TMDB 或 IMDb 标识，将使用片名和年份命名。请在
                Plex 中核对匹配结果。
              </Notice>
            )}
          {plan && (
            <div className="plan">
              {plan.layout_changes?.length ? <p>更新 {plan.layout_changes.length} 个已入库文件的命名</p> : <p>
                {plan.files?.length || 0} 个文件 · 预计写入{" "}
                {(Number(plan.required_bytes || 0) / 1048576).toFixed(1)} MiB
              </p>}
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
            </div>
          )}
        </section>
      )}
      {tab === "history" && (
        <section className="panel">
          <div className="sectionline">
            <h2>任务记录</h2>
            <div className="inline">
              <button
                disabled={disabled}
                onClick={() =>
                  action.run(async () => {
                    await api("/collections/" + id + "/retry", "POST", {});
                    change();
                  })
                }
              >
                <Icon name="refresh" size={15} />
                重试当前阶段
              </button>
              <button
                className="quiet"
                disabled={disabled}
                onClick={() => CC(!confirmCancel)}
              >
                停止跟踪
              </button>
            </div>
          </div>
          {confirmCancel && (
            <div className="notice notice-warn stop-confirm">
              <span>
                停止后，该下载单将结束自动整理和清理，之后可在页面顶部恢复跟踪。
              </span>
              <button
                className="danger"
                disabled={disabled}
                onClick={() =>
                  action.run(async () => {
                    await api("/collections/" + id + "/cancel", "POST", {});
                    CC(false);
                    change();
                  })
                }
              >
                确认停止
              </button>
            </div>
          )}
          <ol className="history">
            {c.history?.map((v: Data, i: number) => (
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
        </section>
      )}
      {c.progress.published > 0 && (
        <div className="footnote">
          文件已入库，待 Plex 扫描
          {c.progress.waived > 0 && ` · ${c.progress.waived} 集不再补字幕`}
        </div>
      )}
    </>
  );
}
