import { msg } from '@/lib/i18n'
import '@/lib/i18n'
/** GitHub Pages 独立入口：本地主题、静态手册缓存和官网路由。 */
import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { RouterProvider } from '@tanstack/react-router'
import { StaticThemeProvider } from '@/components/themes/static-theme-provider'
import { TooltipProvider } from '@/components/ui/tooltip'
import { pagesRouter } from '@/pages-router'
import '@/styles.css'

const queryClient = new QueryClient({
  defaultOptions: { queries: { retry: false, staleTime: Infinity, refetchOnWindowFocus: false } },
})
const root = document.getElementById('root')
if (!root) throw new Error(msg('common.missingRootMountPoint'))

createRoot(root).render(
  <StrictMode>
    <StaticThemeProvider>
      <TooltipProvider>
        <QueryClientProvider client={queryClient}>
          <RouterProvider router={pagesRouter} />
        </QueryClientProvider>
      </TooltipProvider>
    </StaticThemeProvider>
  </StrictMode>,
)
