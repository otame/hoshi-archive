import { useState } from "react";
import { Notice, Pill } from "../components/ui";
import { api } from "../api/client";
import { useAction, useLoad } from "../api/load";
import { Icon } from "../components/icons";
import SubscribePanel, { verdictBadge } from "../releases/SubscribePanel";
import type { CollectionDetail, CollectionSubscription } from "../api/types";

export function TrackingTab({
  collection,
  onChange,
}: {
  collection: CollectionDetail;
  onChange: () => void;
}) {
  const [subTick, setSubTick] = useState(0);
  const [pollMsg, setPollMsg] = useState("");
  const pollAction = useAction();
  const { data, error } = useLoad<CollectionSubscription>(
    "/collections/" + collection.id + "/subscription",
    subTick,
  );
  const sub = data?.subscription || null;
  const items = sub?.items || [];
  // 面板里来回切换保留两份草稿。换源保存后，从新订阅重新初始化，丢弃旧源的脱敏地址和字幕组。
  const storedType = sub?.feeds?.find((feed) => !feed.backup)?.type;

  return (
    <div className="tracking-tab">
      <section className="panel tracking-tab-bar">
        <div className="sectionline">
          <div>
            <h2>订阅状态与手动拉取</h2>
            <p className="muted">
              {sub
                ? `状态：${sub.status === "completed" ? "已完结停订" : sub.enabled ? "运行中" : "已暂停"}` +
                  (sub.last_polled_at
                    ? " · 最近检查 " +
                      new Date(sub.last_polled_at * 1000).toLocaleString("zh-CN", {
                        hour12: false,
                      })
                    : "")
                : "尚未绑定追番规则"}
            </p>
          </div>
          {sub && (
            <button
              type="button"
              disabled={pollAction.busy}
              onClick={() =>
                pollAction.run(async () => {
                  setPollMsg("");
                  const res = await api(
                    "/collections/" + collection.id + "/subscription/poll",
                    "POST",
                    {},
                  );
                  setPollMsg(
                    `本次检查完成：新提交 ${res.submitted || 0} 集` +
                      (res.submitted_v2 ? `，v2 洗集 ${res.submitted_v2} 集` : "") +
                      (res.submitted_primary
                        ? `，换成主字幕组 ${res.submitted_primary} 集`
                        : "") +
                      `，跳过 ${res.skipped || 0} 条`,
                  );
                  window.dispatchEvent(new Event("hoshi:tracking-changed"));
                  setSubTick((n) => n + 1);
                  onChange();
                })
              }
            >
              <Icon name="refresh" size={15} />
              {pollAction.busy ? "拉取中…" : "立即拉取"}
            </button>
          )}
        </div>
        <Notice tone={error || pollAction.message || sub?.last_error ? "warn" : "ok"}>
          {error || pollAction.message || sub?.last_error || pollMsg}
        </Notice>
      </section>

      {data && (
        <SubscribePanel
          key={[collection.id, sub?.id || "new", storedType].join(":")}
          mode={sub ? "edit" : "create"}
          work={collection.work}
          collectionId={collection.id}
          initial={sub}
          suggestedOffset={Number(data.suggested_offset || 0)}
          targetSeason={collection.targets?.[0]?.season ?? undefined}
          onSaved={() => {
            setSubTick((n) => n + 1);
            onChange();
          }}
          onDeleted={() => {
            setSubTick((n) => n + 1);
            onChange();
          }}
        />
      )}

      {items.length > 0 && (
        <section className="panel feed-audit-panel" aria-label="RSS 命中与跳过审计">
          <div className="sectionline">
            <div>
              <h2>RSS 决策审计</h2>
              <p className="muted">最近拉取到的条目及其命中/跳过原因，便于核对规则。</p>
            </div>
            <Pill tone="muted">共 {items.length} 条</Pill>
          </div>
          <div className="tablewrap">
            <table>
              <thead>
                <tr>
                  <th>判定</th>
                  <th>目标集</th>
                  <th>种子标题</th>
                  <th>原因</th>
                </tr>
              </thead>
              <tbody>
                {items.map((item) => {
                  const badge = verdictBadge(item.verdict);
                  return (
                    <tr key={item.guid}>
                      <td>
                        <Pill tone={badge.tone}>{badge.label}</Pill>
                      </td>
                      <td>
                        <code>
                          {item.parsed?.target_key || "—"}
                          {(item.parsed?.revision ?? 0) > 1 ? ` v${item.parsed.revision}` : ""}
                        </code>
                      </td>
                      <td className="audit-title-cell">{item.title}</td>
                      <td>{item.reason}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </section>
      )}
    </div>
  );
}
