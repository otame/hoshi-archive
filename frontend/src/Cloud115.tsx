import { useState } from "react";
import { api, bytes, Data, Notice, Pill, useAction, useLoad } from "./ui";

export function OpenListSettings() {
  const [tick, refresh] = useState(0);
  const { data, error, loading } = useLoad("/openlist", tick);
  const [address, setAddress] = useState<string | null>(null);
  const [directory, setDirectory] = useState<string | null>(null);
  const [token, setToken] = useState("");
  const [message, setMessage] = useState("");
  const action = useAction();
  const url = address ?? data?.url ?? "";
  const folder = directory ?? data?.folder ?? "/115/AnimeBD";
  const canReuse = data?.connected && url.trim().replace(/\/+$/, "") === data.url;
  const busy = action.busy || loading;
  const incomplete = busy || !url.trim() || !folder.trim() || (!canReuse && !token.trim());

  function clearResult() {
    setMessage("");
    action.clear();
  }

  function run(command: "save" | "test" | "disconnect") {
    clearResult();
    void action.run(async () => {
      if (command === "test") {
        await api("/openlist/test", "POST", { url, folder, token });
        setMessage("目录和离线任务列表可访问，已找到 115 Cloud 下载工具。");
        return;
      }
      if (command === "disconnect") {
        await api("/openlist", "DELETE");
        setMessage("已移除本机连接，云端任务和文件仍保留。");
      } else {
        await api("/openlist", "PUT", { url, folder, token });
        setMessage("OpenList 连接已验证并保存。");
      }
      setAddress(null);
      setDirectory(null);
      setToken("");
      refresh(n => n + 1);
    });
  }

  return (
    <section className="panel settings-panel">
      <header className="settings-head">
        <div>
          <h2>115 云下载 · OpenList</h2>
          <small>先在 OpenList 中用 Cookie 挂载
            <a href="https://doc.oplist.org/guide/drivers/115" target="_blank" rel="noreferrer"> 115 Cloud</a>
            ，并在离线下载设置中把 115 临时目录设到该挂载下。保存目录需事先创建，并允许读写和离线下载。</small>
        </div>
        <Pill tone={data?.connected ? "ok" : "muted"}>{data?.connected ? "已配置" : "未配置"}</Pill>
      </header>
      <div className="settings-fields">
        <div className="settings-field">
          <label htmlFor="openlist-url">OpenList 地址</label>
          <div className="settings-entry">
            <input id="openlist-url" value={url} disabled={busy} type="url"
              placeholder="http://openlist:5244" onChange={e => {
                setAddress(e.target.value);
                setToken("");
                clearResult();
              }} />
          </div>
        </div>
        <div className="settings-field">
          <label htmlFor="openlist-token">OpenList 令牌</label>
          <div className="settings-entry">
            <input id="openlist-token" type="password" autoComplete="new-password" value={token} disabled={busy}
              placeholder={canReuse ? "已保存，留空沿用" : "填写 OpenList 的 Token"}
              onChange={e => { setToken(e.target.value); clearResult(); }} />
          </div>
        </div>
        <div className="settings-field">
          <label htmlFor="openlist-folder">115 保存目录</label>
          <div className="settings-entry">
            <input id="openlist-folder" value={folder} disabled={busy} placeholder="/115/AnimeBD"
              onChange={e => { setDirectory(e.target.value); clearResult(); }} />
          </div>
        </div>
      </div>
      <div className="settings-test">
        <button type="button" disabled={incomplete} onClick={() => run("test")}>测试 OpenList</button>
        <button type="button" disabled={incomplete} onClick={() => run("save")}>保存 OpenList</button>
        {data?.connected && <button type="button" className="quiet" disabled={busy} onClick={() => {
          if (window.confirm("移除本机 OpenList 连接？进行中的回传会停止，云端文件保留。")) run("disconnect");
        }}>断开 OpenList</button>}
        <Notice tone="error">{error || action.message}</Notice>
        <Notice tone="info">{message}</Notice>
      </div>
    </section>
  );
}

export function Cloud115Transfer({ task, disabled, connected, onAction }: {
  task: Data; disabled: boolean; connected: boolean; onAction: (command: string) => void;
}) {
  const job = task.cloud;
  if (["retired", "retiring", "ready"].includes(task.status)) return null;
  // 只管已有的 115 任务；发起加速在片单页右上角和片库多选里。
  if (!job) return null;
  const locked = ["installing", "checking", "restoring"].includes(job.phase);
  const failed = job.phase === "failed" || job.phase === "cancelled";
  const direct = job.kind === "direct";
  return (
    <div className="cloud115-transfer">
      <div className="transfer-progress">
        <span>115 云下载</span>
        <progress aria-label="115 云下载进度" value={job.progress} max={1} />
        <span>{Math.round(job.progress * 100)}%</span>
      </div>
      {job.total > 0 && <div className="transfer-progress">
        <span>{direct ? "本地回传" : "补全文件"}</span>
        <progress aria-label="115 本地回传进度" value={job.done} max={job.total} />
        <span>{bytes(job.done)} / {bytes(job.total)}</span>
      </div>}
      <small>{job.message}</small>
      {!locked && job.phase !== "ready" && <div className="inline">
        {connected && failed && <button disabled={disabled} onClick={() => onAction("retry")}>重试 115</button>}
        {direct && <button disabled={disabled} onClick={() => onAction("fallback")}>切换到 qB</button>}
        {!direct && !failed &&
          <button disabled={disabled} onClick={() => onAction("cancel")}>停止加速</button>}
      </div>}
    </div>
  );
}
