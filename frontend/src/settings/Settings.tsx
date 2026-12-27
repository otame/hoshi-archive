import { ReactNode, useRef, useState } from "react";
import "./settings.css";
import AccessTokens from "./AccessTokens";
import AccountSettings from "./AccountSettings";
import { Frame, Notice } from "../components/ui";
import { Data } from "../api/client";
import { useLoad } from "../api/load";
import { go } from "../lib/navigation";
import {
  ActionKey,
  ACTION_DEPENDS,
  CATALOG_DAYS,
  DRIVES,
  driveNames,
  fieldLabel,
  FIELDS,
  sameValue,
  SectionKey,
  SECTIONS,
  settingsRoute,
} from "./settingsModel";
import { Form, normalizeUrl } from "./fields";
import { BangumiSection } from "./sections/BangumiSection";
import { DownloadSection } from "./sections/DownloadSection";
import { LibrarySection } from "./sections/LibrarySection";
import { MetadataSection } from "./sections/MetadataSection";
import { PlexSection } from "./sections/PlexSection";
import { ProxySection } from "./sections/ProxySection";
import { ReleaseSection } from "./sections/ReleaseSection";
import { SystemSection } from "./sections/SystemSection";
import { TrackingSection } from "./sections/TrackingSection";
import type { Settings as SettingsView } from "../api/types";
import { ResultToast, SaveDock } from "./SaveDock";
import { SectionDrawer, SectionPicker } from "./SectionDrawer";
import { SectionNav } from "./SectionNav";
import { useConnectionTests } from "./useConnectionTests";
import { useLeaveGuard } from "./useLeaveGuard";
import { useModuleStatus } from "./useModuleStatus";
import { useSettingsSave } from "./useSettingsSave";
import { useSettingsSpot } from "./useSettingsSpot";

const VIEWS: Record<Exclude<SectionKey, "account">, (props: { form: Form }) => ReactNode> = {
  metadata: MetadataSection,
  download: DownloadSection,
  library: LibrarySection,
  plex: PlexSection,
  bangumi: BangumiSection,
  tracking: TrackingSection,
  release: ReleaseSection,
  proxy: ProxySection,
  system: SystemSection,
};

// 测试失败时在侧栏哪个分区标出异常。
const SERVICE_SECTION: Record<string, SectionKey> = {
  tmdb: "metadata",
  tvdb: "metadata",
  qb: "download",
  openlist: "download",
  baidu: "download",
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

  const live = saved.mode === "live";
  const modules = useModuleStatus(live);
  const {
    plexLoad,
    plexRevision,
    setPlexTick,
    bangumiLoad,
    setBangumiTick,
    catalog,
    drives,
  } = modules;
  const tests = useConnectionTests(draftRef);
  const { results, running, invalidate, runProbe, probe } = tests;
  const { section, panel, naming, setNaming, reveal } = useSettingsSpot(search);
  const count = Object.keys(draft).length;
  const dirty = count > 0;
  useLeaveGuard(count);
  const {
    saving,
    submitting,
    result,
    setResult,
    failure,
    invalid,
    showChanges,
    setShowChanges,
    touched,
    save,
    undo,
  } = useSettingsSave({ saved, savedValue, setSaved, draft, draftRef, setDraft, modules, tests, reveal });

  // ---- 读写草稿
  function savedValue(key: string): unknown {
    if (key === CATALOG_DAYS) return catalog.status?.interval_days;
    for (const id of driveNames) {
      if (key === id + "_url") return drives[id].data?.url ?? "";
      if (key === id + "_folder") return drives[id].data?.folder ?? DRIVES[id].folder;
      if (key === id + "_token") return "";
    }
    return savedFields[key];
  }
  const value = (key: string) => draft[key] ?? savedValue(key) ?? "";
  const boolValue = (key: string) => Boolean(draft[key] ?? savedFields[key]);
  const secrets = new Set([...Object.keys(saved.configured ?? {}), ...driveNames.map(id => id + "_token")]);

  function edit(key: string, next: unknown) {
    // 换 OpenList 地址时清掉刚填的令牌；换 Plex 地址时旧服务器的媒体库规则作废。
    invalidate([key]);
    setDraft((prev) => {
      const out = { ...prev };
      const unchanged = secrets.has(key) ? next === "" : sameValue(next, savedValue(key));
      // 请求完成前，改回旧值也是一次编辑。等知道提交是否成功后再与基准比较。
      if (unchanged && !(submitting && key in submitting)) delete out[key];
      else out[key] = next;
      if (key === "plex_url" && normalizeUrl(next) !== normalizeUrl(saved.plex_url))
        delete out.plex_section_tiers;
      for (const id of driveNames) if (key === id + "_url") delete out[id + "_token"];
      // 保种只使用当前选择的阈值，隐藏的输入（包括未填完的数字）不随草稿提交。
      if (key === "u2_retention") {
        if (next !== "ratio") delete out.u2_seed_ratio;
        if (next !== "hours") delete out.u2_seed_hours;
      }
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

  // ---- 侧栏标记
  const dirtySections = new Set(
    Object.keys(draft)
      .map((k) => FIELDS[k]?.section)
      .filter((s): s is SectionKey => Boolean(s)),
  );
  const alertSections = new Set<SectionKey>();
  if (driveNames.some(id => drives[id].error || (drives[id].data?.managed && !drives[id].data?.connected)))
    alertSections.add("download");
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
    drives,
    naming: {
      open: naming,
      toggle: (kind) => setNaming((open) => ({ ...open, [kind]: !open[kind] })),
    },
  };
  const info = SECTIONS[section];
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
          <SectionPicker
            section={section}
            dirty={dirty}
            alertSections={alertSections}
            drawer={drawer}
          />
          <header className="settings-section-head">
            <h2>
              {info.name}
              <small>{info.about}</small>
            </h2>
          </header>
          {View ? (
            <View form={form} />
          ) : (
            <>
              <div id="settings-panel-password" data-panel="password">
                <AccountSettings enabled={accountEnabled} />
              </div>
              <AccessTokens enabled={accountEnabled} />
            </>
          )}
        </div>
      </div>
      <SectionDrawer
        drawer={drawer}
        section={section}
        dirtySections={dirtySections}
        alertSections={alertSections}
        pick={pick}
      />
      {dirty ? (
        <SaveDock
          draft={draft}
          count={count}
          changedSections={changedSections}
          failure={failure}
          saving={saving}
          showChanges={showChanges}
          setShowChanges={setShowChanges}
          reveal={reveal}
          save={save}
          undo={undo}
        />
      ) : (
        result && <ResultToast result={result} setResult={setResult} />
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
