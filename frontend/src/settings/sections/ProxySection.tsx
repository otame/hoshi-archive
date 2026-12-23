import { api } from "../../api/client";
import { Icon } from "../../components/icons";
import type { SiteTest } from "../../api/types";
import { Card, Field, FieldError, type Form, type SiteResult } from "../fields";

// ---------------------------------------------------------------- 网络代理

const PROXY_GROUPS: { name: string; items: Record<string, string> }[] = [
  { name: "元数据", items: { bangumi: "Bangumi", tmdb: "TMDB", tvdb: "TheTVDB" } },
  {
    name: "片源与订阅",
    items: {
      nyaa: "Nyaa",
      dmhy: "动漫花园",
      u2: "U2 分享园",
      mikan: "Mikan（蜜柑计划）",
      anibt: "AniBT",
      animegarden: "AnimeGarden",
      rss: "自定义 RSS",
    },
  },
  { name: "字幕", items: { subtitles: "在线字幕（VCB、喵萌奶茶屋、OpenSubtitles）" } },
  { name: "应用更新", items: { github: "GitHub（检查和下载新版本）" } },
];

/** 一键检测 10 个外部站点；未保存的代理与凭据草稿也一并参与检测。 */
function SiteCheck({ form }: { form: Form }) {
  const result = form.result("sites");
  const busy = form.testing("sites");
  const items = result?.items ?? null;
  const failed = items?.filter((i) => !i.ok) ?? [];
  function run() {
    form.runProbe(
      "sites",
      async (changes, signal) => {
        const body: SiteTest = { draft: changes };
        const r = await api<{ items?: SiteResult[] }>("/settings/test-sites", "POST", body, signal);
        const list = r.items || [];
        const bad = list.filter((i) => !i.ok).length;
        return {
          ok: bad === 0,
          text: bad ? `${list.length - bad} 个正常 · ${bad} 个异常` : `全部 ${list.length} 个站点正常`,
          items: list,
        };
      },
      30000,
      "检测超时，请检查网络或代理后重试",
    );
  }
  return (
    <div className="site-check">
      <div className="site-check-bar">
        <button type="button" disabled={busy || form.saving} onClick={run}>
          <Icon name="refresh" size={15} />
          {busy ? "正在检测外部站点…" : items ? "重新检测" : "检测外部站点"}
        </button>
        {result && !busy && (
          <span role={result.items ? "status" : "alert"} className={result.ok ? "probe-ok" : "probe-failed"}>
            {result.text}
            {result.draft && <small className="settings-draft-note">（基于未保存更改）</small>}
          </span>
        )}
      </div>
      {items && (
        <ul className="site-check-list" aria-label="站点检测结果" aria-busy={busy}>
          {[...failed, ...items.filter((i) => i.ok)].map((i) => (
            <li key={i.service} className={i.ok ? "is-ok" : "is-failed"}>
              <span className="site-check-mark" aria-hidden="true">
                <Icon name={i.ok ? "check" : "alert"} size={14} />
              </span>
              <strong>{i.label}</strong>
              <span className="site-check-state">{i.ok ? "正常" : "异常"}</span>
              <span className="site-check-message">{i.message}</span>
              <small className="site-check-meta">
                {i.route}
                {i.ms > 0 ? ` · ${(i.ms / 1000).toFixed(1)} 秒` : ""}
              </small>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

export function ProxySection({ form }: { form: Form }) {
  const mode = form.value("proxy_mode");
  const services: string[] = form.value("proxy_services") || [];
  return (
    <>
      <Card panel="proxy" title="代理配置" about="可继承容器环境变量，或指定独立的 HTTP(S) 代理地址。">
        <div className="settings-fields">
          <div className="settings-field" data-field="proxy_mode">
            <label htmlFor="setting-proxy_mode">代理模式</label>
            <div className="settings-entry settings-select-wrap">
              <select
                id="setting-proxy_mode"
                aria-label="代理模式"
                aria-invalid={form.invalid?.field === "proxy_mode" || undefined}
                value={mode}
                onChange={(e) => form.edit("proxy_mode", e.target.value)}
              >
                <option value="inherit">继承部署配置</option>
                <option value="custom">自定义代理</option>
                <option value="off">关闭代理</option>
              </select>
              {mode === "inherit" && (
                <p className="muted settings-inline-hint">
                  {form.saved.proxy_inherited_address || "当前部署未指定代理地址"}
                </p>
              )}
            </div>
            <FieldError form={form} name="proxy_mode" id="setting-proxy_mode" />
          </div>
          {mode === "custom" && (
            <Field
              form={form}
              spec={{ name: "proxy_url", label: "HTTP(S) 代理地址", secret: true, hint: "http://主机:端口" }}
            />
          )}
        </div>
      </Card>

      <Card panel="services" title="使用代理的服务" about="勾选的外部服务走上面的代理，其余直连。">
        {mode === "off" ? (
          <p className="settings-card-note muted">代理已关闭，所有外部请求直连。</p>
        ) : (
          <div className="proxy-groups" data-field="proxy_services">
            {PROXY_GROUPS.map((group) => (
              <fieldset className="proxy-scopes" key={group.name}>
                <legend>{group.name}</legend>
                {Object.entries(group.items).map(([k, label]) => (
                  <label key={k}>
                    <input
                      type="checkbox"
                      checked={services.includes(k)}
                      onChange={(e) =>
                        form.edit(
                          "proxy_services",
                          e.target.checked ? [...services, k] : services.filter((s) => s !== k),
                        )
                      }
                    />
                    {label}
                  </label>
                ))}
              </fieldset>
            ))}
            <FieldError form={form} name="proxy_services" id="setting-proxy_services" />
          </div>
        )}
      </Card>

      <Card
        panel="sites"
        title="外部站点检测"
        about="检测 Bangumi、TMDB、TheTVDB、Mikan、AniBT、AnimeGarden、Nyaa、动漫花园、U2 和在线字幕这 10 个站点能否连通，带上还没保存的代理设置。"
      >
        <SiteCheck form={form} />
      </Card>
    </>
  );
}
