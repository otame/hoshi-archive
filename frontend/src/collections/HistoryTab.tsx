import { api } from "../api/client";
import type { useAction } from "../api/load";
import { Icon } from "../components/icons";
import type { CollectionDetail } from "../api/types";
import { HistoryList } from "./detailParts";

// 「记录」标签页：这张片单的任务记录，以及重试当前阶段、停止跟踪。
export function HistoryTab({
  id,
  collection: c,
  disabled,
  action,
  changed: change,
  confirmCancel,
  setConfirmCancel: CC,
}: {
  id: string;
  collection: CollectionDetail;
  disabled: boolean;
  action: ReturnType<typeof useAction>;
  changed: () => void;
  /** 「停止跟踪」的确认条开着没有。由片单页拿着：切到别的标签页再回来还开着。 */
  confirmCancel: boolean;
  setConfirmCancel: (open: boolean) => void;
}) {
  return (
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
            停止后，该片单将结束自动整理和清理，之后可在页面顶部恢复跟踪。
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
      <HistoryList entries={c.history} />
    </section>
  );
}
