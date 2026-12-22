/** 在 <html> 上用 data-touch 标记当前是否在用触摸操作，供样式决定悬停才出现的按钮要不要常驻。
 *  不能只看 hover 媒体查询：有的 Windows 电脑明明在用鼠标，Chrome 却报告没有任何可悬停的设备。
 *  所以媒体查询只定初始值，之后以实际收到的指针事件为准。 */
export function trackTouchInput() {
  const root = document.documentElement;
  root.toggleAttribute("data-touch", matchMedia("(hover: none) and (pointer: coarse)").matches);
  const read = (event: PointerEvent) =>
    root.toggleAttribute("data-touch", event.pointerType !== "mouse");
  addEventListener("pointermove", read, { capture: true, passive: true });
  addEventListener("pointerdown", read, { capture: true, passive: true });
}
