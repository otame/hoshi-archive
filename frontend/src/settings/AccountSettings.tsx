import { FormEvent, useState } from "react";
import { api } from "../api/client";

export default function AccountSettings({ enabled }: { enabled: boolean }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [saved, setSaved] = useState(false);

  async function changePassword(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy) return;
    const form = event.currentTarget;
    const values = new FormData(form);
    const newPassword = String(values.get("new_password") ?? "");
    setSaved(false);
    setError("");
    if ([...newPassword].length < 8 || [...newPassword].length > 128) {
      setError("新密码须为 8 至 128 个字符");
      return;
    }
    if (newPassword !== values.get("confirm_password")) {
      setError("两次输入的新密码不一致");
      return;
    }
    setBusy(true);
    try {
      await api("/auth/password", "POST", Object.fromEntries(values));
      form.reset();
      setSaved(true);
    } catch (err) {
      setError(err instanceof Error ? err.message : "密码修改失败，请重试");
    } finally {
      setBusy(false);
    }
  }

  return (
    <section className="panel settings-panel">
      <header className="settings-head">
        <div>
          <h2>登录凭据</h2>
          <small>
            {enabled
              ? "修改密码后，其他浏览器需要重新登录；访问令牌不受影响，请在下面单独撤销。"
              : "当前启用了本机免登录访问。"}
          </small>
        </div>
      </header>
      {enabled ? (
        <form
          className="account-form"
          onSubmit={changePassword}
          onChange={() => {
            setSaved(false);
            setError("");
          }}
        >
          <input
            className="sr-only"
            autoComplete="username"
            value="admin"
            readOnly
            tabIndex={-1}
            aria-hidden="true"
          />
          <div className="settings-fields">
            <div className="settings-field">
              <label htmlFor="account-current-password">当前密码</label>
              <div className="settings-entry">
                <input id="account-current-password" type="password" name="current_password" autoComplete="current-password" required />
              </div>
            </div>
            <div className="settings-field">
              <label htmlFor="account-new-password">新密码</label>
              <div className="settings-entry">
                <input id="account-new-password" type="password" name="new_password" aria-describedby="new-password-hint" autoComplete="new-password" required />
              </div>
              <small id="new-password-hint" className="account-hint">8 至 128 个字符</small>
            </div>
            <div className="settings-field">
              <label htmlFor="account-confirm-password">确认新密码</label>
              <div className="settings-entry">
                <input id="account-confirm-password" type="password" name="confirm_password" autoComplete="new-password" required />
              </div>
            </div>
          </div>
          <div className="settings-test">
            <button type="submit" className="primary" disabled={busy}>
              {busy ? "正在修改…" : "修改登录密码"}
            </button>
            {error && <span role="alert" className="probe-failed">{error}</span>}
            {saved && <span role="status" className="probe-ok">登录密码已修改。</span>}
          </div>
        </form>
      ) : (
        <div className="settings-panel-copy">
          <p>可在容器环境中设置 ANIMEBD_ADMIN_PASSWORD 并重启以启用管理员登录。</p>
        </div>
      )}
    </section>
  );
}
