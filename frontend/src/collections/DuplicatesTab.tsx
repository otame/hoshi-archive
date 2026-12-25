import { useState } from "react";
import { Notice } from "../components/ui";
import { api } from "../api/client";
import { useAction, useLoad } from "../api/load";
import { bytes } from "../lib/format";
import { episodeLabel } from "../components/readiness";
import type {
  CollectionDetail,
  DuplicateAudit,
  DuplicateFile,
  DuplicateGroup,
  EditionCompareReport,
} from "../api/types";

const KIND_LABELS: Record<DuplicateGroup["kind"], { label: string; tone: string }> = {
  hardlink: { label: "硬链接", tone: "dup-kind-hardlink" },
  duplicate: { label: "重复副本", tone: "dup-kind-duplicate" },
  version: { label: "多版本", tone: "dup-kind-version" },
};

const HASH_LABELS: Record<DuplicateFile["hash_status"], string> = {
  skipped_hardlink: "同 inode，免哈希",
  skipped_size: "大小不同，免哈希",
  cached: "复用缓存 SHA-256",
  computed: "已核验 SHA-256",
};

function Count({
  label,
  value,
  warn = false,
}: {
  label: string;
  value: string | number;
  warn?: boolean;
}) {
  return (
    <div className={warn ? "is-warn" : undefined}>
      <dt>{label}</dt>
      <dd>{value}</dd>
    </div>
  );
}

function DuplicateFileRow({ file: f }: { file: DuplicateFile }) {
  const details = [
    f.video,
    f.audio.length > 0 ? "音轨：" + f.audio.join("、") : f.probe_error ? "" : "音轨：无",
    f.embedded_subtitles.length > 0 ? "内封字幕：" + f.embedded_subtitles.join("、") : "",
    f.tier && f.tier !== "unknown" ? f.tier.toUpperCase() : "",
    f.release_group,
  ].filter(Boolean);

  return (
    <li className="dup-file">
      <div className="dup-file-head">
        <code title={f.path}>{f.path}</code>
        <span className="dup-file-size">{bytes(f.size)}</span>
      </div>
      <div className="dup-tags">
        <span className={"tag" + (f.managed ? " is-managed" : "")}>
          {f.managed ? "星轨管理" : "未纳管"}
        </span>
        {f.via_plex && <span className="tag">Plex 报告</span>}
        <span className="tag" title={"inode " + f.inode}>
          inode #{f.inode_group} · {f.nlink} 处链接
          {f.external_links > 0 ? `（含组外 ${f.external_links} 处）` : ""}
        </span>
        {f.seeding && (
          <span
            className="tag is-warn"
            title={f.seeding_transfers.join("、") || "正在做种"}
          >
            正在做种
            {f.seeding_transfers.length > 0 ? `（${f.seeding_transfers[0]}）` : ""}
          </span>
        )}
        <span className="muted dup-hash-note">{HASH_LABELS[f.hash_status]}</span>
      </div>
      {details.length > 0 && <div className="dup-meta">{details.join(" · ")}</div>}
      {f.probe_error && <div className="dup-meta is-warn">媒体探测：{f.probe_error}</div>}
      {f.subtitles.length > 0 && (
        <div className="dup-subs">
          <span className="muted">配套字幕：</span>
          {f.subtitles.map((sub) => (
            <span className="dup-sub-item" key={sub.path} title={sub.path}>
              <code>{sub.name}</code>
              <span className="muted">
                （{sub.language}，{bytes(sub.size)}）
              </span>
              {sub.unique && <span className="tag is-warn">独有字幕</span>}
            </span>
          ))}
        </div>
      )}
    </li>
  );
}

function DuplicateGroupCard({ group: g }: { group: DuplicateGroup }) {
  const kind = KIND_LABELS[g.kind];
  return (
    <article className="dup-group" aria-label={episodeLabel(g.key)}>
      <div className="dup-group-head">
        <div className="dup-group-title">
          <strong>{episodeLabel(g.key)}</strong>
          <span className={"pill " + kind.tone}>{kind.label}</span>
          <span className={"pill " + (g.auto_clean_safe ? "dup-safe" : "dup-blocked")}>
            {g.auto_clean_safe ? "无安全阻断（仅预览）" : "已阻断自动清理"}
          </span>
        </div>
        <div className="dup-group-space">
          <span>实际占用 {bytes(g.physical_bytes)}</span>
          <span>
            预计可释放 <b>{bytes(g.reclaimable_bytes)}</b>
          </span>
        </div>
      </div>
      {g.blockers.length > 0 && (
        <div className="dup-blockers" role="note" aria-label="自动清理阻断原因">
          <strong>停止自动清理的原因</strong>
          <ul>
            {g.blockers.map((b) => (
              <li key={b.code}>{b.message}</li>
            ))}
          </ul>
        </div>
      )}
      <ul className="dup-files">
        {g.files.map((f) => (
          <DuplicateFileRow key={f.path} file={f} />
        ))}
      </ul>
    </article>
  );
}

/** H48：版本特征与发行清单只读核对，分开展示文件名标注、容器实际轨道、历史来源与发行清单比对。 */
function EditionCompareSection({ collection: c }: { collection: CollectionDetail }) {
  const [transferId, setTransferId] = useState("");
  const [offsetText, setOffsetText] = useState("");
  const [report, setReport] = useState<EditionCompareReport | null>(null);
  const action = useAction();

  async function runCompare() {
    const body: Record<string, unknown> = {};
    if (transferId) body.transfer_id = transferId;
    if (offsetText.trim() !== "") {
      const parsed = Number(offsetText.trim());
      if (!Number.isInteger(parsed)) {
        throw new Error("跨季集号偏移量需要整数，例如 25");
      }
      body.episode_offset = parsed;
    }
    setReport(
      await api<EditionCompareReport>(
        `/collections/${c.id}/edition-compare`,
        "POST",
        body,
      ),
    );
  }

  return (
    <section className="panel edition-compare" aria-label="版本特征与发行清单核对">
      <div className="dup-head">
        <div>
          <h3>版本特征与发行清单核对（只读）</h3>
          <p className="muted">
            分开列出文件名标注、容器实际轨道、历史入库来源与发行清单字节大小比对。
            大小相符仅作提示，绝不自动覆盖或删除任何文件。
          </p>
        </div>
        <div className="inline">
          {report && report.available_transfers.length > 0 && (
            <label>
              发行清单
              <select value={transferId} onChange={(e) => setTransferId(e.target.value)}>
                <option value="">自动选用片单内清单</option>
                {report.available_transfers.map((t) => (
                  <option key={t.transfer_id} value={t.transfer_id}>
                    {t.title}（{t.file_count} 件）
                  </option>
                ))}
              </select>
            </label>
          )}
          <label>
            跨季偏移（可选）
            <input
              type="number"
              placeholder="如 25"
              value={offsetText}
              onChange={(e) => setOffsetText(e.target.value)}
            />
          </label>
          <button type="button" disabled={action.busy} onClick={() => action.run(runCompare)}>
            {action.busy ? "核对中…" : "核对版本特征"}
          </button>
        </div>
      </div>
      <Notice tone="error">{action.message}</Notice>
      {report && (
        <>
          <Notice tone={report.summary.mismatched_count > 0 ? "warn" : "info"}>
            {report.advisory}
          </Notice>
          <dl className="plan-counts" aria-label="版本核对汇总">
            <Count label="已核对文件" value={report.summary.total_compared_files} />
            <Count label="大小吻合" value={report.summary.matched_files} />
            <Count
              label="大小不符"
              value={report.summary.mismatched_count}
              warn={report.summary.mismatched_count > 0}
            />
            <Count
              label="命名/轨道不一致"
              value={report.summary.filename_vs_container_mismatches}
              warn={report.summary.filename_vs_container_mismatches > 0}
            />
            <Count label="集号偏移" value={report.offset_applied} />
          </dl>
          {report.mismatched_files.length > 0 && (
            <div className="dup-blockers" role="note" aria-label="大小不符文件">
              <strong>仅以下文件大小与发行清单不一致</strong>
              <ul>
                {report.mismatched_files.map((item, idx) => (
                  <li key={`${item.key}-${item.local_name}-${idx}`}>
                    <b>{item.key}</b> · <code>{item.local_name || item.manifest_name}</code> —{" "}
                    {item.reason}
                  </li>
                ))}
              </ul>
            </div>
          )}
          <ul className="dup-files">
            {report.episodes.map((ep) => (
              <li key={ep.key} className="dup-file">
                <div className="dup-file-head">
                  <strong>
                    {episodeLabel(ep.key)}
                    {ep.manifest_episode != null ? ` ← 发行 #${ep.manifest_episode}` : ""}
                  </strong>
                  <code>{ep.path || "尚未入库"}</code>
                </div>
                <div className="dup-meta">
                  文件名标注：{ep.filename_tags.source_tier.toUpperCase()}
                  {ep.filename_tags.audio_tags.length > 0 &&
                    ` / ${ep.filename_tags.audio_tags.join("、")}`}
                  {ep.filename_tags.subtitle_tags.length > 0 &&
                    ` / ${ep.filename_tags.subtitle_tags.join("、")}`}
                  {" · "}
                  容器实际轨道：
                  {ep.container_tracks.audio.length > 0
                    ? ep.container_tracks.audio.join("、")
                    : ep.container_tracks.probe_error || "无"}
                  {ep.ledger_history.length > 0 &&
                    ` · 历史来源：${ep.ledger_history.map((h) => h.tier.toUpperCase()).join(" → ")}`}
                </div>
                {ep.tag_mismatch_reasons.length > 0 && (
                  <div className="dup-meta is-warn">{ep.tag_mismatch_reasons.join("；")}</div>
                )}
              </li>
            ))}
          </ul>
        </>
      )}
    </section>
  );
}

const MATCHED_BY = { id: "单集编号相同", date: "播出日期相同", title: "单集标题相同" };

/** 同一集在 Plex 里用了别的季号或集序。可能是不同发行版，只列出差异，由人判断。 */
function RenumberedCopies({ items }: { items: NonNullable<DuplicateAudit["renumbered"]> }) {
  return (
    <article className="dup-group" aria-label="其他集号下的同一集">
      <div className="dup-group-title">
        <strong>其他集号下的同一集</strong>
        <span className="muted">仅供参考，可能是不同的发行版，请看过片长和音轨再处理</span>
      </div>
      <ul className="dup-files">
        {items.map((item) => (
          <li key={item.path} className="dup-file">
            <div className="dup-file-head">
              <strong>
                {episodeLabel(item.key)} ← Plex {item.plex_key}
              </strong>
              <code title={item.path}>{item.path}</code>
              <span className="dup-file-size">{bytes(item.size)}</span>
            </div>
            <div className="dup-meta">
              {[
                MATCHED_BY[item.matched_by],
                item.minutes != null && `片长 ${item.minutes} 分钟`,
                item.own_minutes != null && `片单里的 ${item.own_minutes} 分钟`,
                !item.own_path && "片单里还没有这一集",
                item.audio.length > 0 && "音轨：" + item.audio.join("、"),
                item.embedded_subtitles.length > 0 &&
                  "内封字幕：" + item.embedded_subtitles.join("、"),
              ]
                .filter(Boolean)
                .join(" · ")}
            </div>
          </li>
        ))}
      </ul>
    </article>
  );
}

/** 片单页的「重复版本」只读检查清单，与「清理源文件」完全分离，不提供任何删除操作。 */
export function DuplicatesTab({ collection: c }: { collection: CollectionDetail }) {
  const [tick, setTick] = useState(0);
  const { data, error, loading } = useLoad<DuplicateAudit>(
    "/collections/" + c.id + "/duplicates",
    tick,
  );
  const s = data?.summary;
  return (
    <>
      <section className="panel dup-panel" aria-label="重复版本检查">
        <div className="dup-head">
          <div>
            <h2>重复版本检查</h2>
            <p className="muted">
              按作品与季集跨命名扫描媒体库与 Plex 路径，区分硬链接、重复副本和多版本。
              Plex 里记在别的集号下的同一集另列在后面。本页仅为只读检查清单，不会删除或改动任何文件。
            </p>
          </div>
          <button disabled={loading} onClick={() => setTick((n) => n + 1)}>
            {loading ? "检查中…" : "重新检查"}
          </button>
        </div>
        <Notice tone="error">{error}</Notice>
        {loading && !data && <p className="muted">正在扫描同集路径与文件特征…</p>}
        {data && s && (
          <>
            <dl className="plan-counts" aria-label="查重汇总">
              <Count label="扫描集数" value={s.scanned_episodes} />
              <Count label="发现分组" value={s.groups} warn={s.groups > 0} />
              <Count label="硬链接" value={s.hardlink_groups} />
              <Count label="重复副本" value={s.duplicate_groups} warn={s.duplicate_groups > 0} />
              <Count label="多版本" value={s.version_groups} warn={s.version_groups > 0} />
              <Count label="预计可释放" value={bytes(s.reclaimable_bytes)} />
              <Count label="存在阻断" value={s.blocked_groups} warn={s.blocked_groups > 0} />
            </dl>
            {data.groups.length === 0 ? (
              <p className="muted">同一集号下没有多个文件或跨命名重复。</p>
            ) : (
              <div className="dup-list">
                {data.groups.map((g) => (
                  <DuplicateGroupCard key={g.key} group={g} />
                ))}
              </div>
            )}
            {(data.renumbered?.length ?? 0) > 0 && <RenumberedCopies items={data.renumbered || []} />}
          </>
        )}
      </section>
      <EditionCompareSection collection={c} />
    </>
  );
}
