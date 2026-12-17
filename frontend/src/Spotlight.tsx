import React, { useEffect, useRef, useState } from "react";
import { api, Icon } from "./ui";
import { useLogoTone } from "./logoTone";
import { warmCollection } from "./artwork";
import { ReadyBadge, watchText } from "./readiness";
import type { Shelf, SpotItem, Spotlight as SpotlightFeed } from "./api/types";
import "./spotlight.css";

// 首页开场：几部带主视觉的精选，接着是横向片架。数据来自 /api/spotlight，
// 形状见 api/types.ts 的 Spotlight（每部作品是 SpotItem，status 说明它此刻到了哪一步）。
const INTERVAL = 9000;
const weekdays = ["", "周一", "周二", "周三", "周四", "周五", "周六", "周日"];
const typeNames: Record<string, string> = { Movie: "剧场版" };

// 上一次的结果先同步画出来，再在后台换成新的：从详情页返回时滚动位置原样恢复，
// 新开的页面也不用干等主视觉，海报墙更不会在它到达时被一下推到下面去。
// 内存里一份；本机再存一份，只拿当天的来画，更早的只借它的片架排布占位。
const STORE = "hoshi:spotlight";
const stored = ((): { day: string; data: SpotlightFeed } | null => {
  try {
    const saved = JSON.parse(localStorage.getItem(STORE) || "null");
    return Array.isArray(saved?.data?.hero) && Array.isArray(saved.data.shelves) ? saved : null;
  } catch {
    return null;
  }
})();
let remembered: SpotlightFeed | null =
  stored?.day === new Date().toDateString() ? stored.data : null;
let layout: Shelf["style"][] = stored
  ? stored.data.shelves.map((shelf) => shelf.style)
  : ["poster", "lockup", "ranked"];

function remember(data: SpotlightFeed) {
  remembered = data;
  layout = data.shelves.map((shelf) => shelf.style);
  try {
    localStorage.setItem(STORE, JSON.stringify({ day: new Date().toDateString(), data }));
  } catch {
    // 本机存储不可用（隐私模式、配额满）时只留在内存里。
  }
}

addEventListener("hoshi:signed-out", () => {
  remembered = null;
  try {
    localStorage.removeItem(STORE);
  } catch {
    // 本机存储不可用（隐私模式、配额满）时只留在内存里。
  }
});

// 画过的横幅再出现时不再从底色里淡入一遍。
const painted = new Set<string>();

function facts(item: SpotItem, today?: number | null) {
  const out: string[] = [];
  if (item.type) out.push(typeNames[item.type] || item.type);
  const year = (item.date || "").slice(0, 4);
  if (/^\d{4}$/.test(year)) out.push(year);
  if (item.weekday)
    out.push(item.weekday === today ? "今天更新" : "每" + weekdays[item.weekday] + "更新");
  return out;
}

// 这一句话回答「它现在到哪一步了」，主视觉和片架卡片共用。
// 就绪的作品不写这句话，片名后面跟一个就绪标记：label 是标记的意思，plex 决定它的样子，
// rest 是除此之外还值得说的（一共几集、看到哪了）。
function standing(item: SpotItem): {
  text: string;
  tone: "new" | "progress" | "ready";
  plex?: boolean;
  label?: string;
  rest?: string;
} {
  const status = item.status;
  if (!status || status.state === "new") return { text: "未收", tone: "new" };
  const plex = status.plex && status.plex !== "off";
  const done = (plex ? status.ready : status.settled) || 0;
  const many = !!status.total && status.total > 1;
  const count = many ? ` ${done}/${status.total}` : "";
  if (status.state === "progress") {
    return { text: (status.airing ? "追更中" : "进行中") + count, tone: "progress" };
  }
  const watch = watchText(status, item.type === "Movie" || item.type === "剧场版");
  const seen = watch && status.watch?.state !== "unwatched" ? watch : "";
  const label = plex ? "Plex 就绪" : "已就绪";
  return {
    text: label + count + (seen ? " · " + seen : ""),
    tone: "ready",
    plex: !!plex,
    label,
    rest: [many ? status.total + " 集" : "", seen].filter(Boolean).join(" · "),
  };
}

// 片架卡片点进去去哪：这一季已经有片单的（就绪或进行中）直接去片单看进度、管文件。
// 条目页是用来选季和片源的，对它们只会提示「已有片单」，白绕一步。
// 停在卡片上就先去取片单，点下去不用再等。
function cardLink(item: SpotItem) {
  const id = item.status?.collection_id;
  return id ? { href: "#/collections/" + id, ...warmCollection(id) } : { href: item.href };
}

// 这里不播放。按钮做的是下一步该做的事：去收、去看进度，或者去 Plex。
function primaryAction(item: SpotItem): { href: string; label: string; external?: boolean } {
  const status = item.status;
  if (status?.state === "ready" && status.open_url) {
    return { href: status.open_url, label: "在 Plex 中打开", external: true };
  }
  if (status?.collection_id) {
    return {
      href: "#/collections/" + status.collection_id,
      label: status.state === "ready" ? "查看片库条目" : "查看进度",
    };
  }
  if (status?.state === "ready") return { href: item.href, label: "查看详情" };
  return { href: item.href, label: item.type === "Movie" ? "找片源下载" : "订阅追更" };
}

function useStillMotion() {
  const [still, setStill] = useState(
    () => window.matchMedia?.("(prefers-reduced-motion: reduce)").matches ?? false,
  );
  useEffect(() => {
    const query = window.matchMedia?.("(prefers-reduced-motion: reduce)");
    if (!query) return;
    const update = () => setStill(query.matches);
    query.addEventListener("change", update);
    return () => query.removeEventListener("change", update);
  }, []);
  return still;
}

// 加载失败的图片记下来，退回到下一种画法（横幅 → 海报 → 纯色；Logo → 文字）。
function useBroken() {
  const [broken, setBroken] = useState<string[]>([]);
  return {
    ok: (url?: string | null): url is string => Boolean(url) && !broken.includes(url!),
    fail: (url: string) => setBroken((list) => (list.includes(url) ? list : [...list, url])),
  };
}

function Hero({ items, today }: { items: SpotItem[]; today?: number | null }) {
  const count = items.length;
  // 记住正在看的是哪一部而不是第几张：新结果到达、顺序变了，画面也不跳到别的作品。
  const [picked, setPicked] = useState<string | null>(null);
  const [hold, setHold] = useState(false);
  const [onScreen, setOnScreen] = useState(true);
  const root = useRef<HTMLElement>(null);
  const swipe = useRef<number | null>(null);
  const still = useStillMotion();
  const images = useBroken();
  const found = items.findIndex((slide) => slide.key === picked);
  const current = found < 0 ? 0 : found;
  const item = items[current];
  const running = count > 1 && !hold && onScreen && !still;
  const show = (position: number) => setPicked(items[(position + count) % count].key);
  const step = (delta: number) => show(current + delta);
  // 只请求眼前这张和下一张的横幅，第一张不用和其余五张抢带宽；看过的留着。
  const near = useRef(new Set<string>());
  near.current.add(item.key);
  if (count > 1) near.current.add(items[(current + 1) % count].key);
  const [, repaint] = useState(0);
  const mark = (url: string) => {
    if (painted.has(url)) return;
    painted.add(url);
    repaint((n) => n + 1);
  };

  useEffect(() => {
    if (!running) return;
    const timer = window.setTimeout(() => show(current + 1), INTERVAL);
    return () => window.clearTimeout(timer);
  }, [running, current, count, items]);
  useEffect(() => {
    const element = root.current;
    if (!element) return;
    let inView = true;
    const update = () => setOnScreen(inView && !document.hidden);
    const observer = new IntersectionObserver(
      ([entry]) => {
        inView = entry.isIntersecting;
        update();
      },
      { threshold: 0.35 },
    );
    observer.observe(element);
    document.addEventListener("visibilitychange", update);
    return () => {
      observer.disconnect();
      document.removeEventListener("visibilitychange", update);
    };
  }, []);

  const meta = facts(item, today);
  const place = standing(item);
  const action = primaryAction(item);
  const logo = images.ok(item.logo) ? item.logo : null;
  const tone = useLogoTone(logo);
  return (
    <section
      ref={root}
      className="spotlight"
      aria-roledescription="carousel"
      aria-label="精选"
      onMouseEnter={() => setHold(true)}
      onMouseLeave={() => setHold(false)}
      onFocus={() => setHold(true)}
      onBlur={(event) => {
        if (!event.currentTarget.contains(event.relatedTarget as Node | null)) setHold(false);
      }}
      onKeyDown={(event) => {
        if (count < 2 || (event.target as HTMLElement).closest("input, textarea, select")) return;
        if (event.key === "ArrowRight") step(1);
        if (event.key === "ArrowLeft") step(-1);
      }}
      onTouchStart={(event) => {
        swipe.current = event.touches[0].clientX;
      }}
      onTouchEnd={(event) => {
        const start = swipe.current;
        swipe.current = null;
        if (start === null || count < 2) return;
        const moved = event.changedTouches[0].clientX - start;
        if (Math.abs(moved) > 48) step(moved < 0 ? 1 : -1);
      }}
    >
      <div className="spot-stage" aria-hidden="true">
        {items.map((slide, position) => {
          const active = position === current;
          const wide = images.ok(slide.backdrop) ? slide.backdrop : null;
          const poster = [slide.poster, slide.poster_fallback].find((url) => images.ok(url));
          // 图片加载后再从当前主题的底色中淡入。
          const fade = (url: string, name: string) => ({
            className: name + (painted.has(url) ? " is-loaded" : ""),
            alt: "",
            decoding: "async" as const,
            ref: (image: HTMLImageElement | null) => {
              if (image?.complete && image.naturalWidth) mark(url);
            },
            onLoad: () => mark(url),
          });
          return (
            <div key={slide.key} className={"spot-slide" + (active ? " is-active" : "")}>
              {!near.current.has(slide.key) ? null : wide ? (
                <img
                  {...fade(wide, "spot-wide")}
                  src={wide}
                  srcSet={
                    active && slide.backdrop_full && slide.backdrop_full !== wide
                      ? `${wide} 1280w, ${slide.backdrop_full} 2560w`
                      : undefined
                  }
                  sizes="100vw"
                  onError={() => images.fail(wide)}
                />
              ) : poster ? (
                <>
                  <img {...fade(poster, "spot-haze")} src={poster} onError={() => images.fail(poster)} />
                  <img {...fade(poster, "spot-poster")} src={poster} />
                </>
              ) : null}
            </div>
          );
        })}
        <div className="spot-scrim" />
      </div>
      <div className="spot-body" key={item.key}>
        <h2 className={"spot-title" + (logo ? " has-logo" : "")}>
          {logo ? (
            <img className={tone} src={logo} alt={item.title} onError={() => images.fail(logo)} />
          ) : (
            item.title
          )}
        </h2>
        <p className="spot-facts">
          {item.score ? (
            <span className="spot-score">
              <b aria-hidden="true">★</b>
              {item.score.toFixed(1)}
            </span>
          ) : null}
          {meta.map((text) => (
            <span key={text}>{text}</span>
          ))}
          {/* 「未收 / 追更中」跟在这一行最后，不再单独占一行；就绪的换成就绪标记加一句话。 */}
          {place.tone === "ready" ? (
            <span className="spot-standing is-ready">
              <ReadyBadge plex={place.plex} quiet />
              {[place.label, place.rest].filter(Boolean).join(" · ")}
            </span>
          ) : (
            <span className={"spot-standing is-" + place.tone}>{place.text}</span>
          )}
        </p>
        {item.overview ? <p className="spot-overview">{item.overview}</p> : null}
        <div className="spot-actions">
          <a
            className="spot-primary"
            href={action.href}
            {...(action.external ? { target: "_blank", rel: "noreferrer" } : {})}
            {...(item.status?.collection_id && !action.external
              ? warmCollection(item.status.collection_id)
              : {})}
          >
            <Icon
              name={action.external ? "external" : place.tone === "new" ? "download" : "right"}
            />
            {action.label}
          </a>
          {action.external && item.status?.collection_id && (
            <a className="spot-quiet" href={"#/collections/" + item.status.collection_id}>
              管理文件
            </a>
          )}
        </div>
      </div>
      {count > 1 && (
        <>
          <button
            type="button"
            className="spot-arrow is-prev"
            aria-label="上一部精选"
            onClick={() => step(-1)}
          >
            <Icon name="left" />
          </button>
          <button
            type="button"
            className="spot-arrow is-next"
            aria-label="下一部精选"
            onClick={() => step(1)}
          >
            <Icon name="right" />
          </button>
          <div className="spot-dots">
            {items.map((slide, position) => (
              <button
                type="button"
                key={slide.key}
                className={position === current ? "is-active" : ""}
                aria-label={`精选 ${position + 1}：${slide.title}`}
                aria-current={position === current ? "true" : undefined}
                onClick={() => show(position)}
              >
                {position === current && (
                  <i
                    key={current + (running ? ":run" : ":hold")}
                    className={running ? "is-running" : ""}
                    style={{ animationDuration: INTERVAL + "ms" }}
                  />
                )}
              </button>
            ))}
          </div>
        </>
      )}
    </section>
  );
}

function ShelfCard({ item, style, rank, today }: { item: SpotItem; style: Shelf["style"]; rank: number; today?: number | null }) {
  const images = useBroken();
  const poster = [item.poster, item.poster_fallback].find((url) => images.ok(url));
  const logo = images.ok(item.logo) ? item.logo : null;
  const tone = useLogoTone(style === "lockup" ? logo : null);
  const place = standing(item);
  const link = cardLink(item);
  // 就绪的作品在片名后面跟一个就绪标记，鼠标停上去能看到集数和看到哪了。
  const name = (
    <span className="shelf-name">
      <span className="shelf-title">{item.title}</span>
      {place.tone === "ready" && <ReadyBadge plex={place.plex} label={place.text} />}
    </span>
  );
  if (style === "lockup") {
    const wide = images.ok(item.backdrop) ? item.backdrop : null;
    return (
      <a className="shelf-card is-lockup" {...link} title={item.title}>
        <span className="lockup-art">
          {wide ? (
            <img className="lockup-wide" src={wide} alt="" loading="lazy" onError={() => images.fail(wide)} />
          ) : poster ? (
            <>
              <img className="lockup-haze" src={poster} alt="" loading="lazy" onError={() => images.fail(poster)} />
              <img className="lockup-poster" src={poster} alt="" loading="lazy" />
            </>
          ) : null}
          {logo ? (
            <img className={"lockup-logo" + tone} src={logo} alt="" loading="lazy" onError={() => images.fail(logo)} />
          ) : (
            <span className="lockup-title">{item.title}</span>
          )}
        </span>
        {name}
        <span className={"shelf-sub shelf-standing is-" + place.tone}>
          {place.tone === "ready" ? place.rest || facts(item, today).join(" · ") : place.text}
        </span>
      </a>
    );
  }
  return (
    <a className={"shelf-card is-" + style} {...link} title={item.title}>
      {style === "ranked" && (
        <span className={"shelf-rank" + (rank >= 10 ? " is-double" : "")} aria-hidden="true">
          {rank}
        </span>
      )}
      <span className="shelf-art">
        {poster ? (
          <img src={poster} alt="" loading="lazy" onError={() => images.fail(poster)} />
        ) : (
          <span className="shelf-blank">暂无封面</span>
        )}
        {place.tone === "progress" && (
          <span className="shelf-flag is-progress">
            <span>{place.text}</span>
          </span>
        )}
      </span>
      {name}
      <span className="shelf-sub">
        {item.score ? (
          <>
            <b aria-hidden="true">★</b> {item.score.toFixed(1)}
          </>
        ) : (
          "暂无评分"
        )}
        {item.weekday && style !== "poster"
          ? " · " + (item.weekday === today ? "今天" : weekdays[item.weekday])
          : ""}
      </span>
    </a>
  );
}

// 电脑上按住鼠标左右拖动片架；手机上的手指滑动交给浏览器原生滚动。
// 松手后顺着甩出去的速度再滑一段，平滑停在最近一张卡片的左边（和手指滑动的吸附一致，不会突然跳一下）。
// 拖过之后的那一下点击不算数，免得拖完就点进了某部作品。
function useDragScroll(row: React.RefObject<HTMLDivElement | null>) {
  const still = useStillMotion();
  const calm = useRef(still);
  calm.current = still;
  useEffect(() => {
    const element = row.current;
    if (!element) return;
    let start: { id: number; x: number; left: number } | null = null;
    let dragging = false;
    let dragged = false;
    let trail: { x: number; t: number }[] = [];
    // 每次松手都换一个号，上一次滑动的收尾不会误关这一次的。
    let settling = 0;
    // 离 goal 最近的停靠点：每张卡片的左边，以及滑到底的位置。
    const nearestStop = (goal: number) => {
      const end = element.scrollWidth - element.clientWidth;
      const origin = element.getBoundingClientRect().left - element.scrollLeft;
      let best = Math.max(0, Math.min(end, goal));
      let gap = Infinity;
      const stops = [end, ...Array.from(element.children, (card) => card.getBoundingClientRect().left - origin)];
      for (const stop of stops) {
        const place = Math.max(0, Math.min(end, stop));
        if (Math.abs(place - goal) < gap) {
          gap = Math.abs(place - goal);
          best = place;
        }
      }
      return best;
    };
    const settle = (goal: number) => {
      const ticket = ++settling;
      // 先挂上「滑行中」再摘「拖动中」：中间不能有一刻打开吸附，否则浏览器会直接跳过去。
      element.classList.add("is-gliding");
      element.classList.remove("is-dragging");
      const target = nearestStop(goal);
      const deadline = performance.now() + 1500;
      // 真滑到停靠点了（或者被别的滚动打断、等太久了）才把吸附还回去。
      const check = () => {
        if (ticket !== settling) return;
        if (Math.abs(element.scrollLeft - target) >= 1 && performance.now() < deadline) {
          window.setTimeout(check, 120);
          return;
        }
        element.classList.remove("is-gliding");
      };
      element.scrollTo({ left: target, behavior: calm.current ? "auto" : "smooth" });
      check();
    };
    const down = (event: PointerEvent) => {
      if (event.pointerType !== "mouse" || event.button !== 0) return;
      start = { id: event.pointerId, x: event.clientX, left: element.scrollLeft };
      dragging = false;
      dragged = false;
      trail = [{ x: event.clientX, t: event.timeStamp }];
    };
    const move = (event: PointerEvent) => {
      if (!start || event.pointerId !== start.id) return;
      const moved = event.clientX - start.x;
      if (!dragging) {
        // 手抖几个像素还算点击。
        if (Math.abs(moved) < 6) return;
        dragging = dragged = true;
        settling++;
        element.setPointerCapture(event.pointerId);
        element.classList.add("is-dragging");
        element.classList.remove("is-gliding");
        window.getSelection()?.removeAllRanges();
        // 上一次松手的滑动还没停的话，从它此刻的位置接着拖。
        start.left = element.scrollLeft + moved;
      }
      element.scrollLeft = start.left - moved;
      trail.push({ x: event.clientX, t: event.timeStamp });
      if (trail.length > 8) trail.shift();
    };
    const release = (event: PointerEvent) => {
      if (!start || event.pointerId !== start.id) return;
      start = null;
      if (!dragging) return;
      dragging = false;
      if (element.hasPointerCapture(event.pointerId)) element.releasePointerCapture(event.pointerId);
      // 松手后紧跟着的那次点击才吞掉；没有点击（比如在窗口外松手）也不留到下一次。
      window.setTimeout(() => {
        dragged = false;
      });
      // 最后 100 毫秒的平均速度（像素 / 毫秒），按减速滑行估算还能再滑多远。
      const recent = trail.filter((point) => event.timeStamp - point.t < 100);
      let velocity = 0;
      if (event.type === "pointerup" && !calm.current && recent.length > 1) {
        const first = recent[0];
        const last = recent[recent.length - 1];
        if (last.t > first.t) velocity = -(last.x - first.x) / (last.t - first.t);
      }
      const carry = Math.abs(velocity) > 0.3 ? Math.max(-4, Math.min(4, velocity)) * 260 : 0;
      settle(element.scrollLeft + carry);
    };
    const swallowClick = (event: MouseEvent) => {
      if (!dragged) return;
      dragged = false;
      event.preventDefault();
      event.stopPropagation();
    };
    // 不让浏览器把链接、图片当成要拖走的东西，否则拖动会被它打断。
    const noNativeDrag = (event: DragEvent) => event.preventDefault();
    element.addEventListener("pointerdown", down);
    element.addEventListener("pointermove", move);
    element.addEventListener("pointerup", release);
    element.addEventListener("pointercancel", release);
    element.addEventListener("click", swallowClick, true);
    element.addEventListener("dragstart", noNativeDrag);
    return () => {
      settling++;
      element.removeEventListener("pointerdown", down);
      element.removeEventListener("pointermove", move);
      element.removeEventListener("pointerup", release);
      element.removeEventListener("pointercancel", release);
      element.removeEventListener("click", swallowClick, true);
      element.removeEventListener("dragstart", noNativeDrag);
    };
  }, [row]);
}

function ShelfRow({ shelf, today }: { shelf: Shelf; today?: number | null }) {
  const row = useRef<HTMLDivElement>(null);
  useDragScroll(row);
  const [edge, setEdge] = useState({ start: true, end: true });
  useEffect(() => {
    const element = row.current;
    if (!element) return;
    const measure = () =>
      setEdge({
        start: element.scrollLeft <= 4,
        end: element.scrollLeft + element.clientWidth >= element.scrollWidth - 4,
      });
    measure();
    element.addEventListener("scroll", measure, { passive: true });
    const observer = new ResizeObserver(measure);
    observer.observe(element);
    return () => {
      element.removeEventListener("scroll", measure);
      observer.disconnect();
    };
  }, [shelf.items.length]);
  const page = (direction: number) =>
    row.current?.scrollBy({ left: direction * row.current.clientWidth * 0.82, behavior: "smooth" });
  return (
    <section className={"shelf shelf-" + shelf.style} aria-label={shelf.title}>
      <header className="shelf-head">
        <h2>
          <a href={shelf.href}>
            {shelf.title}
            <Icon name="right" />
          </a>
        </h2>
      </header>
      <div className="shelf-frame">
        <div className="shelf-row" ref={row}>
          {shelf.items.map((item, position) => (
            <ShelfCard key={item.key} item={item} style={shelf.style} rank={position + 1} today={today} />
          ))}
        </div>
        {!edge.start && (
          <button type="button" className="shelf-arrow is-prev" aria-label={shelf.title + "：向前"} onClick={() => page(-1)}>
            <Icon name="left" />
          </button>
        )}
        {!edge.end && (
          <button type="button" className="shelf-arrow is-next" aria-label={shelf.title + "：向后"} onClick={() => page(1)}>
            <Icon name="right" />
          </button>
        )}
      </div>
    </section>
  );
}

// 还没有可画的结果时：主视觉和片架按上次的排布先占住位置，海报墙从一开始就在它该在的地方。
function Waiting() {
  return (
    <>
      <div className="spotlight is-waiting" aria-hidden="true" />
      <div className="shelves is-waiting" aria-hidden="true">
        {layout.map((style, n) => (
          <section key={n} className={"shelf shelf-" + style}>
            <header className="shelf-head">
              <h2>
                <i />
              </h2>
            </header>
            <div className="shelf-frame">
              <div className="shelf-row">
                {Array.from({ length: style === "lockup" ? 5 : 9 }, (_, i) => (
                  <span key={i} className={"shelf-card is-" + style}>
                    {style === "ranked" && <span className="shelf-rank">{i + 1}</span>}
                    <span className={style === "lockup" ? "lockup-art" : "shelf-art"} />
                    <span className="shelf-name">
                      <i />
                    </span>
                    <span className="shelf-sub">
                      <i />
                    </span>
                  </span>
                ))}
              </div>
            </div>
          </section>
        ))}
      </div>
    </>
  );
}

export function Spotlight() {
  const [data, setData] = useState<SpotlightFeed | null>(remembered);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    const controller = new AbortController();
    api<SpotlightFeed>("/spotlight", "GET", undefined, controller.signal)
      .then((fresh) => {
        remember(fresh);
        setData(fresh);
      })
      .catch(() => {
        if (!controller.signal.aborted) setFailed(true);
      });
    return () => controller.abort();
  }, []);
  if (!data) return failed ? null : <Waiting />;
  if (!data.hero.length) return null;
  return (
    <>
      <Hero items={data.hero} today={data.today_weekday} />
      {data.shelves.length > 0 && (
        <div className="shelves">
          {data.shelves.map((shelf) => (
            <ShelfRow key={shelf.key} shelf={shelf} today={data.today_weekday} />
          ))}
        </div>
      )}
    </>
  );
}
