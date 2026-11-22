import React, { useEffect, useState } from "react";
import { createRoot } from "react-dom/client";
import { Search, Subject, Wall, WorkPage } from "./catalog";
import { Collection, Collections } from "./collections";
import Settings from "./Settings";
import Activity from "./Activity";
import { SessionGate } from "./Login";
import { Notice, useLoad } from "./ui";
import "./style.css";

const navItems = [
  { route: "wall", label: "首页", path: "m3 10 9-7 9 7v10H15v-6H9v6H3z" },
  {
    route: "collections",
    label: "下载单",
    path: "M12 3v11m-5-5 5 5 5-5M4 15v5h16v-5",
  },
  {
    route: "activity", label: "日志",
    path: "M5 3h14v18H5zM8 7h8M8 11h8M8 15h5",
  },
  {
    route: "settings",
    label: "设置",
    path: "M3 6h7m4 0h7M3 12h12m4 0h2M3 18h2m4 0h12M10 4v4m5 2v4M6 16v4",
  },
];

function Icon({ path }: { path: string }) {
  return (
    <svg
      className="nav-icon"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.65"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
    >
      <path d={path} />
    </svg>
  );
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
  const { data: settings, error: settingsError } = useLoad(
    "/settings",
    tab === "settings" ? 1 : 0,
  );
  const preferred = settings?.default_provider || "tmdb";
  const active = ["subjects", "work", "search"].includes(tab) ? "wall" : tab;
  return (
    <div className="workspace-shell">
      <aside className="sidebar" aria-label="应用导航">
        <a className="brand" href="#/wall" aria-label="星轨片库首页">
          <img className="brand-mark" src="/art/logo.svg" alt="" width="40" height="40" />
          <span className="brand-name">
            <b>星轨片库</b>
            <small>HOSHI ARCHIVE</small>
          </span>
        </a>
        <nav aria-label="主导航">
          {navItems.map(({ route: k, label, path: icon }) => (
            <a
              key={k}
              className={active === k ? "selected" : ""}
              href={"#/" + k}
              aria-current={active === k ? "page" : undefined}
              aria-label={label}
              title={label}
            >
              <Icon path={icon} />
              <span>{label}</span>
            </a>
          ))}
        </nav>
        <div className="sidebar-foot">
          <a
            href="/licenses.html"
            target="_blank"
            rel="noreferrer"
            aria-label="数据来源"
            title="数据来源"
          >
            <Icon path="M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18Zm0-10v6m0-10v.2" />
            <span>数据来源</span>
          </a>
          {onLogout && (
            <button
              type="button"
              onClick={() => void onLogout()}
              aria-label="退出登录"
              title="退出登录"
            >
              <Icon path="M10 3H4v18h6m3-5 5-4-5-4m-5 4h12" />
              <span>退出登录</span>
            </button>
          )}
        </div>
      </aside>
      <main
        key={path}
        className={"workspace-content view-" + tab}
        id="main-content"
      >
        {tab === "subjects" && !settings ? (
          <Notice>{settingsError || "正在读取来源偏好…"}</Notice>
        ) : tab === "wall" || tab === "search" ? (
          <>
            {settings && (
              <Search
                key={preferred + search}
                provider={preferred}
                search={search}
              />
            )}
            <Wall />
          </>
        ) : tab === "subjects" ? (
          <Subject
            key={path + search}
            id={id}
            provider={preferred}
            review={new URLSearchParams(search).has("review")}
          />
        ) : tab === "work" ? (
          <WorkPage
            key={path + search}
            provider={parts[2]}
            kind={parts[3]}
            id={parts[4]}
            search={search}
          />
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
          <Wall />
        )}
      </main>
    </div>
  );
}
createRoot(document.getElementById("root")!).render(
  <SessionGate>{(logout) => <App onLogout={logout} />}</SessionGate>,
);
