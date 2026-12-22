import { useEffect, useState } from "react";
import { api } from "../api/client";
import { useAction } from "../api/load";
import { settingsRoute } from "../settings/settingsModel";
import { Notice } from "../components/ui";
import { bytes } from "../lib/format";

interface Job {
  id: string;
  active: boolean;
  path: string;
  count: number;
  message: string;
  choices: string[];
}
interface Status { configured: boolean; pcs: boolean; jobs: Job[] }
interface Entry { name: string; is_dir: boolean; size: number }

export function BaiduImport({ prefix, disabled }: { prefix: string; disabled: boolean }) {
  const [open, setOpen] = useState(false);
  return <section className="panel">
    <details onToggle={e => setOpen(e.currentTarget.open)}>
      <summary>百度网盘</summary>
      {open && <Disk key={prefix} base={prefix + "/baidu"} disabled={disabled} />}
    </details>
  </section>;
}

function Disk({ base, disabled }: { base: string; disabled: boolean }) {
  const [status, setStatus] = useState<Status>();
  const [error, setError] = useState("");
  const [folder, setFolder] = useState("");
  const [rows, setRows] = useState<Entry[]>([]);
  const [selected, select] = useState("");
  const [source, setSource] = useState("");
  const [code, setCode] = useState("");
  const [confirmed, confirm] = useState(false);
  const [subtitles, setSubtitles] = useState(false);
  const [note, setNote] = useState("");
  const action = useAction();
  const busy = disabled || action.busy;
  const magnet = source.trim().startsWith("magnet:");
  const join = (name: string) => folder ? folder + "/" + name : name;
  useEffect(() => {
    const ctrl = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    async function poll() {
      try {
        const next = await api<Status>(base, "GET", undefined, ctrl.signal);
        if (ctrl.signal.aborted) return;
        setStatus(next);
        setError("");
        if (next.configured) timer = setTimeout(poll, 6000);
      } catch (e) {
        if (!ctrl.signal.aborted) setError((e as Error).message);
      }
    }
    void poll();
    return () => { clearTimeout(timer); ctrl.abort(); };
  }, [base]);

  const browse = (path: string) => action.run(async () => {
    const result = await api<{items: Entry[]}>(base + "/files?path=" + encodeURIComponent(path));
    setRows(result.items);
    setNote(result.items.length ? "" : "当前目录为空，可进入网盘添加文件后再浏览。");
    setFolder(path);
    select("");
  });
  const submit = (remote: boolean, watch = false) => action.run(async () => {
    setNote("");
    await api(base, "POST", remote ? {source, code, public_confirmed: confirmed, subtitles}
      : {path: selected ? join(selected) : folder, single: !!selected, watch, subtitles});
    if (remote) { setSource(""); setCode(""); confirm(false); }
    setStatus(await api<Status>(base));
  });
  return <>
    <Notice tone="error">{error || action.message}</Notice>
    {status && !status.configured && <p className="muted">
      尚未连接百度网盘。<a href={"#" + settingsRoute("download", "baidu")}>前往下载与字幕设置</a>
    </p>}
    {status?.configured && <>
      <p className="muted">选择本片单的文件或专用目录。目录会递归导入，监控每 5 分钟检查一次。保留网盘原件和本地下载。</p>
      <label className="inline"><input type="checkbox" checked={subtitles}
        onChange={e => setSubtitles(e.target.checked)} />只下载字幕和字幕包，供整季预览</label>
      <div className="inline import-row">
        <button disabled={busy} onClick={() => browse("")}>浏览网盘</button>
        {folder && <button disabled={busy} onClick={() => browse(folder.split("/").slice(0, -1).join("/"))}>上一级</button>}
        <span>/{folder}</span>
        {!!rows.length && <select aria-label="百度网盘文件" disabled={busy} value={selected}
          onChange={e => {
            const name = e.target.value;
            if (rows.find(row => row.name === name)?.is_dir) void browse(join(name));
            else select(name);
          }}>
          <option value="">{folder ? "当前目录全部文件" : "选择文件或进入子目录"}</option>
          {rows.map(row => <option key={row.name} value={row.name}>
            {row.is_dir ? "目录 · " + row.name : row.name + " · " + bytes(row.size)}
          </option>)}
        </select>}
        <button disabled={busy || (!folder && !selected)} onClick={() => submit(false)}>导入{selected ? "文件" : "目录"}</button>
        <button disabled={busy || !folder || !!selected} onClick={() => submit(false, true)}>导入并监控目录</button>
      </div>
      {status.pcs ? <div className="inline import-row">
        <label>分享链接、VCB 字幕帖或公开磁力
          <input value={source} onChange={e => { setSource(e.target.value); confirm(false); }} />
        </label>
        {magnet ? <label><input type="checkbox" checked={confirmed} onChange={e => confirm(e.target.checked)} />确认是公开磁力</label>
          : <label>提取码<input type="password" maxLength={4} value={code} onChange={e => setCode(e.target.value)} /></label>}
        <button disabled={busy || !source.trim() || (magnet && !confirmed)} onClick={() => submit(true)}>
          {magnet ? "提交百度离线下载" : "转存并下载"}
        </button>
      </div> : null}
    </>}
    {status?.jobs.map(job => <div className="inline import-row" key={job.id}>
      <span>{job.path} · {job.count} 个文件 · {job.message}</span>
      {job.active && <button disabled={action.busy} onClick={() => action.run(async () => {
        await api(base + "/" + job.id, "DELETE");
        setStatus(await api<Status>(base));
      })}>停止回传与监控</button>}
      {job.choices.map(path => <button key={path} disabled={busy} onClick={() => action.run(async () => {
        await api(base + "/" + job.id + "/preview", "POST", {path});
        setNote("已生成预览，请到片单的字幕页核对集数并确认。");
      })}>预览 {path}</button>)}
    </div>)}
    {note && <p role="status">{note}</p>}
  </>;
}
