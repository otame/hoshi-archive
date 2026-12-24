import { useState } from "react";
import { Notice } from "../components/ui";
import { api, Data } from "../api/client";
import { useAction, useLoad } from "../api/load";
import type {
  CollectionDetail,
  FilmShare,
  IssueDecision,
  OtherFilmItem,
  OtherFilms,
} from "../api/types";

type Choice = { provider: string; source_id: string; title: string; year?: number | null };
export type Received = { id: string; title: string };

// 在元数据站里找那部电影；第一次用文件名里的片名搜。
function FilmSearch({
  query,
  own,
  busy,
  pick,
}: {
  query: string;
  own: CollectionDetail["work"];
  busy: boolean;
  pick: (work: Choice) => void;
}) {
  const [text, setText] = useState(query);
  const [sent, setSent] = useState(query);
  const path = sent
    ? "/works?" + new URLSearchParams({ q: sent, kind: "movie", provider: own.provider })
    : "";
  const { data, error } = useLoad(path);
  const found: Data[] = (data?.items || []).filter(
    (w: Data) => String(w.source_id) !== String(own.source_id),
  );
  return (
    <>
      <form
        className="scope-tools"
        onSubmit={(e) => {
          e.preventDefault();
          setSent(text.trim());
        }}
      >
        <input
          type="search"
          aria-label="搜索电影"
          value={text}
          onChange={(e) => setText(e.target.value)}
        />
        <button>搜索</button>
      </form>
      <Notice tone="error">{error}</Notice>
      {sent && !data && !error && <p className="muted">正在搜索…</p>}
      {data && !found.length && <p className="muted">没有找到，换个名字再搜。</p>}
      <div className="scope-tools">
        {found.slice(0, 8).map((w) => (
          <button key={w.source_id} disabled={busy} onClick={() => pick(w as Choice)}>
            收进《{w.title}》{w.year ? `（${w.year}）` : ""}
          </button>
        ))}
      </div>
    </>
  );
}

export function Film({
  film,
  collection: c,
  disabled,
  received,
  send,
}: {
  film: OtherFilmItem;
  collection: CollectionDetail;
  disabled: boolean;
  received: (film: Received) => void;
  send: (payload: IssueDecision) => void;
}) {
  const action = useAction();
  const [searching, setSearching] = useState(!film.collections.length);
  const busy = disabled || action.busy;
  const share = (work: Choice) =>
    action.run(async () => {
      const body: FilmShare = {
        asset_id: film.asset_id,
        work_ref: { provider: work.provider, kind: "movie", source_id: String(work.source_id) },
      };
      received(await api("/collections/" + c.id + "/films", "POST", body));
    });
  const file = (extra: boolean) =>
    send({
      action: "resequence",
      mappings: { [film.asset_id]: [] },
      extras: extra ? [film.asset_id] : [],
    });
  return (
    <div className="scope-group">
      <p>
        <code>{film.relative.split("/").pop()}</code>
      </p>
      {film.collections.length > 0 && (
        <div className="scope-tools">
          {film.collections.map((w) => (
            <button key={w.id} className="primary" disabled={busy} onClick={() => share(w)}>
              收进《{w.title}》{w.year ? `（${w.year}）` : ""}
            </button>
          ))}
          {!searching && <button onClick={() => setSearching(true)}>换一部电影</button>}
        </div>
      )}
      {searching && <FilmSearch query={film.query} own={c.work} busy={busy} pick={share} />}
      <Notice tone="error">{action.message}</Notice>
      <div className="scope-tools">
        <button disabled={busy} onClick={() => file(true)}>
          当作花絮
        </button>
        <button disabled={busy} onClick={() => file(false)}>
          忽略，不入库
        </button>
      </div>
    </div>
  );
}

// 一个下载里有两部电影（前篇和后篇）：另一部收进它自己的片单，两张片单共用这个下载。
export default function OtherFilm({
  collection: c,
  disabled,
  changed,
  send,
}: {
  collection: CollectionDetail;
  disabled: boolean;
  changed: () => void;
  send: (payload: IssueDecision) => void;
}) {
  const waiting = (c.report?.issues || []).filter((i) => i.code === "OTHER_FILM");
  const [done, setDone] = useState<Received[]>([]);
  const { data, error } = useLoad<OtherFilms>(
    waiting.length ? "/collections/" + c.id + "/films" : "",
    waiting.length,
  );
  const shown = new Set(waiting.map((i) => i.asset_id));
  const films = (data?.items || []).filter((f) => shown.has(f.asset_id));
  return (
    <>
      {done.map((film) => (
        <Notice key={film.id} tone="ok">
          已收进《{film.title}》，它会从同一个下载里取自己的正片和花絮。{" "}
          <a href={"#/collections/" + film.id}>打开那张片单</a>
        </Notice>
      ))}
      {waiting.length > 0 && (
        <section className="panel archive-scope" aria-label="下载里的另一部电影">
          <b>
            {films.length > 1
              ? `这个下载里还有另外 ${films.length} 部电影`
              : "这个下载里还有另一部电影"}
          </b>
          <p className="muted">
            收进它自己的片单后，两张片单各取自己的正片和花絮，不用重新下载；那边已有的 WEB
            版会按平常的规则换成 BD。决定之前保留下载源文件。
          </p>
          <Notice tone="error">{error}</Notice>
          {films.map((film) => (
            <Film
              key={film.asset_id}
              film={film}
              collection={c}
              disabled={disabled}
              send={send}
              received={(next) => {
                setDone((old) => [...old.filter((f) => f.id !== next.id), next]);
                changed();
              }}
            />
          ))}
        </section>
      )}
    </>
  );
}
