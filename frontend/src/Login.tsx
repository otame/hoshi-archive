import {
  FormEvent,
  ReactNode,
  useCallback,
  useEffect,
  useRef,
  useState,
} from "react";
import { Icon } from "./icons";
import { LogoMark } from "./LogoMark";
import "./login.css";

type Session = { required: boolean; authenticated: boolean };
type Logout = (() => Promise<void>) | undefined;

type Wallpaper = { id: number; title: string; image: string };

function useWallpaper() {
  const [options, setOptions] = useState<Wallpaper[]>([]);
  const [index, setIndex] = useState(0);
  const [failed, setFailed] = useState<number[]>([]);
  const [wall, setWall] = useState<Wallpaper[]>([]);
  useEffect(() => {
    const controller = new AbortController();
    fetch("/api/auth/wallpapers", {
      cache: "no-store",
      signal: controller.signal,
    })
      .then((r) => (r.ok ? r.json() : { items: [] }))
      .then(({ items, wall }: { items: Wallpaper[]; wall?: Wallpaper[] }) => {
        if (!controller.signal.aborted && Array.isArray(wall)) setWall(wall);
        if (controller.signal.aborted || !Array.isArray(items)) return;
        let last = "";
        try {
          last = sessionStorage.getItem("login-art") || "";
        } catch {
          // 存储不可用（如隐私模式）时当作没有上一张。
        }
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
    // 海报墙优先用老动画封面，取不到时退回当季封面。
    posters: wall.length ? wall : available,
    canSwitch: available.length > 1,
    next: () => setIndex((n) => n + 1),
    skip: () => {
      if (current) setFailed((ids) => [...ids, current.id]);
    },
  };
}

// 登录页背景：调暗、倾斜、缓慢漂移的海报墙。封面来自公开的 Bangumi 目录，不是本机片库。
function PosterWall({ posters }: { posters: Wallpaper[] }) {
  const [loaded, setLoaded] = useState(0);
  if (!posters.length) return <div className="hoshi-wall" aria-hidden="true" />;
  const columns = 7;
  const perColumn = 6;
  return (
    <div className={"hoshi-wall" + (loaded ? " is-ready" : "")} aria-hidden="true">
      <div className="hoshi-wall-tilt">
        {Array.from({ length: columns }, (_, c) => (
          <div key={c} className="hoshi-wall-column">
            {Array.from({ length: perColumn * 2 }, (_, i) => {
              // 每列取一段不同的封面，后半段重复前半段，漂移到一半时无缝衔接。
              const poster = posters[(c * perColumn + (i % perColumn)) % posters.length];
              return (
                <img
                  key={i}
                  src={poster.image}
                  alt=""
                  loading="eager"
                  decoding="async"
                  referrerPolicy="no-referrer"
                  onLoad={i === 0 && c === 0 ? () => setLoaded(1) : undefined}
                />
              );
            })}
          </div>
        ))}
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
  // 片库只有一个账号 admin，页面只问密码；隐藏的用户名字段留给密码管理器识别。
  const username = "admin";
  const [password, setPassword] = useState("");
  const [visible, setVisible] = useState(false);
  const [error, setError] = useState("");
  const [capsLock, setCapsLock] = useState(false);
  const [shake, setShake] = useState(0);
  const [busy, setBusy] = useState(false);
  const [leaving, setLeaving] = useState(false);
  const field = useRef<HTMLInputElement>(null);
  const wallpaper = useWallpaper();

  async function submit(event: FormEvent) {
    event.preventDefault();
    if (busy) return;
    setBusy(true);
    setError("");
    try {
      const result = await sessionRequest("login", { username, password });
      setPassword("");
      // 登录成功：表单和海报墙先淡出，再进入片库。
      if (!matchMedia("(prefers-reduced-motion: reduce)").matches) {
        setLeaving(true);
        await new Promise((done) => setTimeout(done, 420));
      }
      onSignedIn(result);
    } catch (err) {
      const message = err instanceof Error ? err.message : "登录失败，请重试";
      setError(message === "用户名或密码不正确" ? "密码不正确" : message);
      setShake((n) => n + 1);
      requestAnimationFrame(() => field.current?.select());
    } finally {
      setBusy(false);
    }
  }

  const hint = error || (capsLock ? "大写锁定已打开" : "");
  return (
    <main className={"hoshi-login" + (leaving ? " is-leaving" : "")}>
      <PosterWall posters={wallpaper.posters} />
      <section className="hoshi-login-panel" aria-labelledby="login-heading">
        <div className="hoshi-login-mark-stage" aria-hidden="true">
          <LogoMark className="hoshi-login-mark" />
        </div>
        <h1 id="login-heading">星轨片库</h1>
        <form onSubmit={submit} noValidate>
          <input
            className="hoshi-login-user"
            name="username"
            autoComplete="username"
            value={username}
            readOnly
            tabIndex={-1}
            aria-hidden="true"
          />
          <label htmlFor="login-password" className="sr-only">
            密码
          </label>
          <div
            key={shake}
            className={"hoshi-login-field" + (shake ? " is-wrong" : "")}
          >
            <input
              ref={field}
              id="login-password"
              name="password"
              type={visible ? "text" : "password"}
              autoComplete="current-password"
              placeholder="密码"
              autoFocus
              value={password}
              aria-invalid={!!error}
              aria-describedby="login-hint"
              onChange={(e) => {
                setPassword(e.target.value);
                if (error) setError("");
              }}
              onKeyUp={(e) => setCapsLock(e.getModifierState("CapsLock"))}
              onKeyDown={(e) => setCapsLock(e.getModifierState("CapsLock"))}
            />
            <button
              type="button"
              className="hoshi-login-eye"
              aria-label={visible ? "隐藏密码" : "显示密码"}
              aria-pressed={visible}
              title={visible ? "隐藏密码" : "显示密码"}
              onClick={() => setVisible(!visible)}
            >
              <Icon name="eye" size={18} />
            </button>
          </div>
          <p
            id="login-hint"
            className={"hoshi-login-hint" + (error ? " is-error" : "")}
            role={error ? "alert" : undefined}
            aria-live="polite"
          >
            {hint}
          </p>
          <button
            className="hoshi-login-submit"
            type="submit"
            disabled={busy}
            aria-busy={busy}
          >
            {busy ? <span className="hoshi-login-spinner" aria-label="正在登录" /> : "登录"}
          </button>
        </form>
      </section>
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
      const result = await sessionRequest("logout");
      // 本机为加快首屏存下的内容（如首页精选）随登录一起清掉。
      dispatchEvent(new Event("hoshi:signed-out"));
      accept(result);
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
