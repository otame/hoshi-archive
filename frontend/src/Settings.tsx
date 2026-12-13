import React, { useEffect, useRef, useState } from "react";
import "./settings.css";
import CatalogRefresh from "./CatalogRefresh";
import { IconName } from "./icons";
import { api, Data, Frame, Icon, Notice, Pill, useAction, useLoad } from "./ui";
import PlexImport from "./PlexImport";
import PlexStatus from "./PlexStatus";
import BangumiStatus from "./BangumiStatus";
import AccountSettings from "./AccountSettings";
import { OpenListSettings } from "./Cloud115";
import NamingSettings from "./NamingSettings";
import { usePollTick } from "./polling";
import type {
  ConnectionTest,
  Settings as SettingsView,
  SettingsPatch,
  SiteTest,
  UpgradeOverview as UpgradeSummary,
} from "./api/types";

type Mapping = { remote: string; local: string };
type FieldSpec = {
  name: string;
  label: string;
  secret?: boolean;
  hint?: string;
};

const SECTIONS: {
  key: string;
  name: string;
  about: string;
  icon: IconName;
  divider?: boolean;
}[] = [
  { key: "connections", name: "连接", about: "元数据源、下载器、索引器、字幕服务与 Bangumi 账号", icon: "link" },
  { key: "media", name: "媒体服务器", about: "连接 Plex 以同步片库与已入库标记", icon: "play" },
  { key: "proxy", name: "网络代理", about: "为外部元数据与站点请求配置代理", icon: "globe" },
  { key: "tracking", name: "新番追更", about: "Mikan 镜像、全局排除、追番分类与受限 v2 洗集开关", icon: "rss" },
  { key: "release", name: "片源偏好", about: "搜索发行包时的默认排序倾向，以及自动洗版", icon: "settings" },
  { key: "paths", name: "目录与入库", about: "容器挂载路径、整理命名与下载器路径映射", icon: "box" },
  { key: "catalog", name: "海报墙更新", about: "Bangumi 年度目录定时同步计划", icon: "refresh" },
  { key: "account", name: "账户管理", about: "管理员登录密码与访问控制", icon: "user", divider: true },
];

const connections: {
  title: string;
  about: string;
  needs: string[];
  fields: FieldSpec[];
  test?: string;
}[] = [
  {
    title: "TMDB",
    about: "作品资料与季集表",
    needs: ["tmdb_token"],
    test: "tmdb",
    fields: [
      {
        name: "tmdb_token",
        label: "TMDB API Key / Read Access Token",
        secret: true,
        hint: "v3 API Key 或 v4 Read Access Token",
      },
    ],
  },
  {
    title: "TheTVDB",
    about: "作品资料，另有 DVD 集序",
    needs: ["tvdb_key"],
    test: "tvdb",
    fields: [
      { name: "tvdb_key", label: "API Key", secret: true },
      { name: "tvdb_pin", label: "订阅 PIN（如适用）", secret: true },
    ],
  },
  {
    title: "qBittorrent",
    about: "执行下载任务",
    needs: ["qb_url", "qb_api_key"],
    test: "qb",
    fields: [
      { name: "qb_url", label: "WebUI 地址", hint: "http://qbittorrent:8080" },
      {
        name: "qb_api_key",
        label: "qBittorrent API Key",
        secret: true,
        hint: "WebUI 设置中生成，以 qbt_ 开头",
      },
    ],
  },
  {
    title: "U2 · Prowlarr",
    about: "通过 Prowlarr 索引器搜索 U2",
    needs: ["prowlarr_url", "prowlarr_key", "u2_indexer"],
    test: "u2",
    fields: [
      {
        name: "prowlarr_url",
        label: "Prowlarr 地址",
        hint: "http://prowlarr:9696",
      },
      { name: "prowlarr_key", label: "API Key", secret: true },
      { name: "u2_indexer", label: "U2 索引器 ID" },
    ],
  },
  {
    title: "OpenSubtitles.com",
    about: "查找单集字幕",
    needs: ["opensubtitles_key"],
    fields: [
      { name: "opensubtitles_key", label: "应用 API Key", secret: true },
      { name: "opensubtitles_username", label: "账号" },
      { name: "opensubtitles_password", label: "密码", secret: true },
    ],
  },
];

const roots: FieldSpec[] = [
  { name: "download_root", label: "下载目录" },
  { name: "tv_root", label: "Plex 剧集库目录" },
  {
    name: "tracking_root",
    label: "追番目录",
    hint: "留空则与 Plex 剧集库目录相同，例如 /volume1/video/Bangumi",
  },
  { name: "movie_root", label: "Plex 电影库目录" },
  { name: "font_root", label: "字体目录" },
];

type SiteResult = {
  service: string;
  label: string;
  ok: boolean;
  message: string;
  route: string;
  ms: number;
};

// 一键检测所有外部站点；未保存的代理与凭据草稿也一并参与检测。
const siteCheckFields = [
  "proxy_mode",
  "proxy_url",
  "proxy_services",
  "mikan_base_url",
  "tmdb_token",
  "tvdb_key",
  "tvdb_pin",
];
function SiteCheck({ draft, disabled }: { draft: Data; disabled: boolean }) {
  const [items, setItems] = useState<SiteResult[] | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const pending = useRef<AbortController | null>(null);
  useEffect(() => () => pending.current?.abort(), []);
  async function run() {
    pending.current?.abort();
    const controller = new AbortController();
    pending.current = controller;
    const timer = window.setTimeout(() => controller.abort(), 30000);
    setBusy(true);
    setError("");
    try {
      const changes = Object.fromEntries(
        Object.entries(draft)
          .filter(([k]) => siteCheckFields.includes(k))
          .map(([k, v]) => [k, v ?? ""]),
      );
      const body: SiteTest = { draft: changes };
      const r = await api("/settings/test-sites", "POST", body, controller.signal);
      if (pending.current === controller) setItems(r.items || []);
    } catch (e) {
      if (pending.current === controller)
        setError(
          controller.signal.aborted
            ? "检测超时，请检查网络或代理后重试"
            : (e as Error).message,
        );
    } finally {
      clearTimeout(timer);
      if (pending.current === controller) {
        pending.current = null;
        setBusy(false);
      }
    }
  }
  const failed = items?.filter((i) => !i.ok) || [];
  return (
    <div className="site-check">
      <div className="site-check-bar">
        <button type="button" disabled={busy || disabled} onClick={run}>
          <Icon name="refresh" size={15} />
          {busy ? "正在检测全部站点…" : items ? "重新检测" : "一键测试全部站点"}
        </button>
        {items && !busy && (
          <span
            role="status"
            className={failed.length ? "probe-failed" : "probe-ok"}
          >
            {failed.length
              ? `${items.length - failed.length} 个正常 · ${failed.length} 个异常`
              : `全部 ${items.length} 个站点正常`}
          </span>
        )}
        {error && (
          <span role="alert" className="probe-failed">
            {error}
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

// 自动洗版的现状：有几部在等新版本、几部正在下。读的是已保存的设置。
function UpgradeOverview({ enabled, dirty }: { enabled: boolean; dirty: boolean }) {
  const [tick, setTick] = useState(0);
  const poll = usePollTick(5000, { enabled });
  const { data } = useLoad<UpgradeSummary>("/upgrade", tick + poll);
  const action = useAction();
  const [queued, setQueued] = useState(false);
  useEffect(() => {
    if (!queued) return;
    const timer = setTimeout(() => setQueued(false), 6000);
    return () => clearTimeout(timer);
  }, [queued]);
  if (!enabled) return null;
  const items = data?.items ?? [];
  return (
    <div className="upgrade-overview">
      <div className="settings-test">
        <button
          type="button"
          disabled={action.busy || dirty}
          title={dirty ? "先保存更改" : undefined}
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

function SettingsForm({
  initial,
  accountEnabled,
}: {
  initial: SettingsView;
  accountEnabled: boolean;
}) {
  const [saved, setSaved] = useState(initial);
  // 表单按字段名读写：draft 是还没保存的改动，已保存的值也按字段名取。
  const savedFields: Readonly<Record<string, unknown>> = saved;
  const [draft, setDraft] = useState<Data>({});
  const [tab, setTab] = useState(() =>
    location.hash.endsWith("?section=plex")
      ? "媒体服务器"
      : location.hash.endsWith("?section=tracking")
        ? "新番追更"
        : "连接",
  );
  // Bangumi 账号并进了「连接」页的末尾；旧链接 ?section=bangumi 直接滚到那一栏。
  const bangumiPanel = useRef<HTMLElement>(null);
  useEffect(() => {
    if (location.hash.endsWith("?section=bangumi")) bangumiPanel.current?.scrollIntoView();
  }, []);
  const [plexRevision, refreshPlex] = useState(0);
  const [bangumiRevision, refreshBangumi] = useState(0);
  const [result, setResult] = useState("");
  const action = useAction();
  const dirty = Object.keys(draft).length > 0;
  const value = (key: string) => draft[key] ?? savedFields[key] ?? "";
  const boolValue = (key: string) => Boolean(draft[key] ?? savedFields[key]);
  const [revealed, setRevealed] = useState<Record<string, boolean>>({});
  const [testing, setTesting] = useState("");
  const [feedback, setFeedback] = useState<{
    service: string;
    ok: boolean;
    text: string;
    confirm?: boolean;
  } | null>(null);
  useEffect(() => {
    // A request to re-enter a key stays until the next edit; a plain receipt leaves.
    if (!result || result.includes("请重新填写")) return;
    const timer = setTimeout(() => setResult(""), 6000);
    return () => clearTimeout(timer);
  }, [result]);
  const pending = useRef<AbortController | null>(null);
  useEffect(() => () => pending.current?.abort(), []);
  function stopTest() {
    pending.current?.abort();
    pending.current = null;
    setTesting("");
    setFeedback(null);
  }
  const normalizeTiers = (raw: unknown): Record<string, string> => {
    if (!raw || typeof raw !== "object") return {};
    const out: Record<string, string> = {};
    for (const [k, v] of Object.entries(raw as Record<string, unknown>)) {
      if (v === "bd" || v === "web") out[k] = v;
    }
    return out;
  };
  const sameTiers = (a: Record<string, string>, b: Record<string, string>) => {
    const ka = Object.keys(a).sort();
    const kb = Object.keys(b).sort();
    return ka.length === kb.length && ka.every((k, i) => k === kb[i] && a[k] === b[k]);
  };
  const normalizeUrl = (u: unknown) => String(u || "").trim().replace(/\/+$/, "");
  const plexEndpointChanged =
    "plex_url" in draft && normalizeUrl(draft.plex_url) !== normalizeUrl(saved.plex_url);
  function edit(key: string, v: unknown) {
    stopTest();
    setDraft((prev) => {
      const next = { ...prev, [key]: v };
      if (key === "plex_url" && normalizeUrl(v) !== normalizeUrl(saved.plex_url)) {
        delete next.plex_section_tiers;
      }
      return next;
    });
    setResult("");
    action.clear();
  }
  function editSectionTiers(nextRaw: Record<string, string>) {
    const cleanNext = normalizeTiers(nextRaw);
    const cleanSaved = normalizeTiers(saved.plex_section_tiers);
    if (sameTiers(cleanNext, cleanSaved)) {
      discardField("plex_section_tiers");
    } else {
      edit("plex_section_tiers", cleanNext);
    }
  }
  function discardField(key: string) {
    stopTest();
    setDraft((prev) => {
      const next = { ...prev };
      delete next[key];
      return next;
    });
    setResult("");
    action.clear();
  }
  function field(spec: FieldSpec) {
    const { name, label, secret, hint } = spec;
    const configured = !!saved.configured?.[name];
    const removed = secret && draft[name] === null;
    const concealed = secret && !revealed[name];
    const id = "setting-" + name;
    return (
      <div className="settings-field" key={name}>
        <label htmlFor={id}>{label}</label>
        <div className="settings-entry">
          <input
            id={id}
            type={concealed ? "password" : "text"}
            aria-label={label}
            autoComplete="off"
            autoCapitalize="none"
            spellCheck={false}
            data-1p-ignore={secret || undefined}
            data-lpignore={secret || undefined}
            value={secret ? (draft[name] ?? "") : value(name)}
            placeholder={
              removed
                ? "保存后清除"
                : configured && secret
                  ? name === "proxy_url"
                    ? saved.proxy_custom_address
                    : "已配置，留空保留"
                  : (hint ?? "")
            }
            onChange={(e) =>
              secret && !e.target.value
                ? discardField(name)
                : edit(name, e.target.value)
            }
          />
          {secret && (
            <button
              type="button"
              className="key-visibility"
              disabled={!draft[name]}
              title="显示或隐藏本次输入"
              aria-label={(concealed ? "显示" : "隐藏") + label}
              aria-pressed={!concealed}
              onClick={() =>
                setRevealed((prev) => ({ ...prev, [name]: !prev[name] }))
              }
            >
              {concealed ? "显示" : "隐藏"}
            </button>
          )}
        </div>
        {secret && configured && (
          <button
            type="button"
            className="textbtn clear-secret"
            onClick={() => (removed ? discardField(name) : edit(name, null))}
          >
            {removed ? "撤销清除" : "清除已保存凭据"}
          </button>
        )}
      </div>
    );
  }
  const proxyKeys = ["proxy_mode", "proxy_url", "proxy_services"];
  async function probe(service: string, confirm = false) {
    stopTest();
    const controller = new AbortController();
    pending.current = controller;
    setResult("");
    setTesting(service);
    const targetFields = connections
      .find((c) => c.test === service)
      ?.fields.map((f) => f.name) ?? [service];
    const relevant = new Set([
      ...(service === "plex"
        ? ["plex_url", "plex_token"]
        : service === "bangumi"
          ? ["bangumi_token"]
        : service === "mikan"
          ? ["mikan_base_url"]
          : targetFields),
      ...(["tmdb", "tvdb", "nyaa", "dmhy", "mikan", "proxy", "bangumi"].includes(service)
        ? proxyKeys
        : []),
    ]);
    const changes = Object.fromEntries(
      Object.entries(draft)
        .filter(([k]) => relevant.has(k))
        .map(([k, v]) => [k, v ?? ""]),
    );
    const timer = window.setTimeout(() => controller.abort(), 24000);
    try {
      const body: ConnectionTest = { service, draft: changes, ...(confirm ? { confirm } : {}) };
      const r = await api("/settings/test", "POST", body, controller.signal);
      if (pending.current === controller)
        setFeedback({
          service,
          ok: !!r.ok,
          text: r.message,
          confirm: !!r.confirm,
        });
    } catch (error) {
      if (pending.current === controller)
        setFeedback({
          service,
          ok: false,
          text: controller.signal.aborted
            ? "连接超时，请检查地址或代理后重试"
            : (error as Error).message,
        });
    } finally {
      clearTimeout(timer);
      if (pending.current === controller) {
        pending.current = null;
        setTesting("");
      }
    }
  }
  function test(service: string, label: string) {
    return (
      <div className="settings-test">
        <button
          type="button"
          disabled={testing === service || action.busy}
          onClick={() => probe(service)}
        >
          {testing === service
            ? "测试中…"
            : "测试" + (/^\w/.test(label) ? " " : "") + label}
        </button>
        {feedback?.service === service && (
          <span
            role="status"
            className={feedback.ok ? "probe-ok" : "probe-failed"}
          >
            {feedback.text}
          </span>
        )}
        {feedback?.service === service && feedback.confirm && (
          <button type="button" onClick={() => probe(service, true)}>
            仍使用此目录
          </button>
        )}
      </div>
    );
  }
  const mappings: Mapping[] = value("path_mappings");
  function changeRow(n: number, patch: Partial<Mapping>) {
    edit(
      "path_mappings",
      mappings.map((m, i) => (i === n ? { ...m, ...patch } : m)),
    );
  }
  async function save() {
    const submitted = { ...draft };
    const patch: SettingsPatch = Object.fromEntries(
      Object.entries(submitted).map(([k, v]) => [k, v === null ? "" : v]),
    );
    const newValues = await api<SettingsView>("/settings", "PUT", patch);
    window.dispatchEvent(new Event("hoshi:settings-changed"));
    const plexResyncKeys = [
      "plex_url",
      "plex_token",
      "plex_tracking_root",
      "download_root",
      "tv_root",
      "movie_root",
      "tracking_root",
    ];
    const touchedPlex =
      "plex_section_tiers" in patch || plexResyncKeys.some((k) => k in patch);
    if (touchedPlex) {
      window.dispatchEvent(new Event("plex-library-changed"));
      if (plexResyncKeys.some((k) => k in patch)) {
        refreshPlex((n) => n + 1);
      }
    }
    if (Object.keys(patch).some((k) => k.startsWith("bangumi_"))) {
      window.dispatchEvent(new Event("hoshi:bangumi-changed"));
      refreshBangumi((n) => n + 1);
    }
    stopTest();
    setSaved(newValues);
    setRevealed({});
    setDraft((prev) => {
      const remaining: Data = {};
      for (const [k, v] of Object.entries(prev)) {
        if (!(k in submitted) || !Object.is(v, submitted[k])) {
          remaining[k] = v;
        }
      }
      return remaining;
    });
    const cleared = [
      ["qb_url", "qb_api_key", "qBittorrent"],
      ["prowlarr_url", "prowlarr_key", "Prowlarr"],
      ["plex_url", "plex_token", "Plex"],
    ].filter(
      ([url, key]) =>
        url in patch && saved.configured?.[key] && !newValues.configured?.[key],
    );
    setResult(
      cleared.length
        ? `设置已保存。地址已更改，请重新填写 ${cleared.map((c) => c[2]).join("、")} 的密钥`
        : "设置已保存",
    );
  }
  const plexReady = Boolean(saved.plex_url);
  const currentSection = SECTIONS.find((s) => s.name === tab) ?? SECTIONS[0];
  return (
    <>
      <div className="settings-page settings-layout">
        <aside className="settings-side">
          <Frame title="设置" />
          {dirty && <p className="settings-summary">有未保存的更改</p>}
          <nav className="settings-tabs" aria-label="设置分类">
            {SECTIONS.map((s) => (
              <button
                type="button"
                key={s.name}
                className={
                  "set-" +
                  s.key +
                  (tab === s.name ? " chosen" : "") +
                  (s.divider ? " settings-tab-divider" : "")
                }
                aria-pressed={tab === s.name}
                onClick={() => setTab(s.name)}
              >
                <span className="settings-badge" aria-hidden="true">
                  <Icon name={s.icon} size={14} />
                </span>
                <span className="settings-tab-name">{s.name}</span>
              </button>
            ))}
          </nav>
        </aside>
        <div className="settings-body">
          <header className="settings-section-head">
            <h2>
              {currentSection.name}
              <small>{currentSection.about}</small>
            </h2>
          </header>
          {tab === "账户管理" && <AccountSettings enabled={accountEnabled} />}
          {tab === "海报墙更新" && <CatalogRefresh />}
          {tab === "媒体服务器" && (
            <section className="panel settings-panel">
              <header className="settings-head">
                <div>
                  <h2>Plex 媒体服务器</h2>
                  <small>保存后读取电影和剧集库，自动区分 BD 与 WEB 片源，并在海报墙显示简洁标签。</small>
                </div>
                <Pill tone={plexReady ? "ok" : "muted"}>
                  {plexReady ? "已配置" : "未配置"}
                </Pill>
              </header>
              <div className="settings-fields">
                {field({name: "plex_url", label: "Plex 服务器地址", hint: "http://你的服务器:32400"})}
                {field({name: "plex_token", label: "Plex 访问令牌", secret: true, hint: "X-Plex-Token · 允许局域网免认证时可留空"})}
                {field({name: "plex_tracking_root", label: "Plex 侧追番目录（可选）", hint: "远端 Plex 看到的追番路径（如 /media/tracking），同机部署可留空"})}
                {field({name: "plex_web_url", label: "Plex 网页地址（可选）", hint: "留空走 app.plex.tv；或填浏览器能打开的服务器地址"})}
                <div className="settings-field settings-field-check">
                  <label className="settings-check-row" htmlFor="setting-plex_scan">
                    <input
                      id="setting-plex_scan"
                      type="checkbox"
                      checked={boolValue("plex_scan")}
                      onChange={(e) => edit("plex_scan", e.target.checked)}
                    />
                    <span>
                      <strong>入库后通知 Plex 扫描</strong>
                      <small>整理好一集后，请 Plex 只扫描这部作品的文件夹，几十秒内变成「Plex 就绪」。Plex 看到的路径对不上时改为扫描整个媒体库。需要服务器管理员的访问令牌。</small>
                    </span>
                  </label>
                </div>
              </div>
              {test("plex", "Plex 连接")}
              <PlexStatus
                revision={plexRevision}
                dirty={dirty}
                disabled={action.busy}
                urlChanged={plexEndpointChanged}
                sectionTiers={(value("plex_section_tiers") as Record<string, string>) || {}}
                onChangeSectionTiers={editSectionTiers}
              />
              {plexReady && <PlexImport disabled={dirty || action.busy} />}
            </section>
          )}
          {tab === "网络代理" && (
            <section className="panel settings-panel">
              <header className="settings-head">
                <div>
                  <h2>代理配置</h2>
                  <small>可继承容器环境变量，或指定独立的 HTTP(S) 代理地址。</small>
                </div>
              </header>
              <div className="settings-fields">
                <div className="settings-field">
                  <label htmlFor="setting-proxy_mode">代理模式</label>
                  <div className="settings-entry settings-select-wrap">
                    <select
                      id="setting-proxy_mode"
                      aria-label="代理模式"
                      value={value("proxy_mode")}
                      onChange={(e) => edit("proxy_mode", e.target.value)}
                    >
                      <option value="inherit">继承部署配置</option>
                      <option value="custom">自定义代理</option>
                      <option value="off">关闭代理</option>
                    </select>
                    {value("proxy_mode") === "inherit" && (
                      <p className="muted settings-inline-hint">
                        {saved.proxy_inherited_address || "当前部署未指定代理地址"}
                      </p>
                    )}
                  </div>
                </div>
                {value("proxy_mode") === "custom" &&
                  field({
                    name: "proxy_url",
                    label: "HTTP(S) 代理地址",
                    secret: true,
                    hint: "http://主机:端口",
                  })}
                {value("proxy_mode") !== "off" && (
                  <div className="settings-field settings-field-top">
                    <span className="settings-field-label" id="proxy-scopes-label">
                      使用代理的服务
                    </span>
                    <fieldset className="proxy-scopes" aria-labelledby="proxy-scopes-label">
                      <legend className="sr-only">使用代理的服务</legend>
                      {Object.entries({
                        bangumi: "Bangumi",
                        tmdb: "TMDB",
                        tvdb: "TheTVDB",
                        nyaa: "Nyaa",
                        dmhy: "动漫花园",
                        mikan: "Mikan（蜜柑计划）",
                        anibt: "AniBT",
                        animegarden: "AnimeGarden",
                        rss: "自定义 RSS",
                        subtitles: "在线字幕（VCB、喵萌奶茶屋）",
                      }).map(([k, label]) => (
                        <label key={k}>
                          <input
                            type="checkbox"
                            checked={value("proxy_services").includes(k)}
                            onChange={(e) =>
                              edit(
                                "proxy_services",
                                e.target.checked
                                  ? [...value("proxy_services"), k]
                                  : value("proxy_services").filter(
                                      (s: string) => s !== k,
                                    ),
                              )
                            }
                          />
                          {label}
                        </label>
                      ))}
                    </fieldset>
                  </div>
                )}
              </div>
              <SiteCheck draft={draft} disabled={action.busy} />
            </section>
          )}
          {tab === "新番追更" && (
            <section className="panel settings-panel">
              <header className="settings-head">
                <div>
                  <h2>新番 RSS 追更</h2>
                  <small>配置 Mikan 镜像域名、全局过滤词、qBittorrent 追番分类与同组 v2 洗集开关。</small>
                </div>
              </header>
              <div className="settings-fields">
                <div className="settings-field">
                  <label htmlFor="setting-mikan_base_url">Mikan 镜像域名</label>
                  <div className="settings-entry">
                    <select
                      id="setting-mikan_base_url"
                      aria-label="Mikan 镜像域名"
                      value={value("mikan_base_url") || "https://mikanani.me"}
                      onChange={(e) => edit("mikan_base_url", e.target.value)}
                    >
                      <option value="https://mikanani.me">https://mikanani.me（主站）</option>
                      <option value="https://mikanime.tv">https://mikanime.tv（官方镜像）</option>
                    </select>
                  </div>
                </div>
                <div className="settings-field">
                  <label htmlFor="setting-rss_global_exclude">全局排除正则</label>
                  <div className="settings-entry">
                    <input
                      id="setting-rss_global_exclude"
                      aria-label="全局排除正则"
                      value={value("rss_global_exclude")}
                      onChange={(e) => edit("rss_global_exclude", e.target.value)}
                      placeholder="720p|合集|BIG5|招募"
                    />
                  </div>
                </div>
                <div className="settings-field">
                  <label htmlFor="setting-rss_default_category">qBittorrent 追番分类</label>
                  <div className="settings-entry">
                    <input
                      id="setting-rss_default_category"
                      aria-label="qBittorrent 追番分类"
                      value={value("rss_default_category")}
                      onChange={(e) => edit("rss_default_category", e.target.value)}
                      placeholder="留空不指定分类，例如 anime-rss"
                    />
                  </div>
                </div>
                <div className="settings-field settings-field-check">
                  <label className="settings-check-row" htmlFor="setting-rss_v2_enabled">
                    <input
                      id="setting-rss_v2_enabled"
                      type="checkbox"
                      checked={boolValue("rss_v2_enabled")}
                      onChange={(e) => edit("rss_v2_enabled", e.target.checked)}
                    />
                    <span>
                      <strong>开启受限版同后缀 v2 洗集</strong>
                      <small>仅在订阅同时勾选允许时，自动用同字幕组、同 WEB 档次、同扩展名的 v2/v3 修订集原子替换旧集。</small>
                    </span>
                  </label>
                </div>
              </div>
              {test("mikan", "Mikan 连接")}
            </section>
          )}
          {tab === "连接" && (
            <>
              <section className="panel settings-panel settings-default">
                <label className="settings-choice" htmlFor="setting-default_provider">
                  <span className="settings-choice-copy">
                    <strong>新片单默认元数据源</strong>
                    <small>新建片单时优先读取此来源的季集表</small>
                  </span>
                  <select
                    id="setting-default_provider"
                    value={value("default_provider")}
                    onChange={(e) => edit("default_provider", e.target.value)}
                  >
                    <option value="tmdb">TMDB</option>
                    <option value="tvdb">TheTVDB</option>
                  </select>
                </label>
                <label className="settings-choice" htmlFor="setting-title_logo">
                  <span className="settings-choice-copy">
                    <strong>标题 Logo</strong>
                    <small>
                      从 TMDB / TheTVDB 刮削作品的标题艺术字，代替纯文字标题；单部作品可在详情页的「标题样式」里另选或上传
                    </small>
                  </span>
                  <select
                    id="setting-title_logo"
                    value={value("title_logo")}
                    onChange={(e) => edit("title_logo", e.target.value)}
                  >
                    <option value="zh">中文优先</option>
                    <option value="ja">日文原版优先</option>
                    <option value="en">英文优先</option>
                    <option value="off">不使用 Logo</option>
                  </select>
                </label>
              </section>
              <div className="settings-grid">
                {connections.map((c) => {
                  const ready = c.needs.every(
                    (name) => saved.configured?.[name] || savedFields[name],
                  );
                  return (
                    <section className="panel settings-panel" key={c.title}>
                      <header className="settings-head">
                        <div>
                          <h2>{c.title}</h2>
                          <small>{c.about}</small>
                        </div>
                        <Pill tone={ready ? "ok" : "muted"}>
                          {ready ? "已配置" : "未配置"}
                        </Pill>
                      </header>
                      <div className="settings-fields">{c.fields.map(field)}</div>
                      {c.test && test(c.test, c.title)}
                    </section>
                  );
                })}
                {saved.mode === "live" && <OpenListSettings />}
              </div>
              <section className="panel settings-panel settings-bangumi" ref={bangumiPanel}>
                <header className="settings-head">
                  <div>
                    <h2>Bangumi 账号</h2>
                    <small>
                      海报墙和首页标出你在 Bangumi 上「在看」「想看」「看过」的动画；可选把 Plex 里看完的集标为看过。
                    </small>
                  </div>
                  <Pill tone={saved.configured?.bangumi_token ? "ok" : "muted"}>
                    {saved.configured?.bangumi_token ? "已连接" : "未配置"}
                  </Pill>
                </header>
                <div className="settings-fields">
                  {field({
                    name: "bangumi_token",
                    label: "Bangumi 个人令牌",
                    secret: true,
                    hint: "登录 Bangumi 后在个人令牌页面生成",
                  })}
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
                  <div className="settings-field settings-field-check">
                    <label className="settings-check-row" htmlFor="setting-bangumi_sync_watched">
                      <input
                        id="setting-bangumi_sync_watched"
                        type="checkbox"
                        checked={boolValue("bangumi_sync_watched")}
                        onChange={(e) => edit("bangumi_sync_watched", e.target.checked)}
                      />
                      <span>
                        <strong>Plex 看完一集，在 Bangumi 标为看过</strong>
                        <small>
                          只处理你在 Bangumi 上「在看」「想看」「搁置」的条目，只会标看过、不会取消；想看或搁置的条目会先改成在看，全部看完时整部标为看过。会出现在你的 Bangumi 时间线上。
                        </small>
                      </span>
                    </label>
                  </div>
                </div>
                {test("bangumi", "Bangumi 连接")}
                <BangumiStatus revision={bangumiRevision} dirty={dirty} disabled={action.busy} />
              </section>
            </>
          )}
          {tab === "片源偏好" && (
            <>
            <section className="panel settings-panel">
              <header className="settings-head">
                <div>
                  <h2>发行包排序</h2>
                  <small>优先覆盖所选集数，再比较片源偏好、做种数和发布时间。</small>
                </div>
              </header>
              <div className="settings-fields">
                <div className="settings-field">
                  <label htmlFor="setting-release_type">优先片源</label>
                  <div className="settings-entry">
                    <select
                      id="setting-release_type"
                      value={value("release_type")}
                      onChange={(e) => edit("release_type", e.target.value)}
                    >
                      <option value="bdrip">BDRip</option>
                      <option value="remux">BD Remux</option>
                    </select>
                  </div>
                </div>
                <div className="settings-field">
                  <label htmlFor="setting-release_resolution">优先分辨率</label>
                  <div className="settings-entry">
                    <select
                      id="setting-release_resolution"
                      value={value("release_resolution")}
                      onChange={(e) => edit("release_resolution", e.target.value)}
                    >
                      <option value="">无偏好</option>
                      {["2160p", "1080p", "720p", "480p"].map((v) => (
                        <option key={v}>{v}</option>
                      ))}
                    </select>
                  </div>
                </div>
                <div className="settings-field">
                  <label htmlFor="setting-release_group">优先发行组</label>
                  <div className="settings-entry">
                    <input
                      id="setting-release_group"
                      list="bd-release-groups"
                      value={value("release_group")}
                      onChange={(e) => edit("release_group", e.target.value)}
                      placeholder="选择压制组或输入其他组名"
                    />
                    <datalist id="bd-release-groups">
                      {(saved.supported_release_groups ?? []).map((name: string) => (
                        <option key={name} value={name} />
                      ))}
                    </datalist>
                  </div>
                </div>
              </div>
            </section>
            <section className="panel settings-panel">
              <header className="settings-head">
                <div>
                  <h2>自动洗版</h2>
                  <small>
                    后台每天给已入库的片单搜一次 Nyaa 和动漫花园，找到更好的 BD 整季包就自动下载。新版本入库后才删除旧文件；还在追更的番等完结后再洗。
                  </small>
                </div>
                <Pill
                  tone={
                    saved.upgrade_web !== "off" || saved.upgrade_bd ? "ok" : "muted"
                  }
                >
                  {saved.upgrade_web !== "off" || saved.upgrade_bd ? "已开启" : "未开启"}
                </Pill>
              </header>
              <div className="settings-fields">
                <div className="settings-field">
                  <label htmlFor="setting-upgrade_web">WEB 换成 BD</label>
                  <div className="settings-entry">
                    <select
                      id="setting-upgrade_web"
                      value={value("upgrade_web") || "off"}
                      onChange={(e) => edit("upgrade_web", e.target.value)}
                    >
                      <option value="off">不换</option>
                      <option value="any">扫到 BD 就换（任意压制组）</option>
                      <option value="groups">只换成指定压制组的 BD</option>
                    </select>
                  </div>
                </div>
                <div className="settings-field settings-field-check">
                  <label className="settings-check-row" htmlFor="setting-upgrade_bd">
                    <input
                      id="setting-upgrade_bd"
                      type="checkbox"
                      checked={boolValue("upgrade_bd")}
                      onChange={(e) => edit("upgrade_bd", e.target.checked)}
                    />
                    <span>
                      <strong>BD 换成指定压制组</strong>
                      <small>
                        已入库的 BD 不是指定压制组、或者排在名单靠后时，扫到排名更靠前的组就换过去。
                      </small>
                    </span>
                  </label>
                </div>
                <div className="settings-field settings-field-top">
                  <label htmlFor="setting-upgrade_groups">指定压制组</label>
                  <div className="upgrade-groups">
                    <div className="settings-entry">
                      <input
                        id="setting-upgrade_groups"
                        aria-label="指定压制组"
                        autoComplete="off"
                        spellCheck={false}
                        value={value("upgrade_groups")}
                        onChange={(e) => edit("upgrade_groups", e.target.value)}
                        placeholder="例如 VCB-Studio, Moozzi2（逗号分隔，越靠前越优先）"
                      />
                    </div>
                    <div className="upgrade-group-picks" aria-label="常见压制组">
                      {(saved.supported_release_groups ?? [])
                        .filter(
                          (name: string) =>
                            !String(value("upgrade_groups"))
                              .split(/[,，、;；]/)
                              .some((g) => g.trim().toLowerCase() === name.toLowerCase()),
                        )
                        .slice(0, 10)
                        .map((name: string) => (
                          <button
                            type="button"
                            key={name}
                            className="textbtn"
                            onClick={() =>
                              edit(
                                "upgrade_groups",
                                [String(value("upgrade_groups")).trim().replace(/[,，、;；]\s*$/, ""), name]
                                  .filter(Boolean)
                                  .join(", "),
                              )
                            }
                          >
                            + {name}
                          </button>
                        ))}
                    </div>
                  </div>
                </div>
              </div>
              <UpgradeOverview
                enabled={saved.upgrade_web !== "off" || Boolean(saved.upgrade_bd)}
                dirty={dirty}
              />
            </section>
            </>
          )}
          {tab === "目录与入库" && (
            <>
              <section className="panel settings-panel">
                <header className="settings-head">
                  <div>
                    <h2>下载与媒体库</h2>
                    <small>填写容器内的绝对路径。使用群晖共享文件夹时，请在 Container Manager 中读写挂载下载目录和媒体库，并给片库账号删除下载文件的权限。</small>
                  </div>
                </header>
                <div className="settings-fields">
                  {roots.map((r) => (
                    <div key={r.name} className="settings-root">
                      {field(r)}
                      {test(r.name, "目录")}
                    </div>
                  ))}
                </div>
                <div className="settings-note">
                  <h3>入库后的清理</h3>
                  <ul>
                    <li>RSS 追番订阅的单集下载完成后整理到追番目录；已有片单的季度沿用原来的目录。</li>
                    <li>入库并校验后，片库会移除自己管理的下载任务，删除对应的源文件。共用同一发行包的片单全部入库后再清理。</li>
                    <li>包内的扫图、OST 和说明文件会一起删除。</li>
                    <li>字体先收集到字体目录，相同的字体只存一份。</li>
                    <li>有无法识别用途的文件时，整包保留不删。</li>
                  </ul>
                </div>
              </section>
              <NamingSettings
                folderFormat={value("tv_folder_format")}
                template={value("tv_episode_template")}
                defaultTemplate={saved.default_episode_template ?? ""}
                movieFolderFormat={value("movie_folder_format")}
                movieTemplate={value("movie_file_template")}
                defaultMovieTemplate={saved.default_movie_template ?? ""}
                onChange={(key, v) =>
                  v === savedFields[key] ? discardField(key) : edit(key, v)
                }
              />
              <section className="panel settings-panel">
                <header className="settings-head">
                  <div>
                    <h2>下载器路径映射</h2>
                    <small>
                      qBittorrent 和应用使用不同挂载路径时，填写同一目录在两端的位置。
                    </small>
                  </div>
                </header>
                {mappings.length > 0 && (
                  <div className="settings-fields">
                    {mappings.map((row, i) => (
                      <div className="inline mapping-row" key={i}>
                        <label>
                          下载器路径
                          <input
                            value={row.remote}
                            onChange={(e) => changeRow(i, { remote: e.target.value })}
                            placeholder="/downloads"
                          />
                        </label>
                        <label>
                          应用路径
                          <input
                            value={row.local}
                            onChange={(e) => changeRow(i, { local: e.target.value })}
                            placeholder="/data/downloads"
                          />
                        </label>
                        <button
                          type="button"
                          className="quiet"
                          onClick={() =>
                            edit(
                              "path_mappings",
                              mappings.filter((_, n) => n !== i),
                            )
                          }
                        >
                          移除
                        </button>
                      </div>
                    ))}
                  </div>
                )}
                <div className="settings-test">
                  <button
                    type="button"
                    onClick={() =>
                      edit("path_mappings", [...mappings, { remote: "", local: "" }])
                    }
                  >
                    添加目录映射
                  </button>
                </div>
              </section>
            </>
          )}
        </div>
      </div>
      {dirty ? (
        <>
          <div className="dock-spacer settings-spacer" />
          <div className="dock settings-dock" role="group" aria-label="未保存的更改">
            <span>
              {action.message ? (
                <span className="probe-failed" role="alert">
                  {action.message}
                </span>
              ) : (
                "有未保存的更改"
              )}
            </span>
            <button
              type="button"
              className="quiet"
              disabled={action.busy}
              onClick={() => {
                stopTest();
                setDraft({});
                setRevealed({});
                setResult("更改已撤销");
                action.clear();
              }}
            >
              撤销更改
            </button>
            <button
              type="button"
              className="primary"
              disabled={action.busy}
              onClick={() => action.run(save)}
            >
              {action.busy ? "保存中…" : "保存设置"}
            </button>
          </div>
        </>
      ) : (
        result && (
          <div
            className={
              "toast notice notice-" +
              (result.includes("请重新填写") ? "warn" : "ok")
            }
            role="status"
          >
            <Icon
              name={result.includes("请重新填写") ? "alert" : "check"}
              size={16}
            />
            <span>{result}</span>
            {result.includes("请重新填写") && (
              <button
                type="button"
                className="quiet toast-close"
                aria-label="关闭提示"
                onClick={() => setResult("")}
              >
                <Icon name="close" size={14} />
              </button>
            )}
          </div>
        )
      )}
    </>
  );
}

export default function Settings({ accountEnabled }: { accountEnabled: boolean }) {
  const { data, error } = useLoad<SettingsView>("/settings");
  return data ? (
    <SettingsForm initial={data} accountEnabled={accountEnabled} />
  ) : (
    <div className="settings-page settings-layout">
      <aside className="settings-side">
        <Frame title="设置" />
        <p className="settings-summary">正在读取…</p>
      </aside>
      <div className="settings-body">
        <Notice tone={error ? "error" : "info"}>{error || "读取设置…"}</Notice>
      </div>
    </div>
  );
}
