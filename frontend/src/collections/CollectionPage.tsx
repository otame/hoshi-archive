import { useState } from "react";
import { Back, Notice } from "../components/ui";
import { useAction } from "../api/load";
import Releases from "../releases/Releases";
import { ArchiveScope, SeasonProgress, unresolvedPackFiles } from "./ArchiveScope";
import Subtitles from "./Subtitles";
import OtherFilm from "./OtherFilm";
import { OnlyFilm } from "./OnlyFilm";
import { FontNotes } from "./FontNotes";
import { DetailPlaceholder, useReveal, useWorkArt, WorkBanner } from "../work/artwork";
import { OrderDiff } from "./OrderDiff";
import { listedSiblings, ownSeason, SeasonSwitch } from "./SeasonSwitch";
import { TrackingTab } from "./TrackingTab";
import { AdoptionStrip, MappingStrip, NextStep, OrganizeStrip, StagingStrip, TrackingRecord, UpgradeStrip } from "./detailParts";
import { scopeOf } from "./scope";
import { reportRows } from "./status";
import { CollectionHero } from "./CollectionHero";
import { CollectionNotes } from "./CollectionNotes";
import { CollectionTabs } from "./CollectionTabs";
import { DuplicatesTab } from "./DuplicatesTab";
import { HistoryTab } from "./HistoryTab";
import { PlansTab } from "./PlansTab";
import { TargetsTab } from "./TargetsTab";
import { VolumeReview } from "./VolumeReview";
import { useCollectionDetail } from "./useCollectionDetail";
import { usePlan } from "./usePlan";

// opening：从地址 ?tab= 带进来的标签页，比如订阅页点海报进来时是 tracking（追更规则）。
export function Collection({
  id,
  opening,
  record = false,
}: {
  id: string;
  opening?: string | null;
  /** 从 BD 片单的「记录」点进来，要看的就是并进去的这张追更片单：不换成 BD 那一页。 */
  record?: boolean;
}) {
  // 各标签页里的状态都放在这里：标签页切走时内容整块卸掉，展开的集、填了一半的映射、
  // 生成的入库预览、开着的确认条要留到切回来。
  const [chosenTab, B] = useState(opening || "targets"),
    [subMode, setSubMode] = useState<"online" | "upload" | "single">("online"),
    [confirmCancel, CC] = useState(false);
  const preview = usePlan(id);
  const [rel, R] = useState(""),
    [mapKeys, M] = useState(""),
    [expand, E] = useState("");
  const { c, error, host, change, issueAction, mapping } = useCollectionDetail(id, opening, record);
  const action = useAction();
  // 同一部作品有几张片单时，只收一季的片单用那一季自己的海报，Logo 和横幅也可以单独选；
  // 只有一张片单时和片库的海报保持一致，用整部作品的。
  const siblings = listedSiblings(c?.siblings || [], id);
  const season = c ? ownSeason(c.work.kind, siblings, scopeOf(c).seasons, c.order) : null;
  const artRef = c?.work?.source_id
    ? { provider: c.work.provider, kind: c.work.kind, source_id: c.work.source_id, season }
    : null;
  const art = useWorkArt(artRef);
  const shown = useReveal(Boolean(c), art.ready);
  if (!c && error) return <Notice tone="error">{error}</Notice>;
  if (!c || host) return <DetailPlaceholder back={null} />;
  // 这一季有自己的海报就用它；那张图坏了再退回整部作品的。
  const seasonPoster = art.art?.poster || null;
  const poster = seasonPoster || c.work.poster;
  const posterFallback = seasonPoster ? c.work.poster : c.work.poster_fallback;
  const banner = (
    <WorkBanner
      back={shown ? <Back href="/collections">片库</Back> : null}
      work={artRef}
      art={art.art}
      onArt={art.setArt}
      shown={shown}
      title={c.work.title}
      poster={poster}
      posterFallback={posterFallback}
      facts={[
        c.work.original_title && c.work.original_title !== c.work.title
          ? c.work.original_title
          : "",
        c.work.year ? String(c.work.year) : "",
        c.work.kind === "movie" ? "电影" : "剧集",
        c.work.provider.toUpperCase() + " " + c.work.source_id,
      ].filter(Boolean)}
      overview={c.work.overview}
    />
  );
  if (!shown) return <DetailPlaceholder banner={banner} />;
  const report = c.report || {},
    rows = reportRows(c),
    disabled = c.cancelled || c.state !== "active" || action.busy || Boolean(mapping?.saving);
  const hasTrackingTab = c.kind === "tracking" || Boolean(c.subscription);
  // 订阅已经删掉时，地址里带的追更规则页没有了，退回逐集状态。
  const tab = chosenTab === "tracking" && !hasTrackingTab ? "targets" : chosenTab;
  const canExpand = c.work.kind === "tv" && !hasTrackingTab && !c.cancelled && c.state === "active" &&
    report.transfers?.some((t) => !["retiring", "retired"].includes(t.status) && t.target_keys == null);
  const unassigned = canExpand
    ? unresolvedPackFiles(c).map((v) => v.asset_id)
    : [];
  const needsMediaReview =
    c.work.kind === "tv" &&
    !c.cancelled &&
    c.state === "active" &&
    (unassigned.length > 0 ||
      (report.scope_candidates || []).some((s) => s.season === 0) ||
      (report.videos || []).some(
        (v) =>
          v.mapping !== "extra" &&
          (v.keys.length > 1 ||
          /(?:vol(?:ume)?|dis[ck]|第\s*[0-9一二三四五六七八九十]+\s*[卷巻枚盘盤碟])/i.test(
            v.relative,
          )),
      ));
  const unsubbed = rows.filter(
    (r) => r.downloaded && !r.subtitle_satisfied && !r.waived && !r.conflict,
  ).length;
  // 并进这张 BD 片单的追更片单（同一季先追更收的 WEB 版），和正在看的这张若就是被并进去的那张。
  const absorbed = (c.siblings || []).filter((s) => s.merged_into === c.id);
  const recordOf = (c.siblings || []).find((s) => s.id === c.id && s.merged_into);
  // BD 还没换到、在库里仍是追更 WEB 版的集：逐集状态照 WEB 版本身的片源、字幕和
  // 入库情况显示（这几集现在就能看），BD 走到哪一步另外标一个。
  const webByKey = new Map(
    absorbed.flatMap((s) => s.web_episodes || []).map((w) => [w.key, w] as const),
  );
  const later = new Set(report.later || []);
  return (
    <>
      {banner}
      <SeasonSwitch current={c.id} siblings={siblings} work={c.work} />
      {recordOf && (
        <Notice>
          这一季已经有 BD 片单，平时打开的是 BD 那一页，这里留着追更时的记录。{" "}
          <a href={"#/collections/" + recordOf.merged_into}>回到 BD 片单</a>
        </Notice>
      )}
      <CollectionHero
        collection={c}
        poster={poster}
        posterFallback={posterFallback}
        later={later}
        hasTrackingTab={hasTrackingTab}
        changed={change}
      />
      <SeasonProgress collection={c} rows={rows} />
      {canExpand && (
          <ArchiveScope key={JSON.stringify([id, c.targets.length, report.scope_candidates, unassigned, report.transfers?.map((t) => t.id)])}
            collection={c} changed={() => { preview.clear(); change(); }} />
        )}
      {needsMediaReview && (
        <VolumeReview
          collection={c}
          disabled={disabled}
          issueAction={issueAction}
          changed={() => {
            preview.clear();
            change();
          }}
        />
      )}
      {c.work.kind === "movie" && (
        <OtherFilm collection={c} disabled={disabled} changed={change}
          send={(payload) => action.run(() => issueAction(payload))} />
      )}
      {c.work.kind === "movie" && (
        <OnlyFilm collection={c} rows={rows} disabled={disabled} mapping={mapping} changed={change}
          send={(payload) => action.run(() => issueAction(payload))} />
      )}
      <NextStep collection={c} rows={rows} open={B} />
      <AdoptionStrip collection={c} changed={change} />
      <MappingStrip progress={c.mapping_progress} />
      <OrganizeStrip progress={c.organize_progress} />
      <StagingStrip staging={c.staging} />
      <UpgradeStrip collection={c} changed={change} />
      <CollectionNotes collection={c} rows={rows} absorbed={absorbed} later={later} changed={change} />
      <FontNotes collection={c} disabled={disabled} changed={change} />
      <Notice tone="error">
        {error ||
          action.message ||
          (c.failure && "后台任务待重试：" + c.failure)}
      </Notice>
      <CollectionTabs tab={tab} hasTrackingTab={hasTrackingTab} unsubbed={unsubbed} open={B} />
      {tab === "tracking" && hasTrackingTab && (
        <TrackingTab collection={c} onChange={change} />
      )}
      {tab === "releases" && <Releases key={c.id} collection={c} onChange={change} />}
      {tab === "subs" && <Subtitles collection={c} initialMode={subMode} onChange={change} />}
      {tab === "targets" && (
        <TargetsTab
          collection={c}
          rows={rows}
          later={later}
          webByKey={webByKey}
          unassigned={unassigned}
          disabled={disabled}
          action={action}
          issueAction={issueAction}
          mapping={mapping}
          open={B}
          openSubtitleOnly={() => {
            setSubMode("single");
            B("subs");
          }}
          expand={expand}
          setExpand={E}
          rel={rel}
          setRel={R}
          mapKeys={mapKeys}
          setMapKeys={M}
        />
      )}
      {tab === "order" && <OrderDiff collection={c} />}
      {tab === "duplicates" && <DuplicatesTab collection={c} />}
      {tab === "plans" && (
        <PlansTab
          collection={c}
          preview={preview}
          disabled={disabled}
          action={action}
          issueAction={issueAction}
          changed={change}
        />
      )}
      {tab === "history" && (
        <HistoryTab
          id={id}
          collection={c}
          disabled={disabled}
          action={action}
          changed={change}
          confirmCancel={confirmCancel}
          setConfirmCancel={CC}
        />
      )}
      {tab === "history" && absorbed.map((s) => <TrackingRecord key={s.id} sibling={s} />)}
      {(c.progress.waived ?? 0) > 0 && (
        <div className="footnote">{c.progress.waived} 集不再补字幕</div>
      )}
    </>
  );
}
