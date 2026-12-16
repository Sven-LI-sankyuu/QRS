import { msg, useLocale } from '@/lib/i18n'
/** 用正交导航组织工作区，内容顶栏只承载当前页面的身份与动作。 */
import { useEffect, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Link, Outlet, useRouterState } from '@tanstack/react-router'
import {
  BookOpen,
  ChartCandlestick,
  ChartNoAxesCombined,
  Database,
  FlaskConical,
  Gauge,
  Landmark,
  Library,
  MonitorPlay,
  Settings2,
  Sigma,
  type LucideIcon,
} from 'lucide-react'
import { QrsMark } from '@/components/icons'
import { runtimeConfig } from '@/lib/runtime-config'
import { Guide } from './guide'
import { api } from '@/lib/api'
import { AlertRibbonPortalContext, PageHeaderPortalContext } from '@/components/page-header-context'
import {
  Sidebar,
  SidebarContent,
  SidebarFooter,
  SidebarGroup,
  SidebarGroupContent,
  SidebarGroupLabel,
  SidebarHeader,
  SidebarInset,
  SidebarMenu,
  SidebarMenuButton,
  SidebarMenuItem,
  SidebarProvider,
  SidebarRail,
  SidebarTrigger,
} from '@/components/ui/sidebar'

type NavigationItem = {
  to:
    | '/'
    | '/strategies'
    | '/experiments'
    | '/factors'
    | '/deployments'
    | '/data'
    | '/market-watch'
    | '/settings'
    | '/docs'
  label: string
  icon: LucideIcon
  mode?: 'backtest' | 'research'
  env?: 'paper' | 'live'
}
const overview: NavigationItem = {
  to: '/',
  get label() {
    return msg('terms.overview')
  },
  icon: Gauge,
}
const settings: NavigationItem = {
  to: '/settings',
  get label() {
    return msg('terms.settings')
  },
  icon: Settings2,
}
const documentation: NavigationItem = {
  to: '/docs',
  get label() {
    return msg('terms.documentation')
  },
  icon: BookOpen,
}
const groups: Array<{ label: string; items: NavigationItem[] }> = [
  {
    get label() {
      return msg('terms.strategyResearch')
    },
    items: [
      {
        to: '/strategies',
        get label() {
          return msg('terms.strategyLibrary')
        },
        icon: Library,
      },
      {
        to: '/experiments',
        get label() {
          return msg('terms.strategyBacktests')
        },
        mode: 'backtest',
        icon: ChartNoAxesCombined,
      },
    ],
  },
  {
    get label() {
      return msg('terms.factorResearch')
    },
    items: [
      {
        to: '/factors',
        get label() {
          return msg('terms.factorLibrary')
        },
        icon: Sigma,
      },
      {
        to: '/experiments',
        get label() {
          return msg('terms.factorExperiments')
        },
        mode: 'research',
        icon: FlaskConical,
      },
    ],
  },
  {
    get label() {
      return msg('terms.deployments')
    },
    items: [
      {
        to: '/deployments',
        get label() {
          return msg('terms.paperTrading')
        },
        env: 'paper',
        icon: MonitorPlay,
      },
      {
        to: '/deployments',
        get label() {
          return msg('terms.liveTrading')
        },
        env: 'live',
        icon: Landmark,
      },
    ],
  },
  {
    get label() {
      return msg('terms.infrastructure')
    },
    items: [
      {
        to: '/data',
        get label() {
          return msg('terms.data')
        },
        icon: Database,
      },
      {
        to: '/market-watch',
        get label() {
          return msg('terms.marketWatch')
        },
        icon: ChartCandlestick,
      },
    ],
  },
]

function NavigationLink({ item, active }: { item: NavigationItem; active: boolean }) {
  const Icon = item.icon
  return (
    <SidebarMenuItem>
      <SidebarMenuButton
        data-tour={
          item.to === '/data' ? 'nav-ops' : item.to === '/market-watch' ? 'nav-market-watch' : undefined
        }
        tooltip={item.label}
        isActive={active}
        render={
          <Link
            to={item.to}
            search={item.mode ? { mode: item.mode } : item.env ? { env: item.env } : undefined}
          />
        }
      >
        <Icon />
        <span>{item.label}</span>
      </SidebarMenuButton>
    </SidebarMenuItem>
  )
}

function AppSidebar() {
  useLocale()
  const location = useRouterState({ select: (state) => state.location })
  const search = location.search as { mode?: string; env?: string }
  const experimentId = location.pathname.startsWith('/experiments/')
    ? location.pathname.split('/')[2]
    : undefined
  const deploymentId = location.pathname.startsWith('/deployments/')
    ? location.pathname.split('/')[2]
    : undefined
  const experiment = useQuery<{ mode: string }>({
    queryKey: ['experiment', experimentId],
    queryFn: ({ signal }) => api.experiment(experimentId!, signal),
    enabled: false,
  })
  const deployment = useQuery<{ environment: string }>({
    queryKey: ['deployment-status', deploymentId],
    queryFn: ({ signal }) => api.deploymentStatus(deploymentId!, signal),
    enabled: false,
  })
  const activeMode = search.mode ?? experiment.data?.mode ?? 'backtest'
  const activeEnvironment = search.env ?? deployment.data?.environment ?? 'paper'
  const active = (item: NavigationItem) =>
    (item.to === '/' ? location.pathname === '/' : location.pathname.startsWith(item.to)) &&
    (!item.mode || activeMode === item.mode) &&
    (!item.env || activeEnvironment === item.env)
  return (
    <Guide>
      {(trigger) => (
        <Sidebar collapsible="icon">
          <SidebarHeader className="h-topbar shrink-0 justify-center border-b border-sidebar-border px-2 py-0">
            <SidebarMenu>
              <SidebarMenuItem>
                <SidebarMenuButton
                  size="lg"
                  className="h-8 gap-2 px-1 group-data-[collapsible=icon]:justify-center"
                  aria-label="QRS"
                  tooltip="QRS"
                  render={<Link to="/about" />}
                >
                  <span className="flex size-6 shrink-0 items-center justify-center rounded-md bg-sidebar-primary text-sidebar-primary-foreground">
                    <QrsMark className="size-4" />
                  </span>
                  <span className="font-semibold tracking-tight group-data-[collapsible=icon]:hidden">
                    QRS
                  </span>
                </SidebarMenuButton>
              </SidebarMenuItem>
            </SidebarMenu>
          </SidebarHeader>
          <SidebarContent>
            <SidebarGroup>
              <SidebarMenu>
                <NavigationLink item={overview} active={active(overview)} />
              </SidebarMenu>
            </SidebarGroup>
            {groups.map((group, index) => (
              <SidebarGroup
                data-tour={['nav-strategy', 'nav-factor', 'nav-ops'][index]}
                key={group.items[0].to}
              >
                <SidebarGroupLabel>{group.label}</SidebarGroupLabel>
                <SidebarGroupContent>
                  <SidebarMenu>
                    {group.items
                      .filter((item) => item.to !== '/market-watch' || runtimeConfig().allow_review)
                      .map((item) => (
                        <NavigationLink
                          key={item.mode ?? item.env ?? item.to}
                          item={item}
                          active={active(item)}
                        />
                      ))}
                  </SidebarMenu>
                </SidebarGroupContent>
              </SidebarGroup>
            ))}
          </SidebarContent>
          <SidebarFooter>
            <SidebarMenu>
              <NavigationLink item={documentation} active={active(documentation)} />
              <NavigationLink item={settings} active={active(settings)} />
              <SidebarMenuItem>{trigger}</SidebarMenuItem>
            </SidebarMenu>
          </SidebarFooter>
          <SidebarRail title={msg('common.toggleSidebar')} aria-label={msg('common.toggleSidebar')} />
        </Sidebar>
      )}
    </Guide>
  )
}

function AppHeader({ onTargetChange }: { onTargetChange: (node: HTMLDivElement | null) => void }) {
  useLocale()
  return (
    <header className="sticky top-0 z-20 flex h-topbar shrink-0 items-center gap-2 border-b bg-background/85 px-4 backdrop-blur-md">
      <SidebarTrigger aria-label={msg('common.toggleSidebar')} className="md:hidden" />
      <div className="flex min-w-0 flex-1" ref={onTargetChange} />
    </header>
  )
}

export function Layout() {
  useLocale()
  const location = useRouterState({ select: (state) => state.location })
  const terminal =
    location.pathname === '/market-watch' && !location.search.market && runtimeConfig().allow_review
  const readingDocs = location.pathname.startsWith('/docs')
  const [pageHeaderTarget, setPageHeaderTarget] = useState<HTMLDivElement | null>(null)
  const [alertTarget, setAlertTarget] = useState<HTMLDivElement | null>(null)
  useEffect(() => {
    if (location.pathname !== '/about' && location.pathname !== '/login') {
      try {
        window.sessionStorage.setItem('qrs:last-workspace-href', location.href)
      } catch {
        // 忽略隐私模式下的存储限制
      }
    }
  }, [location.href, location.pathname])
  return (
    <AlertRibbonPortalContext.Provider value={alertTarget}>
      <PageHeaderPortalContext.Provider value={pageHeaderTarget}>
        <SidebarProvider>
          <AppSidebar />
          <SidebarInset className="min-w-0">
            {!terminal && <AppHeader onTargetChange={setPageHeaderTarget} />}
            <div className="sticky top-topbar z-10 h-0 overflow-visible" ref={setAlertTarget} />
            <main
              className={
                terminal
                  ? 'flex h-dvh min-w-0 flex-col overflow-hidden'
                  : `@container/content flex min-w-0 max-w-full flex-1 flex-col gap-6 p-4 md:p-6 lg:p-8 ${readingDocs ? 'overflow-x-clip' : 'overflow-hidden'}`
              }
            >
              <Outlet />
            </main>
          </SidebarInset>
        </SidebarProvider>
      </PageHeaderPortalContext.Provider>
    </AlertRibbonPortalContext.Provider>
  )
}
