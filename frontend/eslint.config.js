// ESLint 9 扁平配置。typescript-eslint 用不带类型信息的 recommended，不读 tsconfig，跑得快；
// 类型错误交给 npm run build 里的 tsc。CI 里只有 error 会失败，warning 只提示。
import js from "@eslint/js";
import { defineConfig, globalIgnores } from "eslint/config";
import reactHooks from "eslint-plugin-react-hooks";
import globals from "globals";
import tseslint from "typescript-eslint";

export default defineConfig(
  // src/api/schema.ts 由 npm run gen:api 生成，不手改也不检查。
  globalIgnores(["dist/", "playwright-report/", "test-results/", "src/api/schema.ts"]),
  js.configs.recommended,
  tseslint.configs.recommended,
  {
    files: ["**/*.{ts,tsx}"],
    languageOptions: { globals: globals.browser },
    plugins: { "react-hooks": reactHooks },
    rules: {
      // 中文文案用全角空格（U+3000）隔开标签与内容（如「搜索词」「别名」之后），是有意的排版，JSX 文本里放行。
      "no-irregular-whitespace": ["error", { skipJSXText: true }],
      // 只开这两条：插件新版的 recommended 还带 React Compiler 系列规则，需要时再单独加。
      "react-hooks/rules-of-hooks": "error",
      // 补依赖可能改变行为（例如反复请求），所以只提示，逐个人工判断。
      "react-hooks/exhaustive-deps": "warn",
    },
  },
  {
    // 端到端用例（page.evaluate 里仍是浏览器环境）、Playwright/Vite 配置与脚本跑在 Node 里。
    files: ["e2e/**", "scripts/**", "*.config.js"],
    languageOptions: { globals: globals.node },
  },
);
