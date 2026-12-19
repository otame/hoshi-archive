export const matchLabels: Record<string, string> = {
  exact: "高度匹配",
  possible: "可能匹配",
  uncertain: "信息不足",
  conflict: "不匹配",
};

export const foldedMatches = {
  uncertain: "信息不足，待核对",
  conflict: "与目标作品不符",
} as const;
