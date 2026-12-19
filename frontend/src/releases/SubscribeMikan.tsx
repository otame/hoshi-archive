import { useState } from "react";
import type { Data } from "../api/client";
import { Icon } from "../components/icons";
import type { ReleaseState, SubgroupRole, SubscribeMikanState } from "./useSubscribeMikan";

// "2026-11-28 02:31" → "11-28"（今年）或 "2025-11-28"
function releaseDay(stamp: string) {
  const day = String(stamp || "").slice(0, 10);
  return day.startsWith(new Date().getFullYear() + "-") ? day.slice(5) : day;
}

function subgroupProgress(sg: Data, detail?: Data) {
  return [
    detail?.latest_episode ? `更新至第 ${detail.latest_episode} 集` : "",
    sg.updated_at ? releaseDay(sg.updated_at) : "",
  ]
    .filter(Boolean)
    .join(" · ");
}

// 一个字幕组：点卡片设为主字幕组；右上角勾「备用」，主字幕组还没更新时先下它的。
function SubgroupCard({
  sg,
  progress,
  role,
  onPrimary,
  onBackup,
}: {
  sg: Data;
  progress: string;
  role: SubgroupRole;
  onPrimary: () => void;
  onBackup: (on: boolean) => void;
}) {
  return (
    <div className={"mikan-subgroup-card" + (role ? " is-" + role : "")}>
      <button
        type="button"
        className={"mikan-subgroup" + (role === "primary" ? " chosen" : "")}
        aria-pressed={role === "primary"}
        onClick={onPrimary}
      >
        <strong>{sg.name}</strong>
        {progress && <small>{progress}</small>}
      </button>
      {role === "primary" ? (
        <span className="mikan-role">主字幕组</span>
      ) : (
        <label
          className="mikan-role mikan-backup-toggle"
          title="主字幕组还没更新时先下这一组的；主字幕组出了就换掉它，没下完超过 1 小时的直接删掉改下主字幕组的"
        >
          <input
            type="checkbox"
            checked={role === "backup"}
            aria-label={sg.name + " 设为备用字幕组"}
            onChange={(e) => onBackup(e.target.checked)}
          />
          <span aria-hidden="true">{role === "backup" ? "✓ 备用" : "+ 备用"}</span>
        </label>
      )}
    </div>
  );
}

// 选中字幕组后列出它在蜜柑上的最近发布，方便判断更新进度和发布格式再订阅。
function MikanReleases({
  name,
  role,
  state,
  onRetry,
}: {
  name: string;
  role?: SubgroupRole;
  state?: ReleaseState;
  onRetry: () => void;
}) {
  const [expanded, setExpanded] = useState(false);
  const group = state?.data;
  const roleTag = role && (
    <span className={"mikan-releases-role is-" + role}>
      {role === "primary" ? "主字幕组" : "备用字幕组"}
    </span>
  );
  if (!group) {
    return (
      <section
        className="mikan-releases"
        aria-label={`${name} 最近发布`}
        aria-busy={!state?.error}
      >
        <header>
          <div>
            <strong>{name}</strong>
            {roleTag}
          </div>
        </header>
        {state?.error ? (
          <div className="mikan-release-more">
            <span className="mikan-release-error" role="alert">
              读取最近发布失败：{state.error}
            </span>
            <button type="button" className="textbtn" onClick={onRetry}>
              重试
            </button>
          </div>
        ) : (
          <p className="muted">正在读取蜜柑上的最近发布…</p>
        )}
      </section>
    );
  }
  const releases: Data[] = group.releases || [];
  const shown = expanded ? releases : releases.slice(0, 5);
  return (
    <section className="mikan-releases" aria-label={`${name} 最近发布`}>
      <header>
        <div>
          <strong>{name}</strong>
          {roleTag}
          <span>
            {group.latest_episode
              ? `更新至第 ${group.latest_episode} 集`
              : "未识别到集数"}
            {group.updated_at ? ` · 最近发布 ${group.updated_at}` : ""}
          </span>
        </div>
        {(group.tags || []).length > 0 && (
          <ul className="mikan-tags" aria-label="发布格式">
            {(group.tags as string[]).map((tag) => (
              <li key={tag}>{tag}</li>
            ))}
          </ul>
        )}
      </header>
      {releases.length ? (
        <ol className="mikan-release-list" aria-label="发布记录">
          {shown.map((r, i) => (
            <li key={i + r.title}>
              <span className="mikan-release-title">{r.title}</span>
              <small>
                {[r.episode ? `第 ${r.episode} 集` : "", r.size, r.published]
                  .filter(Boolean)
                  .join(" · ")}
              </small>
            </li>
          ))}
        </ol>
      ) : (
        <p className="muted">蜜柑上暂时没有这个字幕组的发布记录。</p>
      )}
      {(releases.length > 5 || group.more) && (
        <div className="mikan-release-more">
          {releases.length > 5 && (
            <button type="button" className="textbtn" onClick={() => setExpanded((v) => !v)}>
              {expanded ? "收起" : `显示全部 ${releases.length} 条`}
            </button>
          )}
          {group.more && expanded && (
            <small className="muted">只列出最近 {releases.length} 条，蜜柑上还有更早的发布</small>
          )}
        </div>
      )}
    </section>
  );
}

/** 蜜柑订阅源：搜番剧、选主字幕组和备用字幕组，下面列出选中那组的最近发布。 */
export function SubscribeMikan({
  mode,
  mikan,
  busy,
}: {
  mode: "create" | "edit";
  mikan: SubscribeMikanState;
  /** 搜索、试匹配、保存里有一个在跑。 */
  busy: boolean;
}) {
  const {
    mikanQuery,
    setMikanQuery,
    mikanResults,
    selectedBangumi,
    subgroups,
    releases,
    selectedSubgroup,
    subgroupName,
    backups,
    focused,
    searchAction,
    doMikanSearch,
    loadSubgroups,
    pickSubgroup,
    toggleBackup,
    roleOf,
    loadReleases,
  } = mikan;
  return (
    <>
      <form
        className="subscribe-search"
        onSubmit={(e) => {
          e.preventDefault();
          if (!busy && mikanQuery.trim()) searchAction.run(doMikanSearch);
        }}
      >
        <label className="subscribe-search-field">
          <Icon name="search" size={16} />
          <input
            aria-label="搜索蜜柑计划番剧"
            value={mikanQuery}
            onChange={(e) => setMikanQuery(e.target.value)}
            placeholder="输入番剧名称"
          />
        </label>
        <button type="submit" disabled={busy || !mikanQuery.trim()}>
          {searchAction.busy ? "搜索中…" : "搜索蜜柑"}
        </button>
      </form>
      {mikanResults.length > 0 && (
        <div className="subscribe-pick">
          <span className="subscribe-pick-label">番剧</span>
          <div className="mikan-results" role="group" aria-label="蜜柑搜索结果">
            {mikanResults.map((item) => (
              <button
                key={item.mikan_bangumi_id}
                type="button"
                className={
                  "mikan-chip" +
                  (selectedBangumi === item.mikan_bangumi_id ? " chosen" : "")
                }
                onClick={() =>
                  searchAction.run((signal) => loadSubgroups(item.mikan_bangumi_id, signal))
                }
              >
                {item.title}
              </button>
            ))}
          </div>
        </div>
      )}
      {subgroups.length > 0 && (
        <div className="subscribe-pick mikan-subgroups" role="group" aria-label="选择字幕组">
          <div className="subscribe-pick-head">
            <span className="subscribe-pick-label">字幕组</span>
            <small className="muted">
              点卡片选主字幕组；勾上「备用」的组在主字幕组还没更新时先下，主字幕组出了再自动换成主字幕组的版本。
            </small>
          </div>
          <div className="mikan-subgroup-list">
            {subgroups.map((sg) => (
              <SubgroupCard
                key={sg.subgroup_id}
                sg={sg}
                progress={subgroupProgress(
                  sg,
                  releases[selectedBangumi + ":" + sg.subgroup_id]?.data,
                )}
                role={roleOf(sg.subgroup_id)}
                onPrimary={() => pickSubgroup(selectedBangumi, sg)}
                onBackup={(on) => toggleBackup(selectedBangumi, sg, on)}
              />
            ))}
          </div>
          {subgroups
            .filter((sg) => sg.subgroup_id === (focused || selectedSubgroup))
            .map((sg) => (
              <MikanReleases
                key={sg.subgroup_id}
                name={sg.name}
                role={backups.length > 0 ? roleOf(sg.subgroup_id) : null}
                state={releases[selectedBangumi + ":" + sg.subgroup_id]}
                onRetry={() => loadReleases(selectedBangumi, sg.subgroup_id)}
              />
            ))}
        </div>
      )}
      {subgroups.length === 0 && mode === "edit" && selectedBangumi && (
        <div className="subscribe-current-groups">
          <span>
            <small>主字幕组</small>
            <b>{subgroupName || "蜜柑订阅"}</b>
          </span>
          <span>
            <small>备用字幕组</small>
            <b>{backups.map((f) => f.subgroup_name).join("、") || "无"}</b>
          </span>
          <button
            type="button"
            className="textbtn"
            disabled={busy}
            onClick={() => searchAction.run((signal) => loadSubgroups(selectedBangumi, signal))}
          >
            {searchAction.busy ? "读取中…" : "调整字幕组"}
          </button>
        </div>
      )}
    </>
  );
}
