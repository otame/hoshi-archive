import React from "react";

/* 长曝光星轨：所有星星绕同一个极点转过同样的角度，只有半径、粗细和亮度不同。
   这正是真实星轨照片的样子，也是它不会看起来像随机虚线的原因。
   弧线由固定种子生成，每次打开都是同一片夜空。 */

const WIDTH = 1600;
const HEIGHT = 900;
const POLE = { x: 1270, y: -150 };
const SWEEP = 13;

function seeded(seed: number) {
  let state = seed;
  return () => {
    state = (state + 0x6d2b79f5) | 0;
    let t = Math.imul(state ^ (state >>> 15), 1 | state);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

function point(radius: number, degrees: number) {
  const angle = (degrees * Math.PI) / 180;
  return (
    (POLE.x + radius * Math.cos(angle)).toFixed(1) +
    " " +
    (POLE.y + radius * Math.sin(angle)).toFixed(1)
  );
}

const trails = (() => {
  const random = seeded(20261209);
  return Array.from({ length: 210 }, (_, index) => {
    const radius = 190 + 1010 * Math.pow(random(), 0.74);
    const middle = 10 + 160 * random();
    const tint = random();
    return {
      key: index,
      d:
        "M" +
        point(radius, middle - SWEEP / 2) +
        "A" +
        radius.toFixed(1) +
        " " +
        radius.toFixed(1) +
        " 0 0 1 " +
        point(radius, middle + SWEEP / 2),
      tone: tint > 0.9 ? "gold" : tint > 0.72 ? "blue" : "",
      width: 0.5 + random() * 0.8,
      opacity: 0.22 + Math.pow(random(), 1.6) * 0.78,
      delay: Math.round(random() * 520),
    };
  });
})();

export function StarTrails() {
  return (
    <svg
      className="star-trails"
      viewBox={"0 0 " + WIDTH + " " + HEIGHT}
      preserveAspectRatio="xMaxYMin slice"
      aria-hidden="true"
      focusable="false"
    >
      {trails.map((trail) => (
        <path
          key={trail.key}
          className={trail.tone ? "is-" + trail.tone : undefined}
          d={trail.d}
          pathLength={1}
          strokeWidth={trail.width.toFixed(2)}
          opacity={trail.opacity.toFixed(2)}
          style={{ animationDelay: trail.delay + "ms" }}
        />
      ))}
    </svg>
  );
}

/* 空状态用的小幅星轨：三道同心弧和一颗星。 */
export function TrailMark() {
  return (
    <svg
      className="trail-mark"
      width="72"
      height="48"
      viewBox="0 0 72 48"
      fill="none"
      aria-hidden="true"
      focusable="false"
    >
      <path d="M6 44A34 34 0 0 1 36 10" />
      <path d="M17 44A23 23 0 0 1 38 21" opacity=".7" />
      <path d="M28 44A12 12 0 0 1 39 32" opacity=".45" />
      <path
        className="trail-mark-star"
        d="M56 6C56.6 12.2 57.8 13.4 64 14C57.8 14.6 56.6 15.8 56 22C55.4 15.8 54.2 14.6 48 14C54.2 13.4 55.4 12.2 56 6Z"
      />
    </svg>
  );
}
