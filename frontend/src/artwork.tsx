import React, { useEffect, useRef, useState } from "react";
import { api, apiForm, fileForm, Icon, Notice } from "./ui";
import type { ArtworkChoice, StoredArtwork } from "./api/types";
import { useLogoTone } from "./logoTone";
import "./spotlight.css";

// 标题 Logo 与横幅：详情页顶部的主视觉，以及手动挑选 / 上传的「标题样式」面板。
export interface WorkRef {
  provider: string;
  kind: string;
  source_id: string | number;
}
interface Candidate {
  url: string;
  full: string;
  language: string;
  width: number;
  height: number;
  source: string;
}
export interface Artwork {
  logo: string | null;
  logo_mode: "auto" | "image" | "text";
  backdrop: string | null;
  backdrop_full: string | null;
  backdrop_custom: boolean;
  logos?: Candidate[];
  backdrops?: Candidate[];
  notice?: string;
  preference?: string;
}

type Data = Record<string, unknown>;

const seen = new Map<string, Artwork>();
const address = (work: WorkRef) => `/works/${work.provider}/${work.kind}/${work.source_id}/artwork`;
const languages: Record<string, string> = { zh: "中文", ja: "日文", en: "英文" };

function useArtwork(work?: WorkRef | null) {
  const key = work ? address(work) : "";
  const [art, setArt] = useState<Artwork | null>(() => (key && seen.get(key)) || null);
  useEffect(() => {
    setArt((key && seen.get(key)) || null);
    if (!key) return;
    const controller = new AbortController();
    api<Artwork>(key, "GET", undefined, controller.signal)
      .then((fresh) => {
        seen.set(key, fresh);
        setArt(fresh);
      })
      // 主视觉只是锦上添花：取不到就保持纯文字标题。
      .catch(() => {});
    return () => controller.abort();
  }, [key]);
  return [
    art,
    (fresh: Artwork) => {
      seen.set(key, fresh);
      setArt(fresh);
    },
  ] as const;
}

function useBroken() {
  const [broken, setBroken] = useState<string[]>([]);
  return {
    ok: (url?: string | null): url is string => Boolean(url) && !broken.includes(url!),
    fail: (url: string) => setBroken((list) => (list.includes(url) ? list : [...list, url])),
  };
}

function LogoImage({ src }: { src: string }) {
  const tone = useLogoTone(src);
  return <img className={tone.trim() || undefined} src={src} alt="" loading="lazy" />;
}

function Tile({
  selected,
  label,
  note,
  wide,
  disabled,
  onPick,
  children,
}: {
  selected: boolean;
  label: string;
  note?: string;
  wide?: boolean;
  disabled?: boolean;
  onPick: () => void;
  children: React.ReactNode;
}) {
  return (
    <button
      type="button"
      className={"art-tile" + (wide ? " is-wide" : "") + (selected ? " is-selected" : "")}
      aria-pressed={selected}
      aria-label={label}
      title={label}
      disabled={disabled}
      onClick={onPick}
    >
      <span className="art-tile-view">{children}</span>
      {note && <span className="art-tile-note">{note}</span>}
      {selected && (
        <span className="art-tile-check" aria-hidden="true">
          <Icon name="check" size={14} />
        </span>
      )}
    </button>
  );
}

function Custom({
  what,
  busy,
  onUrl,
  onFile,
}: {
  what: string;
  busy: boolean;
  onUrl: (url: string) => void;
  onFile: (file: File) => void;
}) {
  const [url, setUrl] = useState("");
  const picker = useRef<HTMLInputElement>(null);
  return (
    <form
      className="art-custom"
      onSubmit={(event) => {
        event.preventDefault();
        if (url.trim()) onUrl(url.trim());
        setUrl("");
      }}
    >
      <input
        type="url"
        inputMode="url"
        placeholder={"粘贴" + what + "图片地址（https://…）"}
        aria-label={what + "图片地址"}
        value={url}
        onChange={(event) => setUrl(event.target.value)}
      />
      <button type="submit" disabled={busy || !url.trim()}>
        使用
      </button>
      <button type="button" disabled={busy} onClick={() => picker.current?.click()}>
        上传图片
      </button>
      <input
        ref={picker}
        type="file"
        accept="image/png,image/webp,image/jpeg"
        hidden
        aria-label={"上传" + what}
        onChange={(event) => {
          const file = event.target.files?.[0];
          event.target.value = "";
          if (file) onFile(file);
        }}
      />
    </form>
  );
}

function TitleStyleDialog({
  work,
  title,
  onChange,
  onClose,
}: {
  work: WorkRef;
  title: string;
  onChange: (art: Artwork) => void;
  onClose: () => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [detail, setDetail] = useState<Artwork | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    const element = dialog.current;
    if (element && !element.open) element.showModal();
    let alive = true;
    api<Artwork>(address(work) + "?detail=true")
      .then((fresh) => alive && setDetail(fresh))
      .catch((e) => alive && setError((e as Error).message));
    return () => {
      alive = false;
    };
  }, []);
  const run = async (job: () => Promise<Data>) => {
    setBusy(true);
    setError("");
    try {
      const fresh = (await job()) as unknown as Artwork;
      setDetail(fresh);
      onChange(fresh);
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  };
  const save = (payload: ArtworkChoice) => run(() => api<Data>(address(work), "PUT", payload));
  const upload = (file: File, field: (url: string) => ArtworkChoice) =>
    run(async () => {
      if (file.size > 4 * 1024 * 1024) throw new Error("图片不能超过 4 MiB");
      const stored = await apiForm<StoredArtwork>("/artwork/custom", fileForm(file));
      return api<Data>(address(work), "PUT", field(stored.url));
    });
  const logos = detail?.logos || [];
  const backdrops = detail?.backdrops || [];
  const mode = detail?.logo_mode;
  const ownLogo =
    mode === "image" && detail?.logo && !logos.some((item) => item.url === detail.logo)
      ? detail.logo
      : null;
  const ownBackdrop =
    detail?.backdrop_custom && detail.backdrop && !backdrops.some((item) => item.url === detail.backdrop)
      ? detail.backdrop
      : null;
  const off = detail?.preference === "off";
  return (
    <dialog
      ref={dialog}
      className="art-dialog"
      aria-label="标题样式"
      onClose={onClose}
      onClick={(event) => {
        if (event.target === dialog.current) dialog.current?.close();
      }}
    >
      <header className="art-dialog-head">
        <div>
          <h2>标题样式</h2>
          <p>{title}</p>
        </div>
        <button
          type="button"
          className="icon-btn"
          aria-label="关闭"
          onClick={() => dialog.current?.close()}
        >
          <Icon name="close" />
        </button>
      </header>
      <div className="art-dialog-body">
        {error && <Notice tone="error">{error}</Notice>}
        {detail?.notice && !error && (
          <Notice tone="warn">没能从元数据源取到图片：{detail.notice}</Notice>
        )}
        {!detail && !error && <p className="art-dialog-wait">正在读取可用的 Logo 与横幅…</p>}
        {detail && (
          <>
            <section aria-label="标题 Logo">
              <h3>
                标题 Logo
                <small>
                  {logos.length
                    ? `刮削到 ${logos.length} 个`
                    : "元数据源暂无 Logo，可以上传自己的"}
                </small>
              </h3>
              <div className="art-grid">
                <Tile
                  selected={mode === "auto"}
                  label="自动选择"
                  note={off ? "自动 · 已在设置中关闭" : "自动"}
                  disabled={busy}
                  onPick={() => save({ logo_mode: "auto" })}
                >
                  {logos[0] && !off ? (
                    <LogoImage src={logos[0].url} />
                  ) : (
                    <span className="art-tile-text">{title}</span>
                  )}
                </Tile>
                <Tile
                  selected={mode === "text"}
                  label="只用文字标题"
                  note="文字"
                  disabled={busy}
                  onPick={() => save({ logo_mode: "text" })}
                >
                  <span className="art-tile-text">{title}</span>
                </Tile>
                {ownLogo && (
                  <Tile selected label="自定义 Logo" note="自定义" onPick={() => {}}>
                    <LogoImage src={ownLogo} />
                  </Tile>
                )}
                {logos.map((item, index) => (
                  <Tile
                    key={item.url}
                    selected={mode === "image" && detail.logo === item.url}
                    label={`Logo ${index + 1}（${languages[item.language] || "无文字"}）`}
                    note={languages[item.language] || "无文字"}
                    disabled={busy}
                    onPick={() => save({ logo_mode: "image", logo_url: item.url })}
                  >
                    <LogoImage src={item.url} />
                  </Tile>
                ))}
              </div>
              <Custom
                what=" Logo "
                busy={busy}
                onUrl={(url) => save({ logo_mode: "image", logo_url: url })}
                onFile={(file) => upload(file, (url) => ({ logo_mode: "image", logo_url: url }))}
              />
            </section>
            <section aria-label="横幅背景">
              <h3>
                横幅背景
                <small>{backdrops.length ? `刮削到 ${backdrops.length} 张` : "元数据源暂无横幅"}</small>
              </h3>
              <div className="art-grid">
                <Tile
                  wide
                  selected={!detail.backdrop_custom}
                  label="自动选择横幅"
                  note="自动"
                  disabled={busy}
                  onPick={() => save({ backdrop_url: "" })}
                >
                  {backdrops[0] ? (
                    <img src={backdrops[0].url} alt="" loading="lazy" />
                  ) : (
                    <span className="art-tile-text">无横幅</span>
                  )}
                </Tile>
                {ownBackdrop && (
                  <Tile wide selected label="自定义横幅" note="自定义" onPick={() => {}}>
                    <img src={ownBackdrop} alt="" />
                  </Tile>
                )}
                {backdrops.map((item, index) => (
                  <Tile
                    wide
                    key={item.url}
                    selected={detail.backdrop_custom && detail.backdrop === item.url}
                    label={`横幅 ${index + 1}`}
                    note={item.language ? languages[item.language] || item.language : undefined}
                    disabled={busy}
                    onPick={() => save({ backdrop_url: item.url })}
                  >
                    <img src={item.url} alt="" loading="lazy" />
                  </Tile>
                ))}
              </div>
              <Custom
                what="横幅"
                busy={busy}
                onUrl={(url) => save({ backdrop_url: url })}
                onFile={(file) => upload(file, (url) => ({ backdrop_url: url }))}
              />
            </section>
          </>
        )}
      </div>
      <footer className="art-dialog-foot">
        <span>
          优先使用哪种语言的 Logo，可在 <a href="#/settings">设置 → 连接</a> 中调整。
        </span>
        <button type="button" className="primary" onClick={() => dialog.current?.close()}>
          完成
        </button>
      </footer>
    </dialog>
  );
}

/** 详情页的主视觉。`banner` 存在时标题（h1）在横幅里，页面不必再写一遍。 */
export function useTitleArt(work: WorkRef | null | undefined, title: string, poster?: string | null) {
  const [art, setArt] = useArtwork(work);
  const [open, setOpen] = useState(false);
  const images = useBroken();
  const logo = images.ok(art?.logo) ? art!.logo : null;
  const tone = useLogoTone(logo);
  if (!work || !title) return { banner: null, button: null };
  const wide = images.ok(art?.backdrop) ? art!.backdrop : null;
  const haze = images.ok(poster) ? poster : null;
  const dialog = open ? (
    <TitleStyleDialog work={work} title={title} onChange={setArt} onClose={() => setOpen(false)} />
  ) : null;
  const button = (
    <>
      <button type="button" className="title-style-btn" onClick={() => setOpen(true)}>
        <Icon name="settings" size={15} />
        标题样式
      </button>
      {dialog}
    </>
  );
  if (!wide && !logo) return { banner: null, button };
  return {
    banner: (
      <section className={"title-banner" + (wide ? "" : " is-plain")} aria-label="主视觉">
        <div className="title-banner-art" aria-hidden="true">
          {wide ? (
            <img
              className="spot-wide"
              src={wide}
              srcSet={
                art?.backdrop_full && art.backdrop_full !== wide
                  ? `${wide} 1280w, ${art.backdrop_full} 2560w`
                  : undefined
              }
              sizes="(min-width: 1760px) 1664px, 94vw"
              alt=""
              onError={() => images.fail(wide)}
            />
          ) : haze ? (
            <img className="spot-haze" src={haze} alt="" onError={() => images.fail(haze)} />
          ) : null}
          <div className="title-banner-scrim" />
        </div>
        <h1 className={"title-banner-name" + (logo ? " has-logo" : "")}>
          {logo ? (
            <>
              <img className={tone} src={logo} alt="" onError={() => images.fail(logo)} />
              <span className="sr-only">{title}</span>
            </>
          ) : (
            title
          )}
        </h1>
        {button}
      </section>
    ),
    button: null,
  };
}
