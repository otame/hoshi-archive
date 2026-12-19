export const today = new Date();
export const yearNow = today.getFullYear();
export const quarterNow = Math.floor(today.getMonth() / 3);
export const quarters = ["冬季", "春季", "夏季", "秋季"];
export const quarterMonths = (q: number) =>
  [q * 3 + 1, q * 3 + 2, q * 3 + 3].join(",");
