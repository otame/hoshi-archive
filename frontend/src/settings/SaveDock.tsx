// 底部保存栏（有未保存的更改时出现），和保存、撤销之后的那条提示。
// 两者都按条件出现，自己不留状态：「查看更改」展开与否、提示文字都由表单拿着。
import type { Dispatch, SetStateAction } from "react";
import type { Data } from "../api/client";
import { Icon } from "../components/icons";
import { ErrorSpot, fieldLabel, FIELDS, GROUPS, SECTIONS } from "./settingsModel";
import type { Failure } from "./useSettingsSave";

/** 底部保存栏的「查看更改」：按分区列出改了哪些项，点一项跳过去。 */
function ChangeList({ keys, onPick }: { keys: string[]; onPick: (key: string) => void }) {
  const rows = GROUPS.flatMap((g) => g.sections)
    .map((s) => [s, keys.filter((k) => FIELDS[k]?.section === s)] as const)
    .filter(([, list]) => list.length);
  return (
    <div className="settings-changes" id="settings-changes">
      {rows.map(([section, list]) => (
        <div key={section}>
          <strong>{SECTIONS[section].name}</strong>
          <ul>
            {list.map((key) => (
              <li key={key}>
                <button type="button" className="textbtn" onClick={() => onPick(key)}>
                  {fieldLabel(key)}
                </button>
              </li>
            ))}
          </ul>
        </div>
      ))}
    </div>
  );
}

export function SaveDock({
  draft,
  count,
  changedSections,
  failure,
  saving,
  showChanges,
  setShowChanges,
  reveal,
  save,
  undo,
}: {
  draft: Data;
  count: number;
  changedSections: string[];
  failure: Failure | null;
  saving: boolean;
  showChanges: boolean;
  setShowChanges: Dispatch<SetStateAction<boolean>>;
  reveal: (spot: ErrorSpot) => void;
  save: () => Promise<void>;
  undo: () => void;
}) {
  return (
    <>
      <div className="dock-spacer settings-spacer" />
      <div className="dock settings-dock" role="group" aria-label="未保存的更改">
        {showChanges && (
          <ChangeList
            keys={Object.keys(draft)}
            onPick={(key) => {
              setShowChanges(false);
              reveal({ ...FIELDS[key], field: key });
            }}
          />
        )}
        <div className="settings-dock-text">
          {failure ? (
            <span className="probe-failed" role="alert">
              {failure.message}
            </span>
          ) : (
            <span>
              <b>{count} 项更改未保存</b>
              <small>{changedSections.join("、")}</small>
            </span>
          )}
        </div>
        <div className="settings-dock-actions">
          {failure?.spot && (
            <button type="button" className="quiet" onClick={() => reveal(failure.spot!)}>
              定位出错项
            </button>
          )}
          <button
            type="button"
            className="quiet"
            aria-expanded={showChanges}
            aria-controls="settings-changes"
            onClick={() => setShowChanges((v) => !v)}
          >
            查看更改
          </button>
          <button type="button" className="quiet" disabled={saving} onClick={undo}>
            撤销更改
          </button>
          <button type="button" className="primary" disabled={saving} onClick={() => void save()}>
            {saving ? "保存中…" : "保存设置"}
          </button>
        </div>
      </div>
    </>
  );
}

export function ResultToast({
  result,
  setResult,
}: {
  result: string;
  setResult: Dispatch<SetStateAction<string>>;
}) {
  return (
    <div
      className={"toast notice notice-" + (result.includes("请重新填写") ? "warn" : "ok")}
      role="status"
    >
      <Icon name={result.includes("请重新填写") ? "alert" : "check"} size={16} />
      <span>{result}</span>
      {result.includes("请重新填写") && (
        <button
          type="button"
          className="quiet toast-close"
          aria-label="关闭提示"
          onClick={() => setResult("")}
        >
          <Icon name="close" size={14} />
        </button>
      )}
    </div>
  );
}
