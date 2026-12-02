import React, { useEffect, useRef, useState } from "react";
import "./settings.css";
import CatalogRefresh from "./CatalogRefresh";
import { IconName } from "./icons";
import { api, Data, Frame, Icon, Notice, Pill, useAction, useLoad } from "./ui";
import PlexStatus from "./PlexStatus";
import AccountSettings from "./AccountSettings";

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
  { key: "connections", name: "连接", about: "元数据源、下载器、索引器与字幕服务", icon: "link" },
  { key: "media", name: "媒体服务器", about: "连接 Plex 以同步片库与已入库标记", icon: "play" },
  { key: "proxy", name: "网络代理", about: "为外部元数据与站点请求配置代理", icon: "globe" },
  { key: "tracking", name: "追番与洗版", about: "Mikan 镜像、全局排除、受限 v2 洗集与蓝光保种策略", icon: "rss" },
  { key: "release", name: "片源偏好", about: "搜索发行包时的默认排序倾向", icon: "settings" },
  { key: "paths", name: "目录与入库", about: "容器挂载路径与下载器路径映射", icon: "box" },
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
  { name: "movie_root", label: "Plex 电影库目录" },
  { name: "font_root", label: "字体目录" },
];

function SettingsForm({ initial, accountEnabled }: { initial: Data; accountEnabled: boolean }) {
  const [saved, setSaved] = useState(initial);
  const [draft, setDraft] = useState<Data>({});
  const [tab, setTab] = useState(() =>
    location.hash.endsWith("?section=plex")
      ? "媒体服务器"
      : location.hash.endsWith("?section=tracking")
        ? "追番与洗版"
        : "连接",
  );
  const [plexRevision, refreshPlex] = useState(0);
  const [result, setResult] = useState("");
  const action = useAction();
  const dirty = Object.keys(draft).length > 0;
  const value = (key: string) => draft[key] ?? saved[key] ?? "";
  const boolValue = (key: string) => Boolean(draft[key] ?? saved[key]);
  const numValue = (key: string) => Number(draft[key] ?? saved[key] ?? 0);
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
  function edit(key: string, v: unknown) {
    stopTest();
    setDraft((prev) => ({ ...prev, [key]: v }));
    setResult("");
    action.clear();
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
        : service === "mikan"
          ? ["mikan_base_url"]
          : targetFields),
      ...(["tmdb", "tvdb", "nyaa", "dmhy", "mikan", "proxy"].includes(service)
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
      const r = await api(
        "/settings/test",
        "POST",
        { service, draft: changes, ...(confirm ? { confirm } : {}) },
        controller.signal,
      );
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
    const patch = Object.fromEntries(
      Object.entries(draft).map(([k, v]) => [k, v === null ? "" : v]),
    );
    const newValues = await api("/settings", "PUT", patch);
    window.dispatchEvent(new Event("hoshi:settings-changed"));
    if ("plex_url" in patch || "plex_token" in patch) {
      window.dispatchEvent(new Event("plex-library-changed"));
      refreshPlex(n => n + 1);
    }
    stopTest();
    setSaved(newValues);
    setRevealed({});
    setDraft({});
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
  const readyConnections = connections.filter((c) =>
    c.needs.every((name) => saved.configured?.[name] || saved[name]),
  ).length;
  const plexReady = Boolean(saved.plex_url);
  const currentSection = SECTIONS.find((s) => s.name === tab) ?? SECTIONS[0];
  return (
    <>
      <div className="settings-page settings-layout">
        <aside className="settings-side">
          <Frame title="设置" />
          <p className="settings-summary">
            {dirty
              ? "有未保存的更改"
              : `已配置 ${readyConnections} / ${connections.length} 项连接`}
          </p>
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
                  <small>保存后读取电影和剧集库。海报下沿的“已入库”腰封表示 Plex 已有该电影或对应季度的正片。</small>
                </div>
                <Pill tone={plexReady ? "ok" : "muted"}>
                  {plexReady ? "已配置" : "未配置"}
                </Pill>
              </header>
              <div className="settings-fields">
                {field({name: "plex_url", label: "Plex 服务器地址", hint: "http://你的服务器:32400"})}
                {field({name: "plex_token", label: "Plex 访问令牌", secret: true, hint: "X-Plex-Token · 允许局域网免认证时可留空"})}
              </div>
              {test("plex", "Plex 连接")}
              <PlexStatus revision={plexRevision} dirty={dirty}/>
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
              <div className="settings-tests">
                {test("proxy", "网络（Bangumi）")}
                {test("mikan", "Mikan")}
                {test("nyaa", "Nyaa")}
                {test("dmhy", "动漫花园")}
              </div>
            </section>
          )}
          {tab === "追番与洗版" && (
            <>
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
              <section className="panel settings-panel">
                <header className="settings-head">
                  <div>
                    <h2>蓝光洗版与私种保种</h2>
                    <small>以下蓝光追踪与私种保种配置为 Phase 2/3 蓝光巡检引擎预留，启用后按此执行。</small>
                  </div>
                </header>
                <div className="settings-fields">
                  <div className="settings-field settings-field-check">
                    <label className="settings-check-row" htmlFor="setting-bd_tracking_enabled">
                      <input
                        id="setting-bd_tracking_enabled"
                        type="checkbox"
                        checked={boolValue("bd_tracking_enabled")}
                        onChange={(e) => edit("bd_tracking_enabled", e.target.checked)}
                      />
                      <span>
                        <strong>开启蓝光追踪总开关</strong>
                        <small>完结番剧自动转入蓝光追踪队列（Phase 2 巡检引擎自动接棒）。</small>
                      </span>
                    </label>
                  </div>
                  <div className="settings-field">
                    <label htmlFor="setting-bd_tracking_mode">蓝光洗版模式</label>
                    <div className="settings-entry">
                      <select
                        id="setting-bd_tracking_mode"
                        aria-label="蓝光洗版模式"
                        value={value("bd_tracking_mode") || "full_auto"}
                        onChange={(e) => edit("bd_tracking_mode", e.target.value)}
                      >
                        <option value="full_auto">全自动（下完且字幕齐备后自动洗版）</option>
                        <option value="auto_download_manual_swap">自动下载，人工确认洗版</option>
                        <option value="notify_only">仅发现并通知，不自动下载</option>
                      </select>
                    </div>
                  </div>
                  <div className="settings-field">
                    <label htmlFor="setting-bd_disk_budget_gb">BD 自动下载磁盘预算（GB）</label>
                    <div className="settings-entry">
                      <input
                        id="setting-bd_disk_budget_gb"
                        type="number"
                        min={0}
                        max={100000}
                        step={1}
                        aria-label="BD 自动下载磁盘预算"
                        value={numValue("bd_disk_budget_gb")}
                        onChange={(e) =>
                          edit("bd_disk_budget_gb", Math.max(0, Math.round(Number(e.target.value) || 0)))
                        }
                      />
                      <small className="muted">填 0 表示不限制预算。</small>
                    </div>
                  </div>
                  <div className="settings-field">
                    <label htmlFor="setting-quarantine_hours">洗版隔离区保留时长（小时）</label>
                    <div className="settings-entry">
                      <input
                        id="setting-quarantine_hours"
                        type="number"
                        min={0}
                        max={720}
                        step={1}
                        aria-label="洗版隔离区保留时长"
                        value={numValue("quarantine_hours")}
                        onChange={(e) =>
                          edit("quarantine_hours", Math.max(0, Math.min(720, Math.round(Number(e.target.value) || 0))))
                        }
                      />
                      <small className="muted">常规洗版保留旧版供一键回滚（默认 72 小时，0 表示立即清理）。</small>
                    </div>
                  </div>
                  <div className="settings-field settings-field-check">
                    <label className="settings-check-row" htmlFor="setting-auto_download_private">
                      <input
                        id="setting-auto_download_private"
                        type="checkbox"
                        checked={boolValue("auto_download_private")}
                        onChange={(e) => edit("auto_download_private", e.target.checked)}
                      />
                      <span>
                        <strong>允许自动下载私种（PT）</strong>
                        <small>请结合下方分享率与时长保种条件使用；两者均为 0 时代表不保种，入库即清理。</small>
                      </span>
                    </label>
                  </div>
                  <div className="settings-field">
                    <label htmlFor="setting-private_seed_ratio">私种目标分享率</label>
                    <div className="settings-entry">
                      <input
                        id="setting-private_seed_ratio"
                        type="number"
                        min={0}
                        max={100}
                        step={0.1}
                        aria-label="私种目标分享率"
                        value={numValue("private_seed_ratio")}
                        onChange={(e) =>
                          edit("private_seed_ratio", Math.max(0, Number(e.target.value) || 0))
                        }
                      />
                      <small className="muted">0 表示不按分享率保种。</small>
                    </div>
                  </div>
                  <div className="settings-field">
                    <label htmlFor="setting-private_seed_hours">私种保种时长（小时）</label>
                    <div className="settings-entry">
                      <input
                        id="setting-private_seed_hours"
                        type="number"
                        min={0}
                        max={8760}
                        step={1}
                        aria-label="私种保种时长"
                        value={numValue("private_seed_hours")}
                        onChange={(e) =>
                          edit("private_seed_hours", Math.max(0, Math.round(Number(e.target.value) || 0)))
                        }
                      />
                      <small className="muted">0 表示不按时长保种；分享率与时长均为 0 时不保种。</small>
                    </div>
                  </div>
                </div>
              </section>
            </>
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
              </section>
              <div className="settings-grid">
                {connections.map((c) => {
                  const ready = c.needs.every(
                    (name) => saved.configured?.[name] || saved[name],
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
              </div>
            </>
          )}
          {tab === "片源偏好" && (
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
                    <li>入库并校验后，片库会移除自己管理的下载任务，删除对应的源文件。共用同一发行包的片单全部入库后再清理。</li>
                    <li>包内的扫图、OST 和说明文件会一起删除。</li>
                    <li>字体先收集到字体目录，相同的字体只存一份。</li>
                    <li>有无法识别用途的文件时，整包保留不删。</li>
                  </ul>
                </div>
              </section>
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
  const { data, error } = useLoad("/settings");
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
