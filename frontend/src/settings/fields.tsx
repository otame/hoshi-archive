import { ReactNode, useState } from "react";
import { CatalogRefreshHook } from "./CatalogRefresh";
import { NamingKind } from "./NamingSettings";
import { Notice, Pill, Tone } from "../components/ui";
import { Data } from "../api/client";
import { Icon } from "../components/icons";
import { ActionKey, SectionKey, settingsRoute } from "./settingsModel";
import type { PlexStatus as PlexState, Settings as SettingsView } from "../api/types";

export type SiteResult = {
  service: string;
  label: string;
  ok: boolean;
  message: string;
  route: string;
  ms: number;
};

/** 一项测试最近的结果；draft 表示测的是还没保存的更改。只在本次打开设置页期间保留。 */
export type TestResult = {
  ok: boolean;
  text: string;
  confirm?: boolean;
  draft: boolean;
  items?: SiteResult[];
};
export type Probe = (changes: Data, signal: AbortSignal) => Promise<Omit<TestResult, "draft">>;

export interface Form {
  saved: SettingsView;
  draft: Data;
  // eslint-disable-next-line @typescript-eslint/no-explicit-any -- 表单按字段名读写，值的类型随字段而定。
  value: (key: string) => any;
  boolValue: (key: string) => boolean;
  edit: (key: string, value: unknown) => void;
  discard: (key: string) => void;
  saving: boolean;
  /** 保存时出错的字段（path_mappings 带行号），改动这个字段后清除。 */
  invalid: { field: string; index?: number; message: string } | null;
  result: (service: string) => TestResult | undefined;
  testing: (service: string) => boolean;
  probe: (service: string, confirm?: boolean) => void;
  runProbe: (service: string, send: Probe, timeoutMs: number, timeoutText: string) => void;
  /** 执行类按钮依赖的字段有未保存的改动时，返回要先保存的原因；没有时为空串。 */
  blocked: (action: ActionKey) => string;
  plex: { data: PlexState | null; error: string; refresh: () => void; revision: number };
  bangumi: { data: Data | null; error: string; refresh: () => void };
  catalog: CatalogRefreshHook;
  openlist: { data: Data | null; error: string; loading: boolean; refresh: () => Promise<void> };
  naming: { open: Record<NamingKind, boolean>; toggle: (kind: NamingKind) => void };
}

// ---------------------------------------------------------------- 通用小件

export const normalizeUrl = (u: unknown) => String(u ?? "").trim().replace(/\/+$/, "").toLowerCase();

/** 某个字段在已保存的设置里是否有值（密钥只知道有没有）。 */
export function isSet(saved: SettingsView, key: string) {
  const configured = saved.configured ?? {};
  if (key in configured) return Boolean(configured[key]);
  const raw = (saved as Readonly<Record<string, unknown>>)[key];
  return Boolean(raw && String(raw).trim());
}

type Level = "none" | "partial" | "full";
export function level(saved: SettingsView, keys: string[]): Level {
  const n = keys.filter((k) => isSet(saved, k)).length;
  return n === 0 ? "none" : n === keys.length ? "full" : "partial";
}

/** 卡片头部的单一标记，按 运行异常 > 测试失败 > 未配置 / 部分配置 > 已验证 / 已配置 取最要紧的一项。 */
export function cardState({
  error,
  test,
  configured,
}: {
  error?: boolean;
  test?: TestResult;
  configured: Level;
}): { label: string; tone: Tone | "muted" } {
  if (error) return { label: "运行异常", tone: "error" };
  if (test && !test.ok) return { label: "测试失败", tone: "error" };
  if (configured === "none") return { label: "未配置", tone: "muted" };
  if (configured === "partial") return { label: "部分配置", tone: "warn" };
  if (test?.ok) return { label: "已验证", tone: "ok" };
  return { label: "已配置", tone: "info" };
}

export function State({ state }: { state: { label: string; tone: Tone | "muted" } }) {
  return <Pill tone={state.tone}>{state.label}</Pill>;
}

export function Card({
  panel,
  title,
  about,
  tag,
  badge,
  className = "",
  children,
}: {
  panel: string;
  title: string;
  about?: ReactNode;
  tag?: string;
  badge?: ReactNode;
  className?: string;
  children?: ReactNode;
}) {
  return (
    <section
      className={"panel settings-panel " + className}
      id={"settings-panel-" + panel}
      data-panel={panel}
    >
      <header className="settings-head">
        <div>
          <h2>{title}</h2>
          {tag && <span className="settings-tag">{tag}</span>}
          {about && <small>{about}</small>}
        </div>
        {badge}
      </header>
      {children}
    </section>
  );
}

/** 跳到设置页另一个分区（卡片）的链接。 */
export function Jump({ to, panel, children }: { to: SectionKey; panel?: string; children: ReactNode }) {
  return (
    <a className="settings-jump" href={"#" + settingsRoute(to, panel)}>
      {children}
      <Icon name="right" size={13} />
    </a>
  );
}

/** 只读的一行：标签在左，值和跳转链接在右。 */
export function Info({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="settings-field settings-info">
      <span className="settings-field-label">{label}</span>
      <div className="settings-info-value">{children}</div>
    </div>
  );
}

export function FieldError({ form, name, id }: { form: Form; name: string; id: string }) {
  const bad = form.invalid?.field === name ? form.invalid : null;
  return bad ? (
    <small className="settings-error" id={id + "-error"} role="alert">
      {bad.message}
    </small>
  ) : null;
}

export type FieldSpec = {
  name: string;
  label: string;
  secret?: boolean;
  hint?: string;
  placeholder?: string;
  disabled?: boolean;
  note?: ReactNode;
};

/** 文本或密钥输入。密钥不回显：已保存时提示「留空保留」，另有显示开关和清除按钮。 */
export function Field({ form, spec }: { form: Form; spec: FieldSpec }) {
  const { name, label, secret, hint, disabled, note } = spec;
  const [revealed, setRevealed] = useState(false);
  const typed = form.draft[name];
  const configured = Boolean(form.saved.configured?.[name]);
  const removed = secret && typed === null;
  const concealed = secret && !(revealed && typed);
  const id = "setting-" + name;
  const bad = form.invalid?.field === name;
  return (
    <div className="settings-field" data-field={name}>
      <label htmlFor={id}>{label}</label>
      <div className="settings-entry">
        <input
          id={id}
          type={concealed ? "password" : "text"}
          aria-label={label}
          aria-invalid={bad || undefined}
          aria-describedby={bad ? id + "-error" : undefined}
          autoComplete="off"
          autoCapitalize="none"
          spellCheck={false}
          disabled={disabled}
          data-1p-ignore={secret || undefined}
          data-lpignore={secret || undefined}
          value={secret ? (typed ?? "") : form.value(name)}
          placeholder={
            removed
              ? "保存后清除"
              : spec.placeholder ??
                (configured && secret
                  ? name === "proxy_url"
                    ? form.saved.proxy_custom_address
                    : "已配置，留空保留"
                  : (hint ?? ""))
          }
          onChange={(e) =>
            secret && !e.target.value ? form.discard(name) : form.edit(name, e.target.value)
          }
        />
        {secret && (
          <button
            type="button"
            className="key-visibility"
            disabled={!typed}
            title="显示或隐藏本次输入"
            aria-label={(concealed ? "显示" : "隐藏") + label}
            aria-pressed={!concealed}
            onClick={() => setRevealed((r) => !r)}
          >
            {concealed ? "显示" : "隐藏"}
          </button>
        )}
      </div>
      {secret && configured && (
        <button
          type="button"
          className="textbtn clear-secret"
          onClick={() => (removed ? form.discard(name) : form.edit(name, null))}
        >
          {removed ? "撤销清除" : "清除已保存凭据"}
        </button>
      )}
      <FieldError form={form} name={name} id={id} />
      {note && <div className="settings-field-note">{note}</div>}
    </div>
  );
}

export function Select({
  form,
  name,
  label,
  fallback = "",
  children,
}: {
  form: Form;
  name: string;
  label: string;
  fallback?: string;
  children: ReactNode;
}) {
  const id = "setting-" + name;
  return (
    <div className="settings-field" data-field={name}>
      <label htmlFor={id}>{label}</label>
      <div className="settings-entry">
        <select
          id={id}
          aria-invalid={form.invalid?.field === name || undefined}
          value={form.value(name) || fallback}
          onChange={(e) => form.edit(name, e.target.value)}
        >
          {children}
        </select>
      </div>
      <FieldError form={form} name={name} id={id} />
    </div>
  );
}

export function Check({
  form,
  name,
  title,
  about,
}: {
  form: Form;
  name: string;
  title: string;
  about: ReactNode;
}) {
  const id = "setting-" + name;
  return (
    <div className="settings-field settings-field-check" data-field={name}>
      <label className="settings-check-row" htmlFor={id}>
        <input
          id={id}
          type="checkbox"
          checked={form.boolValue(name)}
          onChange={(e) => form.edit(name, e.target.checked)}
        />
        <span>
          <strong>{title}</strong>
          <small>{about}</small>
        </span>
      </label>
      <FieldError form={form} name={name} id={id} />
    </div>
  );
}

/** 只有一个下拉框的轻卡片：说明在左，选择在右。 */
export function ChoiceCard({
  form,
  panel,
  name,
  title,
  about,
  children,
}: {
  form: Form;
  panel: string;
  name: string;
  title: string;
  about: string;
  children: ReactNode;
}) {
  const id = "setting-" + name;
  return (
    <section className="panel settings-panel settings-light" id={"settings-panel-" + panel} data-panel={panel}>
      <label className="settings-choice" htmlFor={id} data-field={name}>
        <span className="settings-choice-copy">
          <strong>{title}</strong>
          <small>{about}</small>
        </span>
        <select
          id={id}
          aria-invalid={form.invalid?.field === name || undefined}
          value={form.value(name)}
          onChange={(e) => form.edit(name, e.target.value)}
        >
          {children}
        </select>
      </label>
      <FieldError form={form} name={name} id={id} />
    </section>
  );
}

export function ResultText({ result }: { result?: TestResult }) {
  if (!result) return null;
  return (
    <span role="status" className={result.ok ? "probe-ok" : "probe-failed"}>
      {result.text}
      {result.draft && <small className="settings-draft-note">（基于未保存更改）</small>}
    </span>
  );
}

/** 测试按钮和这项服务自己的最近结果：别的卡片测试、改动别的字段都不会清掉它。 */
export function TestButton({ form, service, label }: { form: Form; service: string; label: string }) {
  const result = form.result(service);
  const busy = form.testing(service);
  return (
    <div className="settings-test">
      <button type="button" disabled={busy || form.saving} onClick={() => form.probe(service)}>
        {busy ? "测试中…" : "测试" + (/^\w/.test(label) ? " " : "") + label}
      </button>
      <ResultText result={result} />
      {result?.confirm && (
        <button type="button" onClick={() => form.probe(service, true)}>
          仍使用此目录
        </button>
      )}
    </div>
  );
}

/** 改了服务地址、但没重填凭据时，提醒保存后已存的凭据会被清空。 */
export function EndpointWarning({
  form,
  url,
  clears,
}: {
  form: Form;
  url: string;
  clears: [string, string][];
}) {
  if (!(url in form.draft) || normalizeUrl(form.draft[url]) === normalizeUrl(form.saved[url as "qb_url"]))
    return null;
  const lost = clears.filter(([key]) => {
    if (key in form.draft) return false;
    if (key === "plex_section_tiers")
      return Object.keys(form.saved.plex_section_tiers ?? {}).length > 0;
    return isSet(form.saved, key);
  });
  if (!lost.length) return null;
  return (
    <div className="settings-card-note">
      <Notice tone="warn">
        保存新地址后会一并清空：{lost.map(([, name]) => name).join("、")}
        {lost.some(([key]) => key.endsWith("_key") || key.endsWith("_token")) ? "，请重新填写。" : "。"}
      </Notice>
    </div>
  );
}

export function Blocked({ reason }: { reason: string }) {
  return reason ? <small className="settings-blocked">{reason}</small> : null;
}
