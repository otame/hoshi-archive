import { useEffect, useState } from "react";
import { pollTimeout } from "../lib/polling";
import { useLoad } from "./load";

/** 读取 115 下载与加速共用的连接状态。请求失败后重试，明确未连接时不轮询。 */
export function useOpenListConnected(enabled = true) {
  const [retry, setRetry] = useState(0);
  const { data, error, loading } = useLoad(enabled ? "/openlist" : "", retry);
  useEffect(() => {
    if (!enabled || !error || loading) return;
    return pollTimeout(() => setRetry(n => n + 1), 5000);
  }, [enabled, error, loading]);
  return !!data?.connected;
}
