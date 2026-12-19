import { useState } from "react";
import { Notice } from "../components/ui";
import { api, Data } from "../api/client";
import { useAction, useLoad } from "../api/load";
import { go } from "../lib/navigation";
import type { CollectionDetail, CompareOrderRequest } from "../api/types";

// 片单的集序：aired、dvd，或 TMDB 剧集组（"group:<剧集组 ID>"）。
export function orderName(order: string) {
  return order.startsWith("group:") ? "剧集组" : order.toUpperCase();
}

export function OrderDiff({ collection: c }: { collection: CollectionDetail }) {
  const [provider, P] = useState(c.work.provider),
    [id, I] = useState(String(c.work.source_id)),
    [order, O] = useState(c.order);
  const [difference, D] = useState<Data | null>(null),
    action = useAction();
  // TMDB 剧集的剧集组也能当目标集序。
  const groups: Data[] =
    useLoad(
      provider === "tmdb" && c.work.kind === "tv" && /^\d+$/.test(id)
        ? "/works/tmdb/tv/" + id + "/episode-groups"
        : "",
      0,
      true,
    ).data?.items || [];
  return (
    <section className="panel">
      <h2>集序对照</h2>
      <p className="muted">
        对照旧集号、目标集号与已入库文件，可按新范围另建片单。
      </p>
      <div className="inline">
        <label>
          目标库
          <select
            value={provider}
            onChange={(e) => {
              P(e.target.value as typeof provider);
              I(
                e.target.value === c.work.provider
                  ? String(c.work.source_id)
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
              // 剧集组属于某一部剧，换了目标作品就回到播出集序。
              if (order.startsWith("group:")) O("aired");
            }}
          />
        </label>
        <label>
          目标集序
          <select
            value={order}
            onChange={(e) => {
              O(e.target.value as typeof order);
              D(null);
            }}
          >
            <option value="aired">Aired</option>
            {provider === "tvdb" && c.work.kind === "tv" && (
              <option value="dvd">DVD</option>
            )}
            {groups.map((g) => (
              <option key={g.id} value={"group:" + g.id}>
                剧集组：{g.name || g.id}
              </option>
            ))}
            {order.startsWith("group:") &&
              !groups.some((g) => "group:" + g.id === order) && (
                <option value={order}>剧集组：{order.slice(6)}</option>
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
                } satisfies CompareOrderRequest),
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
