import { Card, cardState, ChoiceCard, Field, type Form, level, State, TestButton } from "../fields";

// ---------------------------------------------------------------- 元数据

export function MetadataSection({ form }: { form: Form }) {
  return (
    <>
      <ChoiceCard
        form={form}
        panel="preferences"
        name="default_provider"
        title="新片单默认元数据源"
        about="新建片单时优先读取此来源的季集表"
      >
        <option value="tmdb">TMDB</option>
        <option value="tvdb">TheTVDB</option>
      </ChoiceCard>
      <div className="settings-grid">
        <Card
          panel="tmdb"
          title="TMDB"
          about="作品资料与季集表"
          badge={
            <State
              state={cardState({
                test: form.result("tmdb"),
                configured: level(form.saved, ["tmdb_token"]),
              })}
            />
          }
        >
          <div className="settings-fields">
            <Field
              form={form}
              spec={{
                name: "tmdb_token",
                label: "TMDB API Key / Read Access Token",
                secret: true,
                hint: "v3 API Key 或 v4 Read Access Token",
              }}
            />
          </div>
          <TestButton form={form} service="tmdb" label="TMDB" />
        </Card>
        <Card
          panel="tvdb"
          title="TheTVDB"
          about="作品资料，另有 DVD 集序"
          badge={
            <State
              state={cardState({
                test: form.result("tvdb"),
                configured: level(form.saved, ["tvdb_key"]),
              })}
            />
          }
        >
          <div className="settings-fields">
            <Field form={form} spec={{ name: "tvdb_key", label: "API Key", secret: true }} />
            <Field form={form} spec={{ name: "tvdb_pin", label: "订阅 PIN（如适用）", secret: true }} />
          </div>
          <TestButton form={form} service="tvdb" label="TheTVDB" />
        </Card>
      </div>
      <ChoiceCard
        form={form}
        panel="logo"
        name="title_logo"
        title="标题 Logo"
        about="从 TMDB / TheTVDB 刮削作品的标题艺术字，代替纯文字标题；单部作品可在详情页的「标题样式」里另选或上传"
      >
        <option value="zh">中文优先</option>
        <option value="ja">日文原版优先</option>
        <option value="en">英文优先</option>
        <option value="off">不使用 Logo</option>
      </ChoiceCard>
      <ChoiceCard
        form={form}
        panel="poster"
        name="poster_language"
        title="海报语言"
        about="海报墙和片库换用 TMDB / TheTVDB 上这种语言的海报，没有时保留原海报；海报墙的 Bangumi 封面本身就是日文原版"
      >
        <option value="zh">中文优先</option>
        <option value="ja">日文原版优先</option>
        <option value="en">英文优先</option>
      </ChoiceCard>
    </>
  );
}
