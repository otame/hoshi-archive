import { CatalogRefreshState } from "../CatalogRefresh";
import BangumiStatus from "../BangumiStatus";
import { Notice, Pill } from "../../components/ui";
import { useAction } from "../../api/load";
import { CATALOG_DAYS } from "../settingsModel";
import {
  Blocked,
  Card,
  cardState,
  Check,
  Field,
  FieldError,
  type Form,
  Info,
  Jump,
  level,
  State,
  TestButton,
} from "../fields";

// ---------------------------------------------------------------- 海报墙与收藏

export function BangumiSection({ form }: { form: Form }) {
  const { catalog, bangumi, plex } = form;
  const status = catalog.status;
  const running = status?.status === "running";
  const refresh = useAction();
  const days = form.value(CATALOG_DAYS);
  const catalogBlocked = form.blocked("catalogRefresh");
  const plexReady = Boolean(form.saved.plex_url);
  const id = "setting-" + CATALOG_DAYS;
  return (
    <>
      <Card
        panel="catalog"
        title="海报墙年度目录"
        tag="公共内容 · 无需 Bangumi 账号"
        about="同步当年、上一年、下一年和已浏览的年份。首次浏览其他年份时会检查更新。"
        badge={catalog.error || status?.error ? <Pill tone="error">运行异常</Pill> : undefined}
      >
        {status ? (
          <>
            <div className="settings-fields">
              <div className="settings-field" data-field={CATALOG_DAYS}>
                <label htmlFor={id}>更新间隔（天）</label>
                <div className="settings-entry refresh-entry">
                  <input
                    id={id}
                    type="number"
                    min={1}
                    max={365}
                    step={1}
                    aria-invalid={form.invalid?.field === CATALOG_DAYS || undefined}
                    value={days ?? ""}
                    onChange={(e) => form.edit(CATALOG_DAYS, e.target.value)}
                  />
                </div>
                <FieldError form={form} name={CATALOG_DAYS} id={id} />
              </div>
              <div className="settings-field">
                <span className="settings-field-label">同步状态</span>
                <CatalogRefreshState status={status} />
              </div>
            </div>
            <div className="settings-test">
              <button
                type="button"
                disabled={refresh.busy || running || Boolean(catalogBlocked) || form.saving}
                title={catalogBlocked || undefined}
                onClick={() => void refresh.run(catalog.refreshNow)}
              >
                {running ? "更新中…" : "立即更新"}
              </button>
              <Blocked reason={catalogBlocked} />
            </div>
          </>
        ) : null}
        <Notice tone={refresh.message || catalog.error ? "error" : "info"}>
          {refresh.message || catalog.error || (!status && "正在读取更新计划…")}
        </Notice>
      </Card>

      <Card
        panel="account"
        title="Bangumi 账号"
        tag="个人收藏"
        about="海报墙和首页标出你在 Bangumi 上「在看」「想看」「看过」的动画。"
        badge={
          <State
            state={cardState({
              error: Boolean(bangumi.data?.error),
              test: form.result("bangumi"),
              configured: level(form.saved, ["bangumi_token"]),
            })}
          />
        }
      >
        <div className="settings-fields">
          <Field
            form={form}
            spec={{
              name: "bangumi_token",
              label: "Bangumi 个人令牌",
              secret: true,
              hint: "登录 Bangumi 后在个人令牌页面生成",
            }}
          />
          <div className="settings-field">
            <span className="settings-field-label" aria-hidden="true" />
            <div className="settings-entry">
              <p className="muted settings-inline-hint">
                在{" "}
                <a href="https://next.bgm.tv/demo/access-token" target="_blank" rel="noreferrer">
                  Bangumi 个人令牌页面
                </a>{" "}
                创建令牌后粘贴到这里。令牌只保存在本机，设置页不会回显。
              </p>
            </div>
          </div>
        </div>
        <TestButton form={form} service="bangumi" label="Bangumi 连接" />
        <BangumiStatus
          data={bangumi.data}
          error={bangumi.error}
          blocked={form.blocked("bangumiSync")}
          disabled={form.saving}
          onChanged={bangumi.refresh}
        />
      </Card>

      <Card panel="watched" title="观看进度回写" about="把 Plex 里看完的集同步到 Bangumi。">
        <div className="settings-fields">
          <Check
            form={form}
            name="bangumi_sync_watched"
            title="Plex 看完一集，在 Bangumi 标为看过"
            about="只处理你在 Bangumi 上「在看」「想看」「搁置」的条目，只会标看过、不会取消；想看或搁置的条目会先改成在看，全部看完时整部标为看过。会出现在你的 Bangumi 时间线上。"
          />
          <Info label="Plex 连接">
            <span>
              {!plexReady
                ? "未连接 Plex，看完的集暂时无从得知"
                : plex.data?.state === "error"
                  ? "Plex 连接异常：" + (plex.data.message || "请检查媒体服务器设置")
                  : "已连接"}
            </span>
            <Jump to="plex" panel="connection">
              媒体服务器
            </Jump>
          </Info>
          {bangumi.data?.configured && bangumi.data.sync_watched && bangumi.data.plex && (
            <Info label="回写记录">
              <span>
                已在 Bangumi 标记 {bangumi.data.matched || 0} 集看过
                {bangumi.data.pushed > 0 &&
                  `，最近一次 ${new Date(bangumi.data.pushed * 1000).toLocaleString("zh-CN")}`}
              </span>
            </Info>
          )}
        </div>
      </Card>
    </>
  );
}
