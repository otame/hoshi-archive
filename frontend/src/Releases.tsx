import React, { useEffect, useRef, useState } from "react";
import { api, bytes, Data, Empty, file64, go, Notice, useAction } from "./ui";

const sourceNames: Record<string, string> = {
  nyaa: "Nyaa",
  dmhy: "动漫花园",
  u2: "U2",
  manual: "手动导入",
};
const typeNames: Record<string, string> = {
  bdrip: "BDRip",
  remux: "BD Remux",
  disc: "原盘",
  web: "WEB / TV",
  unknown: "来源未标明",
};
const states: Record<string, string> = {
  queued: "待提交",
  submitting: "提交中",
  uncertain: "待核对",
  metadata: "等元数据",
  downloading: "下载中",
  paused_remote: "下载器已暂停",
  checking: "校验 / 搬移",
  waiting_files: "等文件",
  ready: "可整理",
  retiring: "正在清理源文件",
  retired: "已入库，源文件已清理",
  conflict: "来源冲突",
  rejected: "提交被拒",
  demo_manual: "仅记录",
  bound: "已绑定",
  blocked: "待处理",
  pack_review: "整季文件待核对",
  pack_incomplete: "正片未覆盖整季",
};

export default function Releases({
  collection,
  onChange,
  selection,
}: {
  collection: Data;
  onChange?: () => void;
  selection?: Data;
}) {
  const cid = collection.id,
    prefix = "/collections/" + cid;
  const [sources, setSources] = useState(
    selection ? ["nyaa", "dmhy"] : ["nyaa", "dmhy", "u2"],
  );
  const [query, setQuery] = useState("");
  const [filter, setFilter] = useState("bd");
  const [result, setResult] = useState<Data | null>(null);
  const [chosen, setChosen] = useState<Data | null>(null);
  const confirmation = useRef<HTMLElement>(null);
  const chosenButton = useRef<HTMLButtonElement | null>(null);
  const [origin, setOrigin] = useState("");
  const [magnet, setMagnet] = useState("");
  const [torrent, setTorrent] = useState<File | null>(null);
  const torrentInput = useRef<HTMLInputElement>(null);
  const [receipt, setReceipt] = useState("");
  const [refreshError, setRefreshError] = useState("");
  const [bind, setBind] = useState<Record<string, string>>({});
  const [localTransfers, setLocalTransfers] = useState<Data[]>([]);
  const action = useAction();
  const disabled =
    collection.cancelled ||
    (collection.state && collection.state !== "active") ||
    action.busy ||
    (selection && !selection.keys.length);

  useEffect(() => {
    if (chosen) confirmation.current?.focus();
  }, [chosen]);

  // Keep a user's chosen origin and results while the parent polls the collection.
  useEffect(() => {
    if (selection) return;
    setResult(null);
    setChosen(null);
    setReceipt("");
    setQuery("");
    setLocalTransfers([]);
    setRefreshError("");
    let active = true;
    api(prefix + "/transfers")
      .then((x) => active && setLocalTransfers(x.items))
      .catch((e) => active && setRefreshError(e.message));
    const previous = sessionStorage.getItem("release-search:" + cid);
    if (previous)
      api("/searches/" + previous)
        .then((r) => active && setResult(r))
        .catch(() => sessionStorage.removeItem("release-search:" + cid));
    return () => {
      active = false;
    };
  }, [cid, prefix]);

  useEffect(() => {
    if (!result || result.status !== "searching") return;
    let active = true;
    const timer = setTimeout(
      () =>
        api("/searches/" + result.id)
          .then((r) => {
            if (active) {
              setResult(r);
              setRefreshError("");
            }
          })
          .catch((e) => {
            if (active) {
              setRefreshError(e.message);
              setResult({ ...result, status: "interrupted" });
            }
          }),
      900,
    );
    return () => {
      active = false;
      clearTimeout(timer);
    };
  }, [result]);

  async function find() {
    setReceipt("");
    setChosen(null);
    setRefreshError("");
    const r = await api(
      selection ? "/work-searches" : prefix + "/searches",
      "POST",
      { ...selection, sources, query },
    );
    if (!selection) sessionStorage.setItem("release-search:" + cid, r.id);
    setResult(r);
  }
  async function submit(payload: Data) {
    const draft = selection && result;
    const accepted = await api(draft ? "/work-searches/" + draft.id + "/download" : prefix + "/transfers", "POST", payload);
    if (draft) {
      go("/collections/" + accepted.collection_id);
      return;
    }
    setLocalTransfers((old) => [...old.filter((t) => t.id !== accepted.id), accepted]);
    setReceipt("下载任务已受理 · " + accepted.title);
    setChosen(null);
    if (payload.magnet)
      setMagnet((current) => current.trim() === payload.magnet ? "" : current);
    if (payload.torrent_base64 && torrentInput.current?.files?.[0] === torrent) {
      torrentInput.current.value = "";
      setTorrent(null);
    }
    onChange?.();
  }
  const candidates: Data[] = (result?.items || []).filter(
    (r: Data) =>
      filter === "all" ||
      (filter === "bd"
        ? ["bdrip", "remux"].includes(r.type)
        : r.type === filter),
  );
  const transfers = new Map<string, Data>();
  [...localTransfers, ...(collection.report?.transfers || [])].forEach((t) =>
    transfers.set(t.id, t),
  );

  return (
    <>
      <section className="panel">
        <h2>{selection ? "搜索片源" : "搜索发行包"}</h2>
        <form
          className="inline"
          onSubmit={(e) => {
            e.preventDefault();
            action.run(find);
          }}
        >
          <div
            className="checkrow release-sources"
            role="group"
            aria-label="片源站点"
          >
            {["nyaa", "dmhy", "u2"].map((name) => (
              <label key={name}>
                <input
                  type="checkbox"
                  checked={sources.includes(name)}
                  onChange={(e) => {
                    setChosen(null);
                    setResult(null);
                    setSources(
                      e.target.checked
                        ? [...sources, name]
                        : sources.filter((s) => s !== name),
                    );
                  }}
                />
                {sourceNames[name]}
              </label>
            ))}
          </div>
          <label>
            自定义搜索词
            <input
              value={query}
              placeholder="自动使用片名和别名"
              onChange={(e) => {
                setQuery(e.target.value);
                setChosen(null);
                setResult(null);
              }}
            />
          </label>
          <button className="primary" disabled={disabled || !sources.length}>
            搜索片源
          </button>
        </form>
        <Notice>{action.message || refreshError || receipt}</Notice>
        {result && (
          <>
            <div className="sectionline">
              <h3>发行包 · {candidates.length}</h3>
              <label>
                片源类型{" "}
                <select
                  value={filter}
                  onChange={(e) => setFilter(e.target.value)}
                >
                  <option value="bd">蓝光压制 / Remux</option>
                  <option value="all">全部</option>
                  {Object.entries(typeNames).map(([k, v]) => (
                    <option value={k} key={k}>
                      {v}
                    </option>
                  ))}
                </select>
              </label>
            </div>
            <div className="pathrow">
              {result.sources.map((s: Data) => (
                <div key={s.source}>
                  <b>{sourceNames[s.source]}</b>　{s.message}　
                  {s.queries?.length > 0 && (
                    <small>搜索词　{s.queries.join(" / ")}　</small>
                  )}
                  {s.has_more && (
                    <button
                      className="textbtn"
                      disabled={disabled || s.status === "searching"}
                      onClick={() =>
                        action.run(async () =>
                          setResult(
                            await api(
                              "/searches/" + result.id + "/more",
                              "POST",
                              { source: s.source },
                            ),
                          ),
                        )
                      }
                    >
                      {["ok", "empty", "searching"].includes(s.status)
                        ? "载入更多"
                        : "重试此来源"}
                    </button>
                  )}
                </div>
              ))}
            </div>
            {candidates.length === 0 && (
              <Empty>
                {result.status === "searching"
                  ? "正在搜索所选来源…"
                  : "当前范围内没有符合筛选条件的发行包。"}
              </Empty>
            )}
            {candidates.map((r) => (
              <div className="pathrow" key={r.id}>
                <div className="sectionline">
                  <div>
                    <strong>{r.title}</strong>
                    <p className="muted">
                      {[
                        typeNames[r.type],
                        r.pack_status === "review" && "将按文件清单核对集数",
                        r.pack_status === "season" && "整季包",
                        r.group,
                        r.resolution,
                        r.codec,
                        r.bit_depth && r.bit_depth + "bit",
                        bytes(r.size_bytes),
                        r.seeders == null
                          ? "做种数未知"
                          : r.seeders + " 人做种",
                        r.coverage &&
                          "预计覆盖 " +
                            r.coverage +
                            "（含 " +
                            r.estimated_targets +
                            " 个目标集）",
                        r.preference_matches?.length > 0 &&
                          "符合偏好：" + r.preference_matches.join("、"),
                      ]
                        .filter(Boolean)
                        .join(" · ")}
                    </p>
                  </div>
                  <button
                    disabled={disabled}
                    onClick={(event) => {
                      chosenButton.current = event.currentTarget;
                      setChosen(r);
                      setOrigin(r.origins[0].id);
                      setReceipt("");
                    }}
                  >
                    选择发行包
                  </button>
                </div>
                <small>
                  {r.sources
                    .map((s: string) => sourceNames[s] || s)
                    .join(" / ")}
                  　{r.published?.slice(0, 10)}
                </small>
              </div>
            ))}
          </>
        )}
        {chosen && (
          <section
            className="notice"
            aria-label="确认发行包"
            tabIndex={-1}
            ref={confirmation}
          >
            <h3>确认整包下载</h3>
            <strong>{chosen.title}</strong>
            <p>{bytes(chosen.size_bytes)} · 按下载单范围整理</p>
            <label>
              下载来源{" "}
              <select
                value={origin}
                onChange={(e) => setOrigin(e.target.value)}
              >
                {chosen.origins.map((o: Data) => (
                  <option key={o.id} value={o.id}>
                    {sourceNames[o.source]}
                  </option>
                ))}
              </select>
            </label>
            　
            {chosen.origins.find((o: Data) => o.id === origin)?.detail_url && (
              <a
                target="_blank"
                rel="noreferrer"
                href={
                  chosen.origins.find((o: Data) => o.id === origin).detail_url
                }
              >
                查看来源帖 ↗
              </a>
            )}
            <div className="actions">
              <button
                className="primary"
                disabled={disabled}
                onClick={() =>
                  action.run(() =>
                    submit({
                      release_id: chosen.id,
                      origin_id: origin,
                      idempotency_key: "release:" + chosen.id + ":" + origin,
                    }),
                  )
                }
              >
                确认下载
              </button>
              <button
                onClick={() => {
                  setChosen(null);
                  chosenButton.current?.focus();
                }}
              >
                返回比较
              </button>
            </div>
          </section>
        )}
      </section>
      {!selection && (
        <section className="panel">
          <details>
            <summary>手动导入磁力或种子</summary>
            <div className="inline">
              <label>
                磁力链接
                <input
                  type="text"
                  placeholder="magnet:?xt=…"
                  value={magnet}
                  onChange={(e) => {
                    setMagnet(e.target.value);
                  }}
                />
              </label>
              <button
                disabled={disabled || !magnet.trim()}
                onClick={() =>
                  action.run(() =>
                    submit({
                      magnet: magnet.trim(),
                    }),
                  )
                }
              >
                提交磁力
              </button>
            </div>
            <div className="inline">
              <label>
                原始种子
                <input
                  type="file"
                  ref={torrentInput}
                  accept=".torrent,application/x-bittorrent"
                  onChange={(e) => {
                    setTorrent(e.target.files?.[0] || null);
                  }}
                />
              </label>
              <button
                disabled={disabled || !torrent}
                onClick={() =>
                  torrent &&
                  action.run(async () => {
                    if (torrent.size > 16 * 1024 * 1024)
                      throw new Error("种子最大为 16 MiB");
                    await submit({
                      torrent_base64: await file64(torrent),
                      filename: torrent.name,
                    });
                  })
                }
              >
                提交原始种子
              </button>
            </div>
          </details>
        </section>
      )}
      {transfers.size > 0 && (
        <section className="panel">
          <h2>下载器任务</h2>
          {[...transfers.values()].map((t) => (
            <div key={t.id} className="pathrow">
              <b>{t.title}</b>
              <div>
                {states[t.status] || t.status} · {Math.round(t.progress * 100)}%
                · {sourceNames[t.source] || t.source}
              </div>
              <small>{t.message}</small>
              {t.status === "pack_review" && (
                <button disabled={disabled} onClick={() => action.run(async () => {
                  await api(prefix + "/transfers/" + t.id + "/confirm-season", "POST", {confirm_season_pack: true});
                  setReceipt("已确认整季覆盖，正在复核文件");
                  onChange?.();
                })}>我已核对下载器文件清单，确认覆盖整季</button>
              )}
              {t.status !== "retired" && t.status !== "retiring" && <p>
                {t.verified_keys?.length
                  ? "文件清单已核对覆盖 " + t.verified_keys.join("、")
                  : t.status === "ready"
                    ? "文件清单中暂无已核对的目标集"
                    : "等待可核对的文件清单"}
              </p>}
              {["conflict", "uncertain", "rejected"].includes(t.status) && (
                <details>
                  <summary>核对已有下载</summary>
                  <label>
                    下载器内的 infohash
                    <input
                      value={bind[t.id] || ""}
                      onChange={(e) =>
                        setBind({ ...bind, [t.id]: e.target.value })
                      }
                    />
                  </label>
                  <button
                    disabled={disabled || !bind[t.id]?.trim()}
                    onClick={() =>
                      action.run(async () => {
                        await api(
                          prefix + "/transfers/" + t.id + "/reconcile",
                          "POST",
                          { remote_hash: bind[t.id].trim().toLowerCase() },
                        );
                        onChange?.();
                      })
                    }
                  >
                    绑定现有任务
                  </button>
                  {t.status !== "conflict" && (
                    <button
                      disabled={disabled}
                      onClick={() =>
                        action.run(async () => {
                          await api(
                            prefix + "/transfers/" + t.id + "/reconcile",
                            "POST",
                            { confirm_resubmit: true },
                          );
                          onChange?.();
                        })
                      }
                    >
                      已核对无任务，重新提交
                    </button>
                  )}
                </details>
              )}
            </div>
          ))}
        </section>
      )}
    </>
  );
}
