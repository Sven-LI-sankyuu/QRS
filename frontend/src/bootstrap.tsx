import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { RouterProvider } from '@tanstack/react-router'
import { ActiveThemeProvider } from '@/components/themes/active-theme'
import ThemeProvider from '@/components/themes/theme-provider'
import { TooltipProvider } from '@/components/ui/tooltip'
import { router } from '@/router'
import { shouldRetryQuery } from '@/lib/api'
import '@/styles.css'

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      retry: shouldRetryQuery,
      refetchOnWindowFocus: true,
      refetchInterval: (query) =>
        [
          'overview',
          'sources',
          'universes',
          'datasets',
          'strategies',
          'strategy',
          'experiments',
          'experiment',
          'factors',
          'factor',
          'trading',
        ].includes(String(query.queryKey[0]))
          ? 30_000
          : false,
    },
  },
})
const root = document.getElementById('root')
if (!root) throw new Error('缺少 #root 挂载节点')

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
