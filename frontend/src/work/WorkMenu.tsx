import type { Data } from "../api/client";
import type { useAction } from "../api/load";
import { MenuItem, MenuLabel } from "./artwork";
import { GROUP_ORDER } from "./seasonChoice";

// 次要操作（核对匹配、记录对应范围、集序）都收进主视觉角落的「更多」菜单。
export function WorkMenu({
  activeSubjectId,
  subject,
  kind,
  multi,
  action,
  rememberable,
  rememberScope,
  work,
  data,
  provider,
  order,
  groupOrder,
  switchOrder,
  groups,
}: {
  activeSubjectId: string | null;
  subject: string | null;
  kind: string;
  multi: number[] | null;
  action: ReturnType<typeof useAction>;
  rememberable: boolean;
  rememberScope: () => void;
  work: Data | undefined;
  data: Data | null;
  provider: string;
  order: string;
  groupOrder: boolean;
  switchOrder: (next: string) => void;
  groups: Data[];
}) {
  const orders: string[] = data?.orders || ["aired"];
  return (
    <>
      {activeSubjectId && (
        <MenuItem
          icon="link"
          href={"#/subjects/" + activeSubjectId + "?review=1"}
          hint={subject ? "换一个对应作品，或排除错误候选" : "查看这部作品对应的 Bangumi 条目"}
        >
          {subject ? "核对作品匹配" : "对应海报条目"}
        </MenuItem>
      )}
      {subject && kind === "tv" && !multi && (
        <MenuItem
          icon="calendar"
          disabled={action.busy || !rememberable}
          hint="以后从海报墙进来时默认选中这一季"
          onClick={rememberScope}
        >
          将所选整季记为本番对应范围
        </MenuItem>
      )}
      {kind === "tv" && work && (
        <>
          <MenuLabel>
            集序
            <small>
              {groupOrder
                ? `入库后会自动把 Plex 里这部剧的集序改成 TMDB 剧集组「${data?.episode_group?.name || "当前剧集组"}」（需 Plex Media Server 1.43.6 起）`
                : `Plex 里请选 ${provider === "tmdb" ? "The Movie Database" : "TheTVDB"}（${order.toUpperCase()}）`}
            </small>
          </MenuLabel>
          {orders.map((o) => (
            <MenuItem key={o} pressed={o === order} onClick={() => switchOrder(o)}>
              {o === "dvd" ? "DVD 集序" : "播出集序（Aired）"}
            </MenuItem>
          ))}
          {groups.length > 0 && (
            <MenuLabel>
              TMDB 剧集组
              <small>按剧集组分季，集号随所选剧集组</small>
            </MenuLabel>
          )}
          {groups.map((g) => (
            <MenuItem
              key={g.id}
              pressed={order === GROUP_ORDER + g.id}
              hint={[
                g.type_label,
                g.group_count ? g.group_count + " 季" : "",
                g.episode_count ? g.episode_count + " 集" : "",
              ]
                .filter(Boolean)
                .join(" · ")}
              onClick={() => switchOrder(GROUP_ORDER + g.id)}
            >
              {g.name || "未命名剧集组"}
            </MenuItem>
          ))}
        </>
      )}
    </>
  );
}
