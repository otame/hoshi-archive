import { useEffect, useState } from "react";
import { api, type Data } from "../api/client";
import type { PlanTask } from "../api/types";
import { pollTimeout } from "../lib/polling";

/** 片单页拿着的入库预览。整理繁忙时后端先给任务号，这里定时去问，轮到了就换成预览内容。 */
export function usePlan(id: string) {
  const [plan, setPlan] = useState<Data | null>(null);
  const [task, setTask] = useState<PlanTask | null>(null);
  const [error, setError] = useState("");
  const base = "/collections/" + id + "/plans";
  const create = async () => {
    setError("");
    const got = await api<Data | PlanTask>(base, "POST", {});
    if ("task" in got) {
      setPlan(null);
      setTask(got as PlanTask);
    } else {
      setTask(null);
      setPlan(got);
    }
  };
  const clear = () => {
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
      if (next.plan) setPlan(next.plan);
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
  return { plan, task, error, create, clear };
}
