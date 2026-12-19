import NamingSettings from "../NamingSettings";
import { Card, Field, type FieldSpec, type Form, Jump, TestButton } from "../fields";

// ---------------------------------------------------------------- 目录与入库

const ROOTS: FieldSpec[] = [
  { name: "download_root", label: "下载目录" },
  { name: "tv_root", label: "剧集库目录" },
  {
    name: "tracking_root",
    label: "追番目录",
    hint: "留空则与剧集库目录相同，例如 /volume1/video/Bangumi",
  },
  { name: "movie_root", label: "电影库目录" },
  { name: "font_root", label: "字体目录" },
];

type Mapping = { remote: string; local: string };

export function LibrarySection({ form }: { form: Form }) {
  const mappings: Mapping[] = form.value("path_mappings") || [];
  const plexTracking = String(form.value("plex_tracking_root") || "");
  const badRow = form.invalid?.field === "path_mappings" ? form.invalid.index : undefined;
  function changeRow(n: number, patch: Partial<Mapping>) {
    form.edit(
      "path_mappings",
      mappings.map((m, i) => (i === n ? { ...m, ...patch } : m)),
    );
  }
  return (
    <>
      <Card
        panel="roots"
        title="本地目录"
        about="填写容器内的绝对路径。使用群晖共享文件夹时，请在 Container Manager 中读写挂载下载目录和媒体库，并给片库账号删除下载文件的权限。"
      >
        <div className="settings-fields">
          {ROOTS.map((r) => (
            <div key={r.name} className="settings-root">
              <Field form={form} spec={r} />
              <TestButton form={form} service={r.name} label="目录" />
              {r.name === "tracking_root" && (
                <p className="settings-root-note">
                  Plex 侧对应路径：{plexTracking || "未设置（与本机路径相同时无需填写）"}
                  <Jump to="plex" panel="scan">
                    在媒体服务器中修改
                  </Jump>
                </p>
              )}
            </div>
          ))}
        </div>
      </Card>

      <Card
        panel="mappings"
        title="下载器路径映射"
        about="qBittorrent 和本应用使用不同挂载路径时，填写同一目录在两端的位置。"
      >
        {mappings.length > 0 ? (
          <div className="settings-fields" data-field="path_mappings">
            {mappings.map((row, i) => (
              <div className={"inline mapping-row" + (badRow === i ? " is-invalid" : "")} key={i}>
                <label>
                  下载器路径
                  <input
                    id={`setting-path_mappings-${i}`}
                    aria-invalid={badRow === i || undefined}
                    value={row.remote}
                    onChange={(e) => changeRow(i, { remote: e.target.value })}
                    placeholder="/downloads"
                  />
                </label>
                <label>
                  应用路径
                  <input
                    aria-invalid={badRow === i || undefined}
                    value={row.local}
                    onChange={(e) => changeRow(i, { local: e.target.value })}
                    placeholder="/data/downloads"
                  />
                </label>
                <button
                  type="button"
                  className="quiet"
                  onClick={() => form.edit("path_mappings", mappings.filter((_, n) => n !== i))}
                >
                  移除
                </button>
              </div>
            ))}
            {form.invalid?.field === "path_mappings" && (
              <small className="settings-error settings-card-note" role="alert">
                {form.invalid.message}
              </small>
            )}
          </div>
        ) : (
          <p className="settings-card-note muted" data-field="path_mappings">
            两端看到的下载路径相同时无需填写。
          </p>
        )}
        <div className="settings-test">
          <button
            type="button"
            onClick={() => form.edit("path_mappings", [...mappings, { remote: "", local: "" }])}
          >
            添加目录映射
          </button>
        </div>
      </Card>

      <Card
        panel="naming"
        title="整理命名"
        about="剧集与电影入库时的文件夹和文件名，只对之后整理的作品生效：已入库的文件保留原名，同一部作品的新文件继续放进原来的文件夹。"
      >
        <NamingSettings
          folderFormat={form.value("tv_folder_format")}
          template={form.value("tv_episode_template")}
          defaultTemplate={form.saved.default_episode_template ?? ""}
          movieFolderFormat={form.value("movie_folder_format")}
          movieTemplate={form.value("movie_file_template")}
          defaultMovieTemplate={form.saved.default_movie_template ?? ""}
          onChange={form.edit}
          open={form.naming.open}
          onToggle={form.naming.toggle}
          invalid={form.invalid?.field}
        />
      </Card>

      <Card panel="cleanup" title="入库后的清理" about="入库并校验后会删除下载源文件，规则如下。">
        <div className="settings-note">
          <ul>
            <li>RSS 追番订阅的单集下载完成后整理到追番目录；已有片单的季度沿用原来的目录。</li>
            <li>入库并校验后，片库会移除自己管理的下载任务，删除对应的源文件。共用同一发行包的片单全部入库后再清理。</li>
            <li>包内的扫图、OST 和说明文件会一起删除。</li>
            <li>字体先收集到字体目录，相同的字体只存一份。</li>
            <li>有无法识别用途的文件时，整包保留不删。</li>
          </ul>
        </div>
      </Card>
    </>
  );
}
