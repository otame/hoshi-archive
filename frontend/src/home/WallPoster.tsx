import { memo } from "react";
import { useAction } from "../api/load";
import { Icon } from "../components/icons";
import { Cover } from "../components/ui";
import { BANGUMI_LABELS } from "../lib/bangumi";
import { yearNow } from "../lib/calendar";
import { go } from "../lib/navigation";
import { safeSessionSet } from "../lib/session";
import { sourceRibbon, type SourceTier } from "../lib/source";
import type { WallCard } from "../api/types";
import { setWallFavorite } from "./useWallPage";
import { weekdays, type Filters } from "./wallOptions";

const monthOf = (date: string) => date.slice(5);

function libraryRibbonLabel(subject: WallCard): {
  text: string;
  tone: SourceTier;
  detail: string;
} {
  const ribbon = sourceRibbon(subject.library_source, subject.library_source_reason);
  const countNote =
    subject.type === "Movie"
      ? ""
      : subject.library_source_count && subject.library_source_count > 0
        ? ` · ${subject.library_source_count} 集`
        : subject.plex_count && subject.plex_count > 0
          ? ` · Plex 在库 ${subject.plex_count} 集`
          : subject.archive_badge?.published
            ? ` · 本地已入库 ${subject.archive_badge.published} 集`
            : "";
  return { ...ribbon, detail: ribbon.detail + countNote };
}

function archiveCornerBadge(subject: WallCard): { text: string; tone: string } | null {
  const badge = subject.archive_badge;
  if (!badge) return null;
  const pub = Number(badge.published || 0);
  const total = Number(badge.total || 0);
  const inLibrary = Boolean(subject.in_library || subject.plex_downloaded);
  switch (badge.lifecycle) {
    case "tracking":
      return { text: `追更 ${pub}/${total}`, tone: "tracking" };
    case "aired":
      return { text: "已完结", tone: "aired" };
    case "archived":
      return inLibrary ? null : { text: "已归档", tone: "archived" };
    default:
      return inLibrary ? null : { text: `片单 ${pub}/${total}`, tone: "collecting" };
  }
}

type Props = {
  subject: WallCard;
  airing: boolean;
  filters: Filters;
  eager: boolean;
  showAmbient: (src?: string | null) => void;
};

export const WallPoster = memo(function WallPoster({ showAmbient, ...props }: Props) {
  const { subject } = props;
  const marked = !!subject.favorited_at;
  const action = useAction();
  return (
    <div
      className="wall-card"
      onMouseEnter={() => showAmbient(subject.poster)}
      onFocus={() => showAmbient(subject.poster)}
    >
      <PosterButton {...props} />
      <button
        className="wall-favorite"
        type="button"
        aria-label={`${marked ? "取消收藏" : "收藏"}《${subject.title}》`}
        aria-pressed={marked}
        title={marked ? "取消收藏" : "加入本地收藏"}
        disabled={action.busy}
        onClick={() => action.run(() => setWallFavorite(subject.subject_id, !marked))}
      >
        <Icon name="bookmark" size={16} filled={marked} />
        {marked && <span>已收藏</span>}
      </button>
      {action.message && <span className="wall-favorite-error" role="alert">{action.message}</span>}
    </div>
  );
});

function PosterButton({ subject, airing, filters, eager }: Omit<Props, "showAmbient">) {
  const date: string = subject.date || "";
  return (
    <button
      className="poster"
      title={subject.title}
      onClick={() => {
        safeSessionSet("wall-scroll", String(scrollY));
        go("/subjects/" + subject.subject_id);
      }}
    >
      <div className="posterart">
        <Cover
          src={subject.poster}
          fallback={subject.poster_fallback}
          alt={subject.title}
          eager={eager}
        />
        {subject.bangumi && (
          <span
            className={"bgm-mark bgm-" + subject.bangumi}
            title={"Bangumi 收藏：" + BANGUMI_LABELS[subject.bangumi]}
          >
            {BANGUMI_LABELS[subject.bangumi]}
          </span>
        )}
        {(() => {
          // 右上角从上往下：片源胶囊（BD / WEB / BD/WEB），再是片单状态。
          const corner = archiveCornerBadge(subject);
          const plex = Boolean(subject.plex_downloaded);
          const ribbon =
            plex || subject.in_library ? libraryRibbonLabel(subject) : null;
          const label = !ribbon
            ? ""
            : plex
              ? subject.type === "Movie"
                ? "Plex 已下载此电影"
                : "Plex 已下载本季度 " + subject.plex_count + " 集"
              : "本地片库";
          const descId = "plex-src-" + subject.subject_id;
          // 片源还没认出来时不贴胶囊，入库这件事只留给读屏。
          const pill = !ribbon ? null : !ribbon.text ? (
            <span className="sr-only">{label + "：" + ribbon.detail}</span>
          ) : plex ? (
            <>
              <span
                className={"source-pill source-pill-" + ribbon.tone + " plex-check"}
                role="img"
                aria-label={label}
                aria-describedby={descId}
                title={label + " · " + ribbon.detail}
              >
                {ribbon.text}
              </span>
              <span id={descId} className="sr-only">
                片源：{ribbon.detail}
              </span>
            </>
          ) : (
            <span
              className={"source-pill source-pill-" + ribbon.tone + " library-check"}
              role="img"
              aria-label={label + "：" + ribbon.detail}
              title={label + "：" + ribbon.detail}
            >
              {ribbon.text}
            </span>
          );
          if (!pill && !corner) return null;
          return (
            <span className="poster-corner">
              {pill}
              {corner && (
                <span
                  className={"archive-badge archive-badge-" + corner.tone}
                  title={"片单状态：" + corner.text}
                >
                  {corner.text}
                </span>
              )}
            </span>
          );
        })()}
        {subject.plex_downloaded && subject.plex_watched ? (
          <span className="watch-chip">
            {subject.plex_watched >= (subject.plex_count || 0)
              ? "已看完"
              : `已看 ${subject.plex_watched} 集`}
          </span>
        ) : null}
      </div>
      <div className="postertext">
        <h3>{subject.title}</h3>
        <div className="posterfacts">
          <div className="rating">
            <strong className={subject.score == null ? "none" : ""}>
              {subject.score == null
                ? "暂无评分"
                : "★ " + Number(subject.score).toFixed(1)}
            </strong>
          </div>
          <div
            className="meta"
            title={airing ? "每周放送日 · 首播日期" : "首播日期"}
          >
            {airing
              ? [
                  weekdays[Number(subject.weekday) - 1],
                  date
                    ? date.startsWith(yearNow + "-")
                      ? monthOf(date)
                      : date
                    : "",
                ]
                  .filter(Boolean)
                  .join(" · ") || "未定"
              : date
                ? date.startsWith(filters.year + "-")
                  ? monthOf(date)
                  : date
                : "未定"}
          </div>
        </div>
      </div>
    </button>
  );
}
