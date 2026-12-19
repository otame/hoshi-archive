// 窄屏的分区切换：正文顶上的当前分区按钮，和它点开的分区抽屉。
// 抽屉的开合靠 dialog 自己的 showModal / close，所以 dialog 要一直挂着，ref 由表单拿着分给两边。
import type { RefObject } from "react";
import { Icon } from "../components/icons";
import { GROUPS, SectionKey, SECTIONS } from "./settingsModel";
import { Marks, SectionNav } from "./SectionNav";

export function SectionPicker({
  section,
  dirty,
  alertSections,
  drawer,
}: {
  section: SectionKey;
  dirty: boolean;
  alertSections: Set<SectionKey>;
  drawer: RefObject<HTMLDialogElement | null>;
}) {
  const info = SECTIONS[section];
  const groupName = GROUPS.find((g) => g.sections.includes(section))?.name ?? "";
  return (
    <div className="settings-picker">
      <button
        type="button"
        className={"settings-picker-button set-" + section}
        aria-haspopup="dialog"
        aria-label={"切换设置分区，当前：" + info.name}
        onClick={() => drawer.current?.showModal()}
      >
        <span className="settings-badge" aria-hidden="true">
          <Icon name={info.icon} size={14} />
        </span>
        <span className="settings-picker-text">
          <small>{groupName}</small>
          <strong>{info.name}</strong>
        </span>
        <Marks dirty={dirty} alert={alertSections.size > 0} />
        <Icon name="down" size={16} />
      </button>
    </div>
  );
}

export function SectionDrawer({
  drawer,
  section,
  dirtySections,
  alertSections,
  pick,
}: {
  drawer: RefObject<HTMLDialogElement | null>;
  section: SectionKey;
  dirtySections: Set<SectionKey>;
  alertSections: Set<SectionKey>;
  pick: (key: SectionKey) => void;
}) {
  return (
    <dialog
      ref={drawer}
      className="settings-drawer"
      aria-label="设置分区"
      onClick={(e) => {
        if (e.target === e.currentTarget) drawer.current?.close();
      }}
    >
      <div className="settings-drawer-body">
        <div className="settings-drawer-head">
          <strong>设置分区</strong>
          <button
            type="button"
            className="quiet"
            aria-label="关闭"
            onClick={() => drawer.current?.close()}
          >
            <Icon name="close" size={16} />
          </button>
        </div>
        <SectionNav
          label="设置分区"
          current={section}
          dirty={dirtySections}
          alerts={alertSections}
          onPick={pick}
        />
      </div>
    </dialog>
  );
}
