import { useId, useState } from "react";
import type { CollectionBase } from "../api/types";
import { Icon } from "../components/icons";
import { favoriteTarget, isFavorited } from "./favorites";
import { FavoritePicker } from "./FavoritePicker";
import type { FavoriteControls } from "./useCollectionFavorite";

export function FavoriteButton({
  members, controls, poster = false,
}: {
  members: CollectionBase[];
  controls: FavoriteControls;
  poster?: boolean;
}) {
  const pickerId = useId();
  const [open, setOpen] = useState(false);
  const count = members.filter(isFavorited).length;
  const several = members.length > 1;
  const target = several ? null : favoriteTarget(members[0]);
  // 管理过程中取消了一项，也让用户能继续操作其余来源，关闭后才恢复单击。
  const manage = !target || open;
  const label = manage ? "管理收藏" : count ? "取消收藏" : "收藏这张片单";
  return (
    <>
      <button
        type="button"
        className={"favorite-button" + (poster ? " favorite-corner" : "") + (count ? " marked" : "")}
        title={label}
        aria-label={label}
        aria-pressed={manage ? undefined : Boolean(count)}
        aria-haspopup={manage ? "dialog" : undefined}
        aria-expanded={manage ? open : undefined}
        popoverTarget={manage ? pickerId : undefined}
        disabled={!manage && controls.busyIds.has(target.id)}
        onClick={manage ? undefined : () =>
          controls.setFavorite(target.id, !target.favorited_at, members[0].work.title)}
      >
        <Icon name="bookmark" size={poster ? 17 : 15} filled={count === members.length} />
        {several ? count + "/" + members.length : !poster && (count ? "已收藏" : "收藏")}
      </button>
      {manage && (
        <FavoritePicker
          id={pickerId}
          members={members}
          controls={controls}
          open={open}
          setOpen={setOpen}
        />
      )}
    </>
  );
}
