import React, { useState, useEffect } from "react";
import {
  api,
  bytes,
  Data,
  Empty,
  Frame,
  go,
  Notice,
  useAction,
  useLoad,
} from "./ui";
import Releases from "./Releases";
import Subtitles from "./Subtitles";

function Counts({ p }: { p: Data }) {
  return (
    <div className="counts">
      {[
        ["downloaded", "目标已下载"],
        ["subtitled", "对白字幕满足"],
        ["published", "文件已入库"],
      ].map(([key, title]) => (
        <div key={key}>
          <span>{title}</span>
          <strong>
            {p[key] || 0}
            <em> / {p.total || 0}</em>
          </strong>
          <progress max={p.total || 1} value={p[key] || 0} />
        </div>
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

function downloadStatus(c: Data) {
  if (controlNames[c.state]) return controlNames[c.state];
  if (c.cancelled) return "已停止跟踪";
  if (c.report?.complete) {
    if (c.report.source_cleanup?.status === "completed") return "已入库，源文件已清理";
    if (c.report.source_cleanup?.status === "pending") return "已入库，待清理源文件";
    return "已入库";
  }
  const p = c.download_progress;
  if (!p?.count) return "等待选择片源";
  if (p.fraction === 1) return "下载完成";
  if (p.statuses.includes("downloading")) return "下载中";
  if (p.statuses.includes("checking")) return "校验中";
  if (p.statuses.includes("paused_remote")) return "下载器已暂停";
  if (p.statuses.includes("metadata")) return "等待种子元数据";
  if (c.failure || c.report?.issues?.length) return "待处理";
  return "等待下载";
}

function DownloadProgress({ collection: c }: { collection: Data }) {
  const p = c.download_progress;
  if (!p?.count) return <span className="muted">{downloadStatus(c)}</span>;
  const percent =
    typeof p.fraction === "number" ? Math.round(p.fraction * 1000) / 10 : null;
  return (
    <div className="download-progress">
      <div>
        <b>{downloadStatus(c)}</b>
        <span>{percent === null ? "等待下载大小" : percent + "%"}</span>
      </div>
      <progress aria-label="下载进度" max={100} value={percent ?? undefined} />
      {p.known > 0 && (
        <small>
          {bytes(p.completed_bytes)} / {bytes(p.total_bytes)}
          {p.known < p.count && " · 部分任务大小待定"}
        </small>
      )}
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
  const resume = c.state === "paused" || c.state === "resuming";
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
          {!deleting && !c.cancelled && !c.report?.complete && (
            <button
              disabled={action.busy}
              onClick={() =>
                action.run(() => control(resume ? "resume" : "pause"))
              }
            >
              {resume ? "继续" : c.state === "pausing" ? "重试暂停" : "暂停"}
            </button>
          )}
          <button disabled={action.busy} onClick={() => setConfirmDelete(true)}>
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
              className="delete-download"
              disabled={action.busy}
              onClick={() => action.run(() => control("delete"))}
            >
              确认删除
            </button>
          </div>
        </div>
      )}
      <Notice>
        {action.message || (c.failure && controlNames[c.state] && c.failure)}
      </Notice>
    </div>
  );
}

export function Collections() {
  const [tick, T] = useState(0);
  const [receipt, setReceipt] = useState(
    () => new URLSearchParams(location.hash.split("?")[1]).get("notice") || "",
  );
  useEffect(() => {
    const t = setInterval(() => T((v) => v + 1), 3500);
    return () => clearInterval(t);
  }, []);
  const { data, error } = useLoad("/collections", tick);
  return (
    <>
      <Frame title="下载单" />
      <Notice>{error || receipt}</Notice>
      {data && !data.items.length && (
        <Empty>
          还没有下载单。在首页选择作品、季和发行包，确认下载后会显示在这里。
          <button onClick={() => go("/wall")}>浏览海报墙</button>
        </Empty>
      )}
      {data?.items.map((c: Data) => (
        <article key={c.id} className="download-card panel">
          <div className="download-card-title">
            <h2>
              <a href={"#/collections/" + c.id}>{c.work.title}</a>
            </h2>
            <small>
              {c.work.provider.toUpperCase()} · {c.work.year} ·{" "}
              {c.progress.total} 项
            </small>
          </div>
          <DownloadProgress collection={c} />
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
    </>
  );
}

const stateNames: Record<string, string> = {
  missing: "缺片",
  ready: "待入库",
  published: "已入库",
  mapping_conflict: "映射冲突",
  subtitle_required: "待补字幕",
  target_conflict: "目标冲突",
};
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
      <Notice>{action.message}</Notice>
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
                    <td>{r.existing_path || "—"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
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
        </>
      )}
    </section>
  );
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
  if (!c) return <Notice>{error || "正在读取下载单…"}</Notice>;
  const report = c.report || {},
    rows: Data[] =
      report.rows || c.targets.map((t: Data) => ({ ...t, status: "missing" })),
    disabled = c.cancelled || c.state !== "active" || action.busy;
  const localSimplified = rows.filter((r) => r.local_simplified);
  return (
    <>
      <button className="back" onClick={() => go("/collections")}>
        ← 下载单
      </button>
      <Frame
        title={c.work.title}
        tag={
          c.work.provider.toUpperCase() +
          " · " +
          c.work.year +
          "　/　" +
          c.order.toUpperCase()
        }
      >
        <DownloadActions
          collection={c}
          changed={change}
          removed={(message) =>
            go("/collections?notice=" + encodeURIComponent(message))
          }
        />
      </Frame>
      <DownloadProgress collection={c} />
      <Counts p={c.progress} />
      {report.source_cleanup?.message && (
        <Notice>{report.source_cleanup.message}</Notice>
      )}
      {localSimplified.length > 0 && (
        <Notice>
          源文件自带简中字幕 · {localSimplified.length}/{rows.length} 集
          {localSimplified.every((r) => r.subtitle_satisfied) && "。这些集无需另外下载字幕。"}
        </Notice>
      )}
      <Notice>
        {error ||
          action.message ||
          (c.failure && "后台任务待重试：" + c.failure)}
      </Notice>
      <div className="tabs">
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
            onClick={() => B(k)}
          >
            {n}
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
              className="primary"
              disabled={disabled}
              onClick={() => B("releases")}
            >
              选择片源 →
            </button>
          </div>
          {report.issues
            ?.filter((i: Data) => !i.key)
            .map((i: Data) => (
              <Notice key={i.id}>
                {i.message || i.code}
                {i.relative && " · " + i.relative}
              </Notice>
            ))}
          <div className="tablewrap">
            <table>
              <thead>
                <tr>
                  <th>目标集</th>
                  <th>下载</th>
                  <th>字幕</th>
                  <th>入库</th>
                  <th>详情</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((r) => (
                  <React.Fragment key={r.key}>
                    <tr>
                      <td>
                        <b>{r.key}</b>　<span className="muted">{r.title}</span>
                      </td>
                      <td>{r.downloaded ? "已下载" : "缺片"}</td>
                      <td>
                        {r.local_simplified && r.subtitle_satisfied
                          ? "自带简中"
                          : r.subtitle_satisfied
                          ? "已满足"
                          : r.waived
                            ? "已放行"
                            : "待补全"}
                      </td>
                      <td>
                        {r.published
                          ? "已入库"
                          : stateNames[r.status] || r.status}
                      </td>
                      <td>
                        <button
                          className="textbtn"
                          aria-expanded={expand === r.key}
                          onClick={() => E(expand === r.key ? "" : r.key)}
                        >
                          查看
                        </button>
                      </td>
                    </tr>
                    {expand === r.key && (
                      <tr>
                        <td colSpan={5} className="rowdetail">
                          {r.issues?.map((i: Data, n: number) => (
                            <p key={n}>{i.message}</p>
                          ))}
                          {r.source && (
                            <p>
                              下载文件　<code>{r.source}</code>
                            </p>
                          )}
                          {r.destination && (
                            <p>
                              媒体库　<code>{r.destination}</code>
                            </p>
                          )}
                          {r.external_audio?.map((name: string) => (
                            <p key={name}>外挂音频　<code>{name}</code></p>
                          ))}
                          {r.audio_mux && (
                            <p>已合入 {r.audio_mux.added} 条音轨，默认播放第 {r.audio_mux.track} 条音轨（{r.audio_mux.channels} 声道）。</p>
                          )}
                          {r.subtitle && (
                            <p>
                              字幕　
                              {r.subtitle.label ||
                                r.subtitle.name ||
                                r.subtitle.id}
                            </p>
                          )}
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
                                允许无字幕入库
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
                        </td>
                      </tr>
                    )}
                  </React.Fragment>
                ))}
              </tbody>
            </table>
          </div>
          <details>
            <summary>修正文件与目标集的对应</summary>
            <div className="inline">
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
                <p key={i}>
                  {x.relative} · {x.type === "extra" ? "附加视频" : x.type || x.kind}
                  {x.destination && <small>　{x.published ? "已整理" : "待整理"}　{x.destination}</small>}
                </p>
              ))}
            </details>
          )}
        </section>
      )}
      {tab === "order" && <OrderDiff collection={c} />}
      {tab === "plans" && (
        <section className="panel">
          <h2>入库预览</h2>
          {c.work.kind === "movie" &&
            c.work.provider === "tvdb" &&
            !(c.work.external_ids?.tmdb || c.work.external_ids?.imdb) && (
              <Notice>
                该电影缺少可核实的 TMDB 或 IMDb 标识，将使用片名和年份命名。请在
                Plex 中核对匹配结果。
              </Notice>
            )}
          <p className="muted">{c.library_root}</p>
          <div className="actions">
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
          {plan && (
            <>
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
                <Notice key={n}>
                  {i.key} {i.message}
                </Notice>
              ))}
              {plan.files?.map((f: Data, n: number) => (
                <div className="pathrow" key={n}>
                  <small>
                    {f.key} · {f.kind === "extra" ? "附加视频" : f.kind === "video" ? "视频" : "字幕"} ·{" "}
                    {{ hardlink: "硬链接", copy: "复制", mux: "无损合并音轨", existing: "已有文件" }[
                      String(f.mode)
                    ] || f.mode}
                  </small>
                  <code>{f.source}</code>
                  {f.audio?.map((audio: Data) => <code key={audio.path}>＋ {audio.relative}</code>)}
                  <code>→ {f.destination}</code>
                </div>
              ))}
            </>
          )}
        </section>
      )}
      {tab === "history" && (
        <section className="panel">
          <h2>任务记录</h2>
          {c.history?.map((v: Data, i: number) => (
            <div className="pathrow" key={i}>
              <small>
                {new Date(v.time).toLocaleString("zh-CN", { hour12: false })}　{v.label}
              </small>
              {v.message}
            </div>
          ))}
          <div className="actions">
            <button
              disabled={disabled}
              onClick={() =>
                action.run(async () => {
                  await api("/collections/" + id + "/retry", "POST", {});
                  change();
                })
              }
            >
              重试当前阶段
            </button>
            <button disabled={disabled} onClick={() => CC(!confirmCancel)}>
              停止跟踪
            </button>
          </div>
          {confirmCancel && (
            <div className="notice">
              停止后，该下载单将结束自动整理和清理。{" "}
              <button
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
        </section>
      )}
      {c.progress.published > 0 && (
        <div className="footnote">
          文件已入库，待 Plex 扫描 · 字幕放行 {c.progress.waived || 0} 项
        </div>
      )}
    </>
  );
}
