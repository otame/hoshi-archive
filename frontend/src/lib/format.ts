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

/** 时间轴上的位置：12:34.56，一小时以上带小时；seconds 为空时是「未知」。 */
export function clock(seconds?: number | null, digits = 0) {
  if (seconds == null) return "未知";
  const scale = 10 ** digits;
  const total = Math.round(Math.max(0, seconds) * scale) / scale;
  const hours = Math.floor(total / 3600);
  const minutes = String(Math.floor(total / 60) % 60).padStart(2, "0");
  const rest = (total % 60).toFixed(digits).padStart(digits ? digits + 3 : 2, "0");
  return (hours ? hours + ":" : "") + minutes + ":" + rest;
}

/** 当天的时刻，隔天的带上日期。 */
export function moment(iso: string) {
  const at = new Date(iso);
  const today = at.toDateString() === new Date().toDateString();
  return at.toLocaleString("zh-CN", {
    ...(today ? {} : { month: "numeric", day: "numeric" }),
    hour: "2-digit", minute: "2-digit", hour12: false,
  });
}
