import React from "react";

const paths = {
  home: "m3 10 9-7 9 7v10h-6v-6H9v6H3z",
  download: "M12 3v11m-5-5 5 5 5-5M4 15v5h16v-5",
  log: "M5 3h14v18H5zM8 7.5h8M8 12h8M8 16.5h5",
  settings: "M3 6h7m4 0h7M3 12h12m4 0h2M3 18h2m4 0h12M12 4v4m5 2v4M7 16v4",
  info: "M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18Zm0-10v6m0-9.5v.1",
  logout: "M10 3H4v18h6m4-5 5-4-5-4m-5 4h11",
  search: "M10.5 4a6.5 6.5 0 1 1 0 13 6.5 6.5 0 0 1 0-13Zm4.7 11.2L20 20",
  left: "m14.5 5-7 7 7 7",
  right: "m9.5 5 7 7-7 7",
  down: "m6 9 6 6 6-6",
  check: "m5 12.5 4.5 4.5L19 7.5",
  close: "m6 6 12 12M18 6 6 18",
  filter: "M4 6.5h16M7 12h10m-7 5.5h4",
  sun: "M12 8a4 4 0 1 1 0 8 4 4 0 0 1 0-8Zm0-5.5v2m0 15v2M2.5 12h2m15 0h2M5.3 5.3l1.4 1.4m10.6 10.6 1.4 1.4m0-13.4-1.4 1.4M6.7 17.3l-1.4 1.4",
  moon: "M20 14.5A8.5 8.5 0 0 1 9.5 4 8.5 8.5 0 1 0 20 14.5Z",
  screen: "M3.5 4.5h17v12h-17zM9 20h6m-3-3.5V20",
  more: "M5 12h.01M12 12h.01M19 12h.01",
  alert: "M12 9.5v4m0 3v.1M12 3.5 21.5 20h-19z",
  pause: "M8.5 5v14m7-14v14",
  play: "M8 5v14l11-7z",
  trash: "M4.5 7h15m-10 0V4.5h5V7m-8 0 1 13h9l1-13m-7 4v5.5m3-5.5v5.5",
  external: "M13 5h6v6m0-6-8.5 8.5M10 6H5v13h13v-5",
  refresh: "M19.5 12a7.5 7.5 0 1 1-2.2-5.3L19.5 9m0-5v5h-5",
  captions: "M4 5.5h16v13H4zm3.5 7h4m2.5 0h2.5m-9 3h2m2.5 0h4.5",
  box: "m4 8 8-4.5L20 8v8.5L12 21l-8-4.5zm0 0 8 4.5L20 8m-8 4.5V21",
  clock: "M12 3.5a8.5 8.5 0 1 1 0 17 8.5 8.5 0 0 1 0-17ZM12 7v5l3.5 2",
  eye: "M2.5 12S6 5.5 12 5.5 21.5 12 21.5 12 18 18.5 12 18.5 2.5 12 2.5 12ZM12 9.2a2.8 2.8 0 1 1 0 5.6 2.8 2.8 0 0 1 0-5.6Z",
} as const;

export type IconName = keyof typeof paths;

export function Icon({ name, size = 18 }: { name: IconName; size?: number }) {
  return (
    <svg
      className={"icon icon-" + name}
      viewBox="0 0 24 24"
      width={size}
      height={size}
      fill="none"
      stroke="currentColor"
      strokeWidth={name === "more" ? 3 : 1.7}
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
    >
      <path d={paths[name]} />
    </svg>
  );
}
