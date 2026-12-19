import React, { useEffect, useState } from "react";
import { Notice } from "../components/ui";
import { api } from "../api/client";
import { useAction } from "../api/load";
import { sourceReasonLabel, SubjectLibraryState } from "../lib/source";
import type { SourceTierOverride } from "../api/types";
import { invalidateWallPages } from "../home/Wall";

function tierTagText(tier?: string | null): string {
  if (tier === "bd") return "BD";
  if (tier === "web") return "WEB";
  if (tier === "mixed") return "BD/WEB";
  return "待确认";
}

export function SourceTierControl({
  subjectId,
  initial,
  isMovie = false,
  scopeLabel,
  scopeMismatch = false,
  onUpdated,
}: {
  subjectId: string | number;
  initial?: SubjectLibraryState | null;
  isMovie?: boolean;
  scopeLabel?: string;
  scopeMismatch?: boolean;
  onUpdated?: (updated: SubjectLibraryState) => void;
}) {
  const [state, setState] = useState<SubjectLibraryState | null>(initial ?? null);
  const action = useAction();
  const reqSeq = React.useRef(0);
  const aliveRef = React.useRef(true);
  useEffect(() => {
    aliveRef.current = true;
    return () => {
      aliveRef.current = false;
    };
  }, []);
  useEffect(() => {
    setState(initial ?? null);
  }, [initial, subjectId]);

  // Cold-start Plex sync: poll briefly so newly synced library state appears automatically.
  useEffect(() => {
    if (!state?.plex_syncing) return;
    let active = true;
    const timer = window.setTimeout(async () => {
      try {
        const fresh = await api(`/discovery/${subjectId}`);
        const libState: SubjectLibraryState | undefined = fresh?.library_state;
        if (active && aliveRef.current && libState) {
          setState(libState);
          onUpdated?.(libState);
        }
      } catch {
        // 这次刷新失败就保持现有状态，不打扰用户。
      }
    }, 1500);
    return () => {
      active = false;
      clearTimeout(timer);
    };
  }, [state?.plex_syncing, subjectId]);

  if (!state) return null;
  if (!state.in_library && !state.library_source_override) {
    if (state.plex_syncing) {
      return (
        <div className="work-source-bar" aria-label="已入库片源标注">
          <div className="work-source-info">
            <span className="work-source-pill work-source-pill-unknown">同步中</span>
            <span className="work-source-meta">正在读取 Plex 媒体库片源状态…</span>
          </div>
        </div>
      );
    }
    return null;
  }

  const effective = state.library_source || "unknown";
  const currentChoice: "auto" | "bd" | "web" =
    state.library_source_override === "bd" || state.library_source_override === "web"
      ? state.library_source_override
      : "auto";
  const reason = sourceReasonLabel(state.library_source_reason);
  const autoTag =
    state.library_source_override && state.library_source_auto
      ? `自动识别：${tierTagText(state.library_source_auto)}`
      : "";
  const presence = state.plex_downloaded
    ? isMovie || !state.plex_count
      ? "Plex 已入库"
      : `Plex 在库 ${state.plex_count} 集`
    : state.in_library
      ? "本地片库已入库"
      : "当前未在片库中";
  const infoParts = [
    scopeLabel ? `条目：${scopeLabel}` : "",
    presence,
    reason ? `依据：${reason}` : "",
    autoTag,
  ].filter(Boolean);

  function choose(tier: "auto" | "bd" | "web") {
    if (scopeMismatch || tier === currentChoice || action.busy) return;
    const seq = ++reqSeq.current;
    const targetSubject = subjectId;
    action.run(async () => {
      const updated = await api<SubjectLibraryState>(
        `/discovery/${targetSubject}/source-tier`,
        "PUT",
        { tier } satisfies SourceTierOverride,
      );
      if (aliveRef.current && reqSeq.current === seq) {
        setState(updated);
        onUpdated?.(updated);
      }
      invalidateWallPages();
      window.dispatchEvent(new Event("hoshi:tracking-changed"));
    });
  }

  return (
    <div className="work-source-bar" aria-label="已入库片源标注">
      <div className="work-source-info">
        <span className={`work-source-pill work-source-pill-${effective}`}>
          {tierTagText(effective)}
        </span>
        <span className="work-source-meta">{infoParts.join(" · ")}</span>
      </div>
      <div className="segments work-source-switch" role="group" aria-label="调整已入库片源">
        {(
          [
            ["auto", "自动"],
            ["bd", "BD"],
            ["web", "WEB"],
          ] as const
        ).map(([key, label]) => (
          <button
            key={key}
            type="button"
            disabled={action.busy || scopeMismatch}
            className={currentChoice === key ? "chosen" : ""}
            aria-pressed={currentChoice === key}
            onClick={() => choose(key)}
          >
            {label}
          </button>
        ))}
      </div>
      {scopeMismatch && (
        <p className="work-source-hint">
          当前预览的季集与原海报条目范围不一致；切回原播出季或更新对应范围后可调整片源标注。
        </p>
      )}
      {action.message && <Notice tone="error">{action.message}</Notice>}
    </div>
  );
}
