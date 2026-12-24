import { api } from "../api/client";
import { useAction } from "../api/load";
import type { CollectionDetail, FontPackage } from "../api/types";
import { Notice } from "../components/ui";

export const fontStates: Record<FontPackage["status"], string> = {
  collected: "已收集",
  pending: "等待收集",
  failed: "未能收集",
};

/** 没有收集到字体目录的字体包：哪一个、为什么、目录能不能用。收集之前，源文件会一直留着。 */
export function FontNotes({
  collection: c,
  disabled,
  changed,
}: {
  collection: CollectionDetail;
  disabled: boolean;
  changed: () => void;
}) {
  const action = useAction();
  const fonts = c.report?.fonts;
  const packages = fonts?.packages || [];
  if (!fonts || (!packages.length && !fonts.directory)) {
    // 旧报告只有一句句说明。
    return fonts?.problems?.map((problem, i) => (
      <Notice key={i} tone="warn">{problem}</Notice>
    ));
  }
  return (
    <Notice tone="warn">
      <div className="font-notes" role="group" aria-label="字体收集">
        <b>
          {packages.length
            ? `${packages.length} 个字体包还没有收集，相关下载源会一直保留`
            : "字体目录现在用不了"}
        </b>
        {fonts.directory && (
          <span>
            {fonts.directory}　<a href="#/settings?section=library&panel=roots">检查字体目录</a>
          </span>
        )}
        {packages.length > 0 && (
          <ul>
            {packages.map((p) => (
              <li key={(p.transfer_id || "") + p.relative}>
                <code>{p.relative}</code> · {fontStates[p.status]}
                {p.reason && "：" + p.reason}
              </li>
            ))}
          </ul>
        )}
        <Notice tone="error">{action.message}</Notice>
        <div className="actions">
          <button
            disabled={disabled || action.busy}
            onClick={() =>
              action.run(async () => {
                await api("/collections/" + c.id + "/retry", "POST");
                changed();
              })
            }
          >
            重试收集字体
          </button>
        </div>
      </div>
    </Notice>
  );
}
