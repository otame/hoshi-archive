import { useCallback, useEffect, useRef, useState } from "react";

/** 允许用户在读取途中改选。只有最后一次读取能更新结果、错误和忙碌状态。 */
export function useLatestRead() {
  const current = useRef<AbortController | null>(null);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  useEffect(() => () => current.current?.abort(), []);

  const cancel = useCallback(() => {
    current.current?.abort();
    current.current = null;
    setBusy(false);
    setMessage("");
  }, []);

  async function run(read: (signal: AbortSignal) => Promise<void>) {
    current.current?.abort();
    const controller = new AbortController();
    current.current = controller;
    const { signal } = controller;
    setBusy(true);
    setMessage("");
    try {
      await read(signal);
    } catch (error) {
      if (!signal.aborted) setMessage((error as Error).message);
    } finally {
      if (!signal.aborted) {
        current.current = null;
        setBusy(false);
      }
    }
  }

  return { busy, message, run, cancel };
}
