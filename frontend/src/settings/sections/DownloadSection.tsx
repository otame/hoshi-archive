import { useState } from "react";
import { Notice } from "../../components/ui";
import { api } from "../../api/client";
import { useAction } from "../../api/load";
import { DRIVES, driveKeys, driveNames, type Drive } from "../settingsModel";
import { U2Card } from "../U2Card";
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

function OpenListCard({ form, id }: { form: Form; id: Drive }) {
  const { name, endpoint, label, folder: defaultFolder } = DRIVES[id];
  const [urlKey, tokenKey, folderKey] = driveKeys(id);
  const baidu = id === "baidu";
  const shared = !baidu && form.drives.baidu.data?.uses_115;
  const { data, error, loading, refresh } = form.drives[id];
  const url = String(form.value(urlKey));
  const folder = String(form.value(folderKey));
  const token = String(form.draft[tokenKey] ?? "");
  const connected = Boolean(data?.connected);
  const canReuse = connected && url.trim().replace(/\/+$/, "") === data?.url;
  const incomplete = loading || !url.trim() || !folder.trim() || (!canReuse && !token.trim());
  const testing = form.testing(id);
  const [notice, setNotice] = useState("");
  const action = useAction();
  return (
    <Card
      panel={id}
      title={name + " · OpenList"}
      about={baidu ? (
        <>在 OpenList 挂载百度网盘，填写可读的专用目录。请使用 OpenList 令牌，百度刷新令牌只填在 OpenList 中。保存后可从片单导入文件或监控子目录。</>
      ) : (
        <>
          先在 OpenList 中用 Cookie 挂载
          <a href="https://doc.oplist.org/guide/drivers/115" target="_blank" rel="noreferrer">
            {" "}
            115 Cloud
          </a>
          ，并在离线下载设置中把 115 临时目录设到该挂载下。保存目录需事先创建，并允许读写和离线下载。
        </>
      )}
      badge={
        <State
          state={cardState({
            test: form.result(id),
            error: !!error || (data?.managed && !connected),
            configured: connected ? "full" : "none",
          })}
        />
      }
    >
      {data?.managed ? (
        <p className="settings-card-note">
          由服务端环境变量管理 · {data.folder}
          {data.uses_115 && "，复用 115 的 OpenList 地址和令牌"}
          {!connected && "，请检查服务地址、挂载路径和令牌"}
        </p>
      ) : <>
        <div className="settings-fields">
          <Field form={form} spec={{ name: urlKey, label: "OpenList 地址", hint: "http://openlist:5244" }} />
          <Field
            form={form}
            spec={{
              name: tokenKey,
              label: "OpenList 令牌",
              secret: true,
              placeholder: canReuse ? "已保存，留空沿用" : "填写 OpenList 的 Token",
            }}
          />
          <Field form={form} spec={{ name: folderKey, label, hint: defaultFolder }} />
        </div>
        {connected && !canReuse && !token.trim() && (
          <p className="settings-card-note muted">更换地址后需要重新填写令牌，已保存的令牌不会发给新地址。</p>
        )}
        {shared && <p className="settings-card-note">更换或断开此连接也会影响百度网盘。</p>}
        <div className="settings-test">
          <button
            type="button"
            disabled={incomplete || testing || form.saving || action.busy}
            onClick={() =>
              form.runProbe(
                id,
                async (_changes, signal) => {
                  await api(endpoint + "/test", "POST", { url, folder, token }, signal);
                  return { ok: true, text: baidu ? "百度网盘挂载正常，目录可读取。" : "目录和离线任务列表可访问，已找到 115 Cloud 下载工具。" };
                },
                30000,
                "OpenList 连接超时，请检查地址后重试",
              )
            }
          >
            {testing ? "测试中…" : "测试 OpenList · " + name}
          </button>
          <ResultText result={form.result(id)} />
          {connected && (
            <button
              type="button"
              className="quiet"
              disabled={action.busy || loading || form.saving || testing}
              onClick={() => {
                const affected = shared ? "115 和百度网盘" : name;
                if (!window.confirm("断开" + name + "的 OpenList 连接？" + affected + "的回传会暂停，云端文件保留。")) return;
                setNotice("");
                void action.run(async () => {
                  await api(endpoint, "DELETE");
                  driveKeys(id).forEach(form.discard);
                  await refresh();
                  setNotice("已移除本机连接，云端任务和文件仍保留。");
                });
              }}
            >
              断开 OpenList · {name}
            </button>
          )}
        </div>
      </>}
      <Notice tone="error">{error || action.message}</Notice>
      <Notice tone="info">{!connected && notice}</Notice>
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
      </div>

      {/* 离线测试环境（mode 不是 live）不连 OpenList，这一组不出现。 */}
      {form.saved.mode === "live" && <>
        <h3 className="settings-subhead">网盘连接</h3>
        <div className="settings-grid">
          {driveNames.map(id => <OpenListCard key={id} form={form} id={id} />)}
        </div>
      </>}

      <h3 className="settings-subhead">片源索引器</h3>
      <U2Card form={form} />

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
