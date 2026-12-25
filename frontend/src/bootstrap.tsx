import { msg } from '@/lib/i18n'
import '@/lib/i18n'
import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClientProvider } from '@tanstack/react-query'
import { RouterProvider } from '@tanstack/react-router'
import { ActiveThemeProvider } from '@/components/themes/active-theme'
import ThemeProvider from '@/components/themes/theme-provider'
import { TooltipProvider } from '@/components/ui/tooltip'
import { createAppRouter } from '@/router'
import { loadRuntimeConfig } from '@/lib/runtime-config'
import { shouldRetryQuery, queryClient, experimentQuery } from '@/lib/api'
import '@/styles.css'

queryClient.setDefaultOptions({
  queries: {
    retry: shouldRetryQuery,
    retryDelay: (attempt) => Math.min(500 * 2 ** attempt, 2000),
    refetchOnWindowFocus: false,
    refetchIntervalInBackground: false,
    staleTime: 60_000,
    refetchInterval: false,
  },
})
for (const key of ['strategies', 'strategy', 'factors', 'factor', 'sources', 'universes']) {
  queryClient.setQueryDefaults([key], { staleTime: 300_000 })
}
for (const key of ['experiments', 'experiment', 'datasets', 'data-feeds']) {
  queryClient.setQueryDefaults([key], {
    staleTime: 60_000,
    refetchInterval: (query) => {
      const data = query.state.data
      const rows = Array.isArray(data)
        ? data
        : data && typeof data === 'object' && 'items' in data
          ? data.items
          : [data]
      return Array.isArray(rows) &&
        rows.some(
          (item) =>
            item &&
            typeof item === 'object' &&
            'status' in item &&
            ['pending', 'running'].includes(String(item.status)),
        )
        ? 5000
        : false
    },
  })
}
for (const key of ['overview', 'deployments']) {
  queryClient.setQueryDefaults([key], { staleTime: 30_000, refetchInterval: 30_000 })
}
/** 静态代码可以提前到达，入口权限校验通过后才能挂载、预取或读取业务数据。 */
export async function mount(response: Response) {
  await loadRuntimeConfig(response)
  const router = createAppRouter()
  const id = location.pathname.match(/^\/experiments\/([a-zA-Z0-9_-]+)\/?$/)?.[1]
  if (id) void queryClient.prefetchQuery(experimentQuery(id))
  const root = document.getElementById('root')
  if (!root) throw new Error(msg('common.missingRootMountPoint'))

  createRoot(root).render(
    <StrictMode>
      <ThemeProvider>
        <ActiveThemeProvider>
          <TooltipProvider>
            <QueryClientProvider client={queryClient}>
              <RouterProvider router={router} />
            </QueryClientProvider>
          </TooltipProvider>
        </ActiveThemeProvider>
      </ThemeProvider>
    </StrictMode>,
  )
}
