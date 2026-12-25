// 浏览器只在 HTTPS 或 localhost 下提供 navigator.clipboard；局域网里用 http://NAS地址 打开时
// 它不存在，所以退回到选中输入框再执行复制。
export async function copyText(text: string, field?: HTMLInputElement | null) {
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // 权限被拒时也走下面的老办法。
  }
  if (!field) return false;
  field.focus();
  field.select();
  try {
    return document.execCommand("copy");
  } catch {
    return false;
  }
}
