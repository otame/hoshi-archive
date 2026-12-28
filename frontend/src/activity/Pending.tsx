import { useState } from "react";
import { api } from "../api/client";
import { useAction, useLoad } from "../api/load";
import type { PendingItem, PendingList } from "../api/types";
import { Icon } from "../components/icons";
import { Cover, Empty, Notice } from "../components/ui";
import { go } from "../lib/navigation";
import { usePolling } from "../lib/polling";

/** 现在等人处理的事。导航角标读的是同一份清单。 */
export function usePending() {
  const { data, error, refresh } = useLoad<PendingList>("/pending");
  usePolling(refresh, { fastMs: 12000, slowMs: 30000, active: false });
  return { data, error, refresh };
}

// 能当场重试的，按钮直接发请求；要人判断的，带到能处理它的页面。
const REQUESTS = {
  poll: { label: "重新拉取", path: "/subscription/poll", done: "已重新拉取" },
  retry: { label: "重试", path: "/retry", done: "已安排重新检查" },
} as const;

function Entry({ item, refresh, said }: {
  item: PendingItem;
  refresh: () => void;
  said: (text: string) => void;
}) {
  const action = useAction();
  const request =
    item.action === "poll" || item.action === "retry" ? REQUESTS[item.action] : undefined;
  const page = item.collection_id ? "/collections/" + item.collection_id : "";
  const settings = item.settings_section ? "/settings?section=" + item.settings_section : "";
  return (
    <li className={"pending-item" + (item.collection_id ? "" : " is-service")}>
      {item.collection_id ? (
        <div className="cover">
          <Cover src={item.poster} alt="" />
        </div>
      ) : (
        <span className="activity-badge cat-attention" aria-hidden="true">
          <Icon name="alert" size={16} />
        </span>
      )}
      <div className="pending-copy">
        <strong>{page ? <a href={"#" + page}>{item.title}</a> : item.title}</strong>
        <p>{item.message}</p>
        {action.message && <p role="alert">{action.message}</p>}
      </div>
      {request ? (
        <button
          disabled={action.busy}
          aria-label={`${request.label}：${item.title}`}
          onClick={() =>
            action.run(async () => {
              await api("/collections/" + item.collection_id + request.path, "POST", {});
              said(`${item.title}：${request.done}`);
              refresh();
            })
          }
        >
          {action.busy ? "请稍候…" : request.label}
        </button>
      ) : (
        <button
          aria-label={`${settings ? "去设置" : "去处理"}：${item.title}`}
          onClick={() => go(settings || page)}
        >
          {settings ? "去设置" : "去处理"}
        </button>
      )}
    </li>
  );
}

export function PendingItems({ data, error, refresh }: ReturnType<typeof usePending>) {
  const [receipt, setReceipt] = useState("");
  return (
    <section className="activity-main" aria-label="待处理">
      <Notice tone={error ? "error" : receipt ? "ok" : "info"}>
        {error || receipt || (!data && "正在读取…")}
      </Notice>
      {data && data.items.length > 0 && (
        <ul className="pending-list">
          {data.items.map((item) => (
            <Entry key={item.id} item={item} refresh={refresh} said={setReceipt} />
          ))}
        </ul>
      )}
      {data && !data.items.length && <Empty>没有需要处理的事</Empty>}
    </section>
  );
}
