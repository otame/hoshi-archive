const paths = {
  bookmark: "M6 5a2 2 0 0 1 2-2h8a2 2 0 0 1 2 2v16l-6-4-6 4z",
  home: "M4 10.2 12 4l8 6.2V18.5a1.5 1.5 0 0 1-1.5 1.5H15v-5.2a.8.8 0 0 0-.8-.8H9.8a.8.8 0 0 0-.8.8V20H5.5A1.5 1.5 0 0 1 4 18.5z",
  download: "M12 4.5v9.5m-3.8-3.8L12 14l3.8-3.8M5 14.5v2.5A2.5 2.5 0 0 0 7.5 19.5h9A2.5 2.5 0 0 0 19 17v-2.5",
  log: "M8 4h8a2.5 2.5 0 0 1 2.5 2.5v11A2.5 2.5 0 0 1 16 20H8a2.5 2.5 0 0 1-2.5-2.5v-11A2.5 2.5 0 0 1 8 4Zm1 5h6m-6 3.5h6M9 16h3.5",
  settings: "M4.5 8h8m4 0h3m-15 8h3m4 0h8M14.5 6a2 2 0 1 1 0 4 2 2 0 0 1 0-4ZM9.5 14a2 2 0 1 1 0 4 2 2 0 0 1 0-4Z",
  info: "M12 20a8 8 0 1 0 0-16 8 8 0 0 0 0 16Zm0-9v5m0-8v.01",
  logout: "M10 3H4v18h6m4-5 5-4-5-4m-5 4h11",
  search: "M10.8 5a5.8 5.8 0 1 1 0 11.6 5.8 5.8 0 0 1 0-11.6Zm4.3 10.1L19 19",
  left: "m14 6.5-5.5 5.5 5.5 5.5",
  right: "m10 6.5 5.5 5.5-5.5 5.5",
  down: "m7.5 10 4.5 4.5 4.5-4.5",
  check: "m5 12.5 4.5 4.5L19 7.5",
  close: "m7 7 10 10M17 7 7 17",
  filter: "M5 7.5h14M7.8 12h8.4m-5.6 4.5h2.8",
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
  link: "M9.5 14.5 14.5 9.5M7 11l-1.8 1.8a3.5 3.5 0 1 0 5 5L12 16M17 13l1.8-1.8a3.5 3.5 0 1 0-5-5L12 8",
  globe: "M12 3.5a8.5 8.5 0 1 0 0 17 8.5 8.5 0 0 0 0-17ZM3.5 12h17M12 3.5c2.4 2.3 3.7 5.3 3.7 8.5s-1.3 6.2-3.7 8.5c-2.4-2.3-3.7-5.3-3.7-8.5s1.3-6.2 3.7-8.5Z",
  user: "M12 12a3.8 3.8 0 1 0 0-7.6 3.8 3.8 0 0 0 0 7.6ZM5 19.5a7 7 0 0 1 14 0",
  calendar: "M7 3.5v3m10-3v3M4.5 9h15M6 5.5h12A1.5 1.5 0 0 1 19.5 7v11.5A1.5 1.5 0 0 1 18 20H6a1.5 1.5 0 0 1-1.5-1.5V7A1.5 1.5 0 0 1 6 5.5Z",
  grid: "M4.5 4.5h6v6h-6zm9 0h6v6h-6zm-9 9h6v6h-6zm9 0h6v6h-6z",
  rows: "M4.5 6.5h15m-15 5.5h15m-15 5.5h15",
  rss: "M5 19a1 1 0 1 0 0-2 1 1 0 0 0 0 2ZM5 11.5a7.5 7.5 0 0 1 7.5 7.5M5 5.5A13.5 13.5 0 0 1 18.5 19",
} as const;

export type IconName = keyof typeof paths;

export function Icon({ name, size = 18, filled = false }: { name: IconName; size?: number; filled?: boolean }) {
  return (
    <svg
      className={"icon icon-" + name}
      viewBox="0 0 24 24"
      width={size}
      height={size}
      fill={filled ? "currentColor" : "none"}
      stroke="currentColor"
      strokeWidth={name === "more" ? 3 : 1.6}
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
    >
      <path d={paths[name]} />
    </svg>
  );
}
