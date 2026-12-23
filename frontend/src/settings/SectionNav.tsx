// 设置页的分区导航：宽屏在侧栏，窄屏在抽屉里；每个分区带「有异常」「有未保存的更改」「有新版本」三种标记。
import { Icon } from "../components/icons";
import { useUpdates } from "../lib/updates";
import { GROUPS, SectionKey, SECTIONS } from "./settingsModel";

export function Marks({ dirty, alert, fresh }: { dirty: boolean; alert: boolean; fresh?: boolean }) {
  return dirty || alert || fresh ? (
    <span className="settings-marks" aria-hidden="true">
      {fresh && <i className="mark-fresh" />}
      {alert && <i className="mark-alert" />}
      {dirty && <i className="mark-dirty" />}
    </span>
  ) : null;
}

function SectionButton({
  section,
  chosen,
  dirty,
  alert,
  fresh,
  onPick,
}: {
  section: SectionKey;
  chosen: boolean;
  dirty: boolean;
  alert: boolean;
  fresh: boolean;
  onPick: () => void;
}) {
  const info = SECTIONS[section];
  const notes = [fresh && "有新版本", alert && "有异常", dirty && "有未保存的更改"]
    .filter(Boolean)
    .join("，");
  return (
    <button
      type="button"
      className={"set-" + section + (chosen ? " chosen" : "")}
      aria-pressed={chosen}
      aria-description={notes || undefined}
      title={notes || undefined}
      onClick={onPick}
    >
      <span className="settings-badge" aria-hidden="true">
        <Icon name={info.icon} size={14} />
      </span>
      <span className="settings-tab-name">{info.name}</span>
      <Marks dirty={dirty} alert={alert} fresh={fresh} />
    </button>
  );
}

export function SectionNav({
  label,
  current,
  dirty,
  alerts,
  onPick,
}: {
  label: string;
  current: SectionKey;
  dirty: Set<SectionKey>;
  alerts: Set<SectionKey>;
  onPick: (section: SectionKey) => void;
}) {
  const { status } = useUpdates();
  return (
    <nav className="settings-tabs" aria-label={label}>
      {GROUPS.map((group) => (
        <div className="settings-tab-group" key={group.name}>
          <h3 className="settings-group-name">{group.name}</h3>
          {group.sections.map((key) => (
            <SectionButton
              key={key}
              section={key}
              chosen={current === key}
              dirty={dirty.has(key)}
              alert={alerts.has(key)}
              fresh={key === "system" && Boolean(status?.available)}
              onPick={() => onPick(key)}
            />
          ))}
        </div>
      ))}
    </nav>
  );
}
