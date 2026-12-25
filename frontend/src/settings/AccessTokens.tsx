import { type FormEvent, useState } from "react";
import { api } from "../api/client";
import { useAction, useLoad } from "../api/load";
import type { AccessToken, AccessTokenCreated, AccessTokenList } from "../api/types";
import { Notice, Pill } from "../components/ui";
import { copyText } from "../lib/clipboard";
import { Card } from "./fields";

type Scope = AccessToken["scope"];
// 三档各能做什么由后端 backend/operations.py 决定，这里只是说明。
const SCOPES: { key: Scope; name: string; about: string }[] = [
  { key: "read", name: "只读", about: "搜索作品和片源，查看片单、下载和入库预览。" },
  {
    key: "operate",
    name: "可操作",
    about: "另可新建片单、开始和暂停下载、管理订阅。下载完成后仍按你的设置自动入库和洗版。",
  },
  {
    key: "full",
    name: "完全控制",
    about: "另可确认入库、删除下载、改动媒体库文件和修改设置。不能管理密码和令牌。",
  },
];
const EXPIRY = [
  { days: "30", name: "30 天" },
  { days: "90", name: "90 天" },
  { days: "365", name: "1 年" },
  { days: "", name: "不过期" },
];
const day = (seconds: number) => new Date(seconds * 1000).toLocaleDateString("zh-CN");

function TokenRow({ item, busy, revoke }: { item: AccessToken; busy: boolean; revoke: () => void }) {
  const [asking, setAsking] = useState(false);
  const scope = SCOPES.find((s) => s.key === item.scope)!;
  const expired = item.expires != null && item.expires * 1000 <= Date.now();
  return (
    <li>
      <div>
        <strong>{item.name}</strong>
        <Pill tone={expired ? "muted" : item.scope === "full" ? "warn" : "info"}>
          {expired ? "已过期" : scope.name}
        </Pill>
        <small>
          尾号 {item.hint} · {item.expires == null ? "不过期" : `${day(item.expires)} 到期`} ·{" "}
          {item.last_used == null ? "还没用过" : `最近使用 ${day(item.last_used)}`}
        </small>
      </div>
      {asking ? (
        <>
          <button type="button" className="danger" autoFocus disabled={busy} onClick={revoke}>确认撤销</button>
          <button type="button" disabled={busy} onClick={() => setAsking(false)}>取消</button>
        </>
      ) : (
        <button type="button" aria-label={`撤销 ${item.name}`} disabled={busy} onClick={() => setAsking(true)}>
          撤销
        </button>
      )}
    </li>
  );
}

/** 令牌明文只在创建后显示这一次，不写进任何浏览器存储。 */
function Created({ token, close }: { token: string; close: () => void }) {
  const [copied, setCopied] = useState("");
  return (
    <div className="token-created" role="group" aria-label="新的访问令牌">
      <Notice tone="ok">令牌已创建。它只显示这一次，请现在复制保存。</Notice>
      <div className="plex-webhook-url">
        <input type="text" readOnly aria-label="令牌" value={token} onFocus={(e) => e.currentTarget.select()} />
        <button
          type="button"
          className="primary"
          onClick={async (e) => {
            const field = e.currentTarget.parentElement?.querySelector("input");
            setCopied((await copyText(token, field)) ? "已复制" : "请手动选中复制");
          }}
        >
          复制
        </button>
        <button type="button" onClick={close}>我已保存</button>
      </div>
      <small className="muted">
        {copied && <span role="status">{copied}。</span>}
        请求时带上 <code>Authorization: Bearer 令牌</code>，先读 <code>{location.origin}/api/operations</code>。
      </small>
    </div>
  );
}

function Tokens() {
  const [tick, refresh] = useState(0);
  const { data, error } = useLoad<AccessTokenList>("/auth/tokens", tick);
  const [created, setCreated] = useState("");
  const action = useAction();

  function create(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (action.busy) return;
    const form = event.currentTarget;
    const values = new FormData(form);
    const days = String(values.get("expires_days") ?? "");
    void action.run(async () => {
      const reply = await api<AccessTokenCreated>("/auth/tokens", "POST", {
        name: String(values.get("name") ?? "").trim(),
        scope: values.get("scope"),
        expires_days: days ? Number(days) : null,
      });
      form.reset();
      setCreated(reply.token);
      refresh((n) => n + 1);
    });
  }

  function revoke(item: AccessToken) {
    void action.run(async () => {
      await api("/auth/tokens/" + item.id, "DELETE");
      refresh((n) => n + 1);
    });
  }

  return (
    <>
      {data && data.items.length > 0 && (
        <ul className="token-list" aria-label="已有的访问令牌">
          {data.items.map((item) => (
            <TokenRow key={item.id} item={item} busy={action.busy} revoke={() => revoke(item)} />
          ))}
        </ul>
      )}
      {error && <Notice tone="error">{error}</Notice>}
      {created && <Created token={created} close={() => setCreated("")} />}
      <form className="account-form" onSubmit={create} autoComplete="off" hidden={Boolean(created)}>
        <div className="settings-fields">
          <div className="settings-field">
            <label htmlFor="token-name">令牌名称</label>
            <div className="settings-entry">
              <input id="token-name" name="name" maxLength={40} placeholder="例如：家里的 Claude" required />
            </div>
          </div>
          <div className="settings-field">
            <span id="token-scope-label">权限</span>
            <fieldset className="token-scopes" aria-labelledby="token-scope-label">
              {SCOPES.map((scope) => (
                <label key={scope.key}>
                  <input
                    type="radio"
                    name="scope"
                    value={scope.key}
                    aria-label={scope.name}
                    aria-describedby={"token-scope-" + scope.key}
                    defaultChecked={scope.key === "read"}
                  />
                  <span>
                    {scope.name}
                    <small id={"token-scope-" + scope.key}>{scope.about}</small>
                  </span>
                </label>
              ))}
            </fieldset>
          </div>
          <div className="settings-field">
            <label htmlFor="token-expiry">有效期</label>
            <div className="settings-entry">
              <select id="token-expiry" name="expires_days" defaultValue="90">
                {EXPIRY.map((e) => <option key={e.days} value={e.days}>{e.name}</option>)}
              </select>
            </div>
          </div>
        </div>
        <div className="settings-test">
          <button type="submit" className="primary" disabled={action.busy}>创建令牌</button>
        </div>
      </form>
      <Notice tone="error">{action.message}</Notice>
    </>
  );
}

export default function AccessTokens({ enabled }: { enabled: boolean }) {
  return (
    <Card
      panel="tokens"
      title="访问令牌"
      about="给脚本和 AI agent 用，不必交出登录密码。每个用途建一个，可以随时单独撤销。"
    >
      {enabled ? (
        <Tokens />
      ) : (
        <div className="settings-panel-copy">
          <p>当前不用登录就能访问，不需要令牌。设置管理员密码后可以在这里创建。</p>
        </div>
      )}
    </Card>
  );
}
