import { Icon } from "../components/icons";
import type { Filters } from "./wallOptions";

// 海报上方「已加的筛选」那一排，点一下去掉一条。
export function WallNarrowed({
  narrowed,
  update,
}: {
  narrowed: [string, Partial<Filters>][];
  update: (change: Partial<Filters>) => void;
}) {
  return (
    <div className="wall-narrowed" role="group" aria-label="已加的筛选">
      {narrowed.map(([label, reset]) => (
        <button
          key={label}
          title="移除此筛选"
          aria-label={"移除筛选 " + label}
          onClick={() => update(reset)}
        >
          {label}
          <Icon name="close" size={13} />
        </button>
      ))}
    </div>
  );
}
