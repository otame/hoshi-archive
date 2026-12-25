// 设置页的骨架：4 组 10 个分区、旧链接别名、字段所在的分区与卡片，以及各项操作依赖哪些字段。
// 后端 422 返回的 settings.section / panel 与这里的键名一一对应，改名要两边一起改。
import type { IconName } from "../components/icons";
import { ApiError } from "../api/client";

export type SectionKey =
  | "metadata"
  | "download"
  | "library"
  | "plex"
  | "bangumi"
  | "tracking"
  | "release"
  | "proxy"
  | "system"
  | "account";

export type SettingsSpot = { section: SectionKey; panel?: string };

export const SECTIONS: Record<
  SectionKey,
  { name: string; about: string; icon: IconName; panels: string[] }
> = {
  metadata: {
    name: "元数据",
    about: "默认元数据源、TMDB 与 TheTVDB 凭据、标题 Logo 与海报语言",
    icon: "info",
    panels: ["preferences", "tmdb", "tvdb", "logo", "poster"],
  },
  download: {
    name: "下载与字幕",
    about: "下载器、115 与百度网盘、片源索引器、整季字幕包自动补全与在线字幕",
    icon: "download",
    panels: ["qbittorrent", "openlist", "baidu", "prowlarr", "autofill", "opensubtitles"],
  },
  library: {
    name: "目录与入库",
    about: "本地目录、下载器路径映射、整理命名与入库后的清理",
    icon: "box",
    panels: ["roots", "mappings", "naming", "cleanup"],
  },
  plex: {
    name: "媒体服务器",
    about: "Plex 连接、入库扫描、媒体库索引、Webhook、片源识别与已有作品认领",
    icon: "play",
    panels: ["connection", "scan", "index", "webhook", "sections", "import"],
  },
  bangumi: {
    name: "海报墙与收藏",
    about: "公共海报墙年度目录，以及个人 Bangumi 收藏与观看进度回写",
    icon: "grid",
    panels: ["catalog", "account", "watched"],
  },
  tracking: {
    name: "新番追更",
    about: "Mikan 镜像、追番下载规则、修订集替换与季度完结处理",
    icon: "rss",
    panels: ["mikan", "filters", "revisions", "season_end"],
  },
  release: {
    name: "片源偏好与洗版",
    about: "搜索排序偏好、自动洗版规则与运行概览",
    icon: "settings",
    panels: ["preferences", "upgrade", "overview"],
  },
  proxy: {
    name: "网络代理",
    about: "配置外部服务的代理规则，一键检测 10 个外部站点",
    icon: "globe",
    panels: ["proxy", "services", "sites"],
  },
  system: {
    name: "系统更新",
    about: "检查新版本、在网页里更新应用，以及更新渠道和下载镜像",
    icon: "refresh",
    panels: ["update", "source"],
  },
  account: {
    name: "账户管理",
    about: "管理员登录密码，以及给脚本和 AI agent 用的访问令牌",
    icon: "user",
    panels: ["password", "tokens"],
  },
};

export const GROUPS: { name: string; sections: SectionKey[] }[] = [
  { name: "基础配置", sections: ["metadata", "download", "library"] },
  { name: "媒体同步", sections: ["plex", "bangumi"] },
  { name: "获取规则", sections: ["tracking", "release"] },
  { name: "系统", sections: ["proxy", "system", "account"] },
];

export const DEFAULT_SECTION: SectionKey = "metadata";

// 旧链接与口语化的别名：分区键 → 新分区（必要时带上卡片）。
const ALIASES: Record<string, SettingsSpot> = {
  media: { section: "plex" },
  connections: { section: "metadata" },
  paths: { section: "library" },
  catalog: { section: "bangumi", panel: "catalog" },
  downloads: { section: "download" },
};

/** 地址里的 section / panel 换成实际的分区与卡片；认不出的分区落到第一个分区。 */
export function resolveSpot(section: string | null, panel?: string | null): SettingsSpot {
  const key = section ?? "";
  const found: SettingsSpot = Object.hasOwn(SECTIONS, key)
    ? { section: key as SectionKey }
    : Object.hasOwn(ALIASES, key)
      ? ALIASES[key]
      : { section: DEFAULT_SECTION };
  const wanted = panel || found.panel;
  return wanted && SECTIONS[found.section].panels.includes(wanted)
    ? { section: found.section, panel: wanted }
    : { section: found.section };
}

/** 设置页某个分区（和卡片）的路由，不带 #。外围页面直接写字面量，这里给设置页自己用。 */
export function settingsRoute(section: SectionKey, panel?: string) {
  const query = new URLSearchParams({ section });
  if (panel) query.set("panel", panel);
  return "/settings?" + query.toString();
}

// 不在 /settings 里、但也进同一份草稿的几项：海报墙更新间隔和 OpenList 连接。
export const CATALOG_DAYS = "catalog_interval_days";
export const DRIVES = {
  openlist: { name: "115 云下载", endpoint: "/openlist", folder: "/115/AnimeBD", label: "115 保存目录" },
  baidu: { name: "百度网盘", endpoint: "/baidu/connection", folder: "/Baidu/Anime", label: "百度挂载路径" },
};
export type Drive = keyof typeof DRIVES;
export const driveNames = Object.keys(DRIVES) as Drive[];
export const driveKeys = (id: Drive) => [id + "_url", id + "_token", id + "_folder"];
export const EXTRA_KEYS = new Set([CATALOG_DAYS, ...driveNames.flatMap(driveKeys)]);

type FieldInfo = SettingsSpot & { panel: string; label: string };
const at = (section: SectionKey, panel: string, label: string): FieldInfo => ({
  section,
  panel,
  label,
});

/** 每个可编辑字段在哪个分区、哪张卡片，叫什么：保存出错时定位，底部保存栏列出改动。 */
export const FIELDS: Record<string, FieldInfo> = {
  default_provider: at("metadata", "preferences", "默认元数据源"),
  tmdb_token: at("metadata", "tmdb", "TMDB API Key"),
  tvdb_key: at("metadata", "tvdb", "TheTVDB API Key"),
  tvdb_pin: at("metadata", "tvdb", "TheTVDB 订阅 PIN"),
  title_logo: at("metadata", "logo", "标题 Logo"),
  poster_language: at("metadata", "poster", "海报语言"),

  qb_url: at("download", "qbittorrent", "qBittorrent 地址"),
  qb_api_key: at("download", "qbittorrent", "qBittorrent API Key"),
  baidu_url: at("download", "baidu", "百度网盘 · OpenList 地址"),
  baidu_token: at("download", "baidu", "百度网盘 · OpenList 令牌"),
  baidu_folder: at("download", "baidu", "百度挂载路径"),
  openlist_url: at("download", "openlist", "115 · OpenList 地址"),
  openlist_token: at("download", "openlist", "115 · OpenList 令牌"),
  openlist_folder: at("download", "openlist", "115 保存目录"),
  u2_mode: at("download", "prowlarr", "U2 连接方式"),
  u2_retention: at("download", "prowlarr", "U2 保种方式"),
  u2_seed_ratio: at("download", "prowlarr", "U2 目标分享率"),
  u2_seed_hours: at("download", "prowlarr", "U2 保种时长"),
  prowlarr_url: at("download", "prowlarr", "Prowlarr 地址"),
  prowlarr_key: at("download", "prowlarr", "Prowlarr API Key"),
  u2_indexer: at("download", "prowlarr", "U2 索引器 ID"),
  opensubtitles_key: at("download", "opensubtitles", "OpenSubtitles 应用 Key"),
  opensubtitles_username: at("download", "opensubtitles", "OpenSubtitles 账号"),
  opensubtitles_password: at("download", "opensubtitles", "OpenSubtitles 密码"),
  subtitle_pack_autofill: at("download", "autofill", "自动补全整季字幕包"),

  download_root: at("library", "roots", "下载目录"),
  tv_root: at("library", "roots", "剧集库目录"),
  tracking_root: at("library", "roots", "追番目录"),
  movie_root: at("library", "roots", "电影库目录"),
  font_root: at("library", "roots", "字体目录"),
  path_mappings: at("library", "mappings", "下载器路径映射"),
  tv_folder_format: at("library", "naming", "剧集文件夹"),
  tv_episode_template: at("library", "naming", "单集文件名"),
  movie_folder_format: at("library", "naming", "电影文件夹"),
  movie_file_template: at("library", "naming", "电影文件名"),

  plex_url: at("plex", "connection", "Plex 服务器地址"),
  plex_token: at("plex", "connection", "Plex 访问令牌"),
  plex_web_url: at("plex", "connection", "Plex 网页地址"),
  plex_scan: at("plex", "scan", "入库后通知 Plex 扫描"),
  plex_tracking_root: at("plex", "scan", "Plex 侧追番目录"),
  plex_section_tiers: at("plex", "sections", "媒体库片源规则"),

  [CATALOG_DAYS]: at("bangumi", "catalog", "海报墙更新间隔"),
  bangumi_token: at("bangumi", "account", "Bangumi 个人令牌"),
  bangumi_sync_watched: at("bangumi", "watched", "观看进度回写"),

  mikan_base_url: at("tracking", "mikan", "Mikan 镜像域名"),
  rss_global_exclude: at("tracking", "filters", "全局排除正则"),
  rss_default_category: at("tracking", "filters", "qBittorrent 追番分类"),
  rss_v2_enabled: at("tracking", "revisions", "自动替换修订集"),
  tracking_season_end: at("tracking", "season_end", "季度完结处理"),

  release_type: at("release", "preferences", "优先片源"),
  release_resolution: at("release", "preferences", "优先分辨率"),
  release_group: at("release", "preferences", "优先发行组"),
  upgrade_web: at("release", "upgrade", "WEB 换成 BD"),
  upgrade_bd: at("release", "upgrade", "BD 换成指定压制组"),
  upgrade_groups: at("release", "upgrade", "指定压制组"),
  upgrade_stall_hours: at("release", "upgrade", "卡住多久换下一个"),

  proxy_mode: at("proxy", "proxy", "代理模式"),
  proxy_url: at("proxy", "proxy", "代理地址"),
  proxy_services: at("proxy", "services", "使用代理的服务"),

  update_channel: at("system", "source", "更新渠道"),
  update_mirror: at("system", "source", "下载镜像"),
};

export function fieldLabel(key: string) {
  return FIELDS[key]?.label ?? key;
}

export const PROXY_KEYS = ["proxy_mode", "proxy_url", "proxy_services"];
// 连接或目录变更要重读 Plex 媒体库。单独修改分库片源规则只刷新展示。
export const PLEX_RESYNC_KEYS = [
  "plex_url",
  "plex_token",
  "plex_tracking_root",
  "download_root",
  "tv_root",
  "movie_root",
  "tracking_root",
];

/** 执行类按钮依赖的字段：只有这些字段有未保存的改动时才先要求保存。 */
export const ACTION_DEPENDS = {
  plexSync: [...PLEX_RESYNC_KEYS, "plex_section_tiers"],
  plexImport: [
    ...PLEX_RESYNC_KEYS,
    "plex_section_tiers",
    "upgrade_web",
    "upgrade_bd",
    "upgrade_groups",
  ],
  bangumiSync: ["bangumi_token", "bangumi_sync_watched", ...PROXY_KEYS],
  upgradeScan: [
    "upgrade_web",
    "upgrade_bd",
    "upgrade_groups",
    "upgrade_stall_hours",
    "release_type",
    "release_resolution",
    "qb_url",
    "qb_api_key",
    ...PROXY_KEYS,
  ],
  catalogRefresh: [CATALOG_DAYS, ...PROXY_KEYS],
};
export type ActionKey = keyof typeof ACTION_DEPENDS;

// 连接测试：每项测试带上哪些草稿字段；走代理的服务改了代理也要重测。
const TEST_FIELDS: Record<string, string[]> = {
  tmdb: ["tmdb_token"],
  tvdb: ["tvdb_key", "tvdb_pin"],
  qb: ["qb_url", "qb_api_key"],
  u2: ["u2_mode", "prowlarr_url", "prowlarr_key", "u2_indexer"],
  plex: ["plex_url", "plex_token"],
  bangumi: ["bangumi_token"],
  mikan: ["mikan_base_url"],
  openlist: driveKeys("openlist"),
  baidu: driveKeys("baidu"),
  // 一键检测外部站点：未保存的代理与凭据草稿也一并参与。
  sites: ["mikan_base_url", "tmdb_token", "tvdb_key", "tvdb_pin"],
};
const PROXIED = new Set(["tmdb", "tvdb", "bangumi", "mikan", "sites"]);

/** 一项测试读哪些字段（目录测试只读它自己）。 */
export function testFields(service: string): string[] {
  return [...(TEST_FIELDS[service] ?? [service]), ...(PROXIED.has(service) ? PROXY_KEYS : [])];
}

/** 按内容序列化：映射的键排好序，键的先后不影响比较。 */
function stable(value: unknown): string {
  if (Array.isArray(value)) return "[" + value.map(stable).join(",") + "]";
  if (value && typeof value === "object")
    return (
      "{" +
      Object.keys(value)
        .sort()
        .map((k) => JSON.stringify(k) + ":" + stable((value as Record<string, unknown>)[k]))
        .join(",") +
      "}"
    );
  return JSON.stringify(value) ?? "undefined";
}

/** 两个设置值是否相同：列表和映射按内容比较，数字与文本按文本比较。 */
export function sameValue(a: unknown, b: unknown): boolean {
  if (Object.is(a, b)) return true;
  if (a && b && typeof a === "object" && typeof b === "object") return stable(a) === stable(b);
  if ((typeof a === "number" || typeof b === "number") && a !== null && b !== null)
    return String(a) === String(b);
  return false;
}

export type ErrorSpot = SettingsSpot & { field?: string; index?: number };

// 独立接口（/catalog-refresh、/openlist）返回的字段名 -> 设置页草稿里的键名。
const BACKEND_FIELD_ALIASES: Record<string, string> = {
  days: CATALOG_DAYS,
  url: "openlist_url",
  token: "openlist_token",
  folder: "openlist_folder",
};

/** 保存失败时出错项的位置：先看后端给的 settings 分区，再按字段查表；都没有就返回 null。 */
export function locateError(error: unknown, fallback?: ErrorSpot): ErrorSpot | null {
  if (!(error instanceof ApiError)) return fallback ?? null;
  const raw = error.field ?? error.fields?.[0];
  const field = raw ? (BACKEND_FIELD_ALIASES[raw] ?? raw) : undefined;
  const known = field ? FIELDS[field] : undefined;
  if (error.settings) {
    const spot = resolveSpot(error.settings.section, error.settings.panel ?? known?.panel);
    return { ...spot, field, index: error.index };
  }
  if (known) return { section: known.section, panel: known.panel, field, index: error.index };
  return fallback ?? null;
}
