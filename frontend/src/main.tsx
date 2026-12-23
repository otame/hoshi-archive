// 层叠顺序由 style.css 开头的 @layer 声明决定，不再取决于样式表的引入或加载先后
// （分包页面的样式晚到也一样）。它仍放在最前：各层的先后按第一次出现算，这条声明要最先出现。
import "./styles/style.css";
import React, { Suspense, useEffect, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
// 这四行的先后决定首页那份样式表里各页样式的先后（同一层内后写的规则胜出），调换前先比对构建出的 CSS。
import { WorkPage } from "./work/WorkPage";
import { Subject } from "./work/Subject";
import { Wall } from "./home/Wall";
import { SearchBar, SearchResults } from "./home/Search";
import { DetailPlaceholder } from "./work/artwork";
import { SessionGate } from "./login/Login";
import { Icon, IconName } from "./components/icons";
import { LogoMark } from "./components/LogoMark";
import { StarTrails } from "./components/StarTrails";
import { Spotlight } from "./home/Spotlight";
import { Theme, useTheme } from "./lib/theme";
import { Back, Frame, Notice } from "./components/ui";
import { prefetch, useLoad } from "./api/load";
import { mayLeave } from "./lib/navigation";
import { trackTouchInput } from "./lib/pointer";
import type { NavBadges, Settings as SettingsView } from "./api/types";
import { usePollTick } from "./lib/polling";
import { useUpdates, versionSeen } from "./lib/updates";
import { UpdateWatch } from "./components/UpdateWatch";
import { ChunkLoadError, lazyModule, preloadWhenIdle, reloadOnce } from "./lib/lazy";
import "./styles/quiet.css";
// 调色与收尾效果在 starlight 层，按 @layer 声明压过各页样式，与引入先后无关。
import "./styles/starlight.css";
import "./components/update-watch.css";

// 首页首屏用不到的页面按页面分包：打开时才下载，首屏之后也会趁空闲提前下好。
const trackingModule = lazyModule(() => import("./tracking/Tracking"));
const collectionsModule = lazyModule(() => import("./collections/collections"));
const activityModule = lazyModule(() => import("./activity/Activity"));
const settingsModule = lazyModule(() => import("./settings/Settings"));
const Tracking = trackingModule.page((m) => m.default);
const Collections = collectionsModule.page((m) => m.Collections);
const Collection = collectionsModule.page((m) => m.Collection);
const Activity = activityModule.page((m) => m.default);
const Settings = settingsModule.page((m) => m.default);
// 路由名 → 分包模块与它的页面标题（代码下载时占位用）。路由名来自地址栏，可以是任意文本，
// 所以用 Map：普通对象会把 constructor、__proto__ 这类继承来的属性当成路由查出来。
const lazyRoutes = new Map<string, { preload: () => Promise<void>; title: string }>([
  ["tracking", { preload: trackingModule.preload, title: "订阅" }],
  ["collections", { preload: collectionsModule.preload, title: "片库" }],
  ["activity", { preload: activityModule.preload, title: "活动日志" }],
  ["settings", { preload: settingsModule.preload, title: "设置" }],
]);

// 日志、设置两页在窄屏把标题的上边距收成 0（activity.css、settings.css 里 max-width: 899px 的规则），
// 那两份样式随分包一起到。占位时先补上同一条规则，放在同一层，代码到了标题不跳。
const placeholderCss =
  "@layer pages { @media (max-width: 899px) {" +
  " .view-activity > .pagehead, .view-settings > .pagehead { margin-top: 0; } } }";

// 页面代码下载时的占位与页面自己读取数据时一样：标题加一条「正在读取…」，代码到了标题不动。
function PageLoading({ title }: { title?: string }) {
  return (
    <>
      {title && <Frame title={title} />}
      <Notice>正在读取…</Notice>
      {title && <style>{placeholderCss}</style>}
    </>
  );
}

class ErrorBoundary extends React.Component<
  { children: React.ReactNode },
  { error: Error | null; reloading: boolean }
> {
  state: { error: Error | null; reloading: boolean } = { error: null, reloading: false };
  static getDerivedStateFromError(error: Error) {
    return { error };
  }
  componentDidCatch(error: Error) {
    // 应用更新后旧页面要的分包已经不在了：自动刷新一次，换成新版本。
    if (error instanceof ChunkLoadError && reloadOnce()) this.setState({ reloading: true });
  }
  render() {
    const { error, reloading } = this.state;
    if (error) {
      const stale = error instanceof ChunkLoadError;
      return (
        <main className="workspace-content" style={{ maxWidth: 640, margin: "48px auto", padding: 24 }}>
          {stale ? (
            <Notice tone="warn">
              {reloading ? "页面已更新，正在刷新…" : "页面已更新，请刷新后继续。"}
            </Notice>
          ) : (
            <Notice tone="error">页面渲染出现意外错误：{error.message || "未知错误"}</Notice>
          )}
          {!reloading && (
            <div className="actions" style={{ marginTop: 14 }}>
              <button
                className="primary"
                onClick={() => {
                  this.setState({ error: null });
                  location.reload();
                }}
              >
                {stale ? "刷新页面" : "重新加载页面"}
              </button>
              <button
                onClick={() => {
                  this.setState({ error: null });
                  location.hash = "/wall";
                }}
              >
                返回首页
              </button>
            </div>
          )}
        </main>
      );
    }
    return this.props.children;
  }
}

const navItems: { route: string; label: string; icon: IconName }[] = [
  { route: "wall", label: "首页", icon: "home" },
  { route: "tracking", label: "订阅", icon: "download" },
  { route: "collections", label: "片库", icon: "box" },
  { route: "activity", label: "日志", icon: "log" },
  { route: "settings", label: "设置", icon: "settings" },
];

// 停在导航上、按下或聚焦时，先把那一页的代码和它最重的数据取回来：点下去就能画。
// 两页都用 keep 接着用这次取回来的结果。同一页几秒内只取一次。
const navData: Record<string, string> = {
  collections: "/collections",
  tracking: "/tracking/dashboard",
};
const navWarmed = new Map<string, number>();
function warmNav(route: string) {
  lazyRoutes.get(route)?.preload();
  const path = navData[route];
  if (!path || Date.now() - (navWarmed.get(path) || 0) < 8000) return;
  navWarmed.set(path, Date.now());
  prefetch(path);
}

const themes: { value: Theme; label: string; icon: IconName }[] = [
  { value: "auto", label: "配色跟随系统", icon: "screen" },
  { value: "light", label: "浅色配色", icon: "sun" },
  { value: "dark", label: "深色配色", icon: "moon" },
];

function ThemeSwitch() {
  const [theme, setTheme] = useTheme();
  return (
    <div className="theme-switch" role="group" aria-label="界面配色">
      {themes.map(({ value, label, icon }) => (
        <button
          key={value}
          type="button"
          aria-label={label}
          title={label}
          aria-pressed={theme === value}
          onClick={() => setTheme(value)}
        >
          <Icon name={icon} size={16} />
        </button>
      ))}
    </div>
  );
}

function ShellLinks({ onLogout }: { onLogout?: () => Promise<void> }) {
  const available = useUpdates().status?.available;
  return (
    <>
      <ThemeSwitch />
      {available && (
        <a href="#/settings?section=system">
          <Icon name="refresh" />
          <span>新版本 {available.version}</span>
        </a>
      )}
      <a href="/licenses.html" target="_blank" rel="noreferrer">
        <Icon name="info" />
        <span>数据来源</span>
      </a>
      {onLogout && (
        <button type="button" onClick={() => void onLogout()}>
          <Icon name="logout" />
          <span>退出登录</span>
        </button>
      )}
    </>
  );
}

function TopMenu({ onLogout }: { onLogout?: () => Promise<void> }) {
  const menu = useRef<HTMLDetailsElement>(null);
  useEffect(() => {
    const close = (event: Event) => {
      const outside = !menu.current?.contains(event.target as Node);
      const escape = event instanceof KeyboardEvent && event.key === "Escape";
      if (menu.current && (event.type === "pointerdown" ? outside : escape))
        menu.current.open = false;
    };
    addEventListener("pointerdown", close);
    addEventListener("keydown", close);
    return () => {
      removeEventListener("pointerdown", close);
      removeEventListener("keydown", close);
    };
  }, []);
  return (
    <details className="topmenu" ref={menu}>
      <summary aria-label="更多">
        <Icon name="more" size={20} />
      </summary>
      <div className="topmenu-list">
        <ShellLinks onLogout={onLogout} />
      </div>
    </details>
  );
}

function useScrolled() {
  const [scrolled, setScrolled] = useState(false);
  useEffect(() => {
    const read = () => setScrolled(window.scrollY > 8);
    read();
    addEventListener("scroll", read, { passive: true });
    return () => removeEventListener("scroll", read);
  }, []);
  return scrolled;
}

// 滚动和角标轮询只更新各自的区域，避免带着当前页面一起重绘。
function TopBar({ children }: { children: React.ReactNode }) {
  const scrolled = useScrolled();
  return <header className={"topbar" + (scrolled ? " is-raised" : "")}>{children}</header>;
}

function Navigation({ active, badgeTick }: { active: string; badgeTick: number }) {
  const [changes, setChanges] = useState(0);
  useEffect(() => {
    const refresh = () => setChanges((n) => n + 1);
    window.addEventListener("hoshi:tracking-changed", refresh);
    return () => window.removeEventListener("hoshi:tracking-changed", refresh);
  }, []);
  const badgePoll = usePollTick(12000);
  const { data: navBadges } = useLoad<NavBadges>("/tracking/badges", badgeTick + badgePoll + changes);
  const fresh = useUpdates().status?.available?.version;
  const badgeCounts: Record<string, number> = {
    tracking: navBadges?.tracking_decisions || 0,
    collections: navBadges?.collections_issues || 0,
  };
  return (
    <nav aria-label="主导航">
      {navItems.map(({ route: k, label, icon }) => {
        const count = badgeCounts[k] || 0;
        // 有新版本时在「设置」上点一个小圆点，打开过「系统更新」就不再提示这个版本。
        const news = k === "settings" && fresh && !versionSeen(fresh);
        return (
          <a
            key={k}
            className={active === k ? "selected" : ""}
            href={"#/" + k}
            aria-current={active === k ? "page" : undefined}
            aria-label={label}
            aria-description={news ? "有新版本" : undefined}
            title={news ? `${label}（有新版本 ${fresh}）` : label}
            onPointerEnter={() => warmNav(k)}
            onPointerDown={() => warmNav(k)}
            onFocus={() => warmNav(k)}
          >
            <Icon name={icon} size={20} />
            <span>{label}</span>
            {news && <i className="nav-badge nav-dot" aria-hidden="true" />}
            {count > 0 && (
              <i
                className={
                  "nav-badge " +
                  (k === "tracking" ? "nav-badge-decision" : "nav-badge-issue")
                }
                aria-hidden="true"
              >
                {count > 99 ? "99+" : count}
              </i>
            )}
          </a>
        );
      })}
    </nav>
  );
}

function App({ onLogout }: { onLogout?: () => Promise<void> }) {
  const [route, setRoute] = useState(location.hash.slice(1) || "/wall");
  const [badgeTick, setBadgeTick] = useState(0);
  const shown = useRef(route);
  useEffect(() => {
    const h = () => {
      const next = location.hash.slice(1) || "/wall";
      // 设置页有未保存的更改、用户选择留下：地址栏改回原页，不再触发 hashchange。
      if (!mayLeave(next)) {
        history.replaceState(history.state, "", "#" + shown.current);
        return;
      }
      if (next.split("?")[0] !== shown.current.split("?")[0]) setBadgeTick((n) => n + 1);
      shown.current = next;
      setRoute(next);
      window.scrollTo(0, 0);
    };
    // 点页内链接时先问，用户选择留下就不跳，免得历史记录里多出一条。
    const click = (event: MouseEvent) => {
      if (event.defaultPrevented || event.button !== 0) return;
      if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      const link = (event.target as Element | null)?.closest?.("a[href^='#/']");
      if (!link || link.getAttribute("target")) return;
      if (!mayLeave(link.getAttribute("href")!.slice(1))) event.preventDefault();
    };
    addEventListener("hashchange", h);
    document.addEventListener("click", click, true);
    return () => {
      removeEventListener("hashchange", h);
      document.removeEventListener("click", click, true);
    };
  }, []);
  const [path, search = ""] = route.split("?"),
    parts = path.split("/"),
    tab = parts[1],
    id = parts[2];
  const [settingsTick, setSettingsTick] = useState(0);
  const {
    data: settings,
    replace: replaceSettings,
    error: settingsError,
    loading: settingsLoading,
  } = useLoad<SettingsView>("/settings", settingsTick);
  useEffect(() => {
    const refresh = (event: Event) => {
      if (event instanceof CustomEvent && event.detail) replaceSettings(event.detail);
      else setSettingsTick((n) => n + 1);
    };
    window.addEventListener("hoshi:settings-changed", refresh);
    return () => {
      window.removeEventListener("hoshi:settings-changed", refresh);
    };
  }, [replaceSettings]);
  // 外壳画出来以后，趁空闲把分包页面先下好，在慢速 NAS 上切页面也不用等。
  useEffect(() => preloadWhenIdle([...lazyRoutes.values()].map((r) => r.preload)), []);
  const preferred = settings?.default_provider || "tmdb";
  const active = !tab || ["subjects", "work", "search"].includes(tab) ? "wall" : tab;
  const home = !tab || tab === "wall" || tab === "search";
  const query = home && new URLSearchParams(search).has("q") ? search : "";
  const validWork = Boolean(parts[2] && parts[3] && parts[4]);
  // 条目页认出作品后会原地换成作品页（?subject=）：仍算同一页，不重播入场动画。
  const linkedSubject = tab === "work" ? new URLSearchParams(search).get("subject") : null;
  const pageKey =
    tab === "subjects" && id
      ? "subject:" + id
      : linkedSubject
        ? "subject:" + linkedSubject
        : path;
  return (
    <div className="workspace-shell">
      <StarTrails />
      <UpdateWatch />
      <aside className="sidebar" aria-label="应用导航">
        <a className="brand" href="#/wall" aria-label="星轨片库首页">
          <LogoMark className="brand-mark" />
          <span className="brand-name">
            <b>星轨片库</b>
            <small>HOSHI ARCHIVE</small>
          </span>
        </a>
        <Navigation active={active} badgeTick={badgeTick} />
        <div className="sidebar-foot">
          <ShellLinks onLogout={onLogout} />
        </div>
      </aside>
      <div className="workspace-main">
        <TopBar>
          <a className="topbar-brand" href="#/wall" aria-label="星轨片库">
            <LogoMark />
          </a>
          <SearchBar
            key={home ? search : ""}
            provider={preferred}
            search={home ? search : ""}
          />
          <TopMenu key={path} onLogout={onLogout} />
        </TopBar>
        <main
          key={pageKey}
          className={"workspace-content view-" + tab}
          id="main-content"
        >
          <Suspense
            fallback={
              <PageLoading
                title={tab === "collections" && id ? undefined : lazyRoutes.get(tab)?.title}
              />
            }
          >
            {tab === "subjects" && (!settings || settingsLoading) ? (
              settingsError ? (
                <>
                  <Notice tone="error">{settingsError}</Notice>
                  <div className="actions">
                    <button onClick={() => setSettingsTick((n) => n + 1)}>
                      重试读取设置
                    </button>
                  </div>
                </>
              ) : (
                <DetailPlaceholder />
              )
            ) : query ? (
              <SearchResults key={query} search={query} />
            ) : tab === "subjects" ? (
              id ? (
                <Subject
                  key={path + search}
                  id={id}
                  provider={preferred}
                  review={new URLSearchParams(search).has("review")}
                />
              ) : (
                <>
                  <Back href="/wall">返回首页</Back>
                  <Notice tone="error">无效的条目链接</Notice>
                </>
              )
            ) : tab === "work" ? (
              validWork ? (
                <WorkPage
                  key={path + search}
                  provider={parts[2]}
                  kind={parts[3]}
                  id={parts[4]}
                  search={search}
                />
              ) : (
                <>
                  <Back href="/wall">返回首页</Back>
                  <Notice tone="error">无效的作品链接，请重新从首页或搜索进入。</Notice>
                </>
              )
            ) : tab === "tracking" ? (
              <Tracking />
            ) : tab === "collections" ? (
              id ? (
                // key：在片单页里换季是换了一张片单，展开的面板、确认框这些都从头来。
                <Collection
                  key={id}
                  id={id}
                  opening={new URLSearchParams(search).get("tab")}
                  record={new URLSearchParams(search).has("record")}
                />
              ) : (
                <Collections search={search} />
              )
            ) : tab === "activity" ? (
              <Activity />
            ) : tab === "settings" ? (
              <Settings accountEnabled={Boolean(onLogout)} search={search} />
            ) : (
              <>
                <Spotlight />
                <Wall />
              </>
            )}
          </Suspense>
        </main>
      </div>
    </div>
  );
}
// 直接打开（或刷新）分包页面时，页面代码和登录状态检查一起下载，不必等外壳渲染完才开始。
lazyRoutes.get(location.hash.slice(1).split(/[/?]/)[1])?.preload();
trackTouchInput();
createRoot(document.getElementById("root")!).render(
  <ErrorBoundary>
    <SessionGate>{(logout) => <App onLogout={logout} />}</SessionGate>
  </ErrorBoundary>,
);
