import React, { useEffect, useRef, useState } from "react";
import { api, Icon } from "./ui";
import { useLogoTone } from "./logoTone";
import { watchText } from "./readiness";
import "./spotlight.css";

// 首页开场：几部带主视觉的精选，接着是横向片架。数据来自 /api/spotlight。
export interface SpotItem {
  key: string;
  href: string;
  subject_id: number | null;
  work: { provider: string; kind: string; source_id: string } | null;
  title: string;
  original_title?: string;
  date?: string;
  type?: string;
  score?: number | null;
  votes?: number;
  weekday?: number | null;
  in_library?: boolean;
  poster?: string | null;
  poster_fallback?: string | null;
  logo?: string | null;
  backdrop?: string | null;
  backdrop_full?: string | null;
  overview?: string;
  label?: string;
  status?: SpotStatus;
}
// 一部作品此刻的位置：还没收、在路上、还是已经可以去 Plex 看。
interface SpotStatus {
  state: "new" | "progress" | "ready";
  collection_id: string | null;
  airing?: boolean;
  total?: number;
  ready?: number;
  settled?: number;
  plex?: "off" | "listed" | "unseen";
  watch?: { state: string; watched: number; available: number; next: unknown } | null;
  open_url?: string;
}
interface Shelf {
  key: string;
  title: string;
  href: string;
  style: "poster" | "lockup" | "ranked";
  items: SpotItem[];
}
interface SpotData {
  hero: SpotItem[];
  shelves: Shelf[];
  today_weekday?: number | null;
}

const INTERVAL = 9000;
const weekdays = ["", "周一", "周二", "周三", "周四", "周五", "周六", "周日"];
const typeNames: Record<string, string> = { Movie: "剧场版" };

// 从详情页返回时要原样恢复滚动位置，所以上一次的结果留在内存里先同步画出来。
let remembered: SpotData | null = null;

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
function standing(item: SpotItem): { text: string; tone: "new" | "progress" | "ready" } {
  const status = item.status;
  if (!status || status.state === "new") return { text: "未收", tone: "new" };
  const plex = status.plex && status.plex !== "off";
  const done = (plex ? status.ready : status.settled) || 0;
  const count = status.total && status.total > 1 ? ` ${done}/${status.total}` : "";
  if (status.state === "progress") {
    return { text: (status.airing ? "追更中" : "进行中") + count, tone: "progress" };
  }
  const watch = watchText(status, item.type === "Movie" || item.type === "剧场版");
  const seen = watch && status.watch?.state !== "unwatched" ? " · " + watch : "";
  return { text: (plex ? "Plex 就绪" : "已就绪") + count + seen, tone: "ready" };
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
  const [index, setIndex] = useState(0);
  const [hold, setHold] = useState(false);
  const [onScreen, setOnScreen] = useState(true);
  const root = useRef<HTMLElement>(null);
  const swipe = useRef<number | null>(null);
  const still = useStillMotion();
  const images = useBroken();
  const current = Math.min(index, count - 1);
  const item = items[current];
  const running = count > 1 && !hold && onScreen && !still;
  const step = (delta: number) => setIndex((current + delta + count) % count);

  useEffect(() => {
    if (!running) return;
    const timer = window.setTimeout(() => setIndex((current + 1) % count), INTERVAL);
    return () => window.clearTimeout(timer);
  }, [running, current, count]);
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
          return (
            <div key={slide.key} className={"spot-slide" + (active ? " is-active" : "")}>
              {wide ? (
                <img
                  className="spot-wide"
                  src={wide}
                  srcSet={
                    active && slide.backdrop_full && slide.backdrop_full !== wide
                      ? `${wide} 1280w, ${slide.backdrop_full} 2560w`
                      : undefined
                  }
                  sizes="100vw"
                  alt=""
                  decoding="async"
                  onError={() => images.fail(wide)}
                />
              ) : poster ? (
                <>
                  <img className="spot-haze" src={poster} alt="" onError={() => images.fail(poster)} />
                  <img className="spot-poster" src={poster} alt="" />
                </>
              ) : null}
            </div>
          );
        })}
        <div className="spot-scrim" />
      </div>
      <div className="spot-body" key={item.key}>
        <p className="spot-label">
          {item.label || "精选"}
          <span className={"spot-standing is-" + place.tone}>{place.text}</span>
        </p>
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
        </p>
        {item.overview ? <p className="spot-overview">{item.overview}</p> : null}
        <div className="spot-actions">
          <a
            className="spot-primary"
            href={action.href}
            {...(action.external ? { target: "_blank", rel: "noreferrer" } : {})}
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
          <a
            className="spot-quiet"
            href="#/wall"
            onClick={(event) => {
              event.preventDefault();
              document.querySelector(".wall-view")?.scrollIntoView({ behavior: "smooth" });
            }}
          >
            浏览本季新番
            <Icon name="down" />
          </a>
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
                onClick={() => setIndex(position)}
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
  const year = (item.date || "").slice(0, 4);
  const logo = images.ok(item.logo) ? item.logo : null;
  const tone = useLogoTone(style === "lockup" ? logo : null);
  const place = standing(item);
  if (style === "lockup") {
    const wide = images.ok(item.backdrop) ? item.backdrop : null;
    return (
      <a className="shelf-card is-lockup" href={item.href} title={item.title}>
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
        <span className="shelf-name">{item.title}</span>
        <span className={"shelf-sub shelf-standing is-" + place.tone}>{place.text}</span>
      </a>
    );
  }
  return (
    <a className={"shelf-card is-" + style} href={item.href} title={item.title}>
      {style === "ranked" && (
        <span className="shelf-rank" aria-hidden="true">
          {rank}
        </span>
      )}
      <span className="shelf-art">
        {poster ? (
          <img src={poster} alt="" loading="lazy" onError={() => images.fail(poster)} />
        ) : (
          <span className="shelf-blank">暂无封面</span>
        )}
        {place.tone !== "new" && (
          <span className={"shelf-flag is-" + place.tone}>{place.text}</span>
        )}
      </span>
      <span className="shelf-name">{item.title}</span>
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

function ShelfRow({ shelf, today }: { shelf: Shelf; today?: number | null }) {
  const row = useRef<HTMLDivElement>(null);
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

export function Spotlight() {
  const [data, setData] = useState<SpotData | null>(remembered);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    const controller = new AbortController();
    api<SpotData>("/spotlight", "GET", undefined, controller.signal)
      .then((fresh) => {
        remembered = fresh;
        setData(fresh);
      })
      .catch(() => {
        if (!controller.signal.aborted) setFailed(true);
      });
    return () => controller.abort();
  }, []);
  if (!data) {
    // 先占住位置，海报墙就不会在主视觉到达时被推下去。
    return failed ? null : <div className="spotlight is-waiting" aria-hidden="true" />;
  }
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
