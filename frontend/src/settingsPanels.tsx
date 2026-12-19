// 设置页 9 个分区的内容。表单状态（草稿、已保存的值、测试结果、各模块状态）都在 Settings.tsx，
// 这里通过 Form 读写；每张卡片是一个 <section>，id 为 settings-panel-<panel>，供 ?panel= 定位。
import { ReactNode, useEffect, useState } from "react";
import { CatalogRefreshHook, CatalogRefreshState } from "./CatalogRefresh";
import BangumiStatus from "./BangumiStatus";
import NamingSettings, { NamingKind } from "./NamingSettings";
import PlexImport from "./PlexImport";
import { PlexIndex, PlexSectionRules, PlexWebhook } from "./PlexStatus";
import { usePollTick } from "./polling";
import { Notice, Pill, Tone } from "./ui";
import { api, Data } from "./api/client";
import { useAction, useLoad } from "./api/load";
import { Icon } from "./icons";
import {
  ActionKey,
  CATALOG_DAYS,
  OPENLIST_KEYS,
  SectionKey,
  settingsRoute,
} from "./settingsModel";
import type {
  PlexStatus as PlexState,
  SeasonEndItem,
  SeasonEndOverview,
  Settings as SettingsView,
  SiteTest,
  UpgradeOverview as UpgradeSummary,
} from "./api/types";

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
function isSet(saved: SettingsView, key: string) {
  const configured = saved.configured ?? {};
  if (key in configured) return Boolean(configured[key]);
  const raw = (saved as Readonly<Record<string, unknown>>)[key];
  return Boolean(raw && String(raw).trim());
}

type Level = "none" | "partial" | "full";
function level(saved: SettingsView, keys: string[]): Level {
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

function State({ state }: { state: { label: string; tone: Tone | "muted" } }) {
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
function Info({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="settings-field settings-info">
      <span className="settings-field-label">{label}</span>
      <div className="settings-info-value">{children}</div>
    </div>
  );
}

function FieldError({ form, name, id }: { form: Form; name: string; id: string }) {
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

function Select({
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

function Check({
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
function ChoiceCard({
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

function ResultText({ result }: { result?: TestResult }) {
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
function EndpointWarning({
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

function Blocked({ reason }: { reason: string }) {
  return reason ? <small className="settings-blocked">{reason}</small> : null;
}

// ---------------------------------------------------------------- 元数据

export function MetadataSection({ form }: { form: Form }) {
  return (
    <>
      <ChoiceCard
        form={form}
        panel="preferences"
        name="default_provider"
        title="新片单默认元数据源"
        about="新建片单时优先读取此来源的季集表"
      >
        <option value="tmdb">TMDB</option>
        <option value="tvdb">TheTVDB</option>
      </ChoiceCard>
      <div className="settings-grid">
        <Card
          panel="tmdb"
          title="TMDB"
          about="作品资料与季集表"
          badge={
            <State
              state={cardState({
                test: form.result("tmdb"),
                configured: level(form.saved, ["tmdb_token"]),
              })}
            />
          }
        >
          <div className="settings-fields">
            <Field
              form={form}
              spec={{
                name: "tmdb_token",
                label: "TMDB API Key / Read Access Token",
                secret: true,
                hint: "v3 API Key 或 v4 Read Access Token",
              }}
            />
          </div>
          <TestButton form={form} service="tmdb" label="TMDB" />
        </Card>
        <Card
          panel="tvdb"
          title="TheTVDB"
          about="作品资料，另有 DVD 集序"
          badge={
            <State
              state={cardState({
                test: form.result("tvdb"),
                configured: level(form.saved, ["tvdb_key"]),
              })}
            />
          }
        >
          <div className="settings-fields">
            <Field form={form} spec={{ name: "tvdb_key", label: "API Key", secret: true }} />
            <Field form={form} spec={{ name: "tvdb_pin", label: "订阅 PIN（如适用）", secret: true }} />
          </div>
          <TestButton form={form} service="tvdb" label="TheTVDB" />
        </Card>
      </div>
      <ChoiceCard
        form={form}
        panel="logo"
        name="title_logo"
        title="标题 Logo"
        about="从 TMDB / TheTVDB 刮削作品的标题艺术字，代替纯文字标题；单部作品可在详情页的「标题样式」里另选或上传"
      >
        <option value="zh">中文优先</option>
        <option value="ja">日文原版优先</option>
        <option value="en">英文优先</option>
        <option value="off">不使用 Logo</option>
      </ChoiceCard>
      <ChoiceCard
        form={form}
        panel="poster"
        name="poster_language"
        title="海报语言"
        about="海报墙和片库换用 TMDB / TheTVDB 上这种语言的海报，没有时保留原海报；海报墙的 Bangumi 封面本身就是日文原版"
      >
        <option value="zh">中文优先</option>
        <option value="ja">日文原版优先</option>
        <option value="en">英文优先</option>
      </ChoiceCard>
    </>
  );
}

// ---------------------------------------------------------------- 下载与字幕

function OpenListCard({ form }: { form: Form }) {
  const { data, error, loading, refresh } = form.openlist;
  const url = String(form.value("openlist_url"));
  const folder = String(form.value("openlist_folder"));
  const token = String(form.draft.openlist_token ?? "");
  const connected = Boolean(data?.connected);
  const canReuse = connected && url.trim().replace(/\/+$/, "") === data?.url;
  const incomplete = loading || !url.trim() || !folder.trim() || (!canReuse && !token.trim());
  const testing = form.testing("openlist");
  const [notice, setNotice] = useState("");
  const action = useAction();
  return (
    <Card
      panel="openlist"
      title="115 云下载 · OpenList"
      about={
        <>
          先在 OpenList 中用 Cookie 挂载
          <a href="https://doc.oplist.org/guide/drivers/115" target="_blank" rel="noreferrer">
            {" "}
            115 Cloud
          </a>
          ，并在离线下载设置中把 115 临时目录设到该挂载下。保存目录需事先创建，并允许读写和离线下载。
        </>
      }
      badge={
        <State
          state={cardState({
            test: form.result("openlist"),
            configured: connected ? "full" : "none",
          })}
        />
      }
    >
      <div className="settings-fields">
        <Field form={form} spec={{ name: "openlist_url", label: "OpenList 地址", hint: "http://openlist:5244" }} />
        <Field
          form={form}
          spec={{
            name: "openlist_token",
            label: "OpenList 令牌",
            secret: true,
            placeholder: canReuse ? "已保存，留空沿用" : "填写 OpenList 的 Token",
          }}
        />
        <Field form={form} spec={{ name: "openlist_folder", label: "115 保存目录", hint: "/115/AnimeBD" }} />
      </div>
      {connected && !canReuse && !token.trim() && (
        <p className="settings-card-note muted">更换地址后需要重新填写令牌，已保存的令牌不会发给新地址。</p>
      )}
      <div className="settings-test">
        <button
          type="button"
          disabled={incomplete || testing || form.saving}
          onClick={() =>
            form.runProbe(
              "openlist",
              async (_changes, signal) => {
                await api("/openlist/test", "POST", { url, folder, token }, signal);
                return { ok: true, text: "目录和离线任务列表可访问，已找到 115 Cloud 下载工具。" };
              },
              30000,
              "OpenList 连接超时，请检查地址后重试",
            )
          }
        >
          {testing ? "测试中…" : "测试 OpenList"}
        </button>
        <ResultText result={form.result("openlist")} />
        {connected && (
          <button
            type="button"
            className="quiet"
            disabled={action.busy || loading || form.saving}
            onClick={() => {
              if (!window.confirm("移除本机 OpenList 连接？进行中的回传会停止，云端文件保留。")) return;
              setNotice("");
              void action.run(async () => {
                await api("/openlist", "DELETE");
                OPENLIST_KEYS.forEach(form.discard);
                await refresh();
                setNotice("已移除本机连接，云端任务和文件仍保留。");
              });
            }}
          >
            断开 OpenList
          </button>
        )}
      </div>
      <Notice tone="error">{error || action.message}</Notice>
      <Notice tone="info">{notice}</Notice>
    </Card>
  );
}

export function DownloadSection({ form }: { form: Form }) {
  const mappings = (form.value("path_mappings") || []) as unknown[];
  const category = String(form.value("rss_default_category") || "");
  const subtitles = level(form.saved, [
    "opensubtitles_key",
    "opensubtitles_username",
    "opensubtitles_password",
  ]);
  return (
    <>
      <h3 className="settings-subhead">下载器</h3>
      <div className="settings-grid">
        <Card
          panel="qbittorrent"
          title="qBittorrent"
          about="执行下载任务"
          badge={
            <State
              state={cardState({
                test: form.result("qb"),
                configured: level(form.saved, ["qb_url", "qb_api_key"]),
              })}
            />
          }
        >
          <div className="settings-fields">
            <Field form={form} spec={{ name: "qb_url", label: "WebUI 地址", hint: "http://qbittorrent:8080" }} />
            <Field
              form={form}
              spec={{
                name: "qb_api_key",
                label: "qBittorrent API Key",
                secret: true,
                hint: "WebUI 设置中生成，以 qbt_ 开头",
              }}
            />
            <Info label="路径映射">
              <span>{mappings.length ? `${mappings.length} 条` : "未设置（两端路径相同时无需填写）"}</span>
              <Jump to="library" panel="mappings">
                目录与入库
              </Jump>
            </Info>
            <Info label="追番分类">
              <span>{category || "未指定"}</span>
              <Jump to="tracking" panel="filters">
                新番追更
              </Jump>
            </Info>
          </div>
          <EndpointWarning form={form} url="qb_url" clears={[["qb_api_key", "已保存的 API Key"]]} />
          <TestButton form={form} service="qb" label="qBittorrent" />
        </Card>
        {form.saved.mode === "live" && <OpenListCard form={form} />}
      </div>

      <h3 className="settings-subhead">片源索引器</h3>
      <Card
        panel="prowlarr"
        title="U2 · Prowlarr"
        about="通过 Prowlarr 索引器搜索 U2"
        badge={
          <State
            state={cardState({
              test: form.result("u2"),
              configured: level(form.saved, ["prowlarr_url", "prowlarr_key", "u2_indexer"]),
            })}
          />
        }
      >
        <div className="settings-fields">
          <Field form={form} spec={{ name: "prowlarr_url", label: "Prowlarr 地址", hint: "http://prowlarr:9696" }} />
          <Field form={form} spec={{ name: "prowlarr_key", label: "API Key", secret: true }} />
          <Field form={form} spec={{ name: "u2_indexer", label: "U2 索引器 ID" }} />
        </div>
        <EndpointWarning form={form} url="prowlarr_url" clears={[["prowlarr_key", "已保存的 API Key"]]} />
        <p className="settings-card-note muted">
          Nyaa、动漫花园等公开源无需配置。U2 只用于手动搜索，不参与自动洗版。
        </p>
        <TestButton form={form} service="u2" label="U2 · Prowlarr" />
      </Card>

      <h3 className="settings-subhead">在线字幕</h3>
      <Card
        panel="autofill"
        title="整季字幕包自动补全"
        about="给缺字幕的片单找 VCB 字幕论坛和喵萌奶茶屋的整季字幕包"
      >
        <div className="settings-fields">
          <Check
            form={form}
            name="subtitle_pack_autofill"
            title="自动下载对得上的整季字幕包"
            about="后台每分钟查一张缺中文字幕的片单，同一张隔 3 天再查。标题要写着这部作品和这一季、包里的字幕要按集号对上整季，才会下载选用；对得上的帖子不止一个、季号或片源对不上时不下载，留在作品的「字幕」页手动选。从 Plex 认领的作品也一样补。"
          />
        </div>
      </Card>
      <Card
        panel="opensubtitles"
        title="OpenSubtitles.com"
        about="查找单集字幕"
        badge={<State state={cardState({ configured: subtitles })} />}
      >
        <div className="settings-fields">
          <Field form={form} spec={{ name: "opensubtitles_key", label: "应用 API Key", secret: true }} />
          <Field form={form} spec={{ name: "opensubtitles_username", label: "账号" }} />
          <Field form={form} spec={{ name: "opensubtitles_password", label: "密码", secret: true }} />
        </div>
        {subtitles === "partial" && (
          <p className="settings-card-note muted">
            {isSet(form.saved, "opensubtitles_key")
              ? "只填了应用 Key：可以查找字幕，下载字幕还需要账号和密码。"
              : "查找和下载字幕都需要应用 API Key。"}
          </p>
        )}
      </Card>
    </>
  );
}

// ---------------------------------------------------------------- 目录与入库

const ROOTS: FieldSpec[] = [
  { name: "download_root", label: "下载目录" },
  { name: "tv_root", label: "剧集库目录" },
  {
    name: "tracking_root",
    label: "追番目录",
    hint: "留空则与剧集库目录相同，例如 /volume1/video/Bangumi",
  },
  { name: "movie_root", label: "电影库目录" },
  { name: "font_root", label: "字体目录" },
];

type Mapping = { remote: string; local: string };

export function LibrarySection({ form }: { form: Form }) {
  const mappings: Mapping[] = form.value("path_mappings") || [];
  const plexTracking = String(form.value("plex_tracking_root") || "");
  const badRow = form.invalid?.field === "path_mappings" ? form.invalid.index : undefined;
  function changeRow(n: number, patch: Partial<Mapping>) {
    form.edit(
      "path_mappings",
      mappings.map((m, i) => (i === n ? { ...m, ...patch } : m)),
    );
  }
  return (
    <>
      <Card
        panel="roots"
        title="本地目录"
        about="填写容器内的绝对路径。使用群晖共享文件夹时，请在 Container Manager 中读写挂载下载目录和媒体库，并给片库账号删除下载文件的权限。"
      >
        <div className="settings-fields">
          {ROOTS.map((r) => (
            <div key={r.name} className="settings-root">
              <Field form={form} spec={r} />
              <TestButton form={form} service={r.name} label="目录" />
              {r.name === "tracking_root" && (
                <p className="settings-root-note">
                  Plex 侧对应路径：{plexTracking || "未设置（与本机路径相同时无需填写）"}
                  <Jump to="plex" panel="scan">
                    在媒体服务器中修改
                  </Jump>
                </p>
              )}
            </div>
          ))}
        </div>
      </Card>

      <Card
        panel="mappings"
        title="下载器路径映射"
        about="qBittorrent 和本应用使用不同挂载路径时，填写同一目录在两端的位置。"
      >
        {mappings.length > 0 ? (
          <div className="settings-fields" data-field="path_mappings">
            {mappings.map((row, i) => (
              <div className={"inline mapping-row" + (badRow === i ? " is-invalid" : "")} key={i}>
                <label>
                  下载器路径
                  <input
                    id={`setting-path_mappings-${i}`}
                    aria-invalid={badRow === i || undefined}
                    value={row.remote}
                    onChange={(e) => changeRow(i, { remote: e.target.value })}
                    placeholder="/downloads"
                  />
                </label>
                <label>
                  应用路径
                  <input
                    aria-invalid={badRow === i || undefined}
                    value={row.local}
                    onChange={(e) => changeRow(i, { local: e.target.value })}
                    placeholder="/data/downloads"
                  />
                </label>
                <button
                  type="button"
                  className="quiet"
                  onClick={() => form.edit("path_mappings", mappings.filter((_, n) => n !== i))}
                >
                  移除
                </button>
              </div>
            ))}
            {form.invalid?.field === "path_mappings" && (
              <small className="settings-error settings-card-note" role="alert">
                {form.invalid.message}
              </small>
            )}
          </div>
        ) : (
          <p className="settings-card-note muted" data-field="path_mappings">
            两端看到的下载路径相同时无需填写。
          </p>
        )}
        <div className="settings-test">
          <button
            type="button"
            onClick={() => form.edit("path_mappings", [...mappings, { remote: "", local: "" }])}
          >
            添加目录映射
          </button>
        </div>
      </Card>

      <Card
        panel="naming"
        title="整理命名"
        about="剧集与电影入库时的文件夹和文件名，只对之后整理的作品生效：已入库的文件保留原名，同一部作品的新文件继续放进原来的文件夹。"
      >
        <NamingSettings
          folderFormat={form.value("tv_folder_format")}
          template={form.value("tv_episode_template")}
          defaultTemplate={form.saved.default_episode_template ?? ""}
          movieFolderFormat={form.value("movie_folder_format")}
          movieTemplate={form.value("movie_file_template")}
          defaultMovieTemplate={form.saved.default_movie_template ?? ""}
          onChange={form.edit}
          open={form.naming.open}
          onToggle={form.naming.toggle}
          invalid={form.invalid?.field}
        />
      </Card>

      <Card panel="cleanup" title="入库后的清理" about="入库并校验后会删除下载源文件，规则如下。">
        <div className="settings-note">
          <ul>
            <li>RSS 追番订阅的单集下载完成后整理到追番目录；已有片单的季度沿用原来的目录。</li>
            <li>入库并校验后，片库会移除自己管理的下载任务，删除对应的源文件。共用同一发行包的片单全部入库后再清理。</li>
            <li>包内的扫图、OST 和说明文件会一起删除。</li>
            <li>字体先收集到字体目录，相同的字体只存一份。</li>
            <li>有无法识别用途的文件时，整包保留不删。</li>
          </ul>
        </div>
      </Card>
    </>
  );
}

// ---------------------------------------------------------------- 媒体服务器

/** 路径比较：统一斜杠、去掉末尾斜杠；Windows 路径不分大小写。 */
function pathKey(path: string) {
  const clean = path.trim().replace(/\\/g, "/").replace(/\/+$/, "");
  return /^([a-z]:|\/\/)/i.test(clean) ? clean.toLowerCase() : clean;
}
function covers(parent: string, child: string) {
  const a = pathKey(parent);
  const b = pathKey(child);
  return Boolean(a) && (a === b || b.startsWith(a + "/"));
}

export function PlexSection({ form }: { form: Form }) {
  const { saved, plex } = form;
  const ready = Boolean(saved.plex_url);
  // 索引、Webhook、片源规则跟着 Plex 状态走；认领只在保存过地址后开放。
  const known = ready || (plex.data != null && plex.data.state !== "unconfigured");
  const urlChanged =
    "plex_url" in form.draft && normalizeUrl(form.draft.plex_url) !== normalizeUrl(saved.plex_url);
  const draftUrl = String(form.value("plex_url") || "").trim();
  const ptr = String(form.value("plex_tracking_root") || "").trim();
  const localTracking = String(form.value("tracking_root") || "").trim();
  const tvRoot = String(form.value("tv_root") || "").trim();
  const sharesTv = !localTracking || pathKey(localTracking) === pathKey(tvRoot);
  const showRoots = (plex.data?.sections ?? [])
    .filter((s) => s.type !== "movie")
    .flatMap((s) => s.locations ?? []);
  const swallowsLibrary = Boolean(ptr) && showRoots.some((loc) => covers(ptr, loc));
  const runtimeError = ready && plex.data?.state === "error";
  return (
    <>
      <Card
        panel="connection"
        title="Plex 连接"
        about="保存后读取电影和剧集库，自动区分 BD 与 WEB 片源，并在海报墙显示简洁标签。"
        badge={
          <State
            state={cardState({
              error: runtimeError,
              test: form.result("plex"),
              configured: ready ? "full" : "none",
            })}
          />
        }
      >
        <div className="settings-fields">
          <Field form={form} spec={{ name: "plex_url", label: "Plex 服务器地址", hint: "http://你的服务器:32400" }} />
          <Field
            form={form}
            spec={{
              name: "plex_token",
              label: "Plex 访问令牌",
              secret: true,
              hint: "X-Plex-Token · 允许局域网免认证时可留空",
            }}
          />
          <Field
            form={form}
            spec={{
              name: "plex_web_url",
              label: "Plex 网页地址（可选）",
              hint: "留空走 app.plex.tv；或填浏览器能打开的服务器地址",
            }}
          />
        </div>
        {saved.plex_url && (
          <EndpointWarning
            form={form}
            url="plex_url"
            clears={[
              ["plex_token", "访问令牌"],
              ["plex_section_tiers", "媒体库片源规则"],
              ["plex_tracking_root", "Plex 侧追番目录"],
            ]}
          />
        )}
        <TestButton form={form} service="plex" label="Plex 连接" />
      </Card>

      <Card panel="scan" title="入库扫描与路径" about="整理好一集后请 Plex 尽快扫到它；Plex 在另一台机器上时，再告诉它追番目录在那边的路径。">
        <div className="settings-fields">
          <Info label="本机追番目录">
            <span>{localTracking || "未单独设置，与剧集库目录相同"}</span>
            <Jump to="library" panel="roots">
              目录与入库
            </Jump>
          </Info>
          <Check
            form={form}
            name="plex_scan"
            title="入库后通知 Plex 扫描"
            about="整理好一集后，请 Plex 只扫描这部作品的文件夹，几十秒内变成「Plex 就绪」。Plex 看到的路径对不上时改为扫描整个媒体库。需要服务器管理员的访问令牌。"
          />
          <Field
            form={form}
            spec={{
              name: "plex_tracking_root",
              label: "Plex 侧追番目录（可选）",
              hint: draftUrl ? "远端 Plex 看到的追番路径（如 /media/tracking），同机部署可留空" : "先填写 Plex 服务器地址",
              disabled: !draftUrl,
              note:
                ptr && sharesTv ? (
                  <div className={"settings-path-warning" + (swallowsLibrary ? " is-error" : "")} role="alert">
                    <Icon name="alert" size={15} />
                    <span>
                      {swallowsLibrary
                        ? "这个路径等于或包含 Plex 剧集库的根目录。"
                        : "本机没有单独的追番目录。"}
                      这个路径也会被当作追番目录，其中的文件在自动识别时会被判为 WEB。
                      {swallowsLibrary ? "请改成只放追番的子目录，或者清空。" : ""}
                    </span>
                    <button type="button" className="textbtn" onClick={() => form.edit("plex_tracking_root", "")}>
                      清空
                    </button>
                  </div>
                ) : undefined,
            }}
          />
        </div>
      </Card>

      {known ? (
        <>
          <Card
            panel="index"
            title="媒体库索引与同步"
            about="同步后才能在海报墙和片单上显示 Plex 就绪与观看进度。"
          >
            <PlexIndex
              data={plex.data}
              error={plex.error}
              blocked={form.blocked("plexSync")}
              disabled={form.saving}
              onChanged={plex.refresh}
            />
          </Card>
          <Card panel="webhook" title="实时通知（Webhook）" about="可选。不填时每 15 分钟同步一次。">
            <PlexWebhook revision={plex.revision} />
          </Card>
          <Card
            panel="sections"
            title="媒体库片源识别"
            about="按 Plex 媒体库指定默认片源，随「保存设置」一起保存。"
          >
            <PlexSectionRules
              data={plex.data}
              urlChanged={urlChanged}
              disabled={form.saving}
              tiers={(form.value("plex_section_tiers") as Record<string, string>) || {}}
              onChange={(next) => form.edit("plex_section_tiers", next)}
              invalid={form.invalid?.field === "plex_section_tiers"}
            />
          </Card>
          {ready && (
            <Card panel="import" title="已有作品认领" about="把 Plex 里已有的作品收进片库。">
              <PlexImport
                disabled={Boolean(form.blocked("plexImport")) || form.saving}
                reason={form.blocked("plexImport")}
              />
            </Card>
          )}
        </>
      ) : (
        <p className="settings-later muted">
          保存 Plex 服务器地址后，这里会出现媒体库索引、Webhook、媒体库片源识别和已有作品认领。
        </p>
      )}
    </>
  );
}

// ---------------------------------------------------------------- 海报墙与收藏

export function BangumiSection({ form }: { form: Form }) {
  const { catalog, bangumi, plex } = form;
  const status = catalog.status;
  const running = status?.status === "running";
  const refresh = useAction();
  const days = form.value(CATALOG_DAYS);
  const catalogBlocked = form.blocked("catalogRefresh");
  const plexReady = Boolean(form.saved.plex_url);
  const id = "setting-" + CATALOG_DAYS;
  return (
    <>
      <Card
        panel="catalog"
        title="海报墙年度目录"
        tag="公共内容 · 无需 Bangumi 账号"
        about="同步当年、上一年、下一年和已浏览的年份。首次浏览其他年份时会检查更新。"
        badge={catalog.error || status?.error ? <Pill tone="error">运行异常</Pill> : undefined}
      >
        {status ? (
          <>
            <div className="settings-fields">
              <div className="settings-field" data-field={CATALOG_DAYS}>
                <label htmlFor={id}>更新间隔（天）</label>
                <div className="settings-entry refresh-entry">
                  <input
                    id={id}
                    type="number"
                    min={1}
                    max={365}
                    step={1}
                    aria-invalid={form.invalid?.field === CATALOG_DAYS || undefined}
                    value={days ?? ""}
                    onChange={(e) => form.edit(CATALOG_DAYS, e.target.value)}
                  />
                </div>
                <FieldError form={form} name={CATALOG_DAYS} id={id} />
              </div>
              <div className="settings-field">
                <span className="settings-field-label">同步状态</span>
                <CatalogRefreshState status={status} />
              </div>
            </div>
            <div className="settings-test">
              <button
                type="button"
                disabled={refresh.busy || running || Boolean(catalogBlocked) || form.saving}
                title={catalogBlocked || undefined}
                onClick={() => void refresh.run(catalog.refreshNow)}
              >
                {running ? "更新中…" : "立即更新"}
              </button>
              <Blocked reason={catalogBlocked} />
            </div>
          </>
        ) : null}
        <Notice tone={refresh.message || catalog.error ? "error" : "info"}>
          {refresh.message || catalog.error || (!status && "正在读取更新计划…")}
        </Notice>
      </Card>

      <Card
        panel="account"
        title="Bangumi 账号"
        tag="个人收藏"
        about="海报墙和首页标出你在 Bangumi 上「在看」「想看」「看过」的动画。"
        badge={
          <State
            state={cardState({
              error: Boolean(bangumi.data?.error),
              test: form.result("bangumi"),
              configured: level(form.saved, ["bangumi_token"]),
            })}
          />
        }
      >
        <div className="settings-fields">
          <Field
            form={form}
            spec={{
              name: "bangumi_token",
              label: "Bangumi 个人令牌",
              secret: true,
              hint: "登录 Bangumi 后在个人令牌页面生成",
            }}
          />
          <div className="settings-field">
            <span className="settings-field-label" aria-hidden="true" />
            <div className="settings-entry">
              <p className="muted settings-inline-hint">
                在{" "}
                <a href="https://next.bgm.tv/demo/access-token" target="_blank" rel="noreferrer">
                  Bangumi 个人令牌页面
                </a>{" "}
                创建令牌后粘贴到这里。令牌只保存在本机，设置页不会回显。
              </p>
            </div>
          </div>
        </div>
        <TestButton form={form} service="bangumi" label="Bangumi 连接" />
        <BangumiStatus
          data={bangumi.data}
          error={bangumi.error}
          blocked={form.blocked("bangumiSync")}
          disabled={form.saving}
          onChanged={bangumi.refresh}
        />
      </Card>

      <Card panel="watched" title="观看进度回写" about="把 Plex 里看完的集同步到 Bangumi。">
        <div className="settings-fields">
          <Check
            form={form}
            name="bangumi_sync_watched"
            title="Plex 看完一集，在 Bangumi 标为看过"
            about="只处理你在 Bangumi 上「在看」「想看」「搁置」的条目，只会标看过、不会取消；想看或搁置的条目会先改成在看，全部看完时整部标为看过。会出现在你的 Bangumi 时间线上。"
          />
          <Info label="Plex 连接">
            <span>
              {!plexReady
                ? "未连接 Plex，看完的集暂时无从得知"
                : plex.data?.state === "error"
                  ? "Plex 连接异常：" + (plex.data.message || "请检查媒体服务器设置")
                  : "已连接"}
            </span>
            <Jump to="plex" panel="connection">
              媒体服务器
            </Jump>
          </Info>
          {bangumi.data?.configured && bangumi.data.sync_watched && bangumi.data.plex && (
            <Info label="回写记录">
              <span>
                已在 Bangumi 标记 {bangumi.data.matched || 0} 集看过
                {bangumi.data.pushed > 0 &&
                  `，最近一次 ${new Date(bangumi.data.pushed * 1000).toLocaleString("zh-CN")}`}
              </span>
            </Info>
          )}
        </div>
      </Card>
    </>
  );
}

// ---------------------------------------------------------------- 新番追更

function proxyRoute(form: Form, service: string) {
  const mode = form.value("proxy_mode");
  if (mode === "off") return "代理已关闭，直连";
  const services: string[] = form.value("proxy_services") || [];
  if (!services.includes(service)) return "直连（未勾选使用代理）";
  if (mode === "custom") return "走自定义代理";
  return form.saved.proxy_inherited_address ? "走部署配置的代理" : "勾选了代理，但部署未指定代理地址";
}

function shortDate(epoch: number) {
  const day = new Date(epoch * 1000);
  const text = `${day.getMonth() + 1} 月 ${day.getDate()} 日`;
  return day.getFullYear() === new Date().getFullYear() ? text : `${day.getFullYear()} 年 ${text}`;
}

function seasonEndText(item: SeasonEndItem) {
  if (item.state === "unfinished") return `还差 ${item.missing} 集，不处理`;
  if (item.state === "due" || !item.due) return "到时间了，正在等片单空闲";
  return `${shortDate(item.due)}处理`;
}

// 季度完结处理的现状：每部追番什么时候处理。读的是已保存的设置。
function SeasonEndPreview({ enabled }: { enabled: boolean }) {
  const poll = usePollTick(15000);
  const { data } = useLoad<SeasonEndOverview>("/tracking/season-end", poll);
  if (!data) return null;
  const ready = data.items.filter((i) => i.state !== "unfinished");
  const note = !enabled
    ? "未开启。开启并保存后，下完的追番按下面的时间处理。"
    : ready.length
      ? `${ready.length} 部已下完，到时间后处理`
      : "目前没有下完的追番";
  return (
    <div className="upgrade-overview">
      <p className="settings-card-note muted" role="status">
        {note}
      </p>
      {data.items.length > 0 && (
        <ul className="upgrade-list" aria-label="追番的完结处理时间">
          {data.items.slice(0, 30).map((i) => (
            <li key={i.collection_id}>
              <a href={"#/collections/" + i.collection_id}>{i.title}</a>
              <span>{seasonEndText(i)}</span>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

export function TrackingSection({ form }: { form: Form }) {
  const trackingRoot = String(form.value("tracking_root") || "").trim();
  const tvRoot = String(form.value("tv_root") || "").trim();
  const moves = Boolean(trackingRoot) && trackingRoot !== tvRoot;
  const qb = level(form.saved, ["qb_url", "qb_api_key"]);
  return (
    <>
      <Card
        panel="mikan"
        title="Mikan 镜像"
        about="RSS 订阅和字幕组搜索使用的 Mikan 域名。"
        badge={form.result("mikan") ? <State state={cardState({ test: form.result("mikan"), configured: "full" })} /> : undefined}
      >
        <div className="settings-fields">
          <Select form={form} name="mikan_base_url" label="Mikan 镜像域名" fallback="https://mikanani.me">
            <option value="https://mikanani.me">https://mikanani.me（主站）</option>
            <option value="https://mikanime.tv">https://mikanime.tv（官方镜像）</option>
          </Select>
          <Info label="代理">
            <span>{proxyRoute(form, "mikan")}</span>
            <Jump to="proxy" panel="services">
              网络代理
            </Jump>
          </Info>
        </div>
        <TestButton form={form} service="mikan" label="Mikan 连接" />
      </Card>

      <Card panel="filters" title="追番下载规则" about="对所有追番订阅生效；单个订阅的包含、排除规则在订阅里另设。">
        <div className="settings-fields">
          <div className="settings-field" data-field="rss_global_exclude">
            <label htmlFor="setting-rss_global_exclude">全局排除正则</label>
            <div className="settings-entry">
              <input
                id="setting-rss_global_exclude"
                aria-label="全局排除正则"
                aria-invalid={form.invalid?.field === "rss_global_exclude" || undefined}
                value={form.value("rss_global_exclude")}
                onChange={(e) => form.edit("rss_global_exclude", e.target.value)}
                placeholder="720p|合集|BIG5|招募"
              />
            </div>
            <FieldError form={form} name="rss_global_exclude" id="setting-rss_global_exclude" />
          </div>
          <div className="settings-field" data-field="rss_default_category">
            <label htmlFor="setting-rss_default_category">qBittorrent 追番分类</label>
            <div className="settings-entry">
              <input
                id="setting-rss_default_category"
                aria-label="qBittorrent 追番分类"
                aria-invalid={form.invalid?.field === "rss_default_category" || undefined}
                value={form.value("rss_default_category")}
                onChange={(e) => form.edit("rss_default_category", e.target.value)}
                placeholder="留空不指定分类，例如 anime-rss"
              />
            </div>
            <FieldError form={form} name="rss_default_category" id="setting-rss_default_category" />
          </div>
          <Info label="qBittorrent">
            <span className={qb === "full" ? "" : "probe-failed"}>
              {qb === "full" ? "已配置" : qb === "partial" ? "部分配置，追番无法下载" : "未配置，追番无法下载"}
            </span>
            <Jump to="download" panel="qbittorrent">
              下载与字幕
            </Jump>
          </Info>
          <Info label="追番入库目录">
            <span>{trackingRoot || `与剧集库目录相同（${form.value("tv_root") || "未设置"}）`}</span>
            <Jump to="library" panel="roots">
              目录与入库
            </Jump>
          </Info>
        </div>
      </Card>

      <Card panel="revisions" title="修订集替换" about="字幕组发布 v2、v3 修订版时，是否自动换掉已入库的旧集。">
        <div className="settings-fields">
          <Check
            form={form}
            name="rss_v2_enabled"
            title="允许自动替换修订集（v2/v3）"
            about="订阅里也勾选了允许时，同一字幕组、同一 WEB 档次、同扩展名的 v2/v3 修订集会原子替换旧集。"
          />
        </div>
      </Card>

      <Card
        panel="season_end"
        title="季度完结处理"
        about="下完的追番自动取消订阅，并从追番目录移到剧集库目录。默认关闭，需要时再开。"
      >
        <div className="settings-fields">
          <Check
            form={form}
            name="tracking_season_end"
            title="自动处理下完的追番"
            about={
              moves
                ? "取消订阅，文件移到剧集库目录。同一块盘上直接改名；跨盘先复制、校验，再删除原文件。"
                : "没有单独设置追番目录，只取消订阅，文件不动。"
            }
          />
        </div>
        <div className="settings-note">
          <ul>
            <li>每部番算在它开播的那一季。这一季结束前就下完最后一集的，到下一季开始（1、4、7、10 月 1 日）时处理。</li>
            <li>新一季开始后才下完最后一集的（跨季的半年番、延期），下完 7 天后处理。</li>
            <li>还没下完的不处理，继续订阅。</li>
          </ul>
        </div>
        <SeasonEndPreview
          key={String(Boolean(form.saved.tracking_season_end))}
          enabled={Boolean(form.saved.tracking_season_end)}
        />
      </Card>
    </>
  );
}

// ---------------------------------------------------------------- 片源偏好与洗版

// 自动洗版的现状：有几部在等新版本、几部正在下。读的是已保存的设置。
function UpgradeOverview({ enabled, blocked, disabled }: { enabled: boolean; blocked: string; disabled: boolean }) {
  const [tick, setTick] = useState(0);
  const poll = usePollTick(5000, { enabled });
  const { data } = useLoad<UpgradeSummary>(enabled ? "/upgrade" : "", tick + poll);
  const action = useAction();
  const [queued, setQueued] = useState(false);
  useEffect(() => {
    if (!queued) return;
    const timer = setTimeout(() => setQueued(false), 6000);
    return () => clearTimeout(timer);
  }, [queued]);
  if (!enabled)
    return <p className="settings-card-note muted">自动洗版未开启。开启并保存后，这里显示在等新版本和正在下载的片单。</p>;
  const items = data?.items ?? [];
  return (
    <div className="upgrade-overview">
      <div className="settings-test">
        <button
          type="button"
          disabled={action.busy || Boolean(blocked) || disabled}
          title={blocked || undefined}
          onClick={() =>
            action.run(async () => {
              await api("/upgrade/scan", "POST");
              setQueued(true);
              setTick((n) => n + 1);
            })
          }
        >
          立即扫描全部片单
        </button>
        <span role="status" className={action.message ? "probe-failed" : "probe-ok"}>
          {action.message ||
            (queued
              ? "已排队，后台每分钟检查一部"
              : data
                ? `${data.waiting} 部在等新版本 · ${data.downloading} 部正在下载` +
                  (data.attention ? ` · ${data.attention} 部等你处理` : "")
                : "")}
        </span>
        <Blocked reason={blocked} />
      </div>
      {items.length > 0 && (
        <ul className="upgrade-list" aria-label="洗版中的片单">
          {items.slice(0, 30).map((i) => (
            <li key={i.collection_id}>
              <a href={"#/collections/" + i.collection_id}>{i.title}</a>
              <span>{i.text}</span>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

export function ReleaseSection({ form }: { form: Form }) {
  const { saved } = form;
  const groups = String(form.value("upgrade_groups") || "");
  const enabled = saved.upgrade_web !== "off" || Boolean(saved.upgrade_bd);
  const draftEnabled = form.value("upgrade_web") !== "off" || form.boolValue("upgrade_bd");
  return (
    <>
      <Card
        panel="preferences"
        title="片源偏好"
        about="搜索发行包时，优先覆盖所选集数，再比较片源偏好、做种数和发布时间。"
      >
        <div className="settings-fields">
          <Select form={form} name="release_type" label="优先片源">
            <option value="bdrip">BDRip</option>
            <option value="remux">BD Remux</option>
          </Select>
          <Select form={form} name="release_resolution" label="优先分辨率">
            <option value="">无偏好</option>
            {["2160p", "1080p", "720p", "480p"].map((v) => (
              <option key={v}>{v}</option>
            ))}
          </Select>
          <div className="settings-field" data-field="release_group">
            <label htmlFor="setting-release_group">优先发行组</label>
            <div className="settings-entry">
              <input
                id="setting-release_group"
                list="bd-release-groups"
                aria-invalid={form.invalid?.field === "release_group" || undefined}
                value={form.value("release_group")}
                onChange={(e) => form.edit("release_group", e.target.value)}
                placeholder="选择压制组或输入其他组名"
              />
              <datalist id="bd-release-groups">
                {(saved.supported_release_groups ?? []).map((name: string) => (
                  <option key={name} value={name} />
                ))}
              </datalist>
            </div>
            <FieldError form={form} name="release_group" id="setting-release_group" />
          </div>
        </div>
        <p className="settings-card-note muted">
          「优先片源」和「优先分辨率」同时影响搜索排序与自动洗版；「优先发行组」只影响搜索排序，自动洗版要换成哪些组在下面的「指定压制组」里填。
        </p>
      </Card>

      <Card
        panel="upgrade"
        title="自动洗版"
        about="后台每天给已入库的片单搜一次 Nyaa 和动漫花园，找到更好的 BD 整季包就自动下载。还在追更的番等完结后再洗。"
        badge={<Pill tone={enabled ? "ok" : "muted"}>{enabled ? "已开启" : "未开启"}</Pill>}
      >
        <div className="settings-fields">
          <Select form={form} name="upgrade_web" label="WEB 换成 BD" fallback="off">
            <option value="off">不换</option>
            <option value="any">扫到 BD 就换（任意压制组）</option>
            <option value="groups">只换成指定压制组的 BD</option>
          </Select>
          <Check
            form={form}
            name="upgrade_bd"
            title="BD 换成指定压制组"
            about="已入库的 BD 不是指定压制组、或者排在名单靠后时，扫到排名更靠前的组就换过去。"
          />
          <div className="settings-field settings-field-top" data-field="upgrade_groups">
            <label htmlFor="setting-upgrade_groups">指定压制组</label>
            <div className="upgrade-groups">
              <div className="settings-entry">
                <input
                  id="setting-upgrade_groups"
                  aria-label="指定压制组"
                  aria-invalid={form.invalid?.field === "upgrade_groups" || undefined}
                  autoComplete="off"
                  spellCheck={false}
                  value={groups}
                  onChange={(e) => form.edit("upgrade_groups", e.target.value)}
                  placeholder="例如 VCB-Studio, Moozzi2（逗号分隔，越靠前越优先）"
                />
              </div>
              <div className="upgrade-group-picks" aria-label="常见压制组">
                {(saved.supported_release_groups ?? [])
                  .filter(
                    (name: string) =>
                      !groups.split(/[,，、;；]/).some((g) => g.trim().toLowerCase() === name.toLowerCase()),
                  )
                  .slice(0, 10)
                  .map((name: string) => (
                    <button
                      type="button"
                      key={name}
                      className="textbtn"
                      onClick={() =>
                        form.edit(
                          "upgrade_groups",
                          [groups.trim().replace(/[,，、;；]\s*$/, ""), name].filter(Boolean).join(", "),
                        )
                      }
                    >
                      + {name}
                    </button>
                  ))}
              </div>
            </div>
            <FieldError form={form} name="upgrade_groups" id="setting-upgrade_groups" />
          </div>
          <Select form={form} name="upgrade_stall_hours" label="卡住多久换下一个" fallback="48">
            <option value="24">24 小时</option>
            <option value="48">48 小时</option>
            <option value="72">72 小时</option>
            <option value="168">一周</option>
            <option value="0">不换，一直等</option>
          </Select>
        </div>
        <p className="settings-card-note muted">
          洗版下载按这段时间（下载器里实际在下的时间，暂停和排队不算）的速度还要一周以上才能下完时，换成做种更多的发行包，删掉卡住的那个。只换自动洗版自己开始的下载。
        </p>
        {draftEnabled && (
          <div className="settings-card-note">
            <Notice tone="warn">
              开启后，找到更好的版本会自动下载，并在新版本入库后删除、替换原来的文件。
            </Notice>
          </div>
        )}
      </Card>

      <Card panel="overview" title="洗版运行概览" about="按已保存的规则：在等新版本、正在下载和等你处理的片单。" className="settings-status-card">
        <UpgradeOverview enabled={enabled} blocked={form.blocked("upgradeScan")} disabled={form.saving} />
      </Card>
    </>
  );
}

// ---------------------------------------------------------------- 网络代理

const PROXY_GROUPS: { name: string; items: Record<string, string> }[] = [
  { name: "元数据", items: { bangumi: "Bangumi", tmdb: "TMDB", tvdb: "TheTVDB" } },
  {
    name: "片源与订阅",
    items: {
      nyaa: "Nyaa",
      dmhy: "动漫花园",
      mikan: "Mikan（蜜柑计划）",
      anibt: "AniBT",
      animegarden: "AnimeGarden",
      rss: "自定义 RSS",
    },
  },
  { name: "字幕", items: { subtitles: "在线字幕（VCB、喵萌奶茶屋、OpenSubtitles）" } },
];

/** 一键检测 9 个外部站点；未保存的代理与凭据草稿也一并参与检测。 */
function SiteCheck({ form }: { form: Form }) {
  const result = form.result("sites");
  const busy = form.testing("sites");
  const items = result?.items ?? null;
  const failed = items?.filter((i) => !i.ok) ?? [];
  function run() {
    form.runProbe(
      "sites",
      async (changes, signal) => {
        const body: SiteTest = { draft: changes };
        const r = await api<{ items?: SiteResult[] }>("/settings/test-sites", "POST", body, signal);
        const list = r.items || [];
        const bad = list.filter((i) => !i.ok).length;
        return {
          ok: bad === 0,
          text: bad ? `${list.length - bad} 个正常 · ${bad} 个异常` : `全部 ${list.length} 个站点正常`,
          items: list,
        };
      },
      30000,
      "检测超时，请检查网络或代理后重试",
    );
  }
  return (
    <div className="site-check">
      <div className="site-check-bar">
        <button type="button" disabled={busy || form.saving} onClick={run}>
          <Icon name="refresh" size={15} />
          {busy ? "正在检测外部站点…" : items ? "重新检测" : "检测外部站点"}
        </button>
        {result && !busy && (
          <span role={result.items ? "status" : "alert"} className={result.ok ? "probe-ok" : "probe-failed"}>
            {result.text}
            {result.draft && <small className="settings-draft-note">（基于未保存更改）</small>}
          </span>
        )}
      </div>
      {items && (
        <ul className="site-check-list" aria-label="站点检测结果" aria-busy={busy}>
          {[...failed, ...items.filter((i) => i.ok)].map((i) => (
            <li key={i.service} className={i.ok ? "is-ok" : "is-failed"}>
              <span className="site-check-mark" aria-hidden="true">
                <Icon name={i.ok ? "check" : "alert"} size={14} />
              </span>
              <strong>{i.label}</strong>
              <span className="site-check-state">{i.ok ? "正常" : "异常"}</span>
              <span className="site-check-message">{i.message}</span>
              <small className="site-check-meta">
                {i.route}
                {i.ms > 0 ? ` · ${(i.ms / 1000).toFixed(1)} 秒` : ""}
              </small>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

export function ProxySection({ form }: { form: Form }) {
  const mode = form.value("proxy_mode");
  const services: string[] = form.value("proxy_services") || [];
  return (
    <>
      <Card panel="proxy" title="代理配置" about="可继承容器环境变量，或指定独立的 HTTP(S) 代理地址。">
        <div className="settings-fields">
          <div className="settings-field" data-field="proxy_mode">
            <label htmlFor="setting-proxy_mode">代理模式</label>
            <div className="settings-entry settings-select-wrap">
              <select
                id="setting-proxy_mode"
                aria-label="代理模式"
                aria-invalid={form.invalid?.field === "proxy_mode" || undefined}
                value={mode}
                onChange={(e) => form.edit("proxy_mode", e.target.value)}
              >
                <option value="inherit">继承部署配置</option>
                <option value="custom">自定义代理</option>
                <option value="off">关闭代理</option>
              </select>
              {mode === "inherit" && (
                <p className="muted settings-inline-hint">
                  {form.saved.proxy_inherited_address || "当前部署未指定代理地址"}
                </p>
              )}
            </div>
            <FieldError form={form} name="proxy_mode" id="setting-proxy_mode" />
          </div>
          {mode === "custom" && (
            <Field
              form={form}
              spec={{ name: "proxy_url", label: "HTTP(S) 代理地址", secret: true, hint: "http://主机:端口" }}
            />
          )}
        </div>
      </Card>

      <Card panel="services" title="使用代理的服务" about="勾选的外部服务走上面的代理，其余直连。">
        {mode === "off" ? (
          <p className="settings-card-note muted">代理已关闭，所有外部请求直连。</p>
        ) : (
          <div className="proxy-groups" data-field="proxy_services">
            {PROXY_GROUPS.map((group) => (
              <fieldset className="proxy-scopes" key={group.name}>
                <legend>{group.name}</legend>
                {Object.entries(group.items).map(([k, label]) => (
                  <label key={k}>
                    <input
                      type="checkbox"
                      checked={services.includes(k)}
                      onChange={(e) =>
                        form.edit(
                          "proxy_services",
                          e.target.checked ? [...services, k] : services.filter((s) => s !== k),
                        )
                      }
                    />
                    {label}
                  </label>
                ))}
              </fieldset>
            ))}
            <FieldError form={form} name="proxy_services" id="setting-proxy_services" />
          </div>
        )}
      </Card>

      <Card
        panel="sites"
        title="外部站点检测"
        about="检测 Bangumi、TMDB、TheTVDB、Mikan、AniBT、AnimeGarden、Nyaa、动漫花园和在线字幕这 9 个公共站点能否连通，带上还没保存的代理设置。"
      >
        <SiteCheck form={form} />
      </Card>
    </>
  );
}
