import { loadRuntimeConfig } from '@/lib/runtime-config'

/** 先取得真实入口权限，再加载路由与业务页面。 */
async function start() {
  await loadRuntimeConfig()
  await import('./bootstrap')
}

void start().catch((error: unknown) => {
  const root = document.getElementById('root')
  if (root) root.textContent = error instanceof Error ? error.message : '运行配置加载失败'
  console.error(error)
})
