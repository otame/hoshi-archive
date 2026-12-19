import PlexImport from "../PlexImport";
import { PlexIndex, PlexSectionRules, PlexWebhook } from "../PlexStatus";
import { Icon } from "../../components/icons";
import {
  Card,
  cardState,
  Check,
  EndpointWarning,
  Field,
  type Form,
  Info,
  Jump,
  normalizeUrl,
  State,
  TestButton,
} from "../fields";

// ---------------------------------------------------------------- 媒体服务器

/** 路径比较：统一斜杠、去掉末尾斜杠；Windows 路径不分大小写。 */
function pathKey(path: string) {
  const clean = path.trim().replace(/\\/g, "/").replace(/\/+$/, "");
  return /^([a-z]:|\/\/)/i.test(clean) ? clean.toLowerCase() : clean;
}
function covers(parent: string, child: string) {
  const a = pathKey(parent);
  const b = pathKey(child);
  return Boolean(a) && (a === b || b.startsWith(a + "/"));
}

export function PlexSection({ form }: { form: Form }) {
  const { saved, plex } = form;
  const ready = Boolean(saved.plex_url);
  // 索引、Webhook、片源规则跟着 Plex 状态走；认领只在保存过地址后开放。
  const known = ready || (plex.data != null && plex.data.state !== "unconfigured");
  const urlChanged =
    "plex_url" in form.draft && normalizeUrl(form.draft.plex_url) !== normalizeUrl(saved.plex_url);
  const draftUrl = String(form.value("plex_url") || "").trim();
  const ptr = String(form.value("plex_tracking_root") || "").trim();
  const localTracking = String(form.value("tracking_root") || "").trim();
  const tvRoot = String(form.value("tv_root") || "").trim();
  const sharesTv = !localTracking || pathKey(localTracking) === pathKey(tvRoot);
  const showRoots = (plex.data?.sections ?? [])
    .filter((s) => s.type !== "movie")
    .flatMap((s) => s.locations ?? []);
  const swallowsLibrary = Boolean(ptr) && showRoots.some((loc) => covers(ptr, loc));
  const runtimeError = ready && plex.data?.state === "error";
  return (
    <>
      <Card
        panel="connection"
        title="Plex 连接"
        about="保存后读取电影和剧集库，自动区分 BD 与 WEB 片源，并在海报墙显示简洁标签。"
        badge={
          <State
            state={cardState({
              error: runtimeError,
              test: form.result("plex"),
              configured: ready ? "full" : "none",
            })}
          />
        }
      >
        <div className="settings-fields">
          <Field form={form} spec={{ name: "plex_url", label: "Plex 服务器地址", hint: "http://你的服务器:32400" }} />
          <Field
            form={form}
            spec={{
              name: "plex_token",
              label: "Plex 访问令牌",
              secret: true,
              hint: "X-Plex-Token · 允许局域网免认证时可留空",
            }}
          />
          <Field
            form={form}
            spec={{
              name: "plex_web_url",
              label: "Plex 网页地址（可选）",
              hint: "留空走 app.plex.tv；或填浏览器能打开的服务器地址",
            }}
          />
        </div>
        {saved.plex_url && (
          <EndpointWarning
            form={form}
            url="plex_url"
            clears={[
              ["plex_token", "访问令牌"],
              ["plex_section_tiers", "媒体库片源规则"],
              ["plex_tracking_root", "Plex 侧追番目录"],
            ]}
          />
        )}
        <TestButton form={form} service="plex" label="Plex 连接" />
      </Card>

      <Card panel="scan" title="入库扫描与路径" about="整理好一集后请 Plex 尽快扫到它；Plex 在另一台机器上时，再告诉它追番目录在那边的路径。">
        <div className="settings-fields">
          <Info label="本机追番目录">
            <span>{localTracking || "未单独设置，与剧集库目录相同"}</span>
            <Jump to="library" panel="roots">
              目录与入库
            </Jump>
          </Info>
          <Check
            form={form}
            name="plex_scan"
            title="入库后通知 Plex 扫描"
            about="整理好一集后，请 Plex 只扫描这部作品的文件夹，几十秒内变成「Plex 就绪」。Plex 看到的路径对不上时改为扫描整个媒体库。需要服务器管理员的访问令牌。"
          />
          <Field
            form={form}
            spec={{
              name: "plex_tracking_root",
              label: "Plex 侧追番目录（可选）",
              hint: draftUrl ? "远端 Plex 看到的追番路径（如 /media/tracking），同机部署可留空" : "先填写 Plex 服务器地址",
              disabled: !draftUrl,
              note:
                ptr && sharesTv ? (
                  <div className={"settings-path-warning" + (swallowsLibrary ? " is-error" : "")} role="alert">
                    <Icon name="alert" size={15} />
                    <span>
                      {swallowsLibrary
                        ? "这个路径等于或包含 Plex 剧集库的根目录。"
                        : "本机没有单独的追番目录。"}
                      这个路径也会被当作追番目录，其中的文件在自动识别时会被判为 WEB。
                      {swallowsLibrary ? "请改成只放追番的子目录，或者清空。" : ""}
                    </span>
                    <button type="button" className="textbtn" onClick={() => form.edit("plex_tracking_root", "")}>
                      清空
                    </button>
                  </div>
                ) : undefined,
            }}
          />
        </div>
      </Card>

      {known ? (
        <>
          <Card
            panel="index"
            title="媒体库索引与同步"
            about="同步后才能在海报墙和片单上显示 Plex 就绪与观看进度。"
          >
            <PlexIndex
              data={plex.data}
              error={plex.error}
              blocked={form.blocked("plexSync")}
              disabled={form.saving}
              onChanged={plex.refresh}
            />
          </Card>
          <Card panel="webhook" title="实时通知（Webhook）" about="可选。不填时每 15 分钟同步一次。">
            <PlexWebhook revision={plex.revision} />
          </Card>
          <Card
            panel="sections"
            title="媒体库片源识别"
            about="按 Plex 媒体库指定默认片源，随「保存设置」一起保存。"
          >
            <PlexSectionRules
              data={plex.data}
              urlChanged={urlChanged}
              disabled={form.saving}
              tiers={(form.value("plex_section_tiers") as Record<string, string>) || {}}
              onChange={(next) => form.edit("plex_section_tiers", next)}
              invalid={form.invalid?.field === "plex_section_tiers"}
            />
          </Card>
          {ready && (
            <Card panel="import" title="已有作品认领" about="把 Plex 里已有的作品收进片库。">
              <PlexImport
                disabled={Boolean(form.blocked("plexImport")) || form.saving}
                reason={form.blocked("plexImport")}
              />
            </Card>
          )}
        </>
      ) : (
        <p className="settings-later muted">
          保存 Plex 服务器地址后，这里会出现媒体库索引、Webhook、媒体库片源识别和已有作品认领。
        </p>
      )}
    </>
  );
}
