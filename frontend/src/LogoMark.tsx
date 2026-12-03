import { CSSProperties, ReactNode, useId } from "react";
import "./logo-mark.css";

/*
 * 动态 Logo：去掉主星的 /art/logo-orbit-base.svg 作为静止底图，上下各叠一层只含动画元素的 SVG。
 * 底图带多重模糊滤镜，保持为 <img> 只栅格化一次；动起来的是星点和主星。
 * 坐标与 logo.svg 的 128×128 viewBox 一致。减少动态效果时直接显示完整的原版 logo.svg。
 *
 * 星环是按飘带主体（含左下弯头与盘右出缘段）拟合出的标准椭圆：环绕星点、主星与延长星轨共用同一条轨道。
 * 环绕的星点在外层先压扁再旋转、内层反向旋转并还原，得到的正是匀速圆周运动的透视投影：盘前快、两端慢。
 * 经过盘前时画在底图之上，绕到盘后时画在底图之下，透过玻璃盘自然变暗。
 *
 * 飘带离开盘右缘后原本几乎笔直地扎进主星，若拖到末端再硬拐回椭圆，右上角会折出尖弯。
 * 因此在飘带刚出盘右缘、与椭圆重合且切线一致的位置（转角 47°）就交由动画层接管：
 * 底图里的飘带在此之后淡出（logo-orbit-base.svg 的 g-tip-fade），动画层沿标准椭圆一笔续画，
 * 宽度与配色平滑收细，自然绕过右上弧顶、越过盘顶、绕到盘后，最后在左端钻进飘带弯头正中。
 * 延长部分随主星第一圈长出，之后一直保留；主星在转角 8° 起步，绕盘后时从盘上缘切入、出盘左缘切回盘前。
 */

const ORBIT_SECONDS = 12;
const HERO_SECONDS = 18;

// 轨道是压扁成椭圆的圆：中心、半长轴、短长轴之比、倾角，以及起点所在的转角（度）
type Orbit = { cx: number; cy: number; a: number; ratio: number; tilt: number; start: number };
const RING: Orbit = { cx: 59.14, cy: 63.88, a: 52.0, ratio: 0.398, tilt: -36.44, start: 0 };
const HERO: Orbit = { ...RING, start: 8 };

function orbitPoint(o: Orbit, deg: number): [number, number] {
  const t = (o.tilt * Math.PI) / 180;
  const th = (deg * Math.PI) / 180;
  const x = o.a * Math.cos(th);
  const y = o.a * o.ratio * Math.sin(th);
  return [o.cx + x * Math.cos(t) - y * Math.sin(t), o.cy + x * Math.sin(t) + y * Math.cos(t)];
}
const HERO_STAR =
  "M105.5 15.0C106.4 28.4 108.6 32.8 122.5 34.5C108.6 36.2 106.4 40.6 105.5 51.2" +
  "C104.6 40.6 102.4 36.2 88.5 34.5C102.4 32.8 104.6 28.4 105.5 15.0Z";
const SPARKLE =
  "M0 -10C0.33 -2.17 2.17 -0.33 10 0C2.17 0.33 0.33 2.17 0 10" +
  "C-0.33 2.17 -2.17 0.33 -10 0C-2.17 -0.33 -0.33 -2.17 0 -10Z";

// logo.svg 里的星环飘带轮廓，流光只在飘带内部可见
const RIBBON =
  "M27.5 70.0C16.5 76.2 9.4 86.2 12.6 94.6C17.6 107.6 45.0 102.6 69.4 86.8" +
  "C90.0 73.4 102.2 56.4 106.2 35.4L104.2 35.2C97.6 53.6 82.6 71.0 60.8 83.4" +
  "C37.8 96.4 22.0 97.4 19.6 92.2C17.8 88.2 21.8 80.4 31.2 73.8Z";

// 两颗环绕星，相位相差半圈；各自拖一条由密集光点叠成的尾迹，
// 经过盘前时再带起一段沿飘带流动的光
const RIDERS = [
  { phase: 0, size: 1, trail: 12, flow: 5 },
  { phase: 0.5, size: 0.62, trail: 7, flow: 3 },
];
const TRAIL_LAG = 0.055;
const FLOW_LAG = 0.16;

// 周边闪烁的小星：[x, y, 缩放, 色调, 周期秒, 延迟秒]
const SPARKS: [number, number, number, Tint, number, number][] = [
  [17, 21, 0.36, "c", 4.2, -0.4],
  [67, 9, 0.3, "v", 5.4, -2.6],
  [123, 11, 0.26, "c", 3.9, -2.2],
  [121, 64, 0.34, "p", 4.8, -1.1],
  [110, 104, 0.4, "c", 6.2, -3.9],
  [50, 119, 0.32, "p", 5.8, -0.9],
  [7, 58, 0.3, "v", 5.0, -4.4],
];
type Tint = "c" | "v" | "p";
const TINTS: Tint[] = ["c", "v", "p"];

type Layer = "front" | "back";
// ghost：主星绕到盘后时，在玻璃盘范围内再叠一层淡影，像隔着半透明玻璃看到它
type HeroLayer = Layer | "ghost";

function vars(values: Record<string, string>): CSSProperties {
  return values as CSSProperties;
}

function Rider({
  layer,
  delay,
  orbit = RING,
  seconds,
  hero = false,
  children,
}: {
  layer: HeroLayer;
  delay: number;
  orbit?: Orbit;
  seconds?: number;
  hero?: boolean;
  children: ReactNode;
}) {
  const { cx, cy, a, ratio, tilt, start } = orbit;
  const timing: Record<string, string> = { "--lm-delay": delay.toFixed(3) + "s" };
  if (seconds) timing["--lm-orbit"] = seconds + "s";
  return (
    <g transform={`translate(${cx} ${cy}) rotate(${tilt}) scale(1 ${ratio})`} style={vars(timing)}>
      <g className="lm-anim lm-spin">
        <g transform={`rotate(${start}) translate(${a} 0) rotate(${-start})`}>
          <g className="lm-anim lm-counter">
            <g transform={`scale(1 ${(1 / ratio).toFixed(4)}) rotate(${-tilt})`}>
              <g className={"lm-anim lm-" + (hero ? "hero-" : "") + layer}>{children}</g>
            </g>
          </g>
        </g>
      </g>
    </g>
  );
}

function riderDelay(phase: number, lag: number) {
  // 全部用负延迟：挂载瞬间就处在轨道上，不会先在起点停一下
  return lag - ORBIT_SECONDS * (1 + phase);
}

function Orbiters({ layer, id }: { layer: Layer; id: string }) {
  return (
    <>
      {RIDERS.flatMap(({ phase, size, trail }, n) =>
        // 从尾到头绘制，星头压在拖尾之上
        Array.from({ length: trail + 1 }, (_, k) => trail - k).map((i) => (
          <Rider key={n + "-" + i} layer={layer} delay={riderDelay(phase, i * TRAIL_LAG)}>
            <g transform={`scale(${size})`}>
              {i === 0 ? (
                <>
                  <circle r="6" fill={`url(#${id}-halo)`} />
                  <path d={SPARKLE} transform="scale(.46)" fill="#FFFFFF" opacity=".9" />
                  <circle r="1.3" fill="#FFFFFF" />
                </>
              ) : (
                <circle
                  r={(3.2 * (1 - (0.6 * i) / trail)).toFixed(2)}
                  fill={`url(#${id}-trail)`}
                  opacity={(0.5 * (1 - i / (trail + 1))).toFixed(2)}
                />
              )}
            </g>
          </Rider>
        )),
      )}
    </>
  );
}

function RibbonFlow({ id }: { id: string }) {
  return (
    <g clipPath={`url(#${id}-ribbon)`}>
      {RIDERS.flatMap(({ phase, size, flow }, n) =>
        Array.from({ length: flow }, (_, k) => flow - 1 - k).map((i) => (
          <Rider key={n + "-" + i} layer="front" delay={riderDelay(phase, i * FLOW_LAG)}>
            <circle
              r={(9 * size * (1 - (0.35 * i) / flow)).toFixed(2)}
              fill={`url(#${id}-flow)`}
              opacity={(0.75 * (1 - i / (flow + 0.5))).toFixed(2)}
            />
          </Rider>
        )),
      )}
    </g>
  );
}

// 原图里的主星，整体平移到以自身中心为原点，好让它骑在轨道上
function HeroStar({ id }: { id: string }) {
  const u = (name: string) => `url(#${id}-hs-${name})`;
  return (
    <g transform="translate(-105.5 -34.5)">
      <circle cx="105.5" cy="34.5" r="18" fill={u("halo")} />
      <path d={HERO_STAR} fill={u("base")} />
      <g clipPath={u("clip")}>
        <polygon fill={u("tl")} points="105.5,34.5 105.5,15.0 102.5,31.5" />
        <polygon fill={u("tr")} points="105.5,34.5 105.5,15.0 108.5,31.5" />
        <polygon fill={u("rt")} points="105.5,34.5 122.5,34.5 108.5,31.5" />
        <polygon fill={u("rb")} points="105.5,34.5 122.5,34.5 108.5,37.5" />
        <polygon fill={u("lt")} points="105.5,34.5 88.5,34.5 102.5,31.5" />
        <polygon fill={u("lb")} points="105.5,34.5 88.5,34.5 102.5,37.5" />
        <polygon fill="#E6F8FF" points="105.5,34.5 105.5,51.2 102.5,37.5" />
        <polygon fill="#86D4FF" points="105.5,34.5 105.5,51.2 108.5,37.5" />
      </g>
      <path d={HERO_STAR} fill="none" stroke={u("rim")} strokeWidth="0.45" opacity=".76" />
      <path d="M80.0 34.5L105.5 33.85L126.5 34.5L105.5 35.15Z" fill={u("flare-h")} opacity=".92" />
      <path d="M96.5 25.5L106.05 33.95L114.5 43.5L104.95 35.05Z" fill={u("flare-d1")} opacity=".78" />
      <path d="M114.5 25.5L106.05 35.05L96.5 43.5L104.95 33.95Z" fill={u("flare-d2")} opacity=".78" />
      {/* 原图这里是一个模糊的白点；动起来的元素不用滤镜，改用径向渐变 */}
      <circle cx="105.5" cy="34.5" r="4.2" fill={u("core")} />
      <circle cx="105.5" cy="34.5" r="1.4" fill="#FFFFFF" />
    </g>
  );
}

// 主星离开后延伸出的星轨，连同飘带出盘右缘后的一截。
// 从转角 47° 起（飘带刚出盘缘、与椭圆重合度 < 0.05 单位），沿标准椭圆以 0.5° 步长一路画到 -178°，
// 保持曲率连续单调、右上弯角饱满圆润，主星始终贴在中心线上。
const TRACK_START = 47;
const TRACK_END = -178;
const TRACK_STEP = 0.5;
const TRACK_OPAQUE_FROM = 4.5; // 起笔后多少长度内淡入（与底图 g-tip-fade 交叉衔接）
// 宽度随走过的长度平滑收细：起笔处与原飘带同宽（5.08）、收窄速度相近（每单位 0.125），
// 之后越收越慢，趋近 1.2。
const TRACK_WIDTH_START = 5.08;
const TRACK_WIDTH_FINAL = 1.2;
const TRACK_WIDTH_DECAY = (TRACK_WIDTH_START - TRACK_WIDTH_FINAL) / 0.125;
function trackWidth(along: number) {
  return TRACK_WIDTH_FINAL + (TRACK_WIDTH_START - TRACK_WIDTH_FINAL) * Math.exp(-along / TRACK_WIDTH_DECAY);
}
// 三层叠出原飘带末端的样子：两侧薄荷青描边、浅青色带身、中间一道白色高光。
// [名称, 占带宽的比例, 额外加宽]：原飘带外缘还有一圈 0.65 宽的描边，描边层要多出这一圈
const TRACK_LAYERS: [string, number, number][] = [
  ["edge", 1, 0.6],
  ["body", 0.76, 0],
  ["core", 0.3, 0],
];

function buildTrack() {
  const steps = Math.round((TRACK_START - TRACK_END) / TRACK_STEP);
  const spine: [number, number][] = Array.from({ length: steps + 1 }, (_, i) =>
    orbitPoint(HERO, TRACK_START - i * TRACK_STEP),
  );

  const along = [0];
  for (let i = 1; i < spine.length; i++) {
    along.push(along[i - 1] + Math.hypot(spine[i][0] - spine[i - 1][0], spine[i][1] - spine[i - 1][1]));
  }
  const total = along[along.length - 1];
  const fmt = ([x, y]: [number, number]) => x.toFixed(2) + " " + y.toFixed(2);

  const normals = spine.map((_, i) => {
    const [px, py] = spine[Math.max(i - 1, 0)];
    const [nx, ny] = spine[Math.min(i + 1, spine.length - 1)];
    const len = Math.hypot(nx - px, ny - py);
    return [-(ny - py) / len, (nx - px) / len];
  });
  const outlines = Object.fromEntries(
    TRACK_LAYERS.map(([name, share, extra]) => {
      const left: [number, number][] = [];
      const right: [number, number][] = [];
      spine.forEach(([x, y], i) => {
        const half = (trackWidth(along[i]) * share + extra) / 2;
        left.push([x + normals[i][0] * half, y + normals[i][1] * half]);
        right.push([x - normals[i][0] * half, y - normals[i][1] * half]);
      });
      return [name, "M" + left.map(fmt).join("L") + "L" + right.reverse().map(fmt).join("L") + "Z"];
    }),
  );

  // 露出多少跟着主星走：主星和星轨走同一条椭圆，直接按转角对应到中心线上的弧长
  const frames: string[] = [];
  for (let deg = HERO.start; deg > TRACK_END; deg -= 3) {
    const idx = Math.round((TRACK_START - deg) / TRACK_STEP);
    const pct = (((HERO.start - deg) / 360) * 100).toFixed(2);
    frames.push(`${pct}% { stroke-dashoffset: ${(1000 * (1 - along[idx] / total)).toFixed(1)}px; }`);
  }
  frames.push(`${(((HERO.start - TRACK_END) / 360) * 100).toFixed(2)}% { stroke-dashoffset: 0px; }`);
  frames.push("100% { stroke-dashoffset: 0px; }");

  const opaque = spine[along.findIndex((d) => d >= TRACK_OPAQUE_FROM)];
  return {
    outlines,
    spine: "M" + spine.map(fmt).join("L"),
    start: spine[0],
    opaque,
    keyframes: "@keyframes lm-track-reveal {" + frames.join(" ") + "}",
  };
}
const TRACK = buildTrack();

function HeroTrack({ part, id }: { part: "front" | "back" | "ghost"; id: string }) {
  const body = (
    <g className={"lm-track lm-track-" + part} mask={`url(#${id}-reveal)`}>
      {TRACK_LAYERS.map(([name]) => (
        <path key={name} d={TRACK.outlines[name]} fill={`url(#${id}-track-${name})`} />
      ))}
    </g>
  );
  // 盘外右上那段（含重画的飘带末端）压在底图之上，起笔处在底图飘带上淡入；
  // 其余在底图之下：盘后那段隔着玻璃，到左端钻进飘带弯头
  if (part === "front") {
    return (
      <g clipPath={`url(#${id}-upper)`}>
        <g clipPath={`url(#${id}-outside)`}>
          <g mask={`url(#${id}-fadein)`}>{body}</g>
        </g>
      </g>
    );
  }
  if (part === "back") return <g clipPath={`url(#${id}-lower)`}>{body}</g>;
  return body;
}

function HeroOrbit({ layer, id }: { layer: HeroLayer; id: string }) {
  // 延迟为 0：挂载时正停在原图位置，随后先绕到盘后，再从左下转到盘前回到原位
  return (
    <Rider layer={layer} delay={0} orbit={HERO} seconds={HERO_SECONDS} hero>
      <HeroStar id={id} />
      <Glimmer x={0} y={0} scale={1} seconds={4.6} delay={-0.8} id={id} />
    </Rider>
  );
}

function Glimmer({
  x,
  y,
  scale,
  seconds,
  delay,
  id,
}: {
  x: number;
  y: number;
  scale: number;
  seconds: number;
  delay: number;
  id: string;
}) {
  return (
    <g transform={`translate(${x} ${y}) scale(${scale})`}>
      <g
        className="lm-anim lm-glimmer"
        style={vars({ "--lm-dur": seconds + "s", "--lm-delay": delay + "s" })}
      >
        <circle r="12" fill={`url(#${id}-glow)`} />
        <path d="M0 -17L0.85 0L0 17L-0.85 0Z" fill="#FFFFFF" />
        <path d="M-22 0L0 -0.75L22 0L0 0.75Z" fill="#FFFFFF" opacity=".9" />
        <circle r="1.9" fill="#FFFFFF" />
      </g>
    </g>
  );
}

function Spark({
  x,
  y,
  scale,
  fill,
  seconds,
  delay,
}: {
  x: number;
  y: number;
  scale: number;
  fill: string;
  seconds: number;
  delay: number;
}) {
  return (
    <g transform={`translate(${x} ${y}) scale(${scale})`}>
      <g
        className="lm-anim lm-spark"
        style={vars({ "--lm-dur": seconds + "s", "--lm-delay": delay + "s" })}
      >
        <path d={SPARKLE} fill={fill} />
        <circle r="1.6" fill="#FFFFFF" />
      </g>
    </g>
  );
}

export function LogoMark({ className }: { className?: string }) {
  // 侧栏与移动端顶栏会同时挂载，渐变 id 必须各自唯一
  const id = "lm" + useId().replace(/[^a-zA-Z0-9]/g, "");
  return (
    <span
      className={"logo-mark" + (className ? " " + className : "")}
      style={vars({ "--lm-orbit": ORBIT_SECONDS + "s" })}
      aria-hidden="true"
    >
      <svg className="logo-mark-back" viewBox="0 0 128 128" focusable="false">
        <defs>
          <Gradients id={id} />
        </defs>
        <Orbiters layer="back" id={id} />
        <HeroTrack part="back" id={id} />
        <HeroOrbit layer="back" id={id} />
      </svg>
      <img className="logo-mark-base" src="/art/logo-orbit-base.svg" alt="" width="128" height="128" />
      <img
        className="logo-mark-still"
        src="/art/logo.svg"
        alt=""
        width="128"
        height="128"
        loading="lazy"
      />
      <svg className="logo-mark-front" viewBox="0 0 128 128" focusable="false">
        <style>{TRACK.keyframes}</style>
        <defs>
          <Gradients id={id + "f"} />
        </defs>
        <RibbonFlow id={id + "f"} />
        <Orbiters layer="front" id={id + "f"} />
        <g clipPath={`url(#${id}f-disc)`}>
          <HeroTrack part="ghost" id={id + "f"} />
          <HeroOrbit layer="ghost" id={id + "f"} />
        </g>
        <HeroTrack part="front" id={id + "f"} />
        <HeroOrbit layer="front" id={id + "f"} />
        <Glimmer x={35.8} y={36.2} scale={0.5} seconds={3.8} delay={-2.4} id={id + "f"} />
        <Spark x={92.6} y={22.4} scale={0.32} fill={`url(#${id}f-p)`} seconds={3.3} delay={-1.7} />
        <Spark x={87.4} y={83.4} scale={0.28} fill={`url(#${id}f-c)`} seconds={4.4} delay={-0.3} />
        {SPARKS.map(([x, y, scale, tint, seconds, delay]) => (
          <Spark
            key={x + "," + y}
            x={x}
            y={y}
            scale={scale}
            fill={`url(#${id}f-${tint})`}
            seconds={seconds}
            delay={delay}
          />
        ))}
      </svg>
    </span>
  );
}

function Gradients({ id }: { id: string }) {
  return (
    <>
      <radialGradient id={id + "-halo"}>
        <stop offset="0%" stopColor="#FFFFFF" stopOpacity=".95" />
        <stop offset="24%" stopColor="#D4F6FF" stopOpacity=".62" />
        <stop offset="52%" stopColor="#B4A4FF" stopOpacity=".22" />
        <stop offset="100%" stopColor="#FFB0EA" stopOpacity="0" />
      </radialGradient>
      <radialGradient id={id + "-trail"}>
        <stop offset="0%" stopColor="#FFFFFF" stopOpacity=".95" />
        <stop offset="30%" stopColor="#C4F4FF" stopOpacity=".7" />
        <stop offset="62%" stopColor="#9CB2FF" stopOpacity=".22" />
        <stop offset="100%" stopColor="#8AA0FF" stopOpacity="0" />
      </radialGradient>
      <radialGradient id={id + "-glow"}>
        <stop offset="0%" stopColor="#FFFFFF" stopOpacity=".9" />
        <stop offset="22%" stopColor="#D6F2FF" stopOpacity=".5" />
        <stop offset="52%" stopColor="#C3AEFF" stopOpacity=".16" />
        <stop offset="100%" stopColor="#FFAEE8" stopOpacity="0" />
      </radialGradient>
      <radialGradient id={id + "-flow"}>
        <stop offset="0%" stopColor="#FFFFFF" stopOpacity=".95" />
        <stop offset="36%" stopColor="#D8F8FF" stopOpacity=".55" />
        <stop offset="70%" stopColor="#B8C8FF" stopOpacity=".16" />
        <stop offset="100%" stopColor="#B8C8FF" stopOpacity="0" />
      </radialGradient>
      <clipPath id={id + "-ribbon"}>
        <path d={RIBBON} />
      </clipPath>
      <clipPath id={id + "-disc"}>
        <circle cx="58" cy="66" r="37" />
      </clipPath>
      {/* 星轨：x 从 106 往左到 18 大致就是沿着它走。右端（起笔、末端、弯钩，x≥95）照抄原飘带末端的配色，
          越过盘顶时缓缓变得半透明、偏蓝，到左端接近飘带弯头的蓝 */}
      <linearGradient id={id + "-track-edge"} x1="106" y1="0" x2="18" y2="0" gradientUnits="userSpaceOnUse">
        <stop offset="0%" stopColor="#74EEDF" stopOpacity="0.92" />
        <stop offset="12.5%" stopColor="#74EEDF" stopOpacity="0.92" />
        <stop offset="22%" stopColor="#8FE6EC" stopOpacity="0.72" />
        <stop offset="34%" stopColor="#A2D2FA" stopOpacity="0.52" />
        <stop offset="48%" stopColor="#A6C4FF" stopOpacity="0.42" />
        <stop offset="75%" stopColor="#8AB0FF" stopOpacity="0.4" />
        <stop offset="100%" stopColor="#6A98FF" stopOpacity="0.48" />
      </linearGradient>
      <linearGradient id={id + "-track-body"} x1="106" y1="0" x2="18" y2="0" gradientUnits="userSpaceOnUse">
        <stop offset="0%" stopColor="#DDF6F8" stopOpacity="0.94" />
        <stop offset="12.5%" stopColor="#DDF6F8" stopOpacity="0.94" />
        <stop offset="22%" stopColor="#D4EEFB" stopOpacity="0.74" />
        <stop offset="34%" stopColor="#C2DEFF" stopOpacity="0.54" />
        <stop offset="48%" stopColor="#B2CEFF" stopOpacity="0.44" />
        <stop offset="75%" stopColor="#94B6FF" stopOpacity="0.4" />
        <stop offset="100%" stopColor="#7AA2FF" stopOpacity="0.46" />
      </linearGradient>
      <linearGradient id={id + "-track-core"} x1="106" y1="0" x2="18" y2="0" gradientUnits="userSpaceOnUse">
        <stop offset="0%" stopColor="#FFFFFF" stopOpacity="0.97" />
        <stop offset="12.5%" stopColor="#FFFFFF" stopOpacity="0.97" />
        <stop offset="22%" stopColor="#F6FBFF" stopOpacity="0.78" />
        <stop offset="34%" stopColor="#E6F2FF" stopOpacity="0.58" />
        <stop offset="48%" stopColor="#D4E4FF" stopOpacity="0.46" />
        <stop offset="75%" stopColor="#B4CAFF" stopOpacity="0.42" />
        <stop offset="100%" stopColor="#9CB6FF" stopOpacity="0.46" />
      </linearGradient>
      {/* 起笔处在底图飘带上淡入，免得露出一道切口 */}
      <linearGradient
        id={id + "-fadein-ramp"}
        x1={TRACK.start[0]}
        y1={TRACK.start[1]}
        x2={TRACK.opaque[0]}
        y2={TRACK.opaque[1]}
        gradientUnits="userSpaceOnUse"
      >
        <stop offset="0%" stopColor="#000000" />
        <stop offset="100%" stopColor="#FFFFFF" />
      </linearGradient>
      <mask id={id + "-fadein"} maskUnits="userSpaceOnUse" x="-20" y="-20" width="168" height="168">
        <rect x="-20" y="-20" width="168" height="168" fill={`url(#${id}-fadein-ramp)`} />
      </mask>
      <mask id={id + "-reveal"} maskUnits="userSpaceOnUse" x="-20" y="-20" width="168" height="168">
        <path
          className="lm-track-reveal"
          d={TRACK.spine}
          pathLength="1000"
          fill="none"
          stroke="#FFFFFF"
          strokeWidth="8"
          style={vars({ "--lm-orbit": HERO_SECONDS + "s", "--lm-delay": "0s" })}
        />
      </mask>
      <clipPath id={id + "-upper"}>
        <rect x="-20" y="-20" width="168" height="84" />
      </clipPath>
      <clipPath id={id + "-outside"}>
        <path clipRule="evenodd" d="M-20 -20H148V148H-20ZM58 29A37 37 0 1 0 58 103A37 37 0 1 0 58 29Z" />
      </clipPath>
      <clipPath id={id + "-lower"}>
        <circle cx="58" cy="66" r="37" />
        <rect x="-20" y="64" width="168" height="104" />
      </clipPath>
      <HeroGradients id={id + "-hs"} />
      {/* 星点色调走 CSS 变量，浅色主题换成更饱和的版本 */}
      {TINTS.map((tint) => (
        <radialGradient key={tint} id={id + "-" + tint}>
          <stop offset="0%" stopColor="#FFFFFF" />
          <stop offset="40%" style={{ stopColor: `var(--lm-${tint}-mid)` }} />
          <stop offset="100%" style={{ stopColor: `var(--lm-${tint}-edge)` }} />
        </radialGradient>
      ))}
    </>
  );
}

// 主星的渐变照抄 logo.svg（userSpaceOnUse，坐标仍是原图坐标）
type Stop = [number, string, number?];
const HERO_LINEAR: [string, number, number, number, number, Stop[]][] = [
  ["base", 89, 20, 122, 48, [[0, "#E4F8FF"], [42, "#84D8FF"], [74, "#B49EFF"], [100, "#FF9CE2"]]],
  ["tl", 105.5, 34.5, 105.5, 15, [[0, "#FFFFFF"], [56, "#EEF9FF"], [100, "#72DEFF"]]],
  ["tr", 105.5, 34.5, 105.5, 15, [[0, "#E8F6FF"], [52, "#B6AEFF"], [100, "#78A2FF"]]],
  ["lt", 105.5, 34.5, 88.5, 34.5, [[0, "#FFFFFF"], [56, "#EAF9FF"], [100, "#68E8FF"]]],
  ["rt", 105.5, 34.5, 122.5, 34.5, [[0, "#FFFFFF"], [54, "#F8EEFF"], [100, "#FF9CE2"]]],
  ["rb", 105.5, 34.5, 122.5, 34.5, [[0, "#C8E4FF"], [50, "#8E9CFF"], [100, "#68AEFF"]]],
  ["lb", 105.5, 34.5, 88.5, 34.5, [[0, "#C8F4FF"], [54, "#5CD2FF"], [100, "#52AAFF"]]],
  ["flare-h", 79, 34.5, 126.5, 34.5,
    [[0, "#52F2EC", 0], [26, "#74F0FF", 0.58], [50, "#FFFFFF", 1], [74, "#F4A0FF", 0.6], [100, "#FF94DA", 0]]],
  ["flare-d1", 96.5, 25.5, 114.5, 43.5,
    [[0, "#60ECFF", 0], [34, "#A6F4FF", 0.68], [50, "#FFFFFF", 1], [66, "#E4B0FF", 0.68], [100, "#FF9CE2", 0]]],
  ["flare-d2", 114.5, 25.5, 96.5, 43.5,
    [[0, "#FFA4E4", 0], [34, "#D8BAFF", 0.68], [50, "#FFFFFF", 1], [66, "#8EF2FF", 0.68], [100, "#58F0EE", 0]]],
  ["rim", 24, 28, 92, 102, [
    [0, "#FFFFFF", 0.98], [20, "#A6FAFF", 0.92], [42, "#B898FF", 0.84], [60, "#FF94DF", 0.9],
    [74, "#FFE0C2", 0.88], [88, "#66FFE8", 0.92], [100, "#E6FCFF", 0.98]]],
];

function stops(list: Stop[]) {
  return list.map(([offset, color, opacity]) => (
    <stop key={offset} offset={offset + "%"} stopColor={color} stopOpacity={opacity ?? 1} />
  ));
}

function HeroGradients({ id }: { id: string }) {
  return (
    <>
      <radialGradient id={id + "-halo"} cx="105.5" cy="34.5" r="18" gradientUnits="userSpaceOnUse">
        {stops([[0, "#FFFFFF", 0.96], [18, "#D4F4FF", 0.5], [42, "#AEBEFF", 0.2], [68, "#FFAEE8", 0.08], [100, "#78C8FF", 0]])}
      </radialGradient>
      <radialGradient id={id + "-core"} cx="105.5" cy="34.5" r="4.2" gradientUnits="userSpaceOnUse">
        {stops([[0, "#FFFFFF", 0.95], [50, "#FFFFFF", 0.8], [100, "#FFFFFF", 0]])}
      </radialGradient>
      {HERO_LINEAR.map(([name, x1, y1, x2, y2, list]) => (
        <linearGradient
          key={name}
          id={id + "-" + name}
          x1={x1}
          y1={y1}
          x2={x2}
          y2={y2}
          gradientUnits="userSpaceOnUse"
        >
          {stops(list)}
        </linearGradient>
      ))}
      <clipPath id={id + "-clip"}>
        <path d={HERO_STAR} />
      </clipPath>
    </>
  );
}
