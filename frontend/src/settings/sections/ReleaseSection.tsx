import { useEffect, useState } from "react";
import { usePolling } from "../../lib/polling";
import { Notice, Pill } from "../../components/ui";
import { api } from "../../api/client";
import { useAction, useLoad } from "../../api/load";
import type { UpgradeOverview as UpgradeSummary } from "../../api/types";
import { Blocked, Card, Check, FieldError, type Form, Select } from "../fields";

// ---------------------------------------------------------------- 片源偏好与洗版

// 自动洗版的现状：有几部在等新版本、几部正在下。读的是已保存的设置。
function UpgradeOverview({ enabled, blocked, disabled }: { enabled: boolean; blocked: string; disabled: boolean }) {
  const [tick, setTick] = useState(0);
  const { data, refresh } = useLoad<UpgradeSummary>(enabled ? "/upgrade" : "", tick);
  // 有洗版的下载在进行时照 5 秒读，只是在等新版本出现时放慢。
  usePolling(refresh, { fastMs: 5000, active: !!data?.downloading, enabled });
  const action = useAction();
  const [queued, setQueued] = useState(false);
  useEffect(() => {
    if (!queued) return;
    const timer = setTimeout(() => setQueued(false), 6000);
    return () => clearTimeout(timer);
  }, [queued]);
  if (!enabled)
    return <p className="settings-card-note muted">自动洗版未开启。开启并保存后，这里显示在等新版本和正在下载的片单。</p>;
  const items = data?.items ?? [];
  return (
    <div className="upgrade-overview">
      <div className="settings-test">
        <button
          type="button"
          disabled={action.busy || Boolean(blocked) || disabled}
          title={blocked || undefined}
          onClick={() =>
            action.run(async () => {
              await api("/upgrade/scan", "POST");
              setQueued(true);
              setTick((n) => n + 1);
            })
          }
        >
          立即扫描全部片单
        </button>
        <span role="status" className={action.message ? "probe-failed" : "probe-ok"}>
          {action.message ||
            (queued
              ? "已排队，后台每分钟检查一部"
              : data
                ? `${data.waiting} 部在等新版本 · ${data.downloading} 部正在下载` +
                  (data.attention ? ` · ${data.attention} 部等你处理` : "")
                : "")}
        </span>
        <Blocked reason={blocked} />
      </div>
      {items.length > 0 && (
        <ul className="upgrade-list" aria-label="洗版中的片单">
          {items.slice(0, 30).map((i) => (
            <li key={i.collection_id}>
              <a href={"#/collections/" + i.collection_id}>{i.title}</a>
              <span>{i.text}</span>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

export function ReleaseSection({ form }: { form: Form }) {
  const { saved } = form;
  const groups = String(form.value("upgrade_groups") || "");
  const enabled = saved.upgrade_web !== "off" || Boolean(saved.upgrade_bd);
  const draftEnabled = form.value("upgrade_web") !== "off" || form.boolValue("upgrade_bd");
  return (
    <>
      <Card
        panel="preferences"
        title="片源偏好"
        about="搜索发行包时，优先覆盖所选集数，再比较片源偏好、做种数和发布时间。"
      >
        <div className="settings-fields">
          <Select form={form} name="release_type" label="优先片源">
            <option value="bdrip">BDRip</option>
            <option value="remux">BD Remux</option>
          </Select>
          <Select form={form} name="release_resolution" label="优先分辨率">
            <option value="">无偏好</option>
            {["2160p", "1080p", "720p", "480p"].map((v) => (
              <option key={v}>{v}</option>
            ))}
          </Select>
          <div className="settings-field" data-field="release_group">
            <label htmlFor="setting-release_group">优先发行组</label>
            <div className="settings-entry">
              <input
                id="setting-release_group"
                list="bd-release-groups"
                aria-invalid={form.invalid?.field === "release_group" || undefined}
                value={form.value("release_group")}
                onChange={(e) => form.edit("release_group", e.target.value)}
                placeholder="选择压制组或输入其他组名"
              />
              <datalist id="bd-release-groups">
                {(saved.supported_release_groups ?? []).map((name: string) => (
                  <option key={name} value={name} />
                ))}
              </datalist>
            </div>
            <FieldError form={form} name="release_group" id="setting-release_group" />
          </div>
        </div>
        <p className="settings-card-note muted">
          「优先片源」和「优先分辨率」同时影响搜索排序与自动洗版；「优先发行组」只影响搜索排序，自动洗版要换成哪些组在下面的「指定压制组」里填。
        </p>
      </Card>

      <Card
        panel="upgrade"
        title="自动洗版"
        about="后台每天给已入库的片单搜一次 Nyaa 和动漫花园，找到更好的 BD 整季包就自动下载。还在追更的番等完结后再洗。"
        badge={<Pill tone={enabled ? "ok" : "muted"}>{enabled ? "已开启" : "未开启"}</Pill>}
      >
        <div className="settings-fields">
          <Select form={form} name="upgrade_web" label="WEB 换成 BD" fallback="off">
            <option value="off">不换</option>
            <option value="any">扫到 BD 就换（任意压制组）</option>
            <option value="groups">只换成指定压制组的 BD</option>
          </Select>
          <Check
            form={form}
            name="upgrade_bd"
            title="BD 换成指定压制组"
            about="已入库的 BD 不是指定压制组、或者排在名单靠后时，扫到排名更靠前的组就换过去。"
          />
          <div className="settings-field settings-field-top" data-field="upgrade_groups">
            <label htmlFor="setting-upgrade_groups">指定压制组</label>
            <div className="upgrade-groups">
              <div className="settings-entry">
                <input
                  id="setting-upgrade_groups"
                  aria-label="指定压制组"
                  aria-invalid={form.invalid?.field === "upgrade_groups" || undefined}
                  autoComplete="off"
                  spellCheck={false}
                  value={groups}
                  onChange={(e) => form.edit("upgrade_groups", e.target.value)}
                  placeholder="例如 VCB-Studio, Moozzi2（逗号分隔，越靠前越优先）"
                />
              </div>
              <div className="upgrade-group-picks" aria-label="常见压制组">
                {(saved.supported_release_groups ?? [])
                  .filter(
                    (name: string) =>
                      !groups.split(/[,，、;；]/).some((g) => g.trim().toLowerCase() === name.toLowerCase()),
                  )
                  .slice(0, 10)
                  .map((name: string) => (
                    <button
                      type="button"
                      key={name}
                      className="textbtn"
                      onClick={() =>
                        form.edit(
                          "upgrade_groups",
                          [groups.trim().replace(/[,，、;；]\s*$/, ""), name].filter(Boolean).join(", "),
                        )
                      }
                    >
                      + {name}
                    </button>
                  ))}
              </div>
            </div>
            <FieldError form={form} name="upgrade_groups" id="setting-upgrade_groups" />
          </div>
          <Select form={form} name="upgrade_stall_hours" label="卡住多久换下一个" fallback="48">
            <option value="24">24 小时</option>
            <option value="48">48 小时</option>
            <option value="72">72 小时</option>
            <option value="168">一周</option>
            <option value="0">不换，一直等</option>
          </Select>
        </div>
        <p className="settings-card-note muted">
          洗版下载按这段时间（下载器里实际在下的时间，暂停和排队不算）的速度还要一周以上才能下完时，换成做种更多的发行包，删掉卡住的那个。只换自动洗版自己开始的下载。
        </p>
        {draftEnabled && (
          <div className="settings-card-note">
            <Notice tone="warn">
              开启后，找到更好的版本会自动下载，并在新版本入库后删除、替换原来的文件。
            </Notice>
          </div>
        )}
      </Card>

      <Card panel="overview" title="洗版运行概览" about="按已保存的规则：在等新版本、正在下载和等你处理的片单。" className="settings-status-card">
        <UpgradeOverview enabled={enabled} blocked={form.blocked("upgradeScan")} disabled={form.saving} />
      </Card>
    </>
  );
}
