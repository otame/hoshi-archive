import { Notice } from "../components/ui";
import { Icon } from "../components/icons";
import type { WallPage } from "../api/types";

// 海报上方的提示：筛选填得不对、读取出错、目录同步的进度；出错或拿到的是旧数据（stale）时带一个「重新加载」。
export function WallNotice({
  filterWarning,
  error,
  data,
  preview,
  setPage,
  retry,
}: {
  filterWarning: string;
  error?: string;
  data?: WallPage;
  preview: boolean;
  setPage: (page: number) => void;
  retry: () => void;
}) {
  return (
    <div aria-live="polite">
      <Notice
        tone={
          error || data?.status === "error"
            ? "error"
            : filterWarning || data?.status === "stale"
              ? "warn"
              : "info"
        }
      >
        {filterWarning ||
          error ||
          (data?.message
            ? data.message +
              (data.progress?.total
                ? " · " + data.progress.read + " / " + data.progress.total
                : "") +
              (preview ? " · 以下为已同步条目预览" : "")
            : "")}
      </Notice>
      {(error ||
        data?.status === "error" ||
        (data?.status === "stale" && !data.syncing)) && (
        <button
          className="wall-reload"
          onClick={() => {
            setPage(1);
            retry();
          }}
        >
          <Icon name="refresh" size={16} />
          重新加载
        </button>
      )}
    </div>
  );
}
