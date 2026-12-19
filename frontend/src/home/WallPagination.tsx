import { useState } from "react";

export function Pagination({
  current,
  count,
  select,
}: {
  current: number;
  count: number;
  select: (page: number) => void;
}) {
  const [input, setInput] = useState("");
  const start = Math.max(1, Math.min(current - 4, count - 9));
  const numbers = Array.from(
    { length: Math.min(count, 10) },
    (_, i) => i + start,
  );
  return (
    <nav className="wall-pagination" aria-label="海报墙分页">
      {count > 0 && (
        <>
          <button
            aria-label="第一页"
            disabled={current === 1}
            onClick={() => select(1)}
          >
            «
          </button>
          <button
            aria-label="上一页"
            disabled={current === 1}
            onClick={() => select(current - 1)}
          >
            ‹
          </button>
          {numbers.map((n) => (
            <button
              key={n}
              aria-label={"第 " + n + " 页"}
              aria-current={current === n ? "page" : undefined}
              onClick={() => select(n)}
            >
              {n}
            </button>
          ))}
          <button
            aria-label="下一页"
            disabled={current === count}
            onClick={() => select(current + 1)}
          >
            ›
          </button>
          <button
            aria-label="最后一页"
            disabled={current === count}
            onClick={() => select(count)}
          >
            »
          </button>
          <form
            onSubmit={(e) => {
              e.preventDefault();
              const n = Number(input);
              if (Number.isInteger(n) && n >= 1 && n <= count) {
                select(n);
                setInput("");
              }
            }}
          >
            <input
              aria-label="跳转页码"
              title="输入页码，按回车跳转"
              type="number"
              min={1}
              max={count}
              step={1}
              required
              value={input}
              onChange={(e) => setInput(e.target.value)}
            />
            <button type="submit">跳转</button>
          </form>
        </>
      )}
      <span aria-live="polite">
        {count > 0 ? `第 ${current} / ${count} 页` : "共 0 页"}
      </span>
    </nav>
  );
}
