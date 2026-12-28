import { type ReactNode, useEffect, useState } from "react";
import { ApiError } from "../../api/client";
import { useAction } from "../../api/load";
import type { UpdateAvailable, UpdateJob, UpdateResult, UpdateStatus } from "../../api/types";
import { Notice } from "../../components/ui";
import { RollbackData } from "../../components/UpdateWatch";
import { bytes } from "../../lib/format";
import {
  cancelUpdate,
  checkUpdates,
  installUpdate,
  jobActive,
  markVersionSeen,
  refreshUpdates,
  useUpdates,
} from "../../lib/updates";
import { Card, Field, Info, Jump, Select, State, type Form } from "../fields";
import { ReleaseNotes } from "../ReleaseNotes";

// ---------------------------------------------------------------- 系统更新

const PACKAGE = { docker: "镜像", spk: "套件", source: "源码" };

const when = (seconds: number) =>
  new Date(seconds * 1000).toLocaleString("zh-CN", { dateStyle: "medium", timeStyle: "short" });

function badge(status: UpdateStatus): Parameters<typeof State>[0]["state"] {
  if (jobActive(status.job)) return { label: "正在更新", tone: "info" };
  if (status.available) return { label: "有新版本", tone: "warn" };
  if (!status.supported) return { label: "不支持应用内更新", tone: "muted" };
  if (status.check_error) return { label: "检查失败", tone: "error" };
  return status.checked_at ? { label: "已是最新", tone: "ok" } : { label: "还没检查", tone: "muted" };
}

const STEPS = ["校验清单", "下载", "验签解压", "在线备份", "重启切换"];
const STEP_OF: Record<string, number> = {
  verifying: 0,
  downloading: 1,
  extracting: 2,
  waiting: 3,
  backing_up: 3,
  restarting: 4,
};

function phaseText(job: UpdateJob): string {
  if (job.phase === "verifying") return "正在读取更新清单并核对签名…";
  if (job.phase === "downloading") return `已下载 ${bytes(job.done)}，共 ${bytes(job.total)}`;
  if (job.phase === "extracting") return "正在核对文件、解压，并试着加载新版本…";
  if (job.phase === "backing_up") return "正在备份数据库…";
  if (job.phase === "restarting") return "正在重启服务…";
  return job.waiting.length
    ? `正在等手头的任务做完：${job.waiting.map((task) => task.label).join("、")}`
    : "正在暂停后台任务…";
}

function Progress({ job }: { job: UpdateJob }) {
  const action = useAction();
  const current = STEP_OF[job.phase];
  // 关掉备份时，这一步只等后台任务停下来。
  const steps = STEPS.map((name, i) => (i === 3 && !job.backup ? "暂停任务" : name));
  return (
    <div className="update-progress">
      <h3>正在更新到 {job.version}</h3>
      <ol className="update-steps" aria-label="更新进度">
        {steps.map((name, i) => (
          <li
            key={name}
            className={i < current ? "is-done" : i === current ? "is-current" : ""}
            aria-current={i === current ? "step" : undefined}
          >
            {name}
          </li>
        ))}
      </ol>
      {job.phase === "downloading" && (
        <progress aria-label="下载进度" value={job.done} max={job.total || 1} />
      )}
      <div className="update-progress-foot">
        <span role="status">{phaseText(job)}</span>
        {job.cancellable && (
          <button type="button" disabled={action.busy} onClick={() => action.run(cancelUpdate)}>
            取消更新
          </button>
        )}
      </div>
      {action.message && <Notice tone="error">{action.message}</Notice>}
    </div>
  );
}

function FullUpgrade({ status, available }: { status: UpdateStatus; available: UpdateAvailable }) {
  const how =
    status.install_method === "docker" ? (
      <>
        在部署目录执行 <code>docker compose pull && docker compose up -d</code>；本地构建的先 <code>git pull</code>
        ，再 <code>docker compose up --build -d</code>。
      </>
    ) : status.install_method === "spk" ? (
      <>从发行页面下载新的 SPK，在 DSM 套件中心手动安装。</>
    ) : (
      <>按原来的部署方式更新。</>
    );
  const reason = status.supported ? available.full_upgrade_reason : status.unsupported_reason;
  return (
    <Notice tone="warn">
      这个版本要更新{PACKAGE[status.install_method]}才能用（{reason}）。{how}
    </Notice>
  );
}

function Install({
  form,
  status,
  available,
}: {
  form: Form;
  status: UpdateStatus;
  available: UpdateAvailable;
}) {
  const [backup, setBackup] = useState(true);
  const [asking, setAsking] = useState(false);
  const action = useAction();
  const unsaved = Object.keys(form.draft).length > 0;
  const locked = action.busy || unsaved || status.confirming;

  function start(choice?: "idle" | "now") {
    void action.run(async () => {
      try {
        await installUpdate({ version: available.version, backup, when: choice ?? null });
        setAsking(false);
      } catch (error) {
        if (!(error instanceof ApiError) || error.code !== "UPDATE_BUSY") throw error;
        await refreshUpdates();
        setAsking(true);
      }
    });
  }

  return (
    <>
      <div className="settings-field settings-field-check">
        <label className="settings-check-row" htmlFor="update-backup">
          <input
            id="update-backup"
            type="checkbox"
            checked={backup}
            disabled={action.busy}
            onChange={(e) => setBackup(e.target.checked)}
          />
          <span>
            <strong>更新前备份数据库</strong>
            <small>
              {backup
                ? "新版本起不来时，会用这份备份自动还原。保留最近两次更新的备份。"
                : "新版本起不来时只能换回程序，已经改动的数据库不会还原。"}
            </small>
          </span>
        </label>
      </div>
      <div className="settings-test">
        {asking ? (
          <div className="update-busy" role="group" aria-label="有任务正在处理">
            <p>
              {status.busy.length
                ? `还有任务没做完：${status.busy
                    .map((task) => (task.count ? `${task.label} ${task.count} 项` : task.label))
                    .join("、")}。`
                : "刚才的任务已经做完，可以更新了。"}
              排队的任务都会保留，重启后继续。
            </p>
            <button type="button" className="primary" disabled={locked} onClick={() => start("idle")}>
              等手头的做完再更新
            </button>
            <button type="button" disabled={locked} onClick={() => start("now")}>
              等 15 秒，超时取消更新
            </button>
            <button type="button" className="quiet" onClick={() => setAsking(false)}>
              先不更新
            </button>
          </div>
        ) : (
          <button type="button" className="primary" disabled={locked} onClick={() => start()}>
            {action.busy ? "正在开始…" : "立即更新"}
          </button>
        )}
        {unsaved && (
          <small className="settings-blocked">更新完会刷新页面，请先保存或撤销没保存的更改</small>
        )}
        {status.confirming && <small className="settings-blocked">正在确认刚换上的版本</small>}
        {action.message && (
          <span role="alert" className="probe-failed">
            {action.message}
          </span>
        )}
      </div>
    </>
  );
}

function LastResult({ last }: { last: UpdateResult }) {
  if (last.result === "rolled_back")
    return (
      <div className="settings-card-note">
        <details className="update-last">
          <summary>
            {when(last.at)} 更新到 {last.to_version} 失败，已换回 {last.from_version}
          </summary>
          <pre className="update-reason">{last.reason || "没有记录到原因"}</pre>
          <RollbackData last={last} />
        </details>
      </div>
    );
  const text: ReactNode =
    last.result === "success"
      ? `${when(last.at)} 从 ${last.from_version} 更新到 ${last.to_version}`
      : last.result === "base"
        ? `${when(last.at)} 改用镜像或套件自带的 ${last.to_version}`
        : `${when(last.at)} 改用镜像或套件自带的 ${last.to_version}：${last.reason ?? "和当前运行环境不兼容"}`;
  return <Info label="上次更新">{text}</Info>;
}

function VersionCard({ form, status }: { form: Form; status: UpdateStatus }) {
  const action = useAction();
  const { available, job } = status;
  const active = jobActive(job);
  return (
    <Card panel="update" title="应用版本" badge={<State state={badge(status)} />}>
      <div className="settings-fields">
        <Info label="当前版本">
          <strong className="update-version">{status.version}</strong>
        </Info>
        {status.install_method !== "source" && (
          <Info label={`${PACKAGE[status.install_method]}自带的版本`}>
            {status.base_version}
            {status.base_version !== status.version && (
              <small className="muted">
                应用内更新的版本装在它上面；{PACKAGE[status.install_method]}更新到更高版本后，会自动改用它自带的
              </small>
            )}
          </Info>
        )}
        {status.media_queue && (
          <Info label="等待处理">
            <div role="group" aria-label="片单队列">
              待入库 {status.media_queue.publication} · 归档复查 {status.media_queue.review} · 只读巡检{" "}
              {status.media_queue.inspection}
            </div>
            <small className="muted">按片单计数。已归档的片单会定期核对文件，未变化时跳过重新整理。</small>
          </Info>
        )}
        {status.last && <LastResult last={status.last} />}
      </div>
      {!status.supported && !available && (
        <p className="settings-card-note muted">{status.unsupported_reason}。</p>
      )}
      {status.supported && !active && (
        <div className="settings-test">
          <button type="button" disabled={action.busy} onClick={() => action.run(checkUpdates)}>
            {action.busy ? "正在检查…" : "检查更新"}
          </button>
          {action.message || status.check_error ? (
            <span role="alert" className="probe-failed">
              {action.message || status.check_error}
            </span>
          ) : (
            status.checked_at && <small className="muted">上次检查：{when(status.checked_at)}</small>
          )}
        </div>
      )}
      {active && job && <Progress job={job} />}
      {available && !active && (
        <section className="update-available" aria-label={`新版本 ${available.version}`}>
          <header>
            <h3>
              {available.version}
              {available.channel === "prerelease" && <span className="settings-tag">预发布</span>}
            </h3>
            <small>
              {available.published_at.slice(0, 10)}
              {available.download_size != null &&
                !available.requires_full_upgrade &&
                ` · 需下载 ${bytes(available.download_size)}`}
              {" · "}
              <a href={available.url} target="_blank" rel="noreferrer">
                在 GitHub 查看
              </a>
            </small>
          </header>
          {job?.phase === "failed" && (
            <Notice tone="error">更新到 {job.version} 没有完成，仍在使用原来的版本：{job.error}</Notice>
          )}
          {job?.phase === "cancelled" && <Notice>已取消更新，仍在使用原来的版本。</Notice>}
          {available.notes.trim() && <ReleaseNotes text={available.notes} />}
          {available.requires_full_upgrade || !status.supported ? (
            <FullUpgrade status={status} available={available} />
          ) : (
            <Install form={form} status={status} available={available} />
          )}
        </section>
      )}
    </Card>
  );
}

export function SystemSection({ form }: { form: Form }) {
  const { status, error } = useUpdates();
  // 打开这一页时要看到当前的忙碌状态，不等下一次半小时的轮询。
  useEffect(() => void refreshUpdates(), []);
  const version = status?.available?.version;
  useEffect(() => {
    if (version) markVersionSeen(version);
  }, [version]);
  return (
    <>
      {status ? (
        <VersionCard form={form} status={status} />
      ) : (
        <Notice tone={error ? "error" : "info"}>{error || "正在读取版本信息…"}</Notice>
      )}
      <Card
        panel="source"
        title="更新来源"
        about="新版本从 GitHub 下载，每个文件都核对发布签名和校验值，走镜像时也一样。"
      >
        <div className="settings-fields">
          <Select form={form} name="update_channel" label="更新渠道">
            <option value="stable">正式版</option>
            <option value="prerelease">正式版和预发布版</option>
          </Select>
          <Field
            form={form}
            spec={{
              name: "update_mirror",
              label: "下载镜像",
              hint: "留空直接从 GitHub 下载",
              note: (
                <small className="muted">
                  填镜像站地址，例如 https://镜像域名/，会加在 GitHub 下载地址前面；检查新版本仍直接访问
                  GitHub。也可以在 <Jump to="proxy" panel="services">网络代理</Jump> 里让 GitHub 走代理。
                </small>
              ),
            }}
          />
        </div>
      </Card>
    </>
  );
}
