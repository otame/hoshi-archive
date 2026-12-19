import { useState } from "react";
import { Notice } from "../../components/ui";
import { api } from "../../api/client";
import { useAction } from "../../api/load";
import { OPENLIST_KEYS } from "../settingsModel";
import {
  Card,
  cardState,
  Check,
  EndpointWarning,
  Field,
  type Form,
  Info,
  isSet,
  Jump,
  level,
  ResultText,
  State,
  TestButton,
} from "../fields";

// ---------------------------------------------------------------- 下载与字幕

function OpenListCard({ form }: { form: Form }) {
  const { data, error, loading, refresh } = form.openlist;
  const url = String(form.value("openlist_url"));
  const folder = String(form.value("openlist_folder"));
  const token = String(form.draft.openlist_token ?? "");
  const connected = Boolean(data?.connected);
  const canReuse = connected && url.trim().replace(/\/+$/, "") === data?.url;
  const incomplete = loading || !url.trim() || !folder.trim() || (!canReuse && !token.trim());
  const testing = form.testing("openlist");
  const [notice, setNotice] = useState("");
  const action = useAction();
  return (
    <Card
      panel="openlist"
      title="115 云下载 · OpenList"
      about={
        <>
          先在 OpenList 中用 Cookie 挂载
          <a href="https://doc.oplist.org/guide/drivers/115" target="_blank" rel="noreferrer">
            {" "}
            115 Cloud
          </a>
          ，并在离线下载设置中把 115 临时目录设到该挂载下。保存目录需事先创建，并允许读写和离线下载。
        </>
      }
      badge={
        <State
          state={cardState({
            test: form.result("openlist"),
            configured: connected ? "full" : "none",
          })}
        />
      }
    >
      <div className="settings-fields">
        <Field form={form} spec={{ name: "openlist_url", label: "OpenList 地址", hint: "http://openlist:5244" }} />
        <Field
          form={form}
          spec={{
            name: "openlist_token",
            label: "OpenList 令牌",
            secret: true,
            placeholder: canReuse ? "已保存，留空沿用" : "填写 OpenList 的 Token",
          }}
        />
        <Field form={form} spec={{ name: "openlist_folder", label: "115 保存目录", hint: "/115/AnimeBD" }} />
      </div>
      {connected && !canReuse && !token.trim() && (
        <p className="settings-card-note muted">更换地址后需要重新填写令牌，已保存的令牌不会发给新地址。</p>
      )}
      <div className="settings-test">
        <button
          type="button"
          disabled={incomplete || testing || form.saving}
          onClick={() =>
            form.runProbe(
              "openlist",
              async (_changes, signal) => {
                await api("/openlist/test", "POST", { url, folder, token }, signal);
                return { ok: true, text: "目录和离线任务列表可访问，已找到 115 Cloud 下载工具。" };
              },
              30000,
              "OpenList 连接超时，请检查地址后重试",
            )
          }
        >
          {testing ? "测试中…" : "测试 OpenList"}
        </button>
        <ResultText result={form.result("openlist")} />
        {connected && (
          <button
            type="button"
            className="quiet"
            disabled={action.busy || loading || form.saving}
            onClick={() => {
              if (!window.confirm("移除本机 OpenList 连接？进行中的回传会停止，云端文件保留。")) return;
              setNotice("");
              void action.run(async () => {
                await api("/openlist", "DELETE");
                OPENLIST_KEYS.forEach(form.discard);
                await refresh();
                setNotice("已移除本机连接，云端任务和文件仍保留。");
              });
            }}
          >
            断开 OpenList
          </button>
        )}
      </div>
      <Notice tone="error">{error || action.message}</Notice>
      <Notice tone="info">{notice}</Notice>
    </Card>
  );
}

export function DownloadSection({ form }: { form: Form }) {
  const mappings = (form.value("path_mappings") || []) as unknown[];
  const category = String(form.value("rss_default_category") || "");
  const subtitles = level(form.saved, [
    "opensubtitles_key",
    "opensubtitles_username",
    "opensubtitles_password",
  ]);
  return (
    <>
      <h3 className="settings-subhead">下载器</h3>
      <div className="settings-grid">
        <Card
          panel="qbittorrent"
          title="qBittorrent"
          about="执行下载任务"
          badge={
            <State
              state={cardState({
                test: form.result("qb"),
                configured: level(form.saved, ["qb_url", "qb_api_key"]),
              })}
            />
          }
        >
          <div className="settings-fields">
            <Field form={form} spec={{ name: "qb_url", label: "WebUI 地址", hint: "http://qbittorrent:8080" }} />
            <Field
              form={form}
              spec={{
                name: "qb_api_key",
                label: "qBittorrent API Key",
                secret: true,
                hint: "WebUI 设置中生成，以 qbt_ 开头",
              }}
            />
            <Info label="路径映射">
              <span>{mappings.length ? `${mappings.length} 条` : "未设置（两端路径相同时无需填写）"}</span>
              <Jump to="library" panel="mappings">
                目录与入库
              </Jump>
            </Info>
            <Info label="追番分类">
              <span>{category || "未指定"}</span>
              <Jump to="tracking" panel="filters">
                新番追更
              </Jump>
            </Info>
          </div>
          <EndpointWarning form={form} url="qb_url" clears={[["qb_api_key", "已保存的 API Key"]]} />
          <TestButton form={form} service="qb" label="qBittorrent" />
        </Card>
        {form.saved.mode === "live" && <OpenListCard form={form} />}
      </div>

      <h3 className="settings-subhead">片源索引器</h3>
      <Card
        panel="prowlarr"
        title="U2 · Prowlarr"
        about="通过 Prowlarr 索引器搜索 U2"
        badge={
          <State
            state={cardState({
              test: form.result("u2"),
              configured: level(form.saved, ["prowlarr_url", "prowlarr_key", "u2_indexer"]),
            })}
          />
        }
      >
        <div className="settings-fields">
          <Field form={form} spec={{ name: "prowlarr_url", label: "Prowlarr 地址", hint: "http://prowlarr:9696" }} />
          <Field form={form} spec={{ name: "prowlarr_key", label: "API Key", secret: true }} />
          <Field form={form} spec={{ name: "u2_indexer", label: "U2 索引器 ID" }} />
        </div>
        <EndpointWarning form={form} url="prowlarr_url" clears={[["prowlarr_key", "已保存的 API Key"]]} />
        <p className="settings-card-note muted">
          Nyaa、动漫花园等公开源无需配置。U2 只用于手动搜索，不参与自动洗版。
        </p>
        <TestButton form={form} service="u2" label="U2 · Prowlarr" />
      </Card>

      <h3 className="settings-subhead">在线字幕</h3>
      <Card
        panel="autofill"
        title="整季字幕包自动补全"
        about="给缺字幕的片单找 VCB 字幕论坛和喵萌奶茶屋的整季字幕包"
      >
        <div className="settings-fields">
          <Check
            form={form}
            name="subtitle_pack_autofill"
            title="自动下载对得上的整季字幕包"
            about="后台每分钟查一张缺中文字幕的片单，同一张隔 3 天再查。标题要写着这部作品和这一季、包里的字幕要按集号对上整季，才会下载选用；对得上的帖子不止一个、季号或片源对不上时不下载，留在作品的「字幕」页手动选。从 Plex 认领的作品也一样补。"
          />
        </div>
      </Card>
      <Card
        panel="opensubtitles"
        title="OpenSubtitles.com"
        about="查找单集字幕"
        badge={<State state={cardState({ configured: subtitles })} />}
      >
        <div className="settings-fields">
          <Field form={form} spec={{ name: "opensubtitles_key", label: "应用 API Key", secret: true }} />
          <Field form={form} spec={{ name: "opensubtitles_username", label: "账号" }} />
          <Field form={form} spec={{ name: "opensubtitles_password", label: "密码", secret: true }} />
        </div>
        {subtitles === "partial" && (
          <p className="settings-card-note muted">
            {isSet(form.saved, "opensubtitles_key")
              ? "只填了应用 Key：可以查找字幕，下载字幕还需要账号和密码。"
              : "查找和下载字幕都需要应用 API Key。"}
          </p>
        )}
      </Card>
    </>
  );
}
