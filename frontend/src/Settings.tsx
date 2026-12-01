import React, { useEffect, useRef, useState } from "react";
import "./settings.css";
import CatalogRefresh from "./CatalogRefresh";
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
  const [tab, setTab] = useState(() => location.hash.endsWith("?section=plex") ? "媒体服务器" : "连接");
  const [plexRevision, refreshPlex] = useState(0);
  const [result, setResult] = useState("");
  const action = useAction();
  const dirty = Object.keys(draft).length > 0;
  const value = (key: string) => draft[key] ?? saved[key] ?? "";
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
      ...(service === "plex" ? ["plex_url", "plex_token"] : targetFields),
      ...(["tmdb", "tvdb", "nyaa", "dmhy", "proxy"].includes(service)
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
  return (
    <>
      <Frame title="设置" />
      <div className="settings-layout">
      <nav className="segments settings-tabs" aria-label="设置分类">
        {["连接", "媒体服务器", "网络代理", "片源偏好", "目录与入库", "海报墙更新", "账户管理"].map((name) => (
          <button
            type="button"
            key={name}
            className={tab === name ? "chosen" : ""}
            aria-pressed={tab === name}
            onClick={() => setTab(name)}
          >
            {name}
          </button>
        ))}
      </nav>
      <div className="settings-body">
      {tab === "账户管理" && <AccountSettings enabled={accountEnabled} />}
      {tab === "海报墙更新" && <CatalogRefresh />}
      {tab === "媒体服务器" && (
        <section className="panel settings-panel">
          <h2>Plex 媒体服务器</h2>
          <p className="muted">保存后读取电影和剧集库。海报下沿的“已入库”腰封表示 Plex 已有该电影或对应季度的正片。</p>
          {field({name: "plex_url", label: "Plex 服务器地址", hint: "http://你的服务器:32400"})}
          {field({name: "plex_token", label: "Plex 访问令牌", secret: true, hint: "X-Plex-Token · 允许局域网免认证时可留空"})}
          {test("plex", "Plex 连接")}
          <PlexStatus revision={plexRevision} dirty={dirty}/>
        </section>
      )}
      {tab === "网络代理" && (
        <section className="panel settings-panel">
          <h2>网络代理</h2>
          <label className="settings-choice">
            代理模式
            <select
              value={value("proxy_mode")}
              onChange={(e) => edit("proxy_mode", e.target.value)}
            >
              <option value="inherit">继承部署配置</option>
              <option value="custom">自定义代理</option>
              <option value="off">关闭代理</option>
            </select>
          </label>
          {value("proxy_mode") === "inherit" && (
            <p className="muted">{saved.proxy_inherited_address || "当前部署未指定代理地址"}</p>
          )}
          {value("proxy_mode") === "custom" &&
            field({
              name: "proxy_url",
              label: "HTTP(S) 代理地址",
              secret: true,
              hint: "http://主机:端口",
            })}
          {value("proxy_mode") !== "off" && (
            <fieldset className="proxy-scopes">
              <legend>使用代理的服务</legend>
              {Object.entries({
                bangumi: "Bangumi",
                tmdb: "TMDB",
                tvdb: "TheTVDB",
                nyaa: "Nyaa",
                dmhy: "动漫花园",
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
          )}
          <div className="settings-tests">
            {test("proxy", "网络（Bangumi）")}
            {test("nyaa", "Nyaa")}
            {test("dmhy", "动漫花园")}
          </div>
        </section>
      )}
      {tab === "连接" && (
        <>
          <section className="panel settings-panel settings-default">
            <label className="settings-choice">
              新下载单默认元数据源
              <select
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
        <section className="panel">
          <h2>发行包排序</h2>
          <p className="muted">优先覆盖所选集数，再比较片源偏好、做种数和发布时间。</p>
          <div className="inline release-preference">
            <label>
              优先片源
              <select
                value={value("release_type")}
                onChange={(e) => edit("release_type", e.target.value)}
              >
                <option value="bdrip">BDRip</option>
                <option value="remux">BD Remux</option>
              </select>
            </label>
            <label>
              优先分辨率
              <select
                value={value("release_resolution")}
                onChange={(e) => edit("release_resolution", e.target.value)}
              >
                <option value="">无偏好</option>
                {["2160p", "1080p", "720p", "480p"].map((v) => (
                  <option key={v}>{v}</option>
                ))}
              </select>
            </label>
            <label>
              优先发行组
              <input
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
            </label>
          </div>
        </section>
      )}
      {tab === "目录与入库" && (
        <>
          <section className="panel">
            <h2>下载与媒体库</h2>
            <p className="muted">填写容器内的绝对路径。使用群晖共享文件夹时，请在 Container Manager 中读写挂载下载目录和媒体库，并给片库账号删除下载文件的权限。</p>
            {roots.map((r) => (
              <div key={r.name} className="settings-root">
                {field(r)}
                {test(r.name, "目录")}
              </div>
            ))}
            <div className="settings-note">
              <h3>入库后的清理</h3>
              <ul>
                <li>入库并校验后，片库会移除自己管理的下载任务，删除对应的源文件。共用同一发行包的下载单全部入库后再清理。</li>
                <li>包内的扫图、OST 和说明文件会一起删除。</li>
                <li>字体先收集到字体目录，相同的字体只存一份。</li>
                <li>有无法识别用途的文件时，整包保留不删。</li>
              </ul>
            </div>
          </section>
          <section className="panel">
            <h2>下载器路径映射</h2>
            <p className="muted">
              qBittorrent 和应用使用不同挂载路径时，填写同一目录在两端的位置。
            </p>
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
            <div className="actions">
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
    <>
      <Frame title="设置" />
      <Notice tone={error ? "error" : "info"}>{error || "读取设置…"}</Notice>
    </>
  );
}
