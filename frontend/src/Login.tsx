import {
  FormEvent,
  ReactNode,
  useCallback,
  useEffect,
  useRef,
  useState,
} from "react";
import { Icon } from "./icons";
import "./login.css";

type Session = { required: boolean; authenticated: boolean };
type Logout = (() => Promise<void>) | undefined;

type Wallpaper = { id: number; title: string; image: string };

function useWallpaper() {
  const [options, setOptions] = useState<Wallpaper[]>([]);
  const [index, setIndex] = useState(0);
  const [failed, setFailed] = useState<number[]>([]);
  useEffect(() => {
    const controller = new AbortController();
    fetch("/api/auth/wallpapers", {
      cache: "no-store",
      signal: controller.signal,
    })
      .then((r) => (r.ok ? r.json() : { items: [] }))
      .then(({ items }: { items: Wallpaper[] }) => {
        if (controller.signal.aborted || !Array.isArray(items)) return;
        let last = "";
        try {
          last = sessionStorage.getItem("login-art") || "";
        } catch {}
        const fresh = items.filter((w) => w.image !== last);
        setOptions([...fresh, ...items.filter((w) => w.image === last)]);
        setIndex(0);
        setFailed([]);
      })
      .catch(() => {});
    return () => controller.abort();
  }, []);
  const available = options.filter((w) => !failed.includes(w.id));
  const current = available.length
    ? available[index % available.length]
    : undefined;
  return {
    current,
    canSwitch: available.length > 1,
    next: () => setIndex((n) => n + 1),
    skip: () => {
      if (current) setFailed((ids) => [...ids, current.id]);
    },
  };
}

function LoginArtwork({
  current,
  canSwitch,
  next,
  skip,
}: {
  current?: Wallpaper;
  canSwitch: boolean;
  next: () => void;
  skip: () => void;
}) {
  return (
    <div className="hoshi-login-art">
      <div className="hoshi-login-frame">
        {current && (
          <img
            key={current.id}
            src={current.image}
            alt={current.title}
            referrerPolicy="no-referrer"
            fetchPriority="high"
            onLoad={() => {
              try {
                sessionStorage.setItem("login-art", current.image);
              } catch {}
            }}
            onError={skip}
          />
        )}
        {current && (
          <div className="hoshi-login-caption">
            <div className="hoshi-login-caption-copy">
              <small>精选封面</small>
              <span>{current.title}</span>
            </div>
            {canSwitch && (
              <button
                type="button"
                className="hoshi-login-shuffle"
                aria-label="切换封面"
                title="换一张封面"
                onClick={next}
              >
                <Icon name="refresh" size={14} />
              </button>
            )}
          </div>
        )}
      </div>
    </div>
  );
}

async function sessionRequest(
  action: "session" | "login" | "logout",
  body?: object,
): Promise<Session> {
  const reply = await fetch("/api/auth/" + action, {
    method: action === "session" ? "GET" : "POST",
    credentials: "same-origin",
    cache: "no-store",
    headers: body ? { "Content-Type": "application/json" } : undefined,
    body: body ? JSON.stringify(body) : undefined,
  });
  const result = await reply.json().catch(() => ({}));
  if (!reply.ok || typeof result.authenticated !== "boolean") {
    throw new Error(
      typeof result.detail === "string"
        ? result.detail
        : "无法连接片库，请重试",
    );
  }
  return result;
}

function Login({ onSignedIn }: { onSignedIn: (s: Session) => void }) {
  const [username, setUsername] = useState("admin");
  const [password, setPassword] = useState("");
  const [visible, setVisible] = useState(false);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const wallpaper = useWallpaper();

  async function submit(event: FormEvent) {
    event.preventDefault();
    if (busy) return;
    setBusy(true);
    setError("");
    try {
      const result = await sessionRequest("login", { username, password });
      setPassword("");
      onSignedIn(result);
    } catch (err) {
      setError(err instanceof Error ? err.message : "登录失败，请重试");
    } finally {
      setBusy(false);
    }
  }

  return (
    <main className="hoshi-login">
      {wallpaper.current && (
        <img
          key={wallpaper.current.id}
          className="hoshi-login-ambient"
          src={wallpaper.current.image}
          alt=""
          referrerPolicy="no-referrer"
          aria-hidden="true"
        />
      )}
      <div className="hoshi-login-card">
        <LoginArtwork {...wallpaper} />
        <section className="hoshi-login-panel" aria-labelledby="login-heading">
          <div className="hoshi-login-brand">
            <img src="/art/logo.svg" alt="" width="42" height="42" />
            <span className="hoshi-login-brand-copy">
              <b>星轨片库</b>
              <small>HOSHI ARCHIVE</small>
            </span>
          </div>
          <div className="hoshi-login-head">
            <h1 id="login-heading">登录片库</h1>
            <p className="hoshi-login-lead">自托管动画蓝光收藏与入库工作台</p>
          </div>
          <form onSubmit={submit}>
            <label htmlFor="login-name">用户名</label>
            <input
              id="login-name"
              name="username"
              value={username}
              autoComplete="username"
              autoCapitalize="none"
              spellCheck={false}
              required
              onChange={(e) => setUsername(e.target.value)}
            />
            <label htmlFor="login-password">密码</label>
            <div className="hoshi-login-pass">
              <input
                id="login-password"
                name="password"
                type={visible ? "text" : "password"}
                autoComplete="current-password"
                value={password}
                required
                onChange={(e) => setPassword(e.target.value)}
              />
              <button
                type="button"
                aria-label={visible ? "隐藏密码" : "显示密码"}
                aria-pressed={visible}
                onClick={() => setVisible(!visible)}
              >
                {visible ? "隐藏" : "显示"}
              </button>
            </div>
            {error && (
              <p role="alert" className="hoshi-login-error">
                {error}
              </p>
            )}
            <button
              className="hoshi-login-submit"
              type="submit"
              disabled={busy}
            >
              {busy ? "正在登录…" : "登录"}
            </button>
          </form>
        </section>
      </div>
    </main>
  );
}

export function SessionGate({
  children,
}: {
  children: (logout: Logout) => ReactNode;
}) {
  const [session, setSession] = useState<Session | null>(null);
  const [error, setError] = useState("");
  const revision = useRef(0);

  const accept = useCallback((data: Session) => {
    revision.current++;
    setError("");
    setSession(data);
  }, []);

  const check = useCallback(async () => {
    const current = ++revision.current;
    try {
      const result = await sessionRequest("session");
      if (current === revision.current) accept(result);
    } catch (err) {
      if (current === revision.current) {
        setError(err instanceof Error ? err.message : "无法连接片库");
      }
    }
  }, [accept]);

  useEffect(() => {
    void check();
    const restored = (e: PageTransitionEvent) => {
      if (e.persisted) void check();
    };
    addEventListener("hoshi:login-required", check);
    addEventListener("pageshow", restored);
    return () => {
      revision.current++;
      removeEventListener("hoshi:login-required", check);
      removeEventListener("pageshow", restored);
    };
  }, [check]);

  async function logout() {
    try {
      accept(await sessionRequest("logout"));
    } catch (err) {
      setError(err instanceof Error ? err.message : "退出失败，请重试");
    }
  }

  if (!session) {
    return (
      <main className="hoshi-login">
        <div className="hoshi-login-status" role="status">
          {error || "正在连接片库…"}
          {error && <button onClick={check}>重试</button>}
        </div>
      </main>
    );
  }
  if (!session.authenticated) return <Login onSignedIn={accept} />;
  return (
    <>
      {error && (
        <div className="hoshi-session-notice" role="alert">
          {error}
        </div>
      )}
      {children(session.required ? logout : undefined)}
    </>
  );
}
