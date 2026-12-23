// 更新说明：只认发行说明里常用的几种 Markdown（标题、列表、代码、粗体、链接），其余按原文显示。
// 直接拼成 React 元素，不经过 HTML。
import type { ReactNode } from "react";

const INLINE = /`([^`]+)`|\*\*([^*]+)\*\*|\[([^\]]+)\]\((https:\/\/[^\s)]+)\)/g;

function inline(text: string): ReactNode[] {
  const out: ReactNode[] = [];
  let end = 0;
  for (const match of text.matchAll(INLINE)) {
    out.push(text.slice(end, match.index));
    const [whole, code, bold, label, href] = match;
    const key = match.index;
    if (code) out.push(<code key={key}>{code}</code>);
    else if (bold) out.push(<strong key={key}>{bold}</strong>);
    else
      out.push(
        <a key={key} href={href} target="_blank" rel="noreferrer">
          {label}
        </a>,
      );
    end = match.index + whole.length;
  }
  return [...out, text.slice(end)];
}

export function ReleaseNotes({ text }: { text: string }) {
  const blocks: ReactNode[] = [];
  let items: ReactNode[] = [];
  let paragraph: string[] = [];
  const flush = () => {
    const key = blocks.length;
    if (items.length) blocks.push(<ul key={key}>{items}</ul>);
    if (paragraph.length) blocks.push(<p key={key}>{inline(paragraph.join("\n"))}</p>);
    items = [];
    paragraph = [];
  };
  for (const line of text.split(/\r?\n/)) {
    const heading = /^#{1,6}\s+(.*)$/.exec(line);
    const item = /^\s*[-*]\s+(.*)$/.exec(line);
    if (heading) {
      flush();
      blocks.push(<h4 key={blocks.length}>{inline(heading[1])}</h4>);
    } else if (item) {
      if (paragraph.length) flush();
      items.push(<li key={items.length}>{inline(item[1])}</li>);
    } else if (!line.trim()) flush();
    else {
      if (items.length) flush();
      paragraph.push(line);
    }
  }
  flush();
  return <div className="release-notes">{blocks}</div>;
}
