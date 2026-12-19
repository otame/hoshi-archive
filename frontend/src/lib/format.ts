export async function file64(file: File): Promise<string> {
  if (file.size > 36 * 1024 * 1024) throw new Error("请选择小于 36 MiB 的文件");
  return new Promise((resolve, reject) => {
    const r = new FileReader();
    r.onload = () => resolve(String(r.result).split(",")[1]);
    r.onerror = () => reject(Error("文件读取失败"));
    r.readAsDataURL(file);
  });
}

export function bytes(value?: number) {
  if (value == null) return "体积未知";
  const units = ["B", "KiB", "MiB", "GiB", "TiB"];
  let size = value,
    unit = 0;
  while (size >= 1024 && unit < units.length - 1) {
    size /= 1024;
    unit++;
  }
  return `${size.toLocaleString("zh-CN", { maximumFractionDigits: 1 })} ${units[unit]}`;
}
