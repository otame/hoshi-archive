import React, { useState } from "react";

// 首页精选和作品页主视觉共用的画法：有横幅铺横幅，没有就用海报（模糊的一张垫底、清晰的一张靠右）。

/** 加载失败的图片记下来，退回到下一种画法（横幅 → 海报 → 纯色；Logo → 文字）。 */
export function useBroken() {
  const [broken, setBroken] = useState<string[]>([]);
  return {
    ok: (url?: string | null): url is string => Boolean(url) && !broken.includes(url!),
    fail: (url: string) => setBroken((list) => (list.includes(url) ? list : [...list, url])),
  };
}

export type Fade = (url: string, name: string) => React.ImgHTMLAttributes<HTMLImageElement> & {
  ref: (image: HTMLImageElement | null) => void;
};

/**
 * 主视觉里的图加载好之后才从当前主题的底色中淡入（加 is-loaded）；
 * 记在 painted 里的图再出现时直接亮着，不再淡入一遍。painted 由调用方各自持有。
 */
export function useFadeIn(painted: Set<string>, fail: (url: string) => void): Fade {
  const [, repaint] = useState(0);
  const mark = (url: string) => {
    if (painted.has(url)) return;
    painted.add(url);
    repaint((n) => n + 1);
  };
  return (url, name) => ({
    className: name + (painted.has(url) ? " is-loaded" : ""),
    src: url,
    alt: "",
    decoding: "async",
    ref: (image) => {
      if (image?.complete && image.naturalWidth) mark(url);
    },
    onLoad: () => mark(url),
    onError: () => fail(url),
  });
}

/**
 * 主视觉的画面本身（不含渐暗层和文字）：
 * 有横幅就铺横幅，sharp 是加载好之后再叠上去的高清版；没有横幅就用海报 still。
 */
export function SpotPicture({
  fade,
  wide,
  wideProps,
  sharp,
  still,
}: {
  fade: Fade;
  wide?: string | null;
  /** 横幅的额外属性，例如首页精选的 srcSet / sizes。 */
  wideProps?: React.ImgHTMLAttributes<HTMLImageElement>;
  sharp?: string | null;
  still?: string | null;
}) {
  if (wide) {
    return (
      <>
        <img {...fade(wide, "spot-wide")} {...wideProps} />
        {sharp && <img {...fade(sharp, "spot-wide is-sharp")} />}
      </>
    );
  }
  if (still) {
    return (
      <>
        <img {...fade(still, "spot-haze")} />
        <img {...fade(still, "spot-poster")} />
      </>
    );
  }
  return null;
}
