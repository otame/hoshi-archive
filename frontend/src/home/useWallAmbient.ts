import { useEffect, useState } from "react";

export function useWallAmbient(firstPoster?: string | null) {
  // 氛围背景：取当前（或悬停中）海报的颜色铺在页面顶部，两层交叉淡入。
  const [ambient, setAmbient] = useState<{ src: string; id: number }[]>([]);
  const showAmbient = (src?: string | null) =>
    src &&
    setAmbient((list) =>
      list[list.length - 1]?.src === src
        ? list
        : [...list.slice(-1), { src, id: (list[list.length - 1]?.id || 0) + 1 }],
    );
  useEffect(() => {
    showAmbient(firstPoster);
  }, [firstPoster]);
  return { ambient, showAmbient };
}
