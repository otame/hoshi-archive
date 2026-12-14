import React, { useEffect, useRef, useState } from "react";
import { api, apiForm, Back, fileForm, Icon, keptGet, Notice } from "./ui";
import type { IconName } from "./icons";
import type { ArtworkChoice, StoredArtwork } from "./api/types";
import { logoTone, useLogoTone } from "./logoTone";
import "./spotlight.css";

// 标题 Logo 与横幅：作品页顶部的主视觉，以及手动挑选 / 上传的「标题样式」面板。
export interface WorkRef {
  provider: string;
  kind: string;
  source_id: string | number;
  /** 剧集的某一季（0 是特别篇）：这一季有自己的海报，也可以有自己的 Logo 和横幅。不给就是整部作品。 */
  season?: number | null;
}
interface Candidate {
  url: string;
  full: string;
  language: string;
  width: number;
  height: number;
  source: string;
}
export interface Artwork {
  logo: string | null;
  logo_mode: "auto" | "image" | "text";
  backdrop: string | null;
  backdrop_full: string | null;
  backdrop_custom: boolean;
  /** 按「海报语言」挑的海报：问某一季时先用这一季自己的；元数据源没有合适的时为 null。 */
  poster?: string | null;
  /** 以下三项只在问某一季时才有：哪一季，Logo、横幅是不是为这一季单独选的。 */
  season?: number;
  own_logo?: boolean;
  own_backdrop?: boolean;
  logos?: Candidate[];
  backdrops?: Candidate[];
  notice?: string;
  preference?: string;
}

type Data = Record<string, unknown>;

const seen = new Map<string, Artwork>();
const asking = new Map<string, Promise<Artwork>>();
// 改了标题 Logo 或海报语言之后，记下的主视觉可能不再对：下次用到时重新问。
addEventListener("hoshi:settings-changed", () => seen.clear());
const wholeAddress = (work: WorkRef) =>
  `/works/${work.provider}/${work.kind}/${work.source_id}/artwork`;
const seasonal = (work: WorkRef) => work.kind === "tv" && typeof work.season === "number";
function address(work: WorkRef, detail = false) {
  const query = [seasonal(work) ? "season=" + work.season : "", detail ? "detail=true" : ""]
    .filter(Boolean)
    .join("&");
  return wholeAddress(work) + (query ? "?" + query : "");
}
// 改了一处的选择，同一部作品别的问法（整部作品、其他季）记下的结果可能跟着变了：下次用到时重新问。
function forgetOthers(work: WorkRef, keep: string) {
  const whole = wholeAddress(work);
  for (const key of [...seen.keys()]) {
    if (key !== keep && (key === whole || key.startsWith(whole + "?"))) seen.delete(key);
  }
}
const languages: Record<string, string> = { zh: "中文", ja: "日文", en: "英文" };

// 同一部作品同时只问一次：条目页预取的请求，作品页直接接着用。
function askArtwork(key: string): Promise<Artwork> {
  let task = asking.get(key);
  if (!task) {
    task = api<Artwork>(key).then((fresh) => {
      seen.set(key, fresh);
      return fresh;
    });
    asking.set(key, task);
    const done = () => asking.delete(key);
    task.then(done, done);
  }
  return task;
}

export function prefetchArtwork(work: WorkRef) {
  askArtwork(address(work)).catch(() => {});
}

// 鼠标移到片单入口上（片库的海报和列表卡片、首页片架上已有片单的卡片）就先去取片单和它的主视觉：
// 等点下去，数据多半已经到了。
// 同一个片单短时间内只取一次，来回划过一排卡片不会发一串请求。
const warmed = new Map<string, number>();
export function prefetchCollection(id: string, work?: Partial<WorkRef> | null) {
  const now = Date.now();
  if (now - (warmed.get(id) || 0) < 15_000) return;
  warmed.set(id, now);
  const ref = (w?: Partial<WorkRef> | null): WorkRef | null =>
    w?.provider && w.kind && w.source_id ? (w as WorkRef) : null;
  const known = ref(work);
  if (known) prefetchArtwork(known);
  keptGet<{ work?: Partial<WorkRef> }>("/collections/" + id)
    .then((c) => {
      const found = !known && ref(c.work);
      if (found) prefetchArtwork(found);
    })
    .catch(() => {});
}

// 给片单入口用的事件：鼠标或键盘焦点停留一小会儿才取（一路划过去、一路 Tab 过去不算），按下时立刻取。
let hovering = 0;
export function warmCollection(id: string, work?: Partial<WorkRef> | null) {
  const now = () => {
    window.clearTimeout(hovering);
    prefetchCollection(id, work);
  };
  const soon = () => {
    window.clearTimeout(hovering);
    hovering = window.setTimeout(now, 120);
  };
  const never = () => window.clearTimeout(hovering);
  return {
    onPointerEnter: soon,
    onPointerLeave: never,
    onPointerDown: now,
    onFocus: soon,
    onBlur: never,
  };
}

/** `settled`：这一次的请求已经有了结果（取不到也算），主视觉不必再等它。 */
function useArtwork(work?: WorkRef | null) {
  const key = work ? address(work) : "";
  const fromMemory = () => ({
    key,
    art: (key && seen.get(key)) || null,
    settled: !key || seen.has(key),
  });
  const [state, setState] = useState(fromMemory);
  // 换了作品的那一次渲染里，上一部作品的结果不能算数。
  const current = state.key === key ? state : fromMemory();
  useEffect(() => {
    setState(fromMemory());
    if (!key) return;
    let live = true;
    askArtwork(key).then(
      (art) => live && setState({ key, art, settled: true }),
      // 主视觉只是锦上添花：取不到就保持纯文字标题。
      () => live && setState((old) => ({ ...old, key, settled: true })),
    );
    return () => {
      live = false;
    };
  }, [key]);
  const choose = (fresh: Artwork) => {
    seen.set(key, fresh);
    setState({ key, art: fresh, settled: true });
  };
  return [current.art, choose, current.settled] as const;
}

// Logo 解码完、明暗也量好了才算到齐，免得先露出空白或先黑后白地变一次。
const readyLogos = new Set<string>();
function useLogoReady(url: string | null) {
  const known = () => !url || readyLogos.has(url);
  const [state, setState] = useState(() => ({ url, ready: known() }));
  useEffect(() => {
    setState({ url, ready: known() });
    if (known()) return;
    let live = true;
    const image = new Image();
    image.src = url!;
    Promise.allSettled([image.decode(), logoTone(url!)]).then(() => {
      readyLogos.add(url!);
      if (live) setState({ url, ready: true });
    });
    return () => {
      live = false;
    };
  }, [url]);
  return state.url === url ? state.ready : known();
}

/** 作品页主视觉要用的图：横幅、Logo，以及它们是否已经可以一次画全。 */
export function useWorkArt(work: WorkRef | null) {
  const [art, setArt, settled] = useArtwork(work);
  const logoReady = useLogoReady(settled ? art?.logo || null : null);
  return { art, setArt, ready: settled && logoReady };
}

/**
 * 什么时候把标题、简介和下面的选季一起亮出来：资料到了、主视觉的图也到齐了；
 * 图迟迟不来就最多再等 1.2 秒，先用文字标题。亮出来之后不再收回。
 */
export function useReveal(infoReady: boolean, artReady: boolean) {
  const ready = infoReady && artReady;
  const [held, setHeld] = useState(ready);
  useEffect(() => {
    if (held || !infoReady) return;
    if (ready) return setHeld(true);
    const timer = window.setTimeout(() => setHeld(true), 1200);
    return () => window.clearTimeout(timer);
  }, [held, infoReady, ready]);
  return held || ready;
}

function useBroken() {
  const [broken, setBroken] = useState<string[]>([]);
  return {
    ok: (url?: string | null): url is string => Boolean(url) && !broken.includes(url!),
    fail: (url: string) => setBroken((list) => (list.includes(url) ? list : [...list, url])),
  };
}

function LogoImage({ src }: { src: string }) {
  const tone = useLogoTone(src);
  return <img className={tone.trim() || undefined} src={src} alt="" loading="lazy" />;
}

function Tile({
  selected,
  label,
  note,
  wide,
  disabled,
  onPick,
  children,
}: {
  selected: boolean;
  label: string;
  note?: string;
  wide?: boolean;
  disabled?: boolean;
  onPick: () => void;
  children: React.ReactNode;
}) {
  return (
    <button
      type="button"
      className={"art-tile" + (wide ? " is-wide" : "") + (selected ? " is-selected" : "")}
      aria-pressed={selected}
      aria-label={label}
      title={label}
      disabled={disabled}
      onClick={onPick}
    >
      <span className="art-tile-view">{children}</span>
      {note && <span className="art-tile-note">{note}</span>}
      {selected && (
        <span className="art-tile-check" aria-hidden="true">
          <Icon name="check" size={14} />
        </span>
      )}
    </button>
  );
}

function Custom({
  what,
  busy,
  onUrl,
  onFile,
}: {
  what: string;
  busy: boolean;
  onUrl: (url: string) => void;
  onFile: (file: File) => void;
}) {
  const [url, setUrl] = useState("");
  const picker = useRef<HTMLInputElement>(null);
  return (
    <form
      className="art-custom"
      onSubmit={(event) => {
        event.preventDefault();
        if (url.trim()) onUrl(url.trim());
        setUrl("");
      }}
    >
      <input
        type="url"
        inputMode="url"
        placeholder={"粘贴" + what + "图片地址（https://…）"}
        aria-label={what + "图片地址"}
        value={url}
        onChange={(event) => setUrl(event.target.value)}
      />
      <button type="submit" disabled={busy || !url.trim()}>
        使用
      </button>
      <button type="button" disabled={busy} onClick={() => picker.current?.click()}>
        上传图片
      </button>
      <input
        ref={picker}
        type="file"
        accept="image/png,image/webp,image/jpeg"
        hidden
        aria-label={"上传" + what}
        onChange={(event) => {
          const file = event.target.files?.[0];
          event.target.value = "";
          if (file) onFile(file);
        }}
      />
    </form>
  );
}

function TitleStyleDialog({
  work,
  title,
  onChange,
  onClose,
}: {
  work: WorkRef;
  title: string;
  onChange: (art: Artwork) => void;
  onClose: () => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [detail, setDetail] = useState<Artwork | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  // 从某一季的片单页打开时，选择可以用在整部作品上，也可以只用在这一季。
  const bySeason = seasonal(work);
  const [onlySeason, setOnlySeason] = useState(false);
  useEffect(() => {
    const element = dialog.current;
    if (element && !element.open) element.showModal();
    let alive = true;
    api<Artwork>(address(work, true))
      .then((fresh) => {
        if (!alive) return;
        setDetail(fresh);
        setOnlySeason(Boolean(fresh.own_logo || fresh.own_backdrop));
      })
      .catch((e) => alive && setError((e as Error).message));
    return () => {
      alive = false;
    };
  }, []);
  const run = async (job: () => Promise<Data>) => {
    setBusy(true);
    setError("");
    try {
      let fresh = (await job()) as unknown as Artwork;
      // 改的是整部作品时，回的也是整部作品的样子；这一页要的是这一季的。
      if (bySeason) fresh = await api<Artwork>(address(work, true));
      forgetOthers(work, address(work));
      setDetail(fresh);
      onChange(fresh);
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  };
  // 这一季单独选过的那一样，再改也只改这一季的：不然改了整部作品，这一页看不出变化。
  const target = (part: "logo" | "backdrop") => {
    const own = part === "logo" ? detail?.own_logo : detail?.own_backdrop;
    return address(bySeason && (onlySeason || own) ? work : { ...work, season: null });
  };
  const part = (payload: ArtworkChoice) => (payload.backdrop_url === undefined ? "logo" : "backdrop");
  const save = (payload: ArtworkChoice) =>
    run(() => api<Data>(target(part(payload)), "PUT", payload));
  const upload = (file: File, field: (url: string) => ArtworkChoice) =>
    run(async () => {
      if (file.size > 4 * 1024 * 1024) throw new Error("图片不能超过 4 MiB");
      const stored = await apiForm<StoredArtwork>("/artwork/custom", fileForm(file));
      const payload = field(stored.url);
      return api<Data>(target(part(payload)), "PUT", payload);
    });
  const seasonName = work.season ? `第 ${work.season} 季` : "特别篇";
  const own = Boolean(detail?.own_logo || detail?.own_backdrop);
  const ownWhat = detail?.own_logo ? (detail.own_backdrop ? " Logo 和横幅" : " Logo ") : "横幅";
  const logos = detail?.logos || [];
  const backdrops = detail?.backdrops || [];
  const mode = detail?.logo_mode;
  const ownLogo =
    mode === "image" && detail?.logo && !logos.some((item) => item.url === detail.logo)
      ? detail.logo
      : null;
  const ownBackdrop =
    detail?.backdrop_custom && detail.backdrop && !backdrops.some((item) => item.url === detail.backdrop)
      ? detail.backdrop
      : null;
  const off = detail?.preference === "off";
  return (
    <dialog
      ref={dialog}
      className="art-dialog"
      aria-label="标题样式"
      onClose={onClose}
      onClick={(event) => {
        if (event.target === dialog.current) dialog.current?.close();
      }}
    >
      <header className="art-dialog-head">
        <div>
          <h2>标题样式</h2>
          <p>{title}</p>
        </div>
        <button
          type="button"
          className="icon-btn"
          aria-label="关闭"
          onClick={() => dialog.current?.close()}
        >
          <Icon name="close" />
        </button>
      </header>
      <div className="art-dialog-body">
        {error && <Notice tone="error">{error}</Notice>}
        {detail?.notice && !error && (
          <Notice tone="warn">没能从元数据源取到图片：{detail.notice}</Notice>
        )}
        {!detail && !error && <p className="art-dialog-wait">正在读取可用的 Logo 与横幅…</p>}
        {detail && bySeason && (
          <div className="art-scope">
            <div className="segments" role="group" aria-label="选的样式用在哪里">
              <button
                type="button"
                className={onlySeason ? "" : "chosen"}
                aria-pressed={!onlySeason}
                onClick={() => setOnlySeason(false)}
              >
                整部作品
              </button>
              <button
                type="button"
                className={onlySeason ? "chosen" : ""}
                aria-pressed={onlySeason}
                onClick={() => setOnlySeason(true)}
              >
                只{seasonName}
              </button>
            </div>
            <p>
              {onlySeason
                ? `下面选的只用在${seasonName}的片单页，其他季和作品页不变。`
                : "下面选的用在这部作品的每一季和作品页。"}
              {own && `${seasonName}的${ownWhat}是单独选的，再改也只改这一季。`}
            </p>
            {own && (
              <button
                type="button"
                className="quiet"
                disabled={busy}
                onClick={() =>
                  run(() =>
                    api<Data>(address(work), "PUT", { logo_mode: "inherit", backdrop_url: "" }),
                  ).then(() => setOnlySeason(false))
                }
              >
                {seasonName}改回跟着整部作品
              </button>
            )}
          </div>
        )}
        {detail && (
          <>
            <section aria-label="标题 Logo">
              <h3>
                标题 Logo
                <small>
                  {logos.length
                    ? `刮削到 ${logos.length} 个`
                    : "元数据源暂无 Logo，可以上传自己的"}
                </small>
              </h3>
              <div className="art-grid">
                <Tile
                  selected={mode === "auto"}
                  label="自动选择"
                  note={off ? "自动 · 已在设置中关闭" : "自动"}
                  disabled={busy}
                  onPick={() => save({ logo_mode: "auto" })}
                >
                  {logos[0] && !off ? (
                    <LogoImage src={logos[0].url} />
                  ) : (
                    <span className="art-tile-text">{title}</span>
                  )}
                </Tile>
                <Tile
                  selected={mode === "text"}
                  label="只用文字标题"
                  note="文字"
                  disabled={busy}
                  onPick={() => save({ logo_mode: "text" })}
                >
                  <span className="art-tile-text">{title}</span>
                </Tile>
                {ownLogo && (
                  <Tile selected label="自定义 Logo" note="自定义" onPick={() => {}}>
                    <LogoImage src={ownLogo} />
                  </Tile>
                )}
                {logos.map((item, index) => (
                  <Tile
                    key={item.url}
                    selected={mode === "image" && detail.logo === item.url}
                    label={`Logo ${index + 1}（${languages[item.language] || "无文字"}）`}
                    note={languages[item.language] || "无文字"}
                    disabled={busy}
                    onPick={() => save({ logo_mode: "image", logo_url: item.url })}
                  >
                    <LogoImage src={item.url} />
                  </Tile>
                ))}
              </div>
              <Custom
                what=" Logo "
                busy={busy}
                onUrl={(url) => save({ logo_mode: "image", logo_url: url })}
                onFile={(file) => upload(file, (url) => ({ logo_mode: "image", logo_url: url }))}
              />
            </section>
            <section aria-label="横幅背景">
              <h3>
                横幅背景
                <small>{backdrops.length ? `刮削到 ${backdrops.length} 张` : "元数据源暂无横幅"}</small>
              </h3>
              <div className="art-grid">
                <Tile
                  wide
                  selected={!detail.backdrop_custom}
                  label="自动选择横幅"
                  note="自动"
                  disabled={busy}
                  onPick={() => save({ backdrop_url: "" })}
                >
                  {backdrops[0] ? (
                    <img src={backdrops[0].url} alt="" loading="lazy" />
                  ) : (
                    <span className="art-tile-text">无横幅</span>
                  )}
                </Tile>
                {ownBackdrop && (
                  <Tile wide selected label="自定义横幅" note="自定义" onPick={() => {}}>
                    <img src={ownBackdrop} alt="" />
                  </Tile>
                )}
                {backdrops.map((item, index) => (
                  <Tile
                    wide
                    key={item.url}
                    selected={detail.backdrop_custom && detail.backdrop === item.url}
                    label={`横幅 ${index + 1}`}
                    note={item.language ? languages[item.language] || item.language : undefined}
                    disabled={busy}
                    onPick={() => save({ backdrop_url: item.url })}
                  >
                    <img src={item.url} alt="" loading="lazy" />
                  </Tile>
                ))}
              </div>
              <Custom
                what="横幅"
                busy={busy}
                onUrl={(url) => save({ backdrop_url: url })}
                onFile={(file) => upload(file, (url) => ({ backdrop_url: url }))}
              />
            </section>
          </>
        )}
      </div>
      <footer className="art-dialog-foot">
        <span>
          优先使用哪种语言的 Logo，可在{" "}
          <a href="#/settings?section=metadata&panel=logo">设置 → 元数据</a> 中调整。
        </span>
        <button type="button" className="primary" onClick={() => dialog.current?.close()}>
          完成
        </button>
      </footer>
    </dialog>
  );
}

// 「条目页 → 作品页」那次原地跳转前后仍算同一次等待：提示不会消失了再出现。
let waitStart = 0;
let waitEnd = -Infinity;
function WaitNote({ children }: { children: React.ReactNode }) {
  // 很快就能画好的页面不必闪一下提示，等过半秒才淡入。
  const [delay] = useState(() => {
    const now = performance.now();
    if (now - waitEnd > 200) waitStart = now;
    return Math.round(waitStart + 500 - now);
  });
  useEffect(
    () => () => {
      waitEnd = performance.now();
    },
    [],
  );
  return (
    <p className="work-spot-wait" role="status" style={{ animationDelay: delay + "ms" }}>
      {children}
    </p>
  );
}

/**
 * 作品页、片单页还没读好时的样子：主视觉的空壳加下面一块留位。
 * 读设置、条目页匹配作品、作品页读季集，几段等待画的都是它，前后衔接时画面不动。
 */
export function DetailPlaceholder({
  banner,
  back = <Back href="/wall">返回首页</Back>,
}: {
  banner?: React.ReactNode;
  back?: React.ReactNode;
}) {
  return (
    <>
      {banner ?? <WorkBanner back={back} shown={false} />}
      <div className="work-setup is-waiting" aria-hidden="true" />
    </>
  );
}

// 画过的图再次出现时不再从暗处淡入一遍。
const painted = new Set<string>();

/**
 * 「更多」菜单里的一项：给了 href 是链接，否则是按钮。
 * pressed 用于几选一的项（例如集序），选中的项前面打勾。
 */
export function MenuItem({
  icon,
  href,
  onClick,
  pressed,
  disabled,
  hint,
  children,
}: {
  icon?: IconName;
  href?: string;
  onClick?: () => void;
  pressed?: boolean;
  disabled?: boolean;
  hint?: string;
  children: React.ReactNode;
}) {
  const body = (
    <>
      <span className="banner-menu-icon" aria-hidden="true">
        {pressed !== undefined ? pressed && <Icon name="check" size={16} /> : icon && <Icon name={icon} size={16} />}
      </span>
      <span className="banner-menu-text">
        {children}
        {hint && <small>{hint}</small>}
      </span>
    </>
  );
  return href ? (
    <a className="banner-menu-item" href={href}>
      {body}
    </a>
  ) : (
    <button
      type="button"
      className="banner-menu-item"
      disabled={disabled}
      aria-pressed={pressed}
      onClick={onClick}
    >
      {body}
    </button>
  );
}

/** 菜单里的一组的小标题。 */
export function MenuLabel({ children }: { children: React.ReactNode }) {
  return <p className="banner-menu-label">{children}</p>;
}

/** 主视觉角落的「更多」菜单：页面的次要操作都收在这里，点外面或按 Esc 收起，选了一项也收起。 */
function BannerMenu({ children }: { children: React.ReactNode }) {
  const menu = useRef<HTMLDetailsElement>(null);
  useEffect(() => {
    const close = (event: Event) => {
      const element = menu.current;
      if (!element?.open) return;
      if (event.type === "pointerdown") {
        if (!element.contains(event.target as Node)) element.open = false;
      } else if ((event as KeyboardEvent).key === "Escape") {
        element.open = false;
        element.querySelector("summary")?.focus();
      }
    };
    addEventListener("pointerdown", close);
    addEventListener("keydown", close);
    return () => {
      removeEventListener("pointerdown", close);
      removeEventListener("keydown", close);
    };
  }, []);
  return (
    <details
      className="banner-menu"
      ref={menu}
      onClick={(event) => {
        const item = (event.target as HTMLElement).closest(".banner-menu-item");
        if (item && !(item as HTMLButtonElement).disabled && menu.current) menu.current.open = false;
      }}
    >
      <summary aria-label="更多操作" title="更多操作">
        <Icon name="more" size={18} />
      </summary>
      <div className="banner-menu-list">{children}</div>
    </details>
  );
}

/**
 * 作品页的主视觉：和首页精选同一种通栏画法，标题（h1）、简介和操作都在画面左下。
 * `shown` 之前只占住位置、不画文字，资料和图到齐后一次亮出来；
 * 条目页还在匹配作品时也画同一个空壳，跳到作品页时画面不会变。
 */
export function WorkBanner({
  back,
  work,
  art,
  onArt,
  shown,
  title = "",
  poster,
  posterFallback,
  facts = [],
  overview,
  actions,
  menu,
}: {
  back: React.ReactNode;
  work?: WorkRef | null;
  art?: Artwork | null;
  onArt?: (art: Artwork) => void;
  shown: boolean;
  title?: string;
  poster?: string | null;
  posterFallback?: string | null;
  facts?: string[];
  overview?: string | null;
  actions?: React.ReactNode;
  /** 页面自己的次要操作；给了就在角落放「更多」菜单，「标题样式」也收进去。 */
  menu?: React.ReactNode;
}) {
  const images = useBroken();
  const [open, setOpen] = useState(false);
  const [, repaint] = useState(0);
  const logo = shown && images.ok(art?.logo) ? art!.logo : null;
  const tone = useLogoTone(logo);
  const wide = images.ok(art?.backdrop) ? art!.backdrop : null;
  // 先用 1280 宽的横幅尽快铺满，大屏、高分屏再在它加载好后悄悄换上原图。
  const sharp =
    wide &&
    painted.has(wide) &&
    art?.backdrop_full !== wide &&
    images.ok(art?.backdrop_full) &&
    window.innerWidth * (window.devicePixelRatio || 1) > 1600
      ? art!.backdrop_full
      : null;
  const still = [poster, posterFallback].find((url) => images.ok(url)) || null;
  const mark = (url: string) => {
    if (painted.has(url)) return;
    painted.add(url);
    repaint((n) => n + 1);
  };
  const fade = (url: string, name: string) => ({
    className: name + (painted.has(url) ? " is-loaded" : ""),
    src: url,
    alt: "",
    decoding: "async" as const,
    ref: (image: HTMLImageElement | null) => {
      if (image?.complete && image.naturalWidth) mark(url);
    },
    onLoad: () => mark(url),
    onError: () => images.fail(url),
  });
  return (
    <section
      className={"work-spotlight" + (shown ? " is-shown" : "")}
      aria-label="主视觉"
      aria-busy={!shown}
    >
      <div className="work-spot-stage" aria-hidden="true">
        {wide ? (
          <>
            <img {...fade(wide, "spot-wide")} />
            {sharp && <img {...fade(sharp, "spot-wide is-sharp")} />}
          </>
        ) : shown && still ? (
          <>
            <img {...fade(still, "spot-haze")} />
            <img {...fade(still, "spot-poster")} />
          </>
        ) : null}
        <div className="spot-scrim" />
      </div>
      {back}
      {shown ? (
        <div className="spot-body work-spot-body">
          <h1 className={"spot-title" + (logo ? " has-logo" : "")}>
            {logo ? (
              <>
                <img className={tone.trim() || undefined} src={logo} alt="" onError={() => images.fail(logo)} />
                <span className="sr-only">{title}</span>
              </>
            ) : (
              title
            )}
          </h1>
          {facts.length > 0 && (
            <p className="spot-facts">
              {facts.map((fact, i) => (
                <span key={i}>{fact}</span>
              ))}
            </p>
          )}
          {overview ? <p className="spot-overview">{overview}</p> : null}
          {actions ? <div className="spot-actions">{actions}</div> : null}
        </div>
      ) : (
        <WaitNote>正在载入作品…</WaitNote>
      )}
      {shown && menu ? (
        <BannerMenu>
          {menu}
          {work && (
            <>
              <hr className="banner-menu-sep" />
              <MenuItem icon="settings" onClick={() => setOpen(true)}>
                标题样式
              </MenuItem>
            </>
          )}
        </BannerMenu>
      ) : (
        shown &&
        work && (
          <button type="button" className="title-style-btn" onClick={() => setOpen(true)}>
            <Icon name="settings" size={15} />
            标题样式
          </button>
        )
      )}
      {open && work && (
        <TitleStyleDialog
          work={work}
          title={title}
          onChange={(fresh) => onArt?.(fresh)}
          onClose={() => setOpen(false)}
        />
      )}
    </section>
  );
}
