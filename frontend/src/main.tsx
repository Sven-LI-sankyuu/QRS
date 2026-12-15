import { msg } from '@/lib/i18n'
import { loadRuntimeConfig } from '@/lib/runtime-config'

/** 先取得真实入口权限，再加载路由与业务页面。 */
async function start() {
  await loadRuntimeConfig()
  // 首次直达时提前开始同一个详情查询，仍由路由校验方案与查询参数。
  const id = location.pathname.match(/^\/experiments\/([a-zA-Z0-9_-]+)\/?$/)?.[1]
  if (id)
    void import('./lib/api').then(({ queryClient, experimentQuery }) =>
      queryClient.prefetchQuery(experimentQuery(id)),
    )
  await import('./bootstrap')
}

void start().catch((error: unknown) => {
  const root = document.getElementById('root')
  if (root) root.textContent = msg('common.failedToLoadRuntimeConfiguration')
  console.error(error)
})
