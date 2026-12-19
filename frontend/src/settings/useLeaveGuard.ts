import { useEffect, useRef } from "react";
import { guardLeave } from "../lib/navigation";

/** 离开设置页前确认：关闭或刷新页面、点主导航和页内链接、浏览器后退。count 是还没保存的更改数。 */
export function useLeaveGuard(count: number) {
  const dirty = count > 0;
  const countRef = useRef(count);
  countRef.current = count;
  useEffect(
    () =>
      guardLeave({
        stays: (route) =>
          countRef.current === 0 || route === "/settings" || route.startsWith("/settings?"),
        message: () => `设置里还有 ${countRef.current} 项更改没有保存，离开后会丢失。确定离开吗？`,
      }),
    [],
  );
  useEffect(() => {
    if (!dirty) return;
    const warn = (event: BeforeUnloadEvent) => {
      event.preventDefault();
      event.returnValue = "";
    };
    addEventListener("beforeunload", warn);
    return () => removeEventListener("beforeunload", warn);
  }, [dirty]);
}
