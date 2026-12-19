import { RefObject, useEffect, useRef, useState } from "react";
import { api, Data } from "../api/client";
import { testFields } from "./settingsModel";
import type { Probe, TestResult } from "./fields";
import type { ConnectionTest } from "../api/types";

/** 去掉 drop 选中的键；什么都没去掉时原样返回，免得无谓地重画。 */
function without<T>(record: Record<string, T>, drop: (key: string) => boolean) {
  const keys = Object.keys(record).filter(drop);
  if (!keys.length) return record;
  const next = { ...record };
  for (const key of keys) delete next[key];
  return next;
}

/** 连接测试：每项服务各自的结果，只在影响它的字段（或代理）改动时失效。draftRef 是表单当前的草稿，测试带上其中相关的字段。 */
export function useConnectionTests(draftRef: RefObject<Data>) {
  const [results, setResults] = useState<Record<string, TestResult>>({});
  const [running, setRunning] = useState<Record<string, true>>({});
  const controllers = useRef(new Map<string, AbortController>());
  useEffect(() => {
    const pending = controllers.current;
    return () => pending.forEach((c) => c.abort());
  }, []);

  function invalidate(keys: string[]) {
    const hit = (service: string) => testFields(service).some((k) => keys.includes(k));
    for (const [service, controller] of controllers.current)
      if (hit(service)) {
        controller.abort();
        controllers.current.delete(service);
      }
    setRunning((old) => without(old, hit));
    setResults((old) => without(old, hit));
  }

  async function runProbe(service: string, send: Probe, timeoutMs: number, timeoutText: string) {
    controllers.current.get(service)?.abort();
    const controller = new AbortController();
    controllers.current.set(service, controller);
    setRunning((old) => ({ ...old, [service]: true }));
    setResults((old) => without(old, (s) => s === service));
    const fields = testFields(service);
    const changes = Object.fromEntries(
      Object.entries(draftRef.current)
        .filter(([k]) => fields.includes(k))
        .map(([k, v]) => [k, v ?? ""]),
    );
    const draftBased = Object.keys(changes).length > 0;
    const timer = window.setTimeout(() => controller.abort(), timeoutMs);
    let outcome: TestResult;
    try {
      outcome = { ...(await send(changes, controller.signal)), draft: draftBased };
    } catch (error) {
      outcome = {
        ok: false,
        text: controller.signal.aborted ? timeoutText : (error as Error).message,
        draft: draftBased,
      };
    } finally {
      clearTimeout(timer);
    }
    // 测试途中改了相关字段（或又点了一次）：这次的结果已经作废。
    if (controllers.current.get(service) !== controller) return;
    controllers.current.delete(service);
    setRunning((old) => without(old, (s) => s === service));
    setResults((old) => ({ ...old, [service]: outcome }));
  }

  function probe(service: string, confirm = false) {
    void runProbe(
      service,
      async (changes, signal) => {
        const body: ConnectionTest = { service, draft: changes, ...(confirm ? { confirm } : {}) };
        const r = await api("/settings/test", "POST", body, signal);
        return { ok: !!r.ok, text: r.message, confirm: !!r.confirm };
      },
      24000,
      "连接超时，请检查地址或代理后重试",
    );
  }

  return { results, setResults, running, invalidate, runProbe, probe };
}

export type ConnectionTestsHook = ReturnType<typeof useConnectionTests>;
