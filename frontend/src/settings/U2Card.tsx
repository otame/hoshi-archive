import { type FormEvent, useEffect, useRef, useState } from "react";
import { api, ApiError } from "../api/client";
import { useAction, useLoad } from "../api/load";
import type { U2Captcha, U2Login, U2Status } from "../api/types";
import { Notice, Pill } from "../components/ui";
import {
  Card, cardState, EndpointWarning, Field, type Form, Info, level, Select, State, TestButton,
} from "./fields";

// 登录凭据只在提交时从表单读取，不进入设置草稿、服务测试或本地缓存。
function DirectLogin({ status, update, retry }: {
  status: U2Status;
  update: (next: U2Status) => void;
  retry?: () => void;
}) {
  const [method, setMethod] = useState<"account" | "cookie" | null>(null);
  const [opener, setOpener] = useState<typeof method>(null);
  const [challenge, setChallenge] = useState<U2Captcha | null>(null);
  const captchaInput = useRef<HTMLInputElement>(null);
  const [notice, setNotice] = useState("");
  const action = useAction();
  const account = method === "account";

  // 换图时按钮会临时禁用。只在焦点丢失时移到验证码，避免打断正在输入邮箱的用户。
  useEffect(() => {
    if (challenge && document.activeElement === document.body) captchaInput.current?.focus();
  }, [challenge]);

  function captcha() {
    setChallenge(null);
    void action.run(async () => {
      setChallenge(await api<U2Captcha>("/u2/captcha", "POST"));
    });
  }

  function edit(next: typeof method) {
    if (!method) setOpener(next);
    setNotice("");
    action.clear();
    setMethod(next);
    setChallenge(null);
    if (next === "account") captcha();
  }

  function login(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (action.busy || !method || (account && !challenge)) return;
    const fields = event.currentTarget;
    const values = new FormData(fields);
    const value = (key: string) => String(values.get(key) ?? "");
    const body: U2Login = account && challenge
      ? {
          method: "account", email: value("email").trim(), password: value("password"),
          challenge_id: challenge.challenge_id, captcha: value("captcha").trim(), otp: value("otp").trim(),
        }
      : { method: "cookie", cookie: value("cookie").trim() };
    void action.run(async () => {
      // 验证码只能用一次。登录失败后由用户主动取新图，避免重复尝试。
      setChallenge(null);
      update(await api<U2Status>("/u2", "PUT", body));
      fields.reset();
      setMethod(null);
      setNotice("已登录 U2");
    });
  }

  function test() {
    setNotice("");
    void action.run(async () => {
      try {
        update(await api<U2Status>("/u2/test", "POST"));
        setNotice("U2 连接正常");
      } catch (error) {
        if (error instanceof ApiError && error.code === "AUTH_REQUIRED")
          update({ ...status, connected: false, expired: true });
        throw error;
      }
    });
  }

  function disconnect() {
    if (!window.confirm("解除本机的 U2 绑定？已有下载任务会保留。")) return;
    setNotice("");
    void action.run(async () => {
      update(await api<U2Status>("/u2", "DELETE"));
      setNotice("已解除 U2 绑定");
    });
  }

  return (
    <>
      {status.connected && (
        <Info label="当前账号">
          <span>{status.username || "已绑定"} · {status.method === "cookie" ? "Cookie 登录" : "账号登录"}</span>
        </Info>
      )}
      {method ? (
        <form key={method} className="account-form u2-login" onSubmit={login} autoComplete="off">
          <p className="settings-card-note muted">
            {account
              ? "请通过可信连接登录。星轨只保存登录会话，不保存密码或验证码。"
              : "请先登录 U2 官网，再粘贴 U2 的 Cookie。请像保护密码一样保管 Cookie。"}
          </p>
          <div className="settings-fields">
            {account ? (
              <>
                <div className="settings-field">
                  <label htmlFor="u2-email">U2 邮箱</label>
                  <div className="settings-entry">
                    <input id="u2-email" name="email" type="email" autoCapitalize="none" spellCheck={false} autoFocus required />
                  </div>
                </div>
                <div className="settings-field">
                  <label htmlFor="u2-password">U2 密码</label>
                  <div className="settings-entry">
                    <input id="u2-password" name="password" type="password" autoComplete="off" data-1p-ignore required />
                  </div>
                </div>
                <div className="settings-field">
                  <label htmlFor="u2-captcha">图片验证码</label>
                  <div className="settings-entry u2-captcha">
                    <input key={challenge?.challenge_id} ref={captchaInput} id="u2-captcha" name="captcha" autoCapitalize="none"
                      spellCheck={false} disabled={!challenge} minLength={4} maxLength={4} required />
                    {challenge && <img src={challenge.image} alt="U2 验证码" />}
                    <button className="textbtn" type="button" disabled={action.busy} onClick={captcha}>
                      {challenge ? "换一张" : "获取验证码"}
                    </button>
                  </div>
                </div>
                <div className="settings-field">
                  <label htmlFor="u2-otp">两步验证码</label>
                  <div className="settings-entry">
                    <input id="u2-otp" name="otp" autoComplete="one-time-code" inputMode="numeric"
                      pattern="[0-9]{6}" maxLength={6} placeholder="仅启用两步验证时填写" />
                  </div>
                </div>
              </>
            ) : (
              <div className="settings-field">
                <label htmlFor="u2-cookie">U2 Cookie</label>
                <div className="settings-entry">
                  <input id="u2-cookie" name="cookie" type="password" autoComplete="off" data-1p-ignore autoFocus required />
                </div>
              </div>
            )}
          </div>
          <div className="settings-test">
            <button type="submit" className="primary" disabled={action.busy || (account && !challenge)}>登录 U2</button>
            <button type="button" disabled={action.busy} onClick={() => edit(account ? "cookie" : "account")}>
              {account ? "改用 Cookie" : "改用账号登录"}
            </button>
            <button type="button" disabled={action.busy} onClick={() => edit(null)}>取消</button>
          </div>
        </form>
      ) : (
        <div className="settings-test">
          {retry ? (
            <button type="button" disabled={action.busy} onClick={retry}>重试</button>
          ) : status.connected ? (
            <>
              <button type="button" disabled={action.busy} onClick={test}>测试 U2</button>
              <button type="button" autoFocus={!!opener} disabled={action.busy} onClick={() => edit(status.method || "account")}>重新登录</button>
            </>
          ) : (
            <>
              <button type="button" autoFocus={opener === "account"} disabled={action.busy} onClick={() => edit("account")}>账号登录</button>
              <button type="button" autoFocus={opener === "cookie"} disabled={action.busy} onClick={() => edit("cookie")}>Cookie 登录</button>
            </>
          )}
          {(retry || status.connected || status.expired) && (
            <button type="button" disabled={action.busy} onClick={disconnect}>解除绑定</button>
          )}
          {notice && <span role="status" className="probe-ok">{notice}</span>}
        </div>
      )}
      <Notice tone="error">{action.message}</Notice>
    </>
  );
}

export function U2Card({ form }: { form: Form }) {
  const direct = form.value("u2_mode") !== "prowlarr";
  const live = form.saved.mode === "live";
  const retention = form.value("u2_retention");
  const [tick, refresh] = useState(0);
  const { data, error, loading, replace } = useLoad<U2Status>(live && direct ? "/u2" : "", tick);
  const badge = direct ? (
    !live ? <Pill>演示模式</Pill>
      : loading ? <Pill>读取中…</Pill>
      : error ? <Pill tone="error">读取失败</Pill>
      : data?.expired ? <Pill tone="warn">登录已过期</Pill>
      : data?.connected ? <Pill tone="ok">已连接</Pill> : <Pill>未登录</Pill>
  ) : (
    <State state={cardState({
      test: form.result("u2"),
      configured: level(form.saved, ["prowlarr_url", "prowlarr_key", "u2_indexer"]),
    })} />
  );
  return (
    <Card panel="prowlarr" title="U2 分享园" badge={badge}
      about="U2 只用于手动搜索，不参与自动洗版。私种交给 qBittorrent，不支持 115 云下载或加速。">
      <div className="settings-fields">
        <Select form={form} name="u2_mode" label="U2 连接方式" fallback="direct">
          <option value="direct">直连 U2</option>
          <option value="prowlarr">Prowlarr</option>
        </Select>
        {direct ? (
          !live ? <p className="settings-card-note muted">切换到真实模式后可使用账号或 Cookie 登录 U2。</p>
          : error ? (
            <>
              <Notice tone="error">{error}</Notice>
              <DirectLogin status={{ connected: false }} update={replace} retry={() => refresh(n => n + 1)} />
            </>
          ) : data && <DirectLogin status={data} update={replace} />
        ) : (
          <>
            <Field form={form} spec={{ name: "prowlarr_url", label: "Prowlarr 地址", hint: "http://prowlarr:9696" }} />
            <Field form={form} spec={{ name: "prowlarr_key", label: "API Key", secret: true }} />
            <Field form={form} spec={{ name: "u2_indexer", label: "U2 索引器 ID" }} />
            <EndpointWarning form={form} url="prowlarr_url" clears={[["prowlarr_key", "已保存的 API Key"]]} />
            <TestButton form={form} service="u2" label="U2 · Prowlarr" />
          </>
        )}
        {"u2_mode" in form.draft && (
          <p className="settings-card-note muted">保存设置后，搜索会切换到新的连接方式。{live && "登录和解绑立即生效。"}</p>
        )}
        <Select form={form} name="u2_retention" label="U2 保种方式" fallback="keep_seeding">
          <option value="keep_seeding">持续保种</option>
          <option value="ratio">达到分享率后清理</option>
          <option value="hours">达到做种时长后清理</option>
          <option value="retire_on_publish">入库后立即清理</option>
        </Select>
        {retention === "ratio" && (
          <Field form={form} spec={{ name: "u2_seed_ratio", label: "目标分享率", hint: "大于 0，最高 100" }} />
        )}
        {retention === "hours" && (
          <Field form={form} spec={{ name: "u2_seed_hours", label: "保种时长（小时）", hint: "1 到 8760 之间的整数" }} />
        )}
      </div>
      <p className="settings-card-note muted">
        仅影响新建的 U2 任务。{retention === "keep_seeding"
          ? "入库后会保留 qBittorrent 任务和下载源文件。"
          : "清理会移除 qBittorrent 任务并删除下载源文件，请确认符合站点做种要求。"}
      </p>
    </Card>
  );
}
