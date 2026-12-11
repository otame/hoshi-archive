// First, so the page stylesheets imported below can refine the shared rules.
import "./style.css";
import React, { useEffect, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import { SearchBar, SearchResults, Subject, Wall, WorkPage } from "./catalog";
import { DetailPlaceholder } from "./artwork";
import { Collection, Collections } from "./collections";
import Tracking from "./Tracking";
import Settings from "./Settings";
import Activity from "./Activity";
import { SessionGate } from "./Login";
import { Icon, IconName } from "./icons";
import { LogoMark } from "./LogoMark";
import { StarTrails } from "./StarTrails";
import { Spotlight } from "./Spotlight";
import { Theme, useTheme } from "./theme";
import { Back, Notice, useLoad } from "./ui";
import "./quiet.css";
// Last, so the palette and finishing touches apply on top of every page stylesheet.
import "./starlight.css";

class ErrorBoundary extends React.Component<
  { children: React.ReactNode },
  { error: Error | null }
> {
  state: { error: Error | null } = { error: null };
  static getDerivedStateFromError(error: Error) {
    return { error };
  }
  render() {
    if (this.state.error) {
      return (
        <main className="workspace-content" style={{ maxWidth: 640, margin: "48px auto", padding: 24 }}>
          <Notice tone="error">
            页面渲染出现意外错误：{this.state.error.message || "未知错误"}
          </Notice>
          <div className="actions" style={{ marginTop: 14 }}>
            <button
              className="primary"
              onClick={() => {
                this.setState({ error: null });
                location.reload();
              }}
            >
              重新加载页面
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
  return (
    <>
      <ThemeSwitch />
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

function App({ onLogout }: { onLogout?: () => Promise<void> }) {
  const [route, setRoute] = useState(location.hash.slice(1) || "/wall");
  useEffect(() => {
    const h = () => {
      setRoute(location.hash.slice(1) || "/wall");
      window.scrollTo(0, 0);
    };
    addEventListener("hashchange", h);
    return () => removeEventListener("hashchange", h);
  }, []);
  const [path, search = ""] = route.split("?"),
    parts = path.split("/"),
    tab = parts[1],
    id = parts[2];
  const [settingsTick, setSettingsTick] = useState(0);
  const [badgeTick, setBadgeTick] = useState(0);
  useEffect(() => {
    const refresh = () => setSettingsTick((n) => n + 1);
    const refreshBadges = () => setBadgeTick((n) => n + 1);
    window.addEventListener("hoshi:settings-changed", refresh);
    window.addEventListener("hoshi:tracking-changed", refreshBadges);
    const timer = window.setInterval(refreshBadges, 12000);
    return () => {
      window.removeEventListener("hoshi:settings-changed", refresh);
      window.removeEventListener("hoshi:tracking-changed", refreshBadges);
      window.clearInterval(timer);
    };
  }, []);
  useEffect(() => {
    setBadgeTick((n) => n + 1);
  }, [path]);
  const {
    data: settings,
    error: settingsError,
    loading: settingsLoading,
  } = useLoad("/settings", settingsTick);
  const { data: navBadges } = useLoad("/tracking/badges", badgeTick);
  // 作品详情页自己知道它属于「订阅」还是「片库」。
  const [shelf, setShelf] = useState("");
  useEffect(() => {
    const heard = (event: Event) => setShelf((event as CustomEvent).detail || "");
    window.addEventListener("hoshi:shelf", heard);
    return () => window.removeEventListener("hoshi:shelf", heard);
  }, []);
  useEffect(() => setShelf(""), [path]);
  const badgeCount = (k: string): number =>
    // 要人处理的事都在「订阅」；片库里只有已经整理好的。
    k === "tracking"
      ? Number(navBadges?.tracking_decisions || 0) +
        Number(navBadges?.collections_issues || 0)
      : 0;
  const scrolled = useScrolled();
  const preferred = settings?.default_provider || "tmdb";
  const active =
    !tab || ["subjects", "work", "search"].includes(tab)
      ? "wall"
      : tab === "collections" && id && shelf
        ? shelf
        : tab;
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
      <aside className="sidebar" aria-label="应用导航">
        <a className="brand" href="#/wall" aria-label="星轨片库首页">
          <LogoMark className="brand-mark" />
          <span className="brand-name">
            <b>星轨片库</b>
            <small>HOSHI ARCHIVE</small>
          </span>
        </a>
        <nav aria-label="主导航">
          {navItems.map(({ route: k, label, icon }) => {
            const count = badgeCount(k);
            return (
              <a
                key={k}
                className={active === k ? "selected" : ""}
                href={"#/" + k}
                aria-current={active === k ? "page" : undefined}
                aria-label={label}
                title={label}
              >
                <Icon name={icon} size={20} />
                <span>{label}</span>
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
        <div className="sidebar-foot">
          <ShellLinks onLogout={onLogout} />
        </div>
      </aside>
      <div className="workspace-main">
        <header className={"topbar" + (scrolled ? " is-raised" : "")}>
          <a className="topbar-brand" href="#/wall" aria-label="星轨片库">
            <LogoMark />
          </a>
          <SearchBar
            key={home ? search : ""}
            provider={preferred}
            search={home ? search : ""}
          />
          <TopMenu key={path} onLogout={onLogout} />
        </header>
        <main
          key={pageKey}
          className={"workspace-content view-" + tab}
          id="main-content"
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
              <Collection id={id} />
            ) : (
              <Collections />
            )
          ) : tab === "activity" ? (
            <Activity />
          ) : tab === "settings" ? (
            <Settings accountEnabled={Boolean(onLogout)} />
          ) : (
            <>
              <Spotlight />
              <Wall />
            </>
          )}
        </main>
      </div>
    </div>
  );
}
createRoot(document.getElementById("root")!).render(
  <ErrorBoundary>
    <SessionGate>{(logout) => <App onLogout={logout} />}</SessionGate>
  </ErrorBoundary>,
);
