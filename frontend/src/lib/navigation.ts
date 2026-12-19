import type { Data } from "../api/client";

// 离开当前页之前先问一声：设置页有没保存的更改时登记，主导航、页内链接和浏览器后退都会经过这里。
type LeaveGuard = { stays: (route: string) => boolean; message: () => string };
let leaveGuard: LeaveGuard | null = null;

/** 登记离开前的确认，返回注销函数。stays(route) 为 true 的去处（比如同一页换分区）不问。 */
export function guardLeave(guard: LeaveGuard): () => void {
  leaveGuard = guard;
  return () => {
    if (leaveGuard === guard) leaveGuard = null;
  };
}

/** 要去 route（不带 #）之前调用；用户选择留下时返回 false。确认离开后不再重复询问。 */
export function mayLeave(route: string): boolean {
  const guard = leaveGuard;
  if (!guard || guard.stays(route)) return true;
  if (!window.confirm(guard.message())) return false;
  leaveGuard = null;
  return true;
}
export function go(path: string) {
  location.hash = path;
}
export function params(input: Data) {
  const p = new URLSearchParams();
  Object.entries(input).forEach(([k, v]) => {
    if (v !== "" && v !== null && v !== undefined) p.set(k, String(v));
  });
  return p.toString();
}
