import { usePolling } from "../../lib/polling";
import { useLoad } from "../../api/load";
import type { SeasonEndItem, SeasonEndOverview } from "../../api/types";
import {
  Card,
  cardState,
  Check,
  FieldError,
  type Form,
  Info,
  Jump,
  level,
  Select,
  State,
  TestButton,
} from "../fields";

// ---------------------------------------------------------------- 新番追更

function proxyRoute(form: Form, service: string) {
  const mode = form.value("proxy_mode");
  if (mode === "off") return "代理已关闭，直连";
  const services: string[] = form.value("proxy_services") || [];
  if (!services.includes(service)) return "直连（未勾选使用代理）";
  if (mode === "custom") return "走自定义代理";
  return form.saved.proxy_inherited_address ? "走部署配置的代理" : "勾选了代理，但部署未指定代理地址";
}

function shortDate(epoch: number) {
  const day = new Date(epoch * 1000);
  const text = `${day.getMonth() + 1} 月 ${day.getDate()} 日`;
  return day.getFullYear() === new Date().getFullYear() ? text : `${day.getFullYear()} 年 ${text}`;
}

function seasonEndText(item: SeasonEndItem) {
  if (item.state === "unfinished") return `还差 ${item.missing} 集，不处理`;
  if (item.state === "due" || !item.due) return "到时间了，正在等片单空闲";
  return `${shortDate(item.due)}处理`;
}

// 季度完结处理的现状：每部追番什么时候处理。读的是已保存的设置。
function SeasonEndPreview({ enabled }: { enabled: boolean }) {
  const { data, refresh } = useLoad<SeasonEndOverview>("/tracking/season-end");
  // 有到了时间、正等着处理的追番时照 15 秒读；其余的要等上几天，一分钟看一次就够。
  usePolling(refresh, {
    fastMs: 15000,
    slowMs: 60000,
    active: !!data?.items.some((i) => i.state === "due"),
  });
  if (!data) return null;
  const ready = data.items.filter((i) => i.state !== "unfinished");
  const note = !enabled
    ? "未开启。开启并保存后，下完的追番按下面的时间处理。"
    : ready.length
      ? `${ready.length} 部已下完，到时间后处理`
      : "目前没有下完的追番";
  return (
    <div className="upgrade-overview">
      <p className="settings-card-note muted" role="status">
        {note}
      </p>
      {data.items.length > 0 && (
        <ul className="upgrade-list" aria-label="追番的完结处理时间">
          {data.items.slice(0, 30).map((i) => (
            <li key={i.collection_id}>
              <a href={"#/collections/" + i.collection_id}>{i.title}</a>
              <span>{seasonEndText(i)}</span>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

export function TrackingSection({ form }: { form: Form }) {
  const trackingRoot = String(form.value("tracking_root") || "").trim();
  const tvRoot = String(form.value("tv_root") || "").trim();
  const moves = Boolean(trackingRoot) && trackingRoot !== tvRoot;
  const qb = level(form.saved, ["qb_url", "qb_api_key"]);
  return (
    <>
      <Card
        panel="mikan"
        title="Mikan 镜像"
        about="RSS 订阅和字幕组搜索使用的 Mikan 域名。"
        badge={form.result("mikan") ? <State state={cardState({ test: form.result("mikan"), configured: "full" })} /> : undefined}
      >
        <div className="settings-fields">
          <Select form={form} name="mikan_base_url" label="Mikan 镜像域名" fallback="https://mikanani.me">
            <option value="https://mikanani.me">https://mikanani.me（主站）</option>
            <option value="https://mikanime.tv">https://mikanime.tv（官方镜像）</option>
          </Select>
          <Info label="代理">
            <span>{proxyRoute(form, "mikan")}</span>
            <Jump to="proxy" panel="services">
              网络代理
            </Jump>
          </Info>
        </div>
        <TestButton form={form} service="mikan" label="Mikan 连接" />
      </Card>

      <Card panel="filters" title="追番下载规则" about="对所有追番订阅生效；单个订阅的包含、排除规则在订阅里另设。">
        <div className="settings-fields">
          <div className="settings-field" data-field="rss_global_exclude">
            <label htmlFor="setting-rss_global_exclude">全局排除正则</label>
            <div className="settings-entry">
              <input
                id="setting-rss_global_exclude"
                aria-label="全局排除正则"
                aria-invalid={form.invalid?.field === "rss_global_exclude" || undefined}
                value={form.value("rss_global_exclude")}
                onChange={(e) => form.edit("rss_global_exclude", e.target.value)}
                placeholder="720p|合集|BIG5|招募"
              />
            </div>
            <FieldError form={form} name="rss_global_exclude" id="setting-rss_global_exclude" />
          </div>
          <div className="settings-field" data-field="rss_default_category">
            <label htmlFor="setting-rss_default_category">qBittorrent 追番分类</label>
            <div className="settings-entry">
              <input
                id="setting-rss_default_category"
                aria-label="qBittorrent 追番分类"
                aria-invalid={form.invalid?.field === "rss_default_category" || undefined}
                value={form.value("rss_default_category")}
                onChange={(e) => form.edit("rss_default_category", e.target.value)}
                placeholder="留空不指定分类，例如 anime-rss"
              />
            </div>
            <FieldError form={form} name="rss_default_category" id="setting-rss_default_category" />
          </div>
          <Info label="qBittorrent">
            <span className={qb === "full" ? "" : "probe-failed"}>
              {qb === "full" ? "已配置" : qb === "partial" ? "部分配置，追番无法下载" : "未配置，追番无法下载"}
            </span>
            <Jump to="download" panel="qbittorrent">
              下载与字幕
            </Jump>
          </Info>
          <Info label="追番入库目录">
            <span>{trackingRoot || `与剧集库目录相同（${form.value("tv_root") || "未设置"}）`}</span>
            <Jump to="library" panel="roots">
              目录与入库
            </Jump>
          </Info>
        </div>
      </Card>

      <Card panel="revisions" title="修订集替换" about="字幕组发布 v2、v3 修订版时，是否自动换掉已入库的旧集。">
        <div className="settings-fields">
          <Check
            form={form}
            name="rss_v2_enabled"
            title="允许自动替换修订集（v2/v3）"
            about="订阅里也勾选了允许时，同一字幕组、同一 WEB 档次、同扩展名的 v2/v3 修订集会原子替换旧集。"
          />
        </div>
      </Card>

      <Card
        panel="season_end"
        title="季度完结处理"
        about="下完的追番自动取消订阅，并从追番目录移到剧集库目录。默认关闭，需要时再开。"
      >
        <div className="settings-fields">
          <Check
            form={form}
            name="tracking_season_end"
            title="自动处理下完的追番"
            about={
              moves
                ? "取消订阅，文件移到剧集库目录。同一块盘上直接改名；跨盘先复制、校验，再删除原文件。"
                : "没有单独设置追番目录，只取消订阅，文件不动。"
            }
          />
        </div>
        <div className="settings-note">
          <ul>
            <li>每部番算在它开播的那一季。这一季结束前就下完最后一集的，到下一季开始（1、4、7、10 月 1 日）时处理。</li>
            <li>新一季开始后才下完最后一集的（跨季的半年番、延期），下完 7 天后处理。</li>
            <li>还没下完的不处理，继续订阅。</li>
          </ul>
        </div>
        <SeasonEndPreview
          key={String(Boolean(form.saved.tracking_season_end))}
          enabled={Boolean(form.saved.tracking_season_end)}
        />
      </Card>
    </>
  );
}
