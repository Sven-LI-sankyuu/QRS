# 前端参考源码

`next-shadcn-dashboard-starter/` 是本项目指定的前端组件、应用外壳与主题参考。项目通过 `frontend/src/` 下的薄导出层直接复用 Sidebar、主题组件和基础控件，业务页面继续位于 `frontend/src/`。

- 上游仓库：<https://github.com/Kiranism/next-shadcn-dashboard-starter>
- 固定 commit：`7705dfc0d13889e45c26a55ad5908da6a7a9a605`
- 获取日期：2026-09-29
- 上游许可证：MIT，原始 `LICENSE` 保留在副本中

实现页面时优先复用该副本中的 Sidebar、Table、Data Table、Button、Dropdown、Sheet、Tooltip、主题注册表和布局写法。业务代码不得修改 vendor 源码；框架适配放在薄导出层，量化业务组合放在领域组件中。参考项目的明暗模式组件依赖 Next.js 服务端注入脚本，Vite 边界使用保持同一交互的本地 Provider，避免客户端渲染脚本警告。更新参考副本时必须记录新的上游 commit，并重新核对组件接口和许可证。
