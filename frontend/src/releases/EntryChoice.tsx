import type { EntryMode } from "../api/types";

/** 往已有片单加下载时，说明这次怎样入库；自动入库的片单可以只让这一次先预览。 */
export function EntryChoice({ entry, value, change, disabled }: {
  entry: EntryMode;
  value: boolean;
  change: (value: boolean) => void;
  disabled?: boolean;
}) {
  if (entry.preview) {
    return (
      <small className="entry-choice">
        {entry.once
          ? "上次选择的「这次先预览」还没核对完，这次整理好后也等你核对再入库。"
          : "入库方式：先预览。整理好后等你核对，再写入媒体库。"}
      </small>
    );
  }
  return (
    <label className="entry-choice">
      <input type="checkbox" checked={value} disabled={disabled} onChange={e => change(e.target.checked)} />
      这次先预览，核对后再入库
      <small>{value ? "片单的入库方式不变" : "不勾选时，整理好后自动入库"}</small>
    </label>
  );
}

/** 受理后告诉用户实际生效的入库方式，以后端返回的为准。 */
export function entryReceipt(entry?: EntryMode | null) {
  if (!entry) return "";
  return entry.preview ? "。整理好后等你核对预览，再写入媒体库" : "。整理好后自动入库";
}
