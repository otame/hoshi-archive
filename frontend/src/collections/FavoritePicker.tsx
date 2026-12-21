import { useLayoutEffect, useRef } from "react";
import type { CollectionBase } from "../api/types";
import { Icon } from "../components/icons";
import { favoriteSources } from "./favorites";
import { siblingNames } from "./SeasonSwitch";
import type { FavoriteControls } from "./useCollectionFavorite";

// 一个 BD 片单可能包含不同季的追更记录。每条按自己的季别命名，重名编号在片库、详情保持一致。
function choices(members: CollectionBase[]) {
  const names = siblingNames(members);
  return members.flatMap((member) => {
    const [host, ...records] = favoriteSources(member);
    const title = member.work.title;
    const label = names.get(host.id) + (records.length ? " · BD" : "");
    records.sort((a, b) => a.id.localeCompare(b.id));
    const tracking = siblingNames(records);
    return [
      { source: host, title, label },
      ...records.map((source) => ({ source, title, label: tracking.get(source.id) + " · 追更" })),
    ];
  });
}

// 原生 popover 处理 Escape、点外部关闭和焦点归还，也不会被列表的圆角裁掉。
export function FavoritePicker({
  id, members, controls, open, setOpen,
}: {
  id: string;
  members: CollectionBase[];
  controls: FavoriteControls;
  open: boolean;
  setOpen: (open: boolean) => void;
}) {
  const picker = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    const panel = picker.current;
    const button = panel?.previousElementSibling;
    if (!open || !panel || !button) return;
    const position = () => {
      const rect = button.getBoundingClientRect();
      const { offsetWidth: width, offsetHeight: height } = panel;
      const above = rect.bottom + height + 16 > innerHeight && rect.top > height + 16;
      panel.style.left = Math.max(8, Math.min(rect.left, innerWidth - width - 8)) + "px";
      panel.style.top = (above ? rect.top - height - 8 : Math.min(rect.bottom + 8, innerHeight - height - 8)) + "px";
    };
    position();
    window.addEventListener("resize", position);
    window.addEventListener("scroll", position, true);
    return () => {
      window.removeEventListener("resize", position);
      window.removeEventListener("scroll", position, true);
    };
  }, [open, members]);
  return (
    <div
      ref={picker}
      id={id}
      className="favorite-picker"
      role="dialog"
      aria-label="管理收藏"
      popover="auto"
      onToggle={(e) => setOpen(e.currentTarget.matches(":popover-open"))}
    >
      {open && (
        <div className="topmenu-list" style={{ position: "static" }}>
          <strong>管理收藏</strong>
          <div className="favorite-choices">
            {choices(members).map(({ source, title, label }) => {
              const marked = Boolean(source.favorited_at);
              return (
                <button
                  key={source.id}
                  type="button"
                  aria-pressed={marked}
                  disabled={controls.busyIds.has(source.id)}
                  onClick={() => controls.setFavorite(source.id, !marked, title)}
                >
                  <span>{label}</span>
                  <span className="favorite-mark">
                    <Icon name="bookmark" size={15} filled={marked} />
                    {marked ? "已收藏" : "收藏"}
                  </span>
                </button>
              );
            })}
          </div>
        </div>
      )}
    </div>
  );
}
