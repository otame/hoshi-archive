// 保存与撤销草稿，以及底部保存栏、保存后提示要用的状态。
import { Dispatch, RefObject, SetStateAction, useEffect, useState } from "react";
import { api, ApiError, Data } from "../api/client";
import {
  CATALOG_DAYS,
  ErrorSpot,
  EXTRA_KEYS,
  FIELDS,
  locateError,
  DRIVES,
  driveNames,
  driveKeys,
  type Drive,
  PLEX_RESYNC_KEYS,
  sameValue,
  testFields,
} from "./settingsModel";
import type { Form } from "./fields";
import type { CatalogRefreshStatus, Settings as SettingsView, SettingsPatch } from "../api/types";
import type { ConnectionTestsHook } from "./useConnectionTests";
import type { ModuleStatusHook } from "./useModuleStatus";

/** 草稿本身不完整（还没发给后端）时的错误，带上出错字段，和后端 422 走同一套定位。 */
const draftError = (message: string, field: string) =>
  new ApiError(message, "DRAFT_INVALID", { field });

export type Failure = { message: string; spot: ErrorSpot | null };

export function useSettingsSave({
  saved,
  savedValue,
  setSaved,
  draft,
  draftRef,
  setDraft,
  modules,
  tests,
  reveal,
}: {
  saved: SettingsView;
  savedValue: (key: string) => unknown;
  setSaved: Dispatch<SetStateAction<SettingsView>>;
  draft: Data;
  draftRef: RefObject<Data>;
  setDraft: Dispatch<SetStateAction<Data>>;
  modules: ModuleStatusHook;
  tests: ConnectionTestsHook;
  reveal: (spot: ErrorSpot) => void;
}) {
  const { setPlexTick, setPlexRevision, setBangumiTick, catalog, drives } = modules;
  const { invalidate, setResults } = tests;
  const [submitting, setSubmitting] = useState<Data | null>(null);
  const saving = submitting !== null;
  const [result, setResult] = useState("");
  const [failure, setFailure] = useState<Failure | null>(null);
  const [invalid, setInvalid] = useState<Form["invalid"]>(null);
  const [showChanges, setShowChanges] = useState(false);

  function touched(key: string) {
    setResult("");
    setFailure(null);
    setInvalid((old) => (old?.field === key ? null : old));
  }

  // ---- 保存：按 /settings → /catalog-refresh → 各网盘连接 的顺序提交改动过的部分，各自汇报。
  async function saveSettings(patchDraft: Data) {
    const patch: SettingsPatch = Object.fromEntries(
      Object.entries(patchDraft).map(([k, v]) => [k, v === null ? "" : v]),
    );
    const before = saved;
    const newValues = await api<SettingsView>("/settings", "PUT", patch);
    window.dispatchEvent(
      new CustomEvent<SettingsView>("hoshi:settings-changed", { detail: newValues }),
    );
    const resync = PLEX_RESYNC_KEYS.some((k) => k in patch);
    if (resync || "plex_section_tiers" in patch) {
      window.dispatchEvent(new Event("plex-library-changed"));
      if (resync) {
        setPlexTick((n) => n + 1);
        setPlexRevision((n) => n + 1);
      }
    }
    if (Object.keys(patch).some((k) => k.startsWith("bangumi_"))) {
      window.dispatchEvent(new Event("hoshi:bangumi-changed"));
      setBangumiTick((n) => n + 1);
    }
    setSaved(newValues);
    const cleared = [
      ["qb_url", "qb_api_key", "qBittorrent"],
      ["plex_url", "plex_token", "Plex"],
    ].filter(
      ([url, key]) => url in patch && before.configured?.[key] && !newValues.configured?.[key],
    );
    return cleared.length
      ? `地址已更改，请重新填写 ${cleared.map((c) => c[2]).join("、")} 的密钥`
      : "";
  }

  async function saveCatalog(raw: unknown) {
    const days = Number(raw);
    if (!Number.isInteger(days) || days < 1 || days > 365)
      throw draftError("更新间隔需为 1 至 365 之间的整数天数", CATALOG_DAYS);
    catalog.setStatus(await api<CatalogRefreshStatus>("/catalog-refresh", "PUT", { days }));
    return "";
  }

  async function saveOpenlist(id: Drive, submitted: Data) {
    const { data, refresh } = drives[id];
    const drive = DRIVES[id];
    const url = String(submitted[id + "_url"] ?? data?.url ?? "").trim();
    const folder = String(submitted[id + "_folder"] ?? data?.folder ?? drive.folder).trim();
    const token = String(submitted[id + "_token"] ?? "");
    const canReuse = Boolean(data?.connected) && url.replace(/\/+$/, "") === data?.url;
    if (!url) throw draftError("请填写 OpenList 地址", id + "_url");
    if (!folder) throw draftError("请填写" + drive.label, id + "_folder");
    if (!canReuse && !token.trim())
      throw draftError(
        data?.connected ? "更换 OpenList 地址后需要重新填写令牌" : "请填写 OpenList 令牌",
        id + "_token",
      );
    await api(drive.endpoint, "PUT", { url, folder, token });
    await refresh();
    return "";
  }

  async function save() {
    if (saving) return;
    const submitted = { ...draftRef.current };
    const settingsKeys = Object.keys(submitted).filter((k) => !EXTRA_KEYS.has(k));
    const parts: { keys: string[]; label: string; run: () => Promise<string> }[] = [];
    if (settingsKeys.length)
      parts.push({
        keys: settingsKeys,
        label: "主设置",
        run: () => saveSettings(Object.fromEntries(settingsKeys.map((k) => [k, submitted[k]]))),
      });
    if (CATALOG_DAYS in submitted)
      parts.push({
        keys: [CATALOG_DAYS],
        label: "海报墙更新间隔",
        run: () => saveCatalog(submitted[CATALOG_DAYS]),
      });
    for (const id of driveNames) {
      const keys = driveKeys(id).filter(k => k in submitted);
      if (keys.length) parts.push({ keys, label: DRIVES[id].name, run: () => saveOpenlist(id, submitted) });
    }
    setSubmitting(submitted);
    setFailure(null);
    setInvalid(null);
    setResult("");
    setShowChanges(false);
    const done = new Set<string>();
    const savedParts: string[] = [];
    const failures: { label: string; message: string; spot: ErrorSpot | null }[] = [];
    let warning = "";
    for (const part of parts) {
      try {
        warning = (await part.run()) || warning;
        part.keys.forEach((k) => done.add(k));
        savedParts.push(part.label);
      } catch (error) {
        // 后端没指明字段时，只改了一项就是它；改了好几项就只报错，不乱定位。
        const only = part.keys.length === 1 ? part.keys[0] : "";
        const fallback = only && FIELDS[only] ? { ...FIELDS[only], field: only } : undefined;
        failures.push({
          label: part.label,
          message: (error as Error).message,
          spot: locateError(error, fallback),
        });
      }
    }
    // 只清掉已保存的部分；提交途中又改过的字段留在草稿里，不被旧响应覆盖。
    const remainingDraft = (current: Data) => Object.fromEntries(
      Object.entries(current).filter(([key, value]) => {
        if (!(key in submitted)) return true;
        if (done.has(key)) return !Object.is(value, submitted[key]);
        // 失败时仍用提交前的值作基准。清除密钥用 null，不能当作未改动。
        return value === null || !sameValue(value, savedValue(key));
      }),
    );
    const remaining = remainingDraft(draftRef.current);
    setDraft(remainingDraft);
    // 测试时用的草稿已经保存：结果不再标「基于未保存更改」。
    setResults((old) =>
      Object.fromEntries(
        Object.entries(old).map(([s, r]) => [
          s,
          r.draft && !testFields(s).some((k) => k in remaining) ? { ...r, draft: false } : r,
        ]),
      ),
    );
    setSubmitting(null);
    if (!failures.length) {
      setResult(warning ? "设置已保存。" + warning : "设置已保存");
      return;
    }
    const message =
      parts.length === 1
        ? failures[0].message
        : [
            savedParts.length ? "已保存" + savedParts.join("、") : "",
            ...failures.map((f) => `${f.label}未保存：${f.message}`),
            warning,
          ]
            .filter(Boolean)
            .join("；");
    const first = failures.find((f) => f.spot)?.spot ?? null;
    setFailure({ message, spot: first });
    if (first) {
      if (first.field)
        setInvalid({
          field: first.field,
          index: first.index,
          message: failures.find((f) => f.spot === first)!.message,
        });
      reveal(first);
    }
  }

  function undo() {
    invalidate(Object.keys(draft));
    setDraft({});
    setFailure(null);
    setInvalid(null);
    setShowChanges(false);
    setResult("更改已撤销");
  }

  useEffect(() => {
    // 提示保留到下一次编辑：要求重填密钥的那句不自动消失。
    if (!result || result.includes("请重新填写")) return;
    const timer = setTimeout(() => setResult(""), 6000);
    return () => clearTimeout(timer);
  }, [result]);

  return {
    saving,
    submitting,
    result,
    setResult,
    failure,
    invalid,
    showChanges,
    setShowChanges,
    touched,
    save,
    undo,
  };
}
