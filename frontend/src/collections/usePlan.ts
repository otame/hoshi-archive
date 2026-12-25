import { useEffect, useState } from "react";
import { api, type Data } from "../api/client";
import type { PlanApplied, PlanApply, PlanTask } from "../api/types";
import { pollTimeout } from "../lib/polling";

/** 片单页拿着的入库预览。整理繁忙时后端先给任务号，这里定时去问，轮到了就换成预览内容。 */
export function usePlan(id: string) {
  const [plan, setPlan] = useState<Data | null>(null);
  const [task, setTask] = useState<PlanTask | null>(null);
  const [error, setError] = useState("");
  const [applied, setApplied] = useState<PlanApplied | null>(null);
  const base = "/collections/" + id + "/plans";
  const create = async () => {
    setError("");
    setApplied(null);
    const got = await api<Data | PlanTask>(base, "POST", {});
    if ("task" in got) {
      setPlan(null);
      setTask(got as PlanTask);
    } else {
      setTask(null);
      setPlan(got);
    }
  };
  /** 确认这份计划。片库正忙时先排队，轮到了 applied 才有结果。 */
  const confirm = async (chosen: Data) => {
    setError("");
    const got = await api<PlanApplied>("/plans/" + chosen.id + "/apply", "POST", {
      plan_version: chosen.plan_version,
    } satisfies PlanApply);
    setPlan(null);
    setTask(got.queued ?? null);
    setApplied(got.queued ? null : got);
  };
  const clear = () => {
    setApplied(null);
    setPlan(null);
    setTask(null);
    setError("");
  };
  useEffect(() => {
    if (!task) return;
    let live = true;
    const settle = (next: PlanTask) => {
      if (next.state === "queued" || next.state === "running") return setTask(next);
      setTask(null);
      if (next.applied) setApplied(next.applied);
      else if (next.plan) setPlan(next.plan);
      else setError(next.message || "生成预览失败，请重试");
    };
    const waitMs = Math.min(10000, Math.max(1000, Number(task.retry_after || 1.5) * 1000));
    const cancel = pollTimeout(() => {
      api<PlanTask>(base + "/" + task.task)
        .then((next) => live && settle(next))
        .catch((e) => {
          if (!live) return;
          setTask(null);
          setError((e as Error).message);
        });
    }, waitMs);
    return () => {
      live = false;
      cancel();
    };
  }, [base, task]);
  return { plan, task, error, applied, create, confirm, clear };
}
