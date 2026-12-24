import { useCallback, useEffect, useRef, useState } from "react";
import { Notice, Pill } from "../components/ui";
import { EpisodeMatchSelect } from "../components/EpisodeMatchSelect";
import { api, apiForm, ApiError, Data, fileForm } from "../api/client";
import { useAction } from "../api/load";
import { Icon } from "../components/icons";
import type {
  IssueDecision,
  PackConfirm,
  PackPreviewJson,
  ReportRow,
  SubtitleAutofill,
  SubtitleInputJson,
  SubtitlePackSearch,
} from "../api/types";
import { foldedMatches, matchLabels } from "../lib/searchMatch";
import { moment } from "../lib/format";
import { pollInterval } from "../lib/polling";
import { languageName } from "./ConflictChoice";
import { MovieParts } from "./MovieParts";
import { ItemNote, OpeningCompare, PackGroups, spokenOf, type Languages } from "./PackLanguages";
import { SubtitleOnly } from "./SubtitleOnly";
import { SubtitleTiming } from "./SubtitleTiming";
import "./subtitles.css";

type Props = {
  collection: Data;
  onChange: () => void;
  initialMode?: Mode;
};
type Mode = "online" | "upload" | "single" | "timing";
const sources = { vcb: "VCB 字幕论坛", nekomoe: "喵萌奶茶屋" } as const;
const scripts: Record<string, string> = {
  "zh-Hans": "简体中文",
  "zh-Hant": "繁体中文",
  mixed: "简繁中文",
  zh: "中文",
  en: "英语",
  ja: "日语",
  und: "未标注语言",
};
type Source = keyof typeof sources;
/** 服务器要密码才能打开的字幕包：留着发送它的办法（上传的文件也在里面），
 *  用户只需输入密码再发一次。 */
type Locked = { label: string; send: Send; wrong: boolean };
/** 发出一次预览请求；password 为空时不带密码。 */
type Send = (password: string) => Promise<Data>;

type Failure = { at: string; message: string };

function PackOption({ pack, failure, disabled, select }: {
  pack: Data;
  /** 上次为什么没能预览。 */
  failure?: Failure;
  disabled: boolean;
  select: (pack: Data) => void;
}) {
  const level = pack.match_level;
  return (
    <div className="pack-option">
      <div>
        <strong>{pack.label}</strong>
        <small className="pack-meta">
          {level && (
            <Pill tone={level === "exact" ? "ok" : level === "conflict" ? "warn" : "muted"}>
              {matchLabels[level]}
            </Pill>
          )}
          <Pill tone={["zh-Hans", "mixed"].includes(pack.script) ? "ok" : "muted"}>
            {scripts[pack.script] || "未标注语言"}
          </Pill>
          {pack.match_reason}
        </small>
        {pack.post && (
          <small>
            <a href={pack.post} target="_blank" rel="noreferrer">
              {pack.title || "来源帖"}
            </a>
          </small>
        )}
        {failure && (
          <small className="is-warn">{moment(failure.at)} 没能预览：{failure.message}</small>
        )}
      </div>
      <button disabled={disabled} onClick={() => select(pack)}>{failure ? "再试一次" : "预览匹配"}</button>
    </div>
  );
}

type SiteResult = Pick<SubtitlePackSearch, "items" | "issues"> &
  Partial<SubtitlePackSearch> & { cancelled?: boolean };

/** 等一个来源返回：写明等了多久，随时可以不等。 */
function Waiting({ label, cancel }: { label: string; cancel: () => void }) {
  const [seconds, setSeconds] = useState(0);
  useEffect(() => {
    const start = Date.now();
    return pollInterval(() => setSeconds(Math.round((Date.now() - start) / 1000)), 1000);
  }, []);
  return (
    <p className="muted">
      正在查询{label}，已等 {seconds} 秒
      {seconds >= 10 && "。对方响应较慢，可以先做别的"}{" "}
      <button type="button" className="textbtn" onClick={cancel}>取消</button>
    </p>
  );
}

function Online({
  base,
  title,
  failed,
  select,
  disabled,
}: {
  base: string;
  title: string;
  /** 这次打开页面以后没能预览的字幕包。 */
  failed: Record<string, Failure>;
  select: (pack: Data) => void;
  disabled: boolean;
}) {
  const [keyword, setKeyword] = useState("");
  const [query, setQuery] = useState({ keyword: "", retry: 0, post: "" });
  const [address, setAddress] = useState("");
  const [results, setResults] = useState<Partial<Record<Source, SiteResult>>>({});
  const running = useRef<Partial<Record<Source, AbortController>>>({});
  const load = useCallback((site: Source, refresh: boolean) => {
    running.current[site]?.abort();
    const control = (running.current[site] = new AbortController());
    const settle = (result: SiteResult | undefined) =>
      setResults((old) => ({ ...old, [site]: result }));
    settle(undefined);
    const params = new URLSearchParams({
      source: site,
      keyword: query.keyword,
      post: query.post,
      ...(refresh ? { refresh: "true" } : {}),
    });
    api<SubtitlePackSearch>(base + "?" + params, "GET", undefined, control.signal)
      .then((data) => {
        if (!control.signal.aborted) settle(data);
      })
      .catch((err: Error) => {
        if (!control.signal.aborted) settle({ items: [], issues: [{ message: err.message }] });
      });
  }, [base, query]);
  useEffect(() => {
    const requests = running.current;
    for (const site of Object.keys(sources) as Source[])
      if (!query.post || site === "vcb") load(site, false);
    return () => Object.values(requests).forEach((control) => control.abort());
  }, [load, query]);
  const cancel = (site: Source) => {
    running.current[site]?.abort();
    setResults((old) => ({ ...old, [site]: { items: [], issues: [], cancelled: true } }));
  };
  return (
    <>
      <form
        className="pack-search"
        onSubmit={(event) => {
          event.preventDefault();
          setQuery({
            keyword: keyword.trim(),
            retry: query.retry + 1,
            post: "",
          });
        }}
      >
        <input
          aria-label="字幕搜索片名"
          placeholder="作品名或别名"
          value={keyword}
          onChange={(e) => setKeyword(e.target.value)}
          maxLength={120}
        />
        <button>
          <Icon name="search" size={15} />
          搜索字幕包
        </button>
      </form>
      <details className="pack-link">
        <summary>从 VCB 原帖读取附件</summary>
        <form
          className="pack-search"
          onSubmit={(e) => {
            e.preventDefault();
            setQuery({
              keyword: "",
              retry: query.retry + 1,
              post: address.trim(),
            });
          }}
        >
          <input
            aria-label="字幕帖地址"
            type="url"
            required
            placeholder="https://bbs.acgrip.com/…"
            value={address}
            onChange={(e) => setAddress(e.target.value)}
          />
          <button>读取附件</button>
        </form>
      </details>
      <div aria-live="polite">
        {(Object.entries(sources) as [Source, string][])
          .filter(([site]) => !query.post || site === "vcb")
          .map(([site, label]) => {
            const data = results[site];
            const items: Data[] = data?.items || [];
            // 直接粘贴的帖子始终列出全部附件，仍显示版本提示。
            const visible = query.post ? items : items.filter(
              (pack) => !Object.hasOwn(foldedMatches, pack.match_level),
            );
            const renderPack = (pack: Data) => (
              <PackOption key={pack.url} pack={pack} failure={failed[pack.url] || pack.last_failure}
                disabled={disabled} select={select} />
            );
            return (
              <section className="pack-source" key={site + query.retry}>
                <h3>
                  {label}
                  {data && !data.cancelled && !(data.issues.length && !items.length) && (
                    <Pill>
                      {items.length === visible.length
                        ? items.length + " 个字幕包"
                        : visible.length + " 个匹配 · " + (items.length - visible.length) + " 个已折叠"}
                    </Pill>
                  )}
                </h3>
                {!data && <Waiting key={query.retry} label={label} cancel={() => cancel(site)} />}
                {data && (
                  <p className="muted pack-source-state">
                    {data.cancelled
                      ? "已取消，没有等结果。对方返回后会留在缓存里，再查一次就能看到"
                      : !data.items.length && !data.issues.length
                        ? "查询成功，没有匹配的字幕包"
                        : !data.items.length && "查询失败，不代表没有字幕"}
                    {data.elapsed != null && (
                      <span>{data.cached ? "来自缓存" : `用时 ${data.elapsed} 秒`}</span>
                    )}
                    {data.last_success && <span>上次成功 {moment(data.last_success)}</span>}
                    <button type="button" className="textbtn" onClick={() => load(site, true)}>
                      {data.cancelled || data.issues.length ? "重试" : "刷新"}
                    </button>
                  </p>
                )}
                {!!items.length && !visible.length && (
                  <p className="muted">暂未找到能确认版本的字幕包，可展开下方结果核对。</p>
                )}
                {data?.issues.map((issue: Data, i: number) => (
                  <p className="muted" key={i}>
                    {issue.message}
                  </p>
                ))}
                {site === "vcb" && data && !data.cancelled && !visible.length && !query.post && (
                  <p className="muted">
                    <a
                      href={"https://www.bing.com/search?" + new URLSearchParams({
                        q: "site:bbs.acgrip.com ACG字幕分享 " + (query.keyword || title),
                      })}
                      target="_blank"
                      rel="noreferrer"
                    >
                      用必应查找论坛原帖
                    </a>
                    ，找到后可在上方粘贴原帖地址读取附件。
                  </p>
                )}
                {visible.map(renderPack)}
                {!query.post && Object.entries(foldedMatches).map(([level, caption]) => {
                  const folded = items.filter((pack) => pack.match_level === level);
                  return folded.length > 0 && (
                    <details className="pack-fold" key={level}>
                      <summary>{caption}（{folded.length}）</summary>
                      {folded.map(renderPack)}
                    </details>
                  );
                })}
              </section>
            );
          })}
      </div>
    </>
  );
}

type Overrun = { state: "body" | "review" | "tail"; text: string } | undefined;

const writtenNames: Record<string, string> = {
  written: "已写入",
  blocked: "写入受阻",
  pending: "待写入",
};

/** 换上这份字幕以后要收走的旧件：片库以前写的、同一种语言的。用户自己的文件不算。 */
function replacedBy(chosen: Data | undefined, row: Data, languages: Languages): Data[] {
  if (!chosen) return [];
  const spoken = spokenOf(chosen, languages);
  return (row.existing_files || []).filter(
    (f: Data) =>
      f.managed && !f.same.includes(chosen.id) &&
      (f.language === spoken || (f.language === "zh" && spoken.startsWith("zh"))),
  );
}

function Review({
  draft,
  base,
  confirm,
  busy,
}: {
  draft: Data;
  base: string;
  confirm: (
    choices: Record<string, string>, overrides: string[], keepOld: string[], languages: Languages,
  ) => void;
  busy: boolean;
}) {
  const [choices, setChoices] = useState<Record<string, string>>(() =>
    Object.fromEntries(draft.rows.map((row: Data) => [row.key, row.selected])),
  );
  const [adjust, setAdjust] = useState<string>("");
  const [keepOld, setKeepOld] = useState<string[]>([]);
  const [languages, setLanguages] = useState<Languages>({});
  const overrun = (row: Data, id: string): Overrun => row.overruns?.[id];
  const assignments = Object.fromEntries(
    Object.entries(choices).filter(([, v]) => v),
  );
  const count = Object.keys(assignments).length;
  const overrides = Object.keys(assignments).filter((key) => {
    const item = draft.items.find((i: Data) => i.id === choices[key]);
    const row = draft.rows.find((r: Data) => r.key === key);
    return item?.review_reason || (item?.hint && item.hint !== key) ||
      overrun(row, choices[key])?.state === "review";
  });
  const readonly = !!draft.confirmed;
  const pick = (items: Data[]) => {
    const next = { ...choices };
    for (const row of draft.rows as Data[]) {
      const item = items.find((i) => i.hint === row.key && overrun(row, i.id)?.state !== "body");
      if (item) next[row.key] = item.id;
    }
    setChoices(next);
  };
  const pickGroup = (group: Data) => {
    const next: Record<string, string> = {};
    const assigned = (group.assignments || {}) as Record<string, string>;
    for (const row of draft.rows as Data[]) {
      // 保留已在片单确认过的集；未确认的集仅填入该组无冲突分配，缺集留空不跨目录填补。
      if (row.keep && choices[row.key]) {
        next[row.key] = choices[row.key];
      } else {
        next[row.key] = assigned[row.key] || "";
      }
    }
    setChoices(next);
  };
  const seasonStats = (() => {
    const map = new Map<string, { matched: number; total: number }>();
    for (const row of draft.rows as Data[]) {
      const m = /^S(\d+)E\d+$/.exec(String(row.key || ""));
      if (!m) continue;
      const label = "S" + m[1].padStart(2, "0");
      const entry = map.get(label) || { matched: 0, total: 0 };
      entry.total += 1;
      if (choices[row.key]) entry.matched += 1;
      map.set(label, entry);
    }
    return [...map.entries()];
  })();
  const misplaced = (draft.rows as Data[]).flatMap((row) =>
    (row.existing_files || [])
      .filter((f: Data) => f.content_key)
      .map((f: Data) => ({ key: row.key, content: f.content_key, name: f.name })),
  );
  const kept = keepOld.filter((key) => assignments[key]);
  const replacing = (draft.rows as Data[]).flatMap((row) =>
    kept.includes(row.key)
      ? []
      : replacedBy(draft.items.find((i: Data) => i.id === choices[row.key]), row, languages),
  );
  const states = (draft.rows as Data[]).flatMap((row) => (row.written ? [row.written] : []));
  const reviewCount = (draft.items as Data[]).filter((i) => i.review_reason && !i.unavailable).length;
  return (
    <section className="pack-review" aria-label="整季匹配预览">
      <header>
        <div>
          <h3>{readonly ? "已确认的匹配" : "整季匹配预览"}</h3>
          <p>{draft.name}</p>
          {seasonStats.length > 1 && (
            <small className="muted">
              {seasonStats.map(([s, v]) => `${s} ${v.matched}/${v.total} 集`).join(" · ")}
              {reviewCount > 0 ? ` · ${reviewCount} 项有疑问待核对` : ""}
            </small>
          )}
        </div>
        <b>
          {count} / {draft.rows.length} 集
        </b>
      </header>
      {!!draft.issues?.length && (
        <Notice tone="warn">
          {draft.issues.map((i: Data) => i.message).join("。")}
        </Notice>
      )}
      {readonly && states.length > 0 && (
        <p className="muted" role="status">
          匹配 {count} 集
          {Object.entries(writtenNames).map(([state, label]) => {
            const n = states.filter((s) => s === state).length;
            return n > 0 && ` · ${label} ${n} 集`;
          })}
          {states.includes("blocked") && "。受阻的集在「剧集」页处理同名字幕后才会写入"}
        </p>
      )}
      {!readonly && misplaced.length > 0 && (
        <Notice tone="warn">
          媒体库里有 {misplaced.length} 集放的是另一集的字幕：
          {misplaced.map((m) => `${m.key} 现在是 ${m.content} 的内容`).join("；")
            + "。请核对下面选的字幕，确认后才会改。"}
        </Notice>
      )}
      {!readonly && replacing.length > 0 && (
        <p className="muted">
          {`新字幕写好后，会换下片库以前写的 ${replacing.length} 份同语言字幕。`
            + "你自己放的文件和其他语言都不动。要两份都留，在那一集点「调整」。"}
        </p>
      )}
      {!readonly && (
        <PackGroups
          draft={draft}
          languages={languages}
          setLanguages={setLanguages}
          pick={pick}
          pickGroup={pickGroup}
          busy={busy}
        />
      )}
      <div className="pack-rows">
        {draft.rows.map((row: Data) => {
          const chosen = draft.items.find(
            (i: Data) => i.id === choices[row.key],
          );
          return (
            <div
              className={
                "pack-row" +
                (chosen ? " is-matched" : row.keep ? " is-kept" : "")
              }
              key={row.key}
            >
              <div className="pack-episode">
                <b>{row.key === "movie" ? "电影" : row.key}</b>
                <small>{row.title}</small>
              </div>
              <div className="pack-match">
                {adjust === row.key && !readonly ? (
                  <>
                    <EpisodeMatchSelect
                      episode={row.key} label="字幕文件" choices={choices} disabled={busy}
                      fallback={row.keep ? "保留已有选择" : "暂不指定"}
                      change={id => setChoices({ ...choices, [row.key]: id })}
                      items={draft.items.map((i: Data) => {
                        const past = overrun(row, i.id);
                        const reason = i.unavailable || (past?.state === "body" && "对白超出片长");
                        const note = reason || i.review_reason ||
                          (past?.state === "review" ? "片外还有对白，需核对" : past && "片尾有几句超出，可以用");
                        return { id: i.id, label: i.label + (note ? " · " + note : ""), disabled: !!reason };
                      })}
                    />
                    {chosen?.preview?.length > 0 && (
                      <details>
                        <summary>预览字幕文本</summary>
                        <p>{chosen.preview.join(" / ")}</p>
                      </details>
                    )}
                    {chosen && (
                      <OpeningCompare key={chosen.id} base={base} episode={row.key} item={chosen.id} disabled={busy} />
                    )}
                    {replacedBy(chosen, row, languages).length > 0 && (
                      <label className="subtitle-only-toggle">
                        <input
                          type="checkbox"
                          disabled={busy}
                          checked={keepOld.includes(row.key)}
                          onChange={(e) =>
                            setKeepOld(e.target.checked
                              ? [...keepOld, row.key]
                              : keepOld.filter((key) => key !== row.key))}
                        />
                        两份都留，不换下 {replacedBy(chosen, row, languages).map((f) => f.name).join("、")}
                      </label>
                    )}
                  </>
                ) : (
                  <span>
                    {chosen?.label ||
                      (row.keep ? row.existing || "保留已有选择" : "尚未匹配")}
                  </span>
                )}
                {chosen && <ItemNote item={chosen} languages={languages} />}
                {(overrides.includes(row.key) && (chosen?.review_reason || chosen?.hint !== row.key)) && (
                  <small>
                    已手动指定 ·{" "}
                    {chosen?.review_reason || "文件标注 " + (chosen?.hint || "不明")}
                  </small>
                )}
                {chosen && overrun(row, chosen.id) && (
                  <small className={overrun(row, chosen.id)?.state === "tail" ? undefined : "is-warn"}>
                    {overrun(row, chosen.id)?.text}
                  </small>
                )}
                {!readonly && row.existing_files?.length > 0 && (
                  <small>
                    库里现有：
                    {row.existing_files.map((f: Data) =>
                      `${f.name}（${languageName(f.language)}${f.managed ? "" : "，你自己的"}${
                        f.content_key ? `，内容是 ${f.content_key}` : ""}）`).join("、")}
                  </small>
                )}
                {row.written && (
                  <Pill tone={row.written === "written" ? "ok" : row.written === "blocked" ? "warn" : "muted"}>
                    {writtenNames[row.written]}
                  </Pill>
                )}
              </div>
              {!readonly && (
                <button
                  className="quiet"
                  disabled={busy}
                  onClick={() => setAdjust(adjust === row.key ? "" : row.key)}
                  aria-label={
                    (adjust === row.key ? "收起 " : "调整 ") + row.key
                  }
                >
                  {adjust === row.key ? "收起" : "调整"}
                </button>
              )}
            </div>
          );
        })}
      </div>
      {!readonly && (
        <div className="pack-confirm">
          <button
            className="primary"
            disabled={busy || count === 0}
            onClick={() => confirm(assignments, overrides, kept, Object.fromEntries(
              Object.entries(languages).filter(([id]) => Object.values(assignments).includes(id)),
            ))}
          >
            确认匹配{count > 0 ? "（" + count + " 集）" : ""}
          </button>
        </div>
      )}
    </section>
  );
}

function RemoteEpisodes({
  collection,
  base,
  changed,
  disabled,
}: {
  collection: Data;
  base: string;
  changed: () => void;
  disabled: boolean;
}) {
  const action = useAction();
  const rows = (collection.report?.rows || []).filter((row: Data) =>
    row.candidates?.some((i: Data) => i.source === "opensubtitles"),
  );
  if (!rows.length) return null;
  return (
    <details>
      <summary>OpenSubtitles 已发现的单集字幕</summary>
      <p className="muted">
        下载需要 OpenSubtitles 账号，在{" "}
        <a href="#/settings?section=download&panel=opensubtitles">设置 → 下载与字幕</a> 里填写。
      </p>
      {rows.map((row: Data) => (
        <div key={row.key}>
          <b>{row.key}</b>
          {row.candidates
            .filter((i: Data) => i.source === "opensubtitles")
            .map((i: Data) => (
              <div className="pack-option" key={i.id}>
                <span>{i.label}</span>
                <button
                  disabled={
                    disabled || action.busy || !!i.invalid || i.purpose === "partial"
                  }
                  onClick={() =>
                    action.run(async () => {
                      await api(
                        "/issues/" + collection.id + ".manual/resolve",
                        "POST",
                        {
                          action: "subtitle",
                          key: row.key,
                          candidate_id: i.id,
                        } satisfies IssueDecision,
                      );
                      changed();
                    })
                  }
                >
                  采用
                </button>
                {collection.report?.issues?.some(
                  (v: Data) =>
                    v.key === row.key &&
                    [
                      "SUBTITLE_REQUEST_PENDING",
                      "SUBTITLE_LINK_EXPIRED",
                    ].includes(v.code),
                ) && (
                  <button
                    disabled={disabled || action.busy}
                    onClick={() =>
                      action.run(async () => {
                        await api(
                          base.replace(/subtitle-packs$/, "subtitle-inputs"),
                          "POST",
                          { renew_candidate_id: i.id } satisfies SubtitleInputJson,
                        );
                        changed();
                      })
                    }
                  >
                    重新获取授权（可能计入额度）
                  </button>
                )}
              </div>
            ))}
        </div>
      ))}
      <Notice tone="error">{action.message}</Notice>
    </details>
  );
}

/** 后台自动补全整季字幕包的状态：上次查到了什么、为什么没下载。 */
function AutoFill({
  base,
  status,
  disabled,
  changed,
}: {
  base: string;
  status?: SubtitleAutofill;
  disabled: boolean;
  changed: () => void;
}) {
  const action = useAction();
  if (!status?.text) return null;
  const canRequest =
    status.enabled && !["queued", "unsupported"].includes(status.state);
  return (
    <div className="muted pack-autofill">
      <span>自动补全：{status.text}</span>
      {canRequest && (
        <button
          type="button"
          className="textbtn"
          disabled={disabled || action.busy}
          onClick={() =>
            action.run(async () => {
              await api(base + "/auto", "POST");
              changed();
            })
          }
        >
          立即查找
        </button>
      )}
      <Notice tone="error">{action.message}</Notice>
    </div>
  );
}

export default function Subtitles(props: Props) {
  return <SeasonPacks {...props} key={props.collection.id + "-" + (props.initialMode || "online")} />;
}
function SeasonPacks({ collection, onChange, initialMode = "online" }: Props) {
  const base =
    "/collections/" + encodeURIComponent(collection.id) + "/subtitle-packs";
  const [mode, setMode] = useState<Mode>(initialMode);
  const [draft, setDraft] = useState<Data | null>(null);
  const [generation, setGeneration] = useState(0);
  const [notice, setNotice] = useState("");
  const [loading, setLoading] = useState(true);
  const [showOnline, setShowOnline] = useState(false);
  const [locked, setLocked] = useState<Locked | null>(null);
  const [password, setPassword] = useState("");
  const [failed, setFailed] = useState<Record<string, Failure>>({});
  const rows: Data[] = collection.report?.rows || [];
  const wanting = rows.filter(
    (r) => r.downloaded && !r.subtitle_satisfied && !r.waived && !r.conflict,
  );
  // 找到了但还要确认的，和确实没有找到的，分开说。
  const pending = wanting.filter((r) => r.subtitle_pending);
  const missing = wanting.filter((r) => !r.subtitle_pending);
  const listed = (group: Data[]) =>
    group.slice(0, 8).map((r) => (r.key === "movie" ? "正片" : r.key)).join("、") +
    (group.length > 8 ? "…" : "");
  const split = rows.some((r) => r.parts?.length);
  const unwritten = !!draft?.confirmed && draft.rows.some(
    (r: Data) => r.selected && r.written !== "written" && r.written !== "blocked",
  );
  const allLocal = rows.length > 0 && rows.every((r) => r.local_simplified && r.subtitle_satisfied);
  const action = useAction();
  useEffect(() => {
    const cancel = new AbortController();
    api(base + "/preview", "GET", undefined, cancel.signal)
      .then((d) => {
        if (!cancel.signal.aborted) setDraft(d.draft);
      })
      .catch((e: Error) => {
        if (!cancel.signal.aborted) setNotice(e.message);
      })
      .finally(() => {
        if (!cancel.signal.aborted) setLoading(false);
      });
    return () => cancel.abort();
  }, [base]);
  // 确认只是选好了字幕，写进媒体库由后台做：写完之前继续问结果。
  useEffect(() => {
    if (!unwritten) return;
    return pollInterval(() => {
      api(base + "/preview").then((d) => setDraft(d.draft)).catch(() => {});
    }, 4000);
  }, [base, unwritten]);
  const disabled =
    action.busy ||
    loading ||
    collection.cancelled ||
    collection.state !== "active";
  // 在线字幕包发 JSON，上传的字幕包用 multipart 发原始文件。
  const read = (label: string, send: Send, typed = "", address = "") =>
    action.run(async () => {
      setNotice("正在解包并匹配集数…");
      try {
        const d = await send(typed);
        setDraft(d);
        setGeneration((g) => g + 1);
        setFailed((old) => Object.fromEntries(Object.entries(old).filter(([url]) => url !== address)));
        setLocked(null);
      } catch (e) {
        if (
          e instanceof ApiError &&
          (e.code === "ARCHIVE_PASSWORD" || e.code === "ARCHIVE_PASSWORD_WRONG")
        ) {
          // 留住这次的发送办法（上传的文件不用重选），用户只需输入密码。
          setLocked({ label, send, wrong: e.code === "ARCHIVE_PASSWORD_WRONG" });
          return;
        }
        setLocked(null);
        if (address) {
          setFailed((old) => ({
            ...old, [address]: { at: new Date().toISOString(), message: (e as Error).message },
          }));
        }
        throw new Error(
          `「${label}」没能预览：${(e as Error).message}。` +
          (draft && !draft.confirmed ? `「${draft.name}」的预览和已选的集没有变，仍可确认。` : "") +
          (address ? "同片名的其他字幕包可以在上面继续预览。" : ""),
          { cause: e },
        );
      } finally {
        setPassword("");
        setNotice("");
      }
    });
  const unlock = locked && (
    <form
      className="pack-password"
      onSubmit={(e) => {
        e.preventDefault();
        if (password) void read(locked.label, locked.send, password);
      }}
    >
      <p role="alert">
        {locked.wrong
          ? "解压密码不正确，请重新输入「" + locked.label + "」的密码"
          : "「" + locked.label + "」已加密，请输入解压密码"}
      </p>
      <div className="pack-search">
        <input
          type="password"
          aria-label="解压密码"
          autoComplete="off"
          autoFocus
          maxLength={127}
          value={password}
          disabled={disabled}
          onChange={(e) => setPassword(e.target.value)}
        />
        <button disabled={disabled || !password}>解压并预览</button>
        <button
          type="button"
          className="quiet"
          onClick={() => {
            setLocked(null);
            setPassword("");
          }}
        >
          取消
        </button>
      </div>
    </form>
  );
  return (
    <section className="panel season-packs" aria-label="字幕补全">
      <div className="sectionline">
        <div>
          <h2>字幕补全</h2>
          <p className="muted">
            {wanting.length
              ? [
                  missing.length > 0 && `还缺 ${missing.length} 集：${listed(missing)}`,
                  pending.length > 0 &&
                    `${pending.length} 集找到了字幕，语言或用途待确认：${listed(pending)}。在「剧集」页那一集里核对`,
                ].filter(Boolean).join("；")
              : "选一个字幕包，核对匹配后统一确认。"}
          </p>
        </div>
        <div className="switch" role="group" aria-label="字幕来源">
          <button
            aria-pressed={mode === "online"}
            onClick={() => {
              setMode("online");
              setLocked(null);
            }}
          >
            在线搜索
          </button>
          <button
            aria-pressed={mode === "upload"}
            onClick={() => {
              setMode("upload");
              setLocked(null);
            }}
          >
            上传字幕包
          </button>
          <button
            aria-pressed={mode === "single"}
            onClick={() => {
              setMode("single");
              setLocked(null);
            }}
          >
            只补单集/S00
          </button>
          <button
            aria-pressed={mode === "timing"}
            onClick={() => {
              setMode("timing");
              setLocked(null);
            }}
          >
            核对时间
          </button>
        </div>
      </div>
      {mode === "timing" ? (
        <SubtitleTiming collectionId={collection.id} rows={rows as ReportRow[]} disabled={disabled} onChange={onChange} />
      ) : mode === "single" ? (
        <SubtitleOnly
          collectionId={collection.id}
          disabled={disabled}
          onChange={onChange}
        />
      ) : (
        <>
      {wanting.length > 0 && (
        <AutoFill
          base={base}
          status={collection.subtitle_autofill}
          disabled={disabled}
          changed={onChange}
        />
      )}
      {mode === "online" && allLocal && !showOnline ? (
        <div className="actions">
          <button onClick={() => setShowOnline(true)}>搜索其他版本的字幕</button>
        </div>
      ) : mode === "online" ? (
        <>
          <Online
            base={base}
            title={collection.work.title}
            failed={failed}
            disabled={disabled}
            select={(pack) =>
              read(pack.label, (password) =>
                api(base + "/preview", "POST", {
                  source: pack.source,
                  post: pack.post,
                  url: pack.url,
                  ...(password ? { password } : {}),
                } satisfies PackPreviewJson),
                "", pack.url,
              )
            }
          />
          {unlock}
          <RemoteEpisodes
            collection={collection}
            base={base}
            changed={onChange}
            disabled={disabled}
          />
        </>
      ) : (
        <>
          <label className="pack-upload">
            <span>选择 ZIP、7z、RAR 字幕包或单份 ASS、SSA、SRT 字幕</span>
            <input
              type="file"
              accept=".zip,.7z,.rar,.srt,.ass,.ssa"
              disabled={disabled}
              onChange={(e) => {
                const f = e.currentTarget.files?.[0];
                e.currentTarget.value = "";
                if (f)
                  void read(f.name, async (password) => {
                    if (f.size > 36 * 1024 * 1024) throw new Error("请选择小于 36 MiB 的文件");
                    const form = fileForm(f);
                    // 解压密码只随这一次请求发出，服务器不保存。
                    if (password) form.append("password", password);
                    return apiForm(base + "/preview", form);
                  });
              }}
            />
          </label>
          {unlock}
        </>
      )}
      <Notice tone={action.message ? "error" : "info"}>
        {action.message || notice}
      </Notice>
      {split && (
        <MovieParts
          key={"parts-" + (draft?.id || "")}
          collectionId={collection.id}
          disabled={disabled}
          onChange={onChange}
        />
      )}
      {draft && !split && (
        <Review
          key={draft.id + "-" + draft.confirmed + "-" + generation}
          draft={draft}
          base={base}
          busy={disabled}
          confirm={(choices, overrides, keepOld, languages) =>
            action.run(async () => {
              const result = await api(base + "/confirm", "POST", {
                id: draft.id,
                choices,
                overrides,
                ...(keepOld.length ? { keep_old: keepOld } : {}),
                ...(Object.keys(languages).length ? { languages } : {}),
              } satisfies PackConfirm);
              setDraft({
                ...draft,
                confirmed: true,
                rows: draft.rows.map((r: Data) => ({
                  ...r,
                  selected: choices[r.key] || "",
                  written: choices[r.key] ? "pending" : undefined,
                })),
              });
              setNotice("已确认 " + result.confirmed + " 集字幕匹配，正在写入媒体库");
              onChange();
            })
          }
        />
      )}
        </>
      )}
    </section>
  );
}
