import { useState } from "react";
import { Notice, type Tone } from "../components/ui";
import type { CollectionDetail, CollectionSibling, ReportRow } from "../api/types";
import { bytes } from "../lib/format";
import { replacedText } from "./detailParts";
import { CleanupConfirm } from "./downloads";
import { isSettled, sourcesHeld } from "./status";

// 片单页状态区下面的几句说明：不用人处理，只是交代这张片单现在的情况。
export function CollectionNotes({
  collection: c,
  rows,
  absorbed,
  later,
  changed,
}: {
  collection: CollectionDetail;
  rows: ReportRow[];
  /** 并进这张 BD 片单的追更片单。 */
  absorbed: CollectionSibling[];
  /** 这一季后面单独播出、还没开始收的那几集。 */
  later: Set<string>;
  changed: () => void;
}) {
  // 自动清理不敢删的源文件：在这里直接看是哪些、为什么，核对后就地清理。
  const [checking, setChecking] = useState(false);
  const [cleaned, setCleaned] = useState<{ text: string; tone: Tone } | null>(null);
  const report = c.report || {};
  const localSimplified = rows.filter((r) => r.local_simplified);
  const laterSpan = c.targets.filter((t) => later.has(t.key)).map((t) => t.episode);
  const notes: string[] = [
    later.size > 0 &&
      `第 ${laterSpan[0]}–${laterSpan[laterSpan.length - 1]} 集是这一季后面单独播出的一段，还没开始收，不影响这张片单完成。以后在「片源与下载」里下载，会接着入库`,
    // BD 还没收齐时，没换掉的集在媒体库里仍是追更的 WEB 版，照样能看。
    ...(isSettled(c)
      ? []
      : absorbed
          .filter((s) => (s.replaced ?? 0) < s.episodes)
          .map((s) => `追更时收的 WEB 版${replacedText(s)}，其余的等 BD 入库后换掉`)),
    localSimplified.length > 0 &&
      `源文件自带简中字幕 · ${localSimplified.length}/${rows.length} 集` +
        (localSimplified.every((r) => r.subtitle_satisfied)
          ? "，这些集无需另外下载字幕"
          : ""),
    report.source_cleanup?.cleaned
      ? `已清理 ${report.source_cleanup.cleaned.transfers} 个下载的源文件`
        + `（${report.source_cleanup.cleaned.files} 个文件，${bytes(report.source_cleanup.cleaned.bytes)}）。`
        + `还有 ${report.source_cleanup.waiting} 个下载没清理：${report.source_cleanup.message}`
      : report.source_cleanup?.message,
    report.fonts && report.fonts.files > 0 && `${report.fonts.files} 个字体已在字体目录中` +
      (report.fonts.duplicates ? `，另有 ${report.fonts.duplicates} 个内容重复，只留了一份` : ""),
  ].filter((note): note is string => Boolean(note));
  return (
    <>
      {notes.length > 0 && (
        <ul className="collection-notes">
          {notes.map((note) => (
            <li key={note}>{note}</li>
          ))}
        </ul>
      )}
      {sourcesHeld(c) && !checking && (
        <button className="textbtn" onClick={() => { setCleaned(null); setChecking(true); }}>
          查看受保护的文件
        </button>
      )}
      {checking && (
        <CleanupConfirm
          ids={[c.id]}
          title={c.work.title}
          onClose={() => setChecking(false)}
          onDone={(text, tone) => {
            setChecking(false);
            setCleaned({ text, tone });
            changed();
          }}
        />
      )}
      {cleaned && <Notice tone={cleaned.tone}>{cleaned.text}</Notice>}
    </>
  );
}
