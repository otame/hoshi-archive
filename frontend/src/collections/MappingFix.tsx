import { useAction } from "../api/load";
import type { CollectionDetail, IssueDecision, ReportRow } from "../api/types";
import { Notice } from "../components/ui";
import { BonusVideos } from "./BonusVideos";
import { isBonus } from "./extraKinds";
import Resequence from "./Resequence";
import type { MappingUpdate } from "./useCollectionDetail";

// 「目标集」底下折叠着的「修正文件与目标集的对应」：整包按顺序重排，或者给单个文件指定集号。
export function MappingFix({
  collection: c,
  rows,
  disabled,
  issueAction,
  mapping,
  rel,
  setRel: R,
  mapKeys,
  setMapKeys: M,
}: {
  collection: CollectionDetail;
  rows: ReportRow[];
  disabled: boolean;
  issueAction: (payload: IssueDecision) => Promise<void>;
  mapping: MappingUpdate | null;
  /** 「单个文件」里填的下载文件相对路径和对应集号。 */
  rel: string;
  setRel: (relative: string) => void;
  mapKeys: string;
  setMapKeys: (keys: string) => void;
}) {
  const report = c.report || {};
  const videos = report.videos || [];
  const action = useAction();
  const single = mapping?.payload.action === "map" && mapping.payload.relative === rel;
  return (
    <details id="mapping-fix">
      <summary>修正文件与目标集的对应</summary>
      <h4 className="map-title">
        {c.work.kind === "movie" ? "正片和花絮" : "整包按顺序重排"}
      </h4>
      <Resequence
        videos={videos.filter((v) => !isBonus(v))}
        transfers={report.transfers || []}
        targets={c.targets}
        rows={rows}
        disabled={disabled}
        mapping={mapping}
        send={(payload) => action.run(() => issueAction(payload))}
      />
      <BonusVideos
        videos={videos}
        targets={c.targets}
        disabled={disabled}
        mapping={mapping}
        send={(payload) => action.run(() => issueAction(payload))}
      />
      <Notice tone="error">{action.message}</Notice>
      <h4 className="map-title">单个文件</h4>
      <div className="inline map-form">
        <label>
          下载文件相对路径
          <input
            value={rel}
            disabled={disabled || single}
            onChange={(e) => R(e.target.value)}
            list="asset-paths"
          />
        </label>
        <datalist id="asset-paths">
          {[
            ...new Set(
              [
                ...rows.map((r) => r.relative),
                ...(report.issues || []).flatMap((i) => [
                  i.relative,
                  ...(i.assets || []).map((a) => a.relative),
                ]),
                ...(report.extras || []).map((a) => a.relative),
              ].filter((x): x is string => Boolean(x)),
            ),
          ].map((x) => (
            <option key={x} value={x} />
          ))}
        </datalist>
        <label>
          对应集号（逗号分隔）
          <input
            value={mapKeys}
            disabled={disabled || single}
            placeholder={c.work.kind === "movie" ? "movie" : "S01E01,S01E02"}
            onChange={(e) => M(e.target.value)}
          />
        </label>
        <button
          disabled={disabled || single || !rel}
          onClick={() =>
            action.run(() =>
              issueAction({
                action: "map",
                relative: rel,
                keys: mapKeys.split(/[,， ]+/).filter(Boolean),
              }),
            )
          }
        >
          {single ? (mapping.saving ? "保存中…" : "已保存，正在匹配…") : "保存映射"}
        </button>
      </div>
    </details>
  );
}
