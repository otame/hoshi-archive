import { ReactNode, useCallback, useEffect, useRef, useState } from "react";
import "./settings.css";
import AccountSettings from "./AccountSettings";
import { useCatalogRefresh } from "./CatalogRefresh";
import type { NamingKind } from "./NamingSettings";
import { pollTimeout } from "../lib/polling";
import { Frame, Notice } from "../components/ui";
import { api, ApiError, Data } from "../api/client";
import { useLoad } from "../api/load";
import { go, guardLeave } from "../lib/navigation";
import { Icon } from "../components/icons";
import {
  ActionKey,
  ACTION_DEPENDS,
  CATALOG_DAYS,
  ErrorSpot,
  EXTRA_KEYS,
  FIELDS,
  fieldLabel,
  GROUPS,
  locateError,
  OPENLIST_KEYS,
  resolveSpot,
  sameValue,
  SectionKey,
  SECTIONS,
  settingsRoute,
  testFields,
} from "./settingsModel";
import { Form, normalizeUrl, Probe, TestResult } from "./fields";
import { BangumiSection } from "./sections/BangumiSection";
import { DownloadSection } from "./sections/DownloadSection";
import { LibrarySection } from "./sections/LibrarySection";
import { MetadataSection } from "./sections/MetadataSection";
import { PlexSection } from "./sections/PlexSection";
import { ProxySection } from "./sections/ProxySection";
import { ReleaseSection } from "./sections/ReleaseSection";
import { TrackingSection } from "./sections/TrackingSection";
import type {
  CatalogRefreshStatus,
  ConnectionTest,
  PlexStatus as PlexState,
  Settings as SettingsView,
  SettingsPatch,
} from "../api/types";

const VIEWS: Record<Exclude<SectionKey, "account">, (props: { form: Form }) => ReactNode> = {
  metadata: MetadataSection,
  download: DownloadSection,
  library: LibrarySection,
  plex: PlexSection,
  bangumi: BangumiSection,
  tracking: TrackingSection,
  release: ReleaseSection,
  proxy: ProxySection,
};

// 测试失败时在侧栏哪个分区标出异常。
const SERVICE_SECTION: Record<string, SectionKey> = {
  tmdb: "metadata",
  tvdb: "metadata",
  qb: "download",
  u2: "download",
  openlist: "download",
  plex: "plex",
  bangumi: "bangumi",
  mikan: "tracking",
  sites: "proxy",
  download_root: "library",
  tv_root: "library",
  tracking_root: "library",
  movie_root: "library",
  font_root: "library",
};

// 这些字段保存后 Plex 要按新路径重新读一遍。
const PLEX_RESYNC = [
  "plex_url",
  "plex_token",
  "plex_tracking_root",
  "download_root",
  "tv_root",
  "movie_root",
  "tracking_root",
];

/** 去掉 drop 选中的键；什么都没去掉时原样返回，免得无谓地重画。 */
function without<T>(record: Record<string, T>, drop: (key: string) => boolean) {
  const keys = Object.keys(record).filter(drop);
  if (!keys.length) return record;
  const next = { ...record };
  for (const key of keys) delete next[key];
  return next;
}

/** 草稿本身不完整（还没发给后端）时的错误，带上出错字段，和后端 422 走同一套定位。 */
const draftError = (message: string, field: string) =>
  new ApiError(message, "DRAFT_INVALID", { field });

/** 按字段名找到要聚焦的输入框；列表字段先找第 index 行。 */
function findField(field: string, index?: number): HTMLElement | null {
  const direct =
    (index !== undefined && document.getElementById(`setting-${field}-${index}`)) ||
    document.getElementById("setting-" + field);
  if (direct) return direct;
  const box = document.querySelector<HTMLElement>(`[data-field="${CSS.escape(field)}"]`);
  return (
    box?.querySelector<HTMLElement>("input:not([disabled]), select:not([disabled]), textarea") ?? box
  );
}

function Marks({ dirty, alert }: { dirty: boolean; alert: boolean }) {
  return dirty || alert ? (
    <span className="settings-marks" aria-hidden="true">
      {alert && <i className="mark-alert" />}
      {dirty && <i className="mark-dirty" />}
    </span>
  ) : null;
}

function SectionButton({
  section,
  chosen,
  dirty,
  alert,
  onPick,
}: {
  section: SectionKey;
  chosen: boolean;
  dirty: boolean;
  alert: boolean;
  onPick: () => void;
}) {
  const info = SECTIONS[section];
  const notes = [alert && "有异常", dirty && "有未保存的更改"].filter(Boolean).join("，");
  return (
    <button
      type="button"
      className={"set-" + section + (chosen ? " chosen" : "")}
      aria-pressed={chosen}
      aria-description={notes || undefined}
      title={notes || undefined}
      onClick={onPick}
    >
      <span className="settings-badge" aria-hidden="true">
        <Icon name={info.icon} size={14} />
      </span>
      <span className="settings-tab-name">{info.name}</span>
      <Marks dirty={dirty} alert={alert} />
    </button>
  );
}

function SectionNav({
  label,
  current,
  dirty,
  alerts,
  onPick,
}: {
  label: string;
  current: SectionKey;
  dirty: Set<SectionKey>;
  alerts: Set<SectionKey>;
  onPick: (section: SectionKey) => void;
}) {
  return (
    <nav className="settings-tabs" aria-label={label}>
      {GROUPS.map((group) => (
        <div className="settings-tab-group" key={group.name}>
          <h3 className="settings-group-name">{group.name}</h3>
          {group.sections.map((key) => (
            <SectionButton
              key={key}
              section={key}
              chosen={current === key}
              dirty={dirty.has(key)}
              alert={alerts.has(key)}
              onPick={() => onPick(key)}
            />
          ))}
        </div>
      ))}
    </nav>
  );
}

/** 底部保存栏的「查看更改」：按分区列出改了哪些项，点一项跳过去。 */
function ChangeList({ keys, onPick }: { keys: string[]; onPick: (key: string) => void }) {
  const rows = GROUPS.flatMap((g) => g.sections)
    .map((s) => [s, keys.filter((k) => FIELDS[k]?.section === s)] as const)
    .filter(([, list]) => list.length);
  return (
    <div className="settings-changes" id="settings-changes">
      {rows.map(([section, list]) => (
        <div key={section}>
          <strong>{SECTIONS[section].name}</strong>
          <ul>
            {list.map((key) => (
              <li key={key}>
                <button type="button" className="textbtn" onClick={() => onPick(key)}>
                  {fieldLabel(key)}
                </button>
              </li>
            ))}
          </ul>
        </div>
      ))}
    </div>
  );
}

type Failure = { message: string; spot: ErrorSpot | null };

function SettingsForm({
  initial,
  accountEnabled,
  search,
}: {
  initial: SettingsView;
  accountEnabled: boolean;
  search: string;
}) {
  const [saved, setSaved] = useState(initial);
  // 表单按字段名读写：draft 是所有分区还没保存的改动（含海报墙更新间隔和 OpenList 连接）。
  const savedFields: Readonly<Record<string, unknown>> = saved;
  const [draft, setDraft] = useState<Data>({});
  const draftRef = useRef(draft);
  draftRef.current = draft;
  const [saving, setSaving] = useState(false);
  const [result, setResult] = useState("");
  const [failure, setFailure] = useState<Failure | null>(null);
  const [invalid, setInvalid] = useState<Form["invalid"]>(null);
  const [showChanges, setShowChanges] = useState(false);

  // 地址是唯一的来源：#/settings?section=<分区>&panel=<卡片>，换分区只改地址，表单不卸载。
  const query = new URLSearchParams(search);
  const { section, panel } = resolveSpot(query.get("section"), query.get("panel"));
  const [naming, setNaming] = useState<Record<NamingKind, boolean>>(() => {
    const open = section === "library" && panel === "naming";
    return { tv: open, movie: open };
  });
  const [seenSearch, setSeenSearch] = useState(search);
  if (seenSearch !== search) {
    setSeenSearch(search);
    if (section === "library" && panel === "naming") setNaming({ tv: true, movie: true });
  }

  // ---- 各模块的状态：侧栏异常标记和各分区共用，切换分区不重读。
  const [plexTick, setPlexTick] = useState(0);
  const [plexRevision, setPlexRevision] = useState(0);
  const plexLoad = useLoad<PlexState>("/plex/status", plexTick);
  useEffect(() => {
    if (!plexLoad.data?.syncing) return;
    return pollTimeout(() => setPlexTick((n) => n + 1), 1200);
  }, [plexLoad.data]);

  const [bangumiTick, setBangumiTick] = useState(0);
  const bangumiLoad = useLoad("/bangumi/status", bangumiTick);
  useEffect(() => {
    if (!bangumiLoad.data?.syncing) return;
    return pollTimeout(() => setBangumiTick((n) => n + 1), 1500);
  }, [bangumiLoad.data]);
  // 后台同步完成后收藏数会变，海报墙也要跟着重新标。
  const synced = bangumiLoad.data?.synced || 0;
  useEffect(() => {
    if (synced) window.dispatchEvent(new Event("hoshi:bangumi-changed"));
  }, [synced]);

  const catalog = useCatalogRefresh();

  const live = saved.mode === "live";
  const [openlist, setOpenlist] = useState<{ data: Data | null; error: string; loading: boolean }>({
    data: null,
    error: "",
    loading: live,
  });
  const loadOpenlist = useCallback(async () => {
    if (!live) return;
    setOpenlist((old) => ({ ...old, loading: true }));
    try {
      const data = await api("/openlist");
      setOpenlist({ data, error: "", loading: false });
    } catch (e) {
      setOpenlist((old) => ({ ...old, error: (e as Error).message, loading: false }));
    }
  }, [live]);
  useEffect(() => {
    void loadOpenlist();
  }, [loadOpenlist]);

  // ---- 读写草稿
  function savedValue(key: string): unknown {
    if (key === CATALOG_DAYS) return catalog.status?.interval_days;
    if (key === "openlist_url") return openlist.data?.url ?? "";
    if (key === "openlist_folder") return openlist.data?.folder ?? "/115/AnimeBD";
    if (key === "openlist_token") return "";
    return savedFields[key];
  }
  const value = (key: string) => draft[key] ?? savedValue(key) ?? "";
  const boolValue = (key: string) => Boolean(draft[key] ?? savedFields[key]);
  const secrets = new Set([...Object.keys(saved.configured ?? {}), "openlist_token"]);

  // ---- 连接测试：每项服务各自的结果，只在影响它的字段（或代理）改动时失效。
  const [results, setResults] = useState<Record<string, TestResult>>({});
  const [running, setRunning] = useState<Record<string, true>>({});
  const controllers = useRef(new Map<string, AbortController>());
  useEffect(() => {
    const pending = controllers.current;
    return () => pending.forEach((c) => c.abort());
  }, []);

  function invalidate(keys: string[]) {
    const hit = (service: string) => testFields(service).some((k) => keys.includes(k));
    for (const [service, controller] of controllers.current)
      if (hit(service)) {
        controller.abort();
        controllers.current.delete(service);
      }
    setRunning((old) => without(old, hit));
    setResults((old) => without(old, hit));
  }

  async function runProbe(service: string, send: Probe, timeoutMs: number, timeoutText: string) {
    controllers.current.get(service)?.abort();
    const controller = new AbortController();
    controllers.current.set(service, controller);
    setRunning((old) => ({ ...old, [service]: true }));
    setResults((old) => without(old, (s) => s === service));
    const fields = testFields(service);
    const changes = Object.fromEntries(
      Object.entries(draftRef.current)
        .filter(([k]) => fields.includes(k))
        .map(([k, v]) => [k, v ?? ""]),
    );
    const draftBased = Object.keys(changes).length > 0;
    const timer = window.setTimeout(() => controller.abort(), timeoutMs);
    let outcome: TestResult;
    try {
      outcome = { ...(await send(changes, controller.signal)), draft: draftBased };
    } catch (error) {
      outcome = {
        ok: false,
        text: controller.signal.aborted ? timeoutText : (error as Error).message,
        draft: draftBased,
      };
    } finally {
      clearTimeout(timer);
    }
    // 测试途中改了相关字段（或又点了一次）：这次的结果已经作废。
    if (controllers.current.get(service) !== controller) return;
    controllers.current.delete(service);
    setRunning((old) => without(old, (s) => s === service));
    setResults((old) => ({ ...old, [service]: outcome }));
  }

  function probe(service: string, confirm = false) {
    void runProbe(
      service,
      async (changes, signal) => {
        const body: ConnectionTest = { service, draft: changes, ...(confirm ? { confirm } : {}) };
        const r = await api("/settings/test", "POST", body, signal);
        return { ok: !!r.ok, text: r.message, confirm: !!r.confirm };
      },
      24000,
      "连接超时，请检查地址或代理后重试",
    );
  }

  function touched(key: string) {
    setResult("");
    setFailure(null);
    setInvalid((old) => (old?.field === key ? null : old));
  }

  function edit(key: string, next: unknown) {
    // 换 OpenList 地址时清掉刚填的令牌；换 Plex 地址时旧服务器的媒体库规则作废。
    invalidate([key]);
    setDraft((prev) => {
      const out = { ...prev };
      const unchanged = secrets.has(key) ? next === "" : sameValue(next, savedValue(key));
      if (unchanged) delete out[key];
      else out[key] = next;
      if (key === "plex_url" && normalizeUrl(next) !== normalizeUrl(saved.plex_url))
        delete out.plex_section_tiers;
      if (key === "openlist_url") delete out.openlist_token;
      return out;
    });
    touched(key);
  }

  function discard(key: string) {
    invalidate([key]);
    setDraft((prev) => {
      if (!(key in prev)) return prev;
      const out = { ...prev };
      delete out[key];
      return out;
    });
    touched(key);
  }

  function blocked(action: ActionKey) {
    const keys = ACTION_DEPENDS[action].filter((k) => k in draft);
    if (!keys.length) return "";
    const names = keys.slice(0, 3).map(fieldLabel).join("、") + (keys.length > 3 ? " 等" : "");
    return `先保存「${names}」的更改`;
  }

  // ---- 定位：切到分区、展开折叠的卡片、滚动并聚焦到出错的输入框。
  const focusTarget = useRef<{ field?: string; index?: number } | null>(null);
  const [revealTick, setRevealTick] = useState(0);
  function reveal(spot: ErrorSpot) {
    if (spot.section === "library" && spot.panel === "naming") {
      const f = spot.field ?? "";
      setNaming((open) => ({
        tv: open.tv || !f.startsWith("movie_"),
        movie: open.movie || !f.startsWith("tv_"),
      }));
    }
    focusTarget.current = { field: spot.field, index: spot.index };
    const route = settingsRoute(spot.section, spot.panel);
    if (route !== "/settings?" + search) go(route);
    else setRevealTick((n) => n + 1);
  }
  useEffect(() => {
    const target = focusTarget.current;
    focusTarget.current = null;
    if (!panel && !target?.field) return;
    // 等新分区（或刚展开的命名区）画出来再滚动。
    const frame = requestAnimationFrame(() => {
      const input = target?.field ? findField(target.field, target.index) : null;
      const box = input ?? (panel ? document.getElementById("settings-panel-" + panel) : null);
      if (!box) return;
      box.scrollIntoView({ behavior: "smooth", block: input ? "center" : "start" });
      input?.focus({ preventScroll: true });
    });
    return () => cancelAnimationFrame(frame);
  }, [search, panel, revealTick]);

  // ---- 保存：按 /settings → /catalog-refresh → /openlist 的顺序提交改动过的部分，各自汇报。
  async function saveSettings(patchDraft: Data) {
    const patch: SettingsPatch = Object.fromEntries(
      Object.entries(patchDraft).map(([k, v]) => [k, v === null ? "" : v]),
    );
    const before = saved;
    const newValues = await api<SettingsView>("/settings", "PUT", patch);
    window.dispatchEvent(new Event("hoshi:settings-changed"));
    const resync = PLEX_RESYNC.some((k) => k in patch);
    if (resync || "plex_section_tiers" in patch) {
      window.dispatchEvent(new Event("plex-library-changed"));
      if (resync) {
        setPlexTick((n) => n + 1);
        setPlexRevision((n) => n + 1);
      }
    }
    if (Object.keys(patch).some((k) => k.startsWith("bangumi_"))) {
      window.dispatchEvent(new Event("hoshi:bangumi-changed"));
      setBangumiTick((n) => n + 1);
    }
    setSaved(newValues);
    const cleared = [
      ["qb_url", "qb_api_key", "qBittorrent"],
      ["prowlarr_url", "prowlarr_key", "Prowlarr"],
      ["plex_url", "plex_token", "Plex"],
    ].filter(
      ([url, key]) => url in patch && before.configured?.[key] && !newValues.configured?.[key],
    );
    return cleared.length
      ? `地址已更改，请重新填写 ${cleared.map((c) => c[2]).join("、")} 的密钥`
      : "";
  }

  async function saveCatalog(raw: unknown) {
    const days = Number(raw);
    if (!Number.isInteger(days) || days < 1 || days > 365)
      throw draftError("更新间隔需为 1 至 365 之间的整数天数", CATALOG_DAYS);
    catalog.setStatus(await api<CatalogRefreshStatus>("/catalog-refresh", "PUT", { days }));
    return "";
  }

  async function saveOpenlist(submitted: Data) {
    const data = openlist.data;
    const url = String(submitted.openlist_url ?? data?.url ?? "").trim();
    const folder = String(submitted.openlist_folder ?? data?.folder ?? "/115/AnimeBD").trim();
    const token = String(submitted.openlist_token ?? "");
    const canReuse = Boolean(data?.connected) && url.replace(/\/+$/, "") === data?.url;
    if (!url) throw draftError("请填写 OpenList 地址", "openlist_url");
    if (!folder) throw draftError("请填写 115 保存目录", "openlist_folder");
    if (!canReuse && !token.trim())
      throw draftError(
        data?.connected ? "更换 OpenList 地址后需要重新填写令牌" : "请填写 OpenList 令牌",
        "openlist_token",
      );
    await api("/openlist", "PUT", { url, folder, token });
    await loadOpenlist();
    return "";
  }

  async function save() {
    if (saving) return;
    const submitted = { ...draftRef.current };
    const settingsKeys = Object.keys(submitted).filter((k) => !EXTRA_KEYS.has(k));
    const openKeys = OPENLIST_KEYS.filter((k) => k in submitted);
    const parts: { keys: string[]; label: string; run: () => Promise<string> }[] = [];
    if (settingsKeys.length)
      parts.push({
        keys: settingsKeys,
        label: "主设置",
        run: () => saveSettings(Object.fromEntries(settingsKeys.map((k) => [k, submitted[k]]))),
      });
    if (CATALOG_DAYS in submitted)
      parts.push({
        keys: [CATALOG_DAYS],
        label: "海报墙更新间隔",
        run: () => saveCatalog(submitted[CATALOG_DAYS]),
      });
    if (openKeys.length)
      parts.push({ keys: openKeys, label: "OpenList 连接", run: () => saveOpenlist(submitted) });
    setSaving(true);
    setFailure(null);
    setInvalid(null);
    setResult("");
    setShowChanges(false);
    const done = new Set<string>();
    const savedParts: string[] = [];
    const failures: { label: string; message: string; spot: ErrorSpot | null }[] = [];
    let warning = "";
    for (const part of parts) {
      try {
        warning = (await part.run()) || warning;
        part.keys.forEach((k) => done.add(k));
        savedParts.push(part.label);
      } catch (error) {
        // 后端没指明字段时，只改了一项就是它；改了好几项就只报错，不乱定位。
        const only = part.keys.length === 1 ? part.keys[0] : "";
        const fallback = only && FIELDS[only] ? { ...FIELDS[only], field: only } : undefined;
        failures.push({
          label: part.label,
          message: (error as Error).message,
          spot: locateError(error, fallback),
        });
      }
    }
    // 只清掉已保存的部分；提交途中又改过的字段留在草稿里，不被旧响应覆盖。
    const remaining: Data = {};
    for (const [k, v] of Object.entries(draftRef.current))
      if (!done.has(k) || !Object.is(v, submitted[k])) remaining[k] = v;
    setDraft((prev) => {
      const out: Data = {};
      for (const [k, v] of Object.entries(prev))
        if (!done.has(k) || !Object.is(v, submitted[k])) out[k] = v;
      return out;
    });
    // 测试时用的草稿已经保存：结果不再标「基于未保存更改」。
    setResults((old) =>
      Object.fromEntries(
        Object.entries(old).map(([s, r]) => [
          s,
          r.draft && !testFields(s).some((k) => k in remaining) ? { ...r, draft: false } : r,
        ]),
      ),
    );
    setSaving(false);
    if (!failures.length) {
      setResult(warning ? "设置已保存。" + warning : "设置已保存");
      return;
    }
    const message =
      parts.length === 1
        ? failures[0].message
        : [
            savedParts.length ? "已保存" + savedParts.join("、") : "",
            ...failures.map((f) => `${f.label}未保存：${f.message}`),
            warning,
          ]
            .filter(Boolean)
            .join("；");
    const first = failures.find((f) => f.spot)?.spot ?? null;
    setFailure({ message, spot: first });
    if (first) {
      if (first.field)
        setInvalid({
          field: first.field,
          index: first.index,
          message: failures.find((f) => f.spot === first)!.message,
        });
      reveal(first);
    }
  }

  function undo() {
    invalidate(Object.keys(draft));
    setDraft({});
    setFailure(null);
    setInvalid(null);
    setShowChanges(false);
    setResult("更改已撤销");
  }

  // ---- 离开设置页前确认：关闭或刷新页面、点主导航和页内链接、浏览器后退。
  const count = Object.keys(draft).length;
  const dirty = count > 0;
  const countRef = useRef(count);
  countRef.current = count;
  useEffect(
    () =>
      guardLeave({
        stays: (route) =>
          countRef.current === 0 || route === "/settings" || route.startsWith("/settings?"),
        message: () => `设置里还有 ${countRef.current} 项更改没有保存，离开后会丢失。确定离开吗？`,
      }),
    [],
  );
  useEffect(() => {
    if (!dirty) return;
    const warn = (event: BeforeUnloadEvent) => {
      event.preventDefault();
      event.returnValue = "";
    };
    addEventListener("beforeunload", warn);
    return () => removeEventListener("beforeunload", warn);
  }, [dirty]);

  useEffect(() => {
    // 提示保留到下一次编辑：要求重填密钥的那句不自动消失。
    if (!result || result.includes("请重新填写")) return;
    const timer = setTimeout(() => setResult(""), 6000);
    return () => clearTimeout(timer);
  }, [result]);

  // ---- 侧栏标记
  const dirtySections = new Set(
    Object.keys(draft)
      .map((k) => FIELDS[k]?.section)
      .filter((s): s is SectionKey => Boolean(s)),
  );
  const alertSections = new Set<SectionKey>();
  if (saved.plex_url && plexLoad.data?.state === "error") alertSections.add("plex");
  if (bangumiLoad.data?.error || catalog.error || catalog.status?.error) alertSections.add("bangumi");
  for (const [service, r] of Object.entries(results))
    if (!r.ok && SERVICE_SECTION[service]) alertSections.add(SERVICE_SECTION[service]);

  const drawer = useRef<HTMLDialogElement>(null);
  function pick(key: SectionKey) {
    drawer.current?.close();
    if (key === section && !panel) window.scrollTo({ top: 0, behavior: "smooth" });
    else go(settingsRoute(key));
  }

  const form: Form = {
    saved,
    draft,
    value,
    boolValue,
    edit,
    discard,
    saving,
    invalid,
    result: (service) => results[service],
    testing: (service) => Boolean(running[service]),
    probe,
    runProbe: (...args) => void runProbe(...args),
    blocked,
    plex: {
      data: plexLoad.data,
      error: plexLoad.error,
      refresh: () => setPlexTick((n) => n + 1),
      revision: plexRevision,
    },
    bangumi: {
      data: bangumiLoad.data,
      error: bangumiLoad.error,
      refresh: () => setBangumiTick((n) => n + 1),
    },
    catalog,
    openlist: { ...openlist, refresh: loadOpenlist },
    naming: {
      open: naming,
      toggle: (kind) => setNaming((open) => ({ ...open, [kind]: !open[kind] })),
    },
  };
  const info = SECTIONS[section];
  const groupName = GROUPS.find((g) => g.sections.includes(section))?.name ?? "";
  const View = section === "account" ? null : VIEWS[section];
  const changedSections = [...dirtySections].map((s) => SECTIONS[s].name);
  return (
    <>
      <div className="settings-page settings-layout">
        <aside className="settings-side">
          <Frame title="设置" />
          <SectionNav
            label="设置分类"
            current={section}
            dirty={dirtySections}
            alerts={alertSections}
            onPick={pick}
          />
        </aside>
        <div className="settings-body">
          <div className="settings-picker">
            <button
              type="button"
              className={"settings-picker-button set-" + section}
              aria-haspopup="dialog"
              aria-label={"切换设置分区，当前：" + info.name}
              onClick={() => drawer.current?.showModal()}
            >
              <span className="settings-badge" aria-hidden="true">
                <Icon name={info.icon} size={14} />
              </span>
              <span className="settings-picker-text">
                <small>{groupName}</small>
                <strong>{info.name}</strong>
              </span>
              <Marks dirty={dirty} alert={alertSections.size > 0} />
              <Icon name="down" size={16} />
            </button>
          </div>
          <header className="settings-section-head">
            <h2>
              {info.name}
              <small>{info.about}</small>
            </h2>
          </header>
          {View ? (
            <View form={form} />
          ) : (
            <div id="settings-panel-password" data-panel="password">
              <AccountSettings enabled={accountEnabled} />
            </div>
          )}
        </div>
      </div>
      <dialog
        ref={drawer}
        className="settings-drawer"
        aria-label="设置分区"
        onClick={(e) => {
          if (e.target === e.currentTarget) drawer.current?.close();
        }}
      >
        <div className="settings-drawer-body">
          <div className="settings-drawer-head">
            <strong>设置分区</strong>
            <button
              type="button"
              className="quiet"
              aria-label="关闭"
              onClick={() => drawer.current?.close()}
            >
              <Icon name="close" size={16} />
            </button>
          </div>
          <SectionNav
            label="设置分区"
            current={section}
            dirty={dirtySections}
            alerts={alertSections}
            onPick={pick}
          />
        </div>
      </dialog>
      {dirty ? (
        <>
          <div className="dock-spacer settings-spacer" />
          <div className="dock settings-dock" role="group" aria-label="未保存的更改">
            {showChanges && (
              <ChangeList
                keys={Object.keys(draft)}
                onPick={(key) => {
                  setShowChanges(false);
                  reveal({ ...FIELDS[key], field: key });
                }}
              />
            )}
            <div className="settings-dock-text">
              {failure ? (
                <span className="probe-failed" role="alert">
                  {failure.message}
                </span>
              ) : (
                <span>
                  <b>{count} 项更改未保存</b>
                  <small>{changedSections.join("、")}</small>
                </span>
              )}
            </div>
            <div className="settings-dock-actions">
              {failure?.spot && (
                <button type="button" className="quiet" onClick={() => reveal(failure.spot!)}>
                  定位出错项
                </button>
              )}
              <button
                type="button"
                className="quiet"
                aria-expanded={showChanges}
                aria-controls="settings-changes"
                onClick={() => setShowChanges((v) => !v)}
              >
                查看更改
              </button>
              <button type="button" className="quiet" disabled={saving} onClick={undo}>
                撤销更改
              </button>
              <button type="button" className="primary" disabled={saving} onClick={() => void save()}>
                {saving ? "保存中…" : "保存设置"}
              </button>
            </div>
          </div>
        </>
      ) : (
        result && (
          <div
            className={"toast notice notice-" + (result.includes("请重新填写") ? "warn" : "ok")}
            role="status"
          >
            <Icon name={result.includes("请重新填写") ? "alert" : "check"} size={16} />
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

export default function Settings({
  accountEnabled,
  search = "",
}: {
  accountEnabled: boolean;
  search?: string;
}) {
  const { data, error } = useLoad<SettingsView>("/settings");
  return data ? (
    <SettingsForm initial={data} accountEnabled={accountEnabled} search={search} />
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
