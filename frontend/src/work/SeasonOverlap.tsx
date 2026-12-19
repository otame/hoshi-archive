import type { Data } from "../api/client";
import { Icon } from "../components/icons";
import { span } from "./seasonChoice";

/** 所选的集已经有片单收着时的提示：哪几集重了，各是哪张片单。 */
export function SeasonOverlap({ overlaps, keys }: { overlaps: Data[]; keys: string[] }) {
  return (
    <div className="season-overlap" role="note">
      <Icon name="alert" size={16} />
      <span>
        已有片单包含{" "}
        {overlaps
          .map((s) => span(keys.filter((k) => s.keys.includes(k))))
          .join("、")}
      </span>
      {overlaps.map((s, n) => (
        <a key={s.id} href={"#/collections/" + s.id}>
          查看已有片单{overlaps.length > 1 ? " " + (n + 1) : ""}
          <Icon name="right" size={14} />
        </a>
      ))}
    </div>
  );
}
