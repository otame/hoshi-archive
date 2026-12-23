// 换版本期间盖住整个页面的提示，以及更新失败、自动换回旧版本之后的说明。放在外壳里，在哪一页都看得到。
import { type ReactNode, useEffect, useRef, useState } from "react";
import type { UpdateResult } from "../api/types";
import { failureSeen, markFailureSeen, useUpdates } from "../lib/updates";
import { Notice } from "./ui";

// 正常几十秒就好；新版本起不来要等到超时再换回，也不会超过这么久。
const SLOW_MS = 4 * 60_000;

function Modal({
  label,
  onClose,
  children,
}: {
  label: string;
  onClose?: () => void;
  children: ReactNode;
}) {
  const box = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    if (!box.current?.open) box.current?.showModal();
  }, []);
  return (
    <dialog
      ref={box}
      className="update-dialog"
      aria-label={label}
      onCancel={(event) => {
        if (!onClose) event.preventDefault();
      }}
      onClose={() => {
        if (onClose) onClose();
        else box.current?.showModal(); // 连按两次 Esc 时浏览器会强行关掉，重启没结束就再打开。
      }}
    >
      {children}
    </dialog>
  );
}

function Restarting({
  since,
  version,
  reloading,
}: {
  since: number;
  version: string;
  reloading: boolean;
}) {
  const slow = Date.now() - since > SLOW_MS;
  return (
    <Modal label="正在重启">
      <div className="update-restart" role="status">
        <span className="update-spinner" aria-hidden="true" />
        <h2>{reloading ? "服务已恢复，正在刷新页面" : `正在切换到 ${version}`}</h2>
        <p>
          {reloading
            ? "如果页面没有自动刷新，请点下面的按钮。"
            : "服务正在重启，通常不到一分钟。完成后页面会自动刷新；新版本起不来时会自动换回原来的版本。"}
        </p>
        {slow && !reloading && (
          <Notice tone="warn">
            比预期久。可以继续等，也可以查看容器或套件的日志（以 [launcher] 开头的几行）。
          </Notice>
        )}
        {(slow || reloading) && (
          <button type="button" onClick={() => location.reload()}>
            刷新页面
          </button>
        )}
      </div>
    </Modal>
  );
}

/** 回滚之后数据是什么状态。 */
export function RollbackData({ last }: { last: UpdateResult }) {
  if (last.restore_error)
    return (
      <Notice tone="error">
        程序已换回，但数据没能还原：{last.restore_error}。
        {last.backup && <>更新前的备份在 <code>{last.backup}</code>。</>}
      </Notice>
    );
  if (last.failed_state)
    return (
      <p>
        数据已还原到更新前的备份。更新失败时的数据留在状态文件夹的 <code>{last.failed_state}</code>
        ，确认不需要后可以删除。
      </p>
    );
  return <p>这次更新没有备份，只换回了程序，数据库没有还原。</p>;
}

function RolledBack({ last, onClose }: { last: UpdateResult; onClose: () => void }) {
  return (
    <Modal label="更新失败，已换回原来的版本" onClose={onClose}>
      <h2>更新失败，已换回 {last.from_version}</h2>
      <p>{last.to_version} 没能正常启动：</p>
      <pre className="update-reason">{last.reason || "没有记录到原因"}</pre>
      <RollbackData last={last} />
      <div className="update-dialog-actions">
        <button type="button" className="primary" autoFocus onClick={onClose}>
          知道了
        </button>
      </div>
    </Modal>
  );
}

export function UpdateWatch() {
  const { status, restart } = useUpdates();
  const [closed, setClosed] = useState(0);
  const last = status?.last;
  if (restart) return <Restarting {...restart} />;
  if (last?.result === "rolled_back" && last.at !== closed && !failureSeen(last.at))
    return (
      <RolledBack
        last={last}
        onClose={() => {
          markFailureSeen(last.at);
          setClosed(last.at);
        }}
      />
    );
  return null;
}
