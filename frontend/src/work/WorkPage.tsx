import { useState } from "react";
import { Back, Notice } from "../components/ui";
import { api, Data } from "../api/client";
import { useAction, useLoad } from "../api/load";
import { go } from "../lib/navigation";
import Releases from "../releases/Releases";
import SubscribePanel from "../releases/SubscribePanel";
import { DetailPlaceholder, WorkBanner } from "./artwork";
import { SourceTierControl } from "./SourceTierControl";
import { workPaths } from "./workPaths";
import "./work.css";
import { activeSubject, airingOf, Carry, defaultSeason, seasonTable } from "./seasonChoice";
import { useWorkData } from "./useWorkData";
import { WorkMenu } from "./WorkMenu";
import { MultiSeasonPick, SeasonPick, SpecialPick } from "./SeasonPick";
import { SeasonEpisodes, SeasonPolicy, SeasonToggles } from "./SeasonToggles";
import { SeasonOverlap } from "./SeasonOverlap";
import { WorkMethod } from "./WorkMethod";

type WorkProps = { provider: string; kind: string; id: string; search: string };

export function WorkPage(props: WorkProps) {
  const asked = new URLSearchParams(props.search).get("order");
  const { groups } = workPaths(props.provider, props.kind, props.id, "aired", null);
  // 网址没写集序时，先看这部作品惯用哪个集序：之前的片单是按剧集组排的，就接着用那个剧集组。
  const usual = useLoad(asked ? "" : groups, 0, true);
  const [view, setView] = useState<{ order: string; carry: Carry | null } | null>(null);
  const current =
    view ??
    (asked || !groups
      ? { order: asked || "aired", carry: null }
      : usual.data || usual.error
        ? { order: usual.data?.preferred_order || "aired", carry: null }
        : null);
  if (!current) return <DetailPlaceholder />;
  return (
    <SeasonSourcePage
      key={current.order}
      {...props}
      order={current.order}
      carry={current.carry}
      setOrder={(order, carry) => setView({ order, carry })}
    />
  );
}

function SeasonSourcePage({
  provider,
  kind,
  id,
  search,
  order,
  carry,
  setOrder,
}: WorkProps & {
  order: string;
  carry: Carry | null;
  setOrder: (o: string, carry: Carry) => void;
}) {
  const query = new URLSearchParams(search);
  const subject = query.get("subject");
  const [chosen, setChosen] = useState<string | null>(null);
  const [sourceMode, setSourceMode] = useState<"rss" | "season" | null>(null);
  const [batch, setBatch] = useState<number[] | null>(null);
  const multi = sourceMode === "season" ? batch : null;
  // 特别篇各自独立，可以只下其中几集；null 是全部。
  const [someSpecials, setSomeSpecials] = useState<string[] | null>(null);
  const [preview, setPreview] = useState(false),
    [strict, setStrict] = useState(false),
    [text, setText] = useState(false);
  const action = useAction();
  const [remembered, setRemembered] = useState("");
  const [showEpisodes, setShowEpisodes] = useState(false);
  const [showPolicy, setShowPolicy] = useState(false);
  const { data, error, scopes, ref, art, shown, groups, setLoadTick } = useWorkData(
    provider,
    kind,
    id,
    order,
    subject,
  );
  const work = data?.work;
  const { items, seasons, forSeason, groupOrder, seasonLabel } = seasonTable(data, order);
  const { sameOrder, incoming, verified, partial, staleScope, defaultChoice, seasonHint } =
    defaultSeason({ data, items, seasons, forSeason, groupOrder, order, carry, query, subject });
  const picked = chosen ?? defaultChoice;
  const specials = kind !== "movie" && !multi && picked === "0" && sourceMode !== "rss" ? forSeason(0) : [];
  const keys =
    kind === "movie"
      ? ["movie"]
      : specials.length && someSpecials
        ? specials.filter((k) => someSpecials.includes(k))
      : multi
        ? seasons.filter((s) => multi.includes(s)).flatMap(forSeason)
        : picked === "mapped"
          ? verified
          : picked !== ""
            ? forSeason(Number(picked))
            : [];
  const overlaps: Data[] = (scopes.data?.items || []).filter((s: Data) =>
    s.keys.some((k: string) => keys.includes(k)),
  );
  const selection = {
    work_ref: { provider, kind, source_id: id },
    order,
    keys,
    subject_id: subject,
    policy: {
      preview,
      strict_simplified: strict,
      text_only: text,
      allow_traditional: !strict,
    },
  };
  const back = query.get("back");
  const season = items.filter((t) => keys.includes(t.key));
  const { suggestedOffset, daysSinceAir } = airingOf(season);
  const recommended = kind === "tv" && !multi && daysSinceAir <= 14 ? "rss" : "season";
  const effectiveSourceMode = kind === "movie" ? "season" : sourceMode ?? recommended;
  const { scopeMismatch, activeSubjectId, activeLibraryState, activeScopeLabel } = activeSubject({
    data,
    kind,
    subject,
    keys,
    verified,
    sameOrder,
    incoming,
    chosen,
    picked,
    defaultChoice,
  });
  const facts = [
    work?.original_title !== work?.title ? work?.original_title : "",
    work?.year ? String(work.year) : "",
    kind === "movie" ? "电影" : "剧集",
    provider.toUpperCase() + " " + id,
  ].filter(Boolean) as string[];
  const switchOrder = (next: string) => {
    if (next === order) return;
    setOrder(next, {
      ids: season.map((t) => String(t.provider_episode_id)),
      explicit: chosen !== null || multi !== null,
    });
  };
  // 本番对应范围按播出集序记：剧集组的集换成每集记着的播出集号。
  const airedOf = new Map<string, string>(
    items.filter((t) => t.aired_key).map((t) => [t.key as string, t.aired_key as string]),
  );
  const rememberKeys = groupOrder ? keys.map((k) => airedOf.get(k) || "") : keys;
  const rememberable = rememberKeys.length > 0 && rememberKeys.every(Boolean);
  const rememberScope = () =>
    action.run(async () => {
      await api("/discovery/" + subject + "/matches", "PUT", {
        provider,
        kind,
        source_id: id,
        order: groupOrder ? "aired" : order,
        keys: rememberKeys,
        action: "confirm",
      });
      setRemembered("已把所选整季记为这部动画的本番对应范围");
      window.dispatchEvent(new Event("hoshi:tracking-changed"));
      setLoadTick((n) => n + 1);
    });
  const menu = (
    <WorkMenu
      activeSubjectId={activeSubjectId}
      subject={subject}
      kind={kind}
      multi={multi}
      action={action}
      rememberable={rememberable}
      rememberScope={rememberScope}
      work={work}
      data={data}
      provider={provider}
      order={order}
      groupOrder={groupOrder}
      switchOrder={switchOrder}
      groups={groups}
    />
  );
  const banner = (
    <WorkBanner
      back={
        <Back href={"/wall" + (back ? "?" + back : "")}>
          {back ? "返回搜索结果" : "返回首页"}
        </Back>
      }
      work={ref}
      art={art.art}
      onArt={art.setArt}
      shown={shown}
      title={work?.title || "作品详情"}
      poster={art.art?.poster || work?.poster}
      posterFallback={art.art?.poster ? work?.poster : work?.poster_fallback}
      facts={work ? facts : []}
      overview={work?.overview}
      menu={menu}
    />
  );
  if (!shown) return <DetailPlaceholder banner={banner} />;
  const policyCount = [preview, strict, text].filter(Boolean).length;
  return (
    <>
      {banner}
      <section className="work-setup work-plan" aria-label="选季与片源">
        <div className="work-choice work-season">
          <Notice tone={error || action.message ? "error" : "info"}>
            {error || action.message || data?.mapping_notice}
          </Notice>
          <Notice tone="ok">{remembered}</Notice>
          {!!data?.episode_renumbering?.length && (
            <Notice tone="warn">
              <strong>检测到单集改号（请先确认映射，禁止按旧集号覆盖视频或静默改名）：</strong>
              {data.episode_renumbering
                .map(
                  (r: Data) =>
                    `Plex ${r.plex_key} → 当前 ${r.provider_key}（单集 ID ${r.provider_episode_id}` +
                    (r.occupied_by_new_content
                      ? `；现行 ${r.plex_key} 为 ID ${r.occupying_episode_id} ${r.occupying_date || ""}`
                      : "") +
                    "）",
                )
                .join("；")}
            </Notice>
          )}
          {work && (
            <>
              <div className="season-line">
                {kind === "movie" ? (
                  <b className="season-movie">电影正片</b>
                ) : multi ? (
                  <MultiSeasonPick
                    multi={multi}
                    seasons={seasons}
                    keys={keys}
                    seasonLabel={seasonLabel}
                    forSeason={forSeason}
                    setBatch={setBatch}
                    setChosen={setChosen}
                  />
                ) : (
                  <SeasonPick
                    picked={picked}
                    chosen={chosen}
                    partial={partial}
                    verified={verified}
                    seasons={seasons}
                    seasonLabel={seasonLabel}
                    forSeason={forSeason}
                    keys={keys}
                    season={season}
                    staleScope={staleScope}
                    seasonHint={seasonHint}
                    setChosen={setChosen}
                    setRemembered={setRemembered}
                    setBatch={setBatch}
                    setSourceMode={setSourceMode}
                  />
                )}
                <SeasonToggles
                  season={season}
                  showEpisodes={showEpisodes}
                  setShowEpisodes={setShowEpisodes}
                  showPolicy={showPolicy}
                  setShowPolicy={setShowPolicy}
                  policyCount={policyCount}
                />
              </div>
              {specials.length > 1 && (
                <SpecialPick
                  specials={items.filter((t) => specials.includes(t.key))}
                  keys={keys}
                  change={(next) => setSomeSpecials(next.length === specials.length ? null : next)}
                />
              )}
              {showEpisodes && season.length > 1 && <SeasonEpisodes season={season} />}
              {showPolicy && (
                <SeasonPolicy
                  preview={preview}
                  setPreview={setPreview}
                  strict={strict}
                  setStrict={setStrict}
                  text={text}
                  setText={setText}
                />
              )}
              <Notice tone="error">{scopes.error}</Notice>
              {overlaps.length > 0 && <SeasonOverlap overlaps={overlaps} keys={keys} />}
            </>
          )}
          {activeSubjectId && (
            <SourceTierControl
              subjectId={activeSubjectId}
              initial={activeLibraryState}
              isMovie={kind === "movie"}
              scopeLabel={activeScopeLabel}
              scopeMismatch={subject ? scopeMismatch : false}
            />
          )}
        </div>
        {work && kind === "tv" && (
          <WorkMethod
            effectiveSourceMode={effectiveSourceMode}
            recommended={recommended}
            setSourceMode={setSourceMode}
          />
        )}
      </section>
      {work && effectiveSourceMode === "rss" && kind === "tv" && (
        <SubscribePanel
          key={JSON.stringify({
            work_ref: selection.work_ref,
            order: selection.order,
            keys: selection.keys,
          })}
          mode="create"
          work={work}
          selection={selection}
          suggestedOffset={suggestedOffset}
          targetSeason={season[0]?.season}
          onSaved={(cid) => go("/collections/" + cid)}
        />
      )}
      {work && effectiveSourceMode === "season" && (
        <Releases
          key={JSON.stringify({
            work_ref: selection.work_ref,
            order: selection.order,
            keys: selection.keys,
            subject_id: selection.subject_id,
            multi: !!multi,
          })}
          collection={{ work, targets: season }}
          initialWeb={!multi && daysSinceAir > 14 && daysSinceAir <= 274}
          multi={!!multi}
          selection={selection}
        />
      )}
    </>
  );
}
