// 片库分包的入口：片库页和片单页一起下载（见 main.tsx 的 lazyRoutes）。
// 文件名就是分包名（assets/collections-*.js），e2e/code-split.spec.ts 按这个名字认分包。
export { Collections } from "./CollectionsPage";
export { Collection } from "./CollectionPage";
// 放在最后：同一层里样式表的先后跟着引入顺序走，片库自己的规则要排在所用组件的样式之后。
import "./collections.css";
