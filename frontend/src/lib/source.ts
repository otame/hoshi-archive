export type SourceTier = "bd" | "web" | "mixed" | "unknown";
export interface SubjectLibraryState {
  subject_id: number;
  subject_title?: string;
  in_library: boolean;
  plex_downloaded: boolean;
  plex_count: number;
  plex_state?: string;
  plex_syncing?: boolean;
  plex_source_tier?: SourceTier | null;
  plex_source_reason?: string | null;
  library_source?: SourceTier | null;
  library_source_auto?: SourceTier | null;
  library_source_override?: "bd" | "web" | null;
  library_source_reason?: string | null;
  library_source_count?: number | null;
}

const SOURCE_REASON_LABELS: Record<string, string> = {
  manual: "手动指定",
  app_ledger: "本应用入库记录",
  plex_section: "Plex 媒体库规则",
  tracking_root: "追番目录",
  filename_bd: "文件名/压制组特征",
  filename_web: "文件名/字幕组特征",
  lossless_audio: "无损音轨",
  bd_audio: "蓝光高清音轨",
  pgs_subtitle: "蓝光 PGS 字幕",
  bitmap_subtitle: "图形字幕 (VobSub/DVD)",
  high_bitrate: "高码率压制/原盘",
  mkv_external_sub: "MKV + 外挂字幕",
  mp4_hardsub: "MP4 内嵌字幕",
  mp4_softsub: "MP4 内封字幕",
  mkv_softsub: "MKV 内封字幕",
  lossy_stream_web: "常规流媒体音视频",
  mixed: "同时包含 BD 与 WEB",
  unknown: "待确认片源",
};

export function sourceReasonLabel(reason?: string | null): string {
  if (!reason) return "";
  return SOURCE_REASON_LABELS[reason] || "";
}

/** 已入库片源角标：海报墙与作品搜索结果共用的文字、色调与说明。 */
export function sourceRibbon(
  source?: SourceTier | null,
  reasonCode?: string | null,
): { text: string; tone: SourceTier; detail: string } {
  const reason = sourceReasonLabel(reasonCode);
  const withReason = (base: string) => (reason ? `${base}（${reason}）` : base);
  if (source === "bd") return { text: "BD", tone: "bd", detail: withReason("BD 压制源") };
  if (source === "web") return { text: "WEB", tone: "web", detail: withReason("WEB 源") };
  if (source === "mixed") {
    return { text: "BD/WEB", tone: "mixed", detail: withReason("BD 与 WEB 混合片源") };
  }
  return { text: "", tone: "unknown", detail: "已入库 · 待确认片源" };
}
