import { predictionQuery } from '@/lib/factor-report'
import { queryClient, experimentQuery, selectedVariant, factorScope, factorSummaryQuery } from '@/lib/api'
import { runtimeConfig } from '@/lib/runtime-config'
import {
  dataStatusQuery, deploymentsQuery, deploymentStatusQuery, executionQuery, factorsQuery,
  experimentsQuery, factorQuery, marketSessionsQuery, startOverview, strategiesQuery, strategyQuery,
} from '@/lib/page-queries'
import {
  createRootRoute,
  createRoute,
  createRouter,
  lazyRouteComponent,
  redirect,
} from '@tanstack/react-router'
import { DeploymentRoot } from '@/components/deployment-root'
import { PublicLoginPage } from '@/public-login-page'
import { RouteError, RoutePending } from '@/components/route-feedback'
import { z } from 'zod'
import { watchMarketSchema } from '@/lib/market-watch-schemas'
import { experimentSearchSchema } from '@/lib/schemas'

const reportSearch = z.object({
  run: z.string().min(1).optional(),
  variant: z.string().min(1).optional(),
  output: z.string().min(1).optional(),
  view: z.enum(['overview', 'values', 'relations', 'events']).optional(),
  stage: z.enum(['raw', 'processed', 'combined']).optional(),
  label: z.string().min(1).optional(),
  date: z
    .string()
    .regex(/^\d{4}-\d{2}-\d{2}$/)
    .optional(),
  asset: z.string().min(1).optional(),
  segment: z.enum(['all', 'training', 'validation', 'final_observation']).optional(),
})

const rootRoute = createRootRoute({ component: DeploymentRoot })
const loginRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/login',
  component: PublicLoginPage,
})
const indexRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/',
  beforeLoad: startOverview,
  component: lazyRouteComponent(() => import('@/overview-page'), 'OverviewPage'),
})
const aboutRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/about',
  component: lazyRouteComponent(() => import('@/about-page'), 'AboutPage'),
})
const docsIndexRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/docs',
  beforeLoad: () => {
    throw redirect({ to: '/docs/$slug', params: { slug: 'tldr' }, replace: true })
  },
})
const docsRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/docs/$slug',
  component: lazyRouteComponent(() => import('@/docs-page'), 'DocsPage'),
})
const strategiesRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/strategies',
  beforeLoad: () => void queryClient.prefetchQuery(strategiesQuery),
  component: lazyRouteComponent(() => import('@/strategies-page'), 'StrategiesPage'),
})
const strategyDetailRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/strategies/$strategyId',
  beforeLoad: ({ params }) => void queryClient.prefetchQuery(strategyQuery(params.strategyId)),
  component: lazyRouteComponent(() => import('@/strategy-detail-page'), 'StrategyDetailPage'),
})
const factorsRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/factors',
  beforeLoad: () => void queryClient.prefetchQuery(factorsQuery),
  component: lazyRouteComponent(() => import('@/factors-page'), 'FactorsPage'),
})
const factorDetailRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/factors/$factorId',
  beforeLoad: ({ params }) => void queryClient.prefetchQuery(factorQuery(params.factorId)),
  component: lazyRouteComponent(() => import('@/factor-detail-page'), 'FactorDetailPage'),
  validateSearch: (search: Record<string, unknown>) =>
    reportSearch.extend({ experiment: z.string().min(1).optional() }).parse(search),
})
const experimentsRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/experiments',
  component: lazyRouteComponent(() => import('@/experiments-page'), 'ExperimentsPage'),
  validateSearch: (search: Record<string, unknown>) => {
    const parsed = experimentSearchSchema.safeParse(search)
    return parsed.success ? parsed.data : {}
  },
  beforeLoad: ({ location, search }) => {
    if (!experimentSearchSchema.safeParse(location.search).success) {
      throw redirect({ to: '/experiments', search: { mode: 'backtest' }, replace: true })
    }
    void queryClient.prefetchQuery(experimentsQuery(search.mode ?? 'backtest'))
  },
})
const experimentDetailRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/experiments/$experimentId',
  beforeLoad: ({ params, search, abortController }) => {
    // 与页面模块并行。方案由实验详情确定，预测切片仍由冻结摘要选择。
    const id = params.experimentId
    void queryClient.fetchQuery(experimentQuery(id)).then(
      (experiment) => {
        if (abortController.signal.aborted || experiment.mode !== 'research') return
        const selected = selectedVariant(experiment, search)
        if (!selected?.result_run_id || (search.variant && selected.variant_key !== search.variant)) return
        const scope = factorScope(id, selected)
        const runId = selected.result_run_id
        const summary = factorSummaryQuery(runId, scope)
        if (search.output || search.stage || search.label || search.segment) {
          void queryClient.prefetchQuery(summary)
          return
        }
        void queryClient.fetchQuery(summary).then(
          (report) => {
            const selection = report.default_selection
            if (abortController.signal.aborted || !selection || selection.method !== 'cross_sectional') return
            const context = { scope, runId, selection }
            for (const method of ['prediction_series', 'prediction_groups'] as const)
              void queryClient.prefetchQuery(predictionQuery(context, method, true))
          },
          () => {
            /* 当前页显示原始摘要错误。 */
          },
        )
      },
      () => {
        /* 挂载后的同一查询显示错误并提供重试。 */
      },
    )
  },
  component: lazyRouteComponent(() => import('@/detail-pages'), 'ExperimentDetailPage'),
  validateSearch: (search: Record<string, unknown>) => reportSearch.parse(search),
})
const dataRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/data',
  beforeLoad: () => void queryClient.prefetchQuery(dataStatusQuery()),
  component: lazyRouteComponent(() => import('@/data-page'), 'DataPage'),
})
const marketWatchRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/market-watch',
  component: lazyRouteComponent(() => import('@/market-watch-page'), 'MarketWatchPage'),
  validateSearch: (search: Record<string, unknown>) =>
    z
      .object({
        market: watchMarketSchema.optional(),
        dataset: z.string().regex(/^[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}$/).optional(),
        source: z.enum(['csi', 'eastmoney', 'yahoo_finance']).optional(),
        layout: z.string().optional(),
        symbol: z.string().optional(),
      })
      .parse(search),
  beforeLoad: ({ search }) => {
    const { market, dataset, source, layout, symbol } = search
    if (market && runtimeConfig().allow_review && layout === undefined && symbol === undefined)
      void queryClient.prefetchQuery(marketSessionsQuery(market, dataset, source))
  },
})
const runRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/runs/$runId',
  component: lazyRouteComponent(() => import('@/run-page'), 'RunPage'),
})

const deploymentsRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/deployments',
  beforeLoad: ({ search }) => {
    if (!search.deployment) {
      void queryClient.prefetchQuery(deploymentsQuery(search.env))
      if (runtimeConfig().access_mode === 'workspace') void queryClient.prefetchQuery(executionQuery)
    }
  },
  component: lazyRouteComponent(() => import('@/deployments-page'), 'DeploymentsPage'),
  validateSearch: (search: Record<string, unknown>) =>
    z
      .object({ env: z.enum(['paper', 'live']).default('paper'), deployment: z.string().min(1).optional() })
      .parse(search),
})
const settingsRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/settings',
  component: lazyRouteComponent(() => import('@/settings-page'), 'SettingsPage'),
})
const deploymentDetailRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/deployments/$deploymentId',
  beforeLoad: ({ params }) => void queryClient.prefetchQuery(deploymentStatusQuery(params.deploymentId)),
  component: lazyRouteComponent(() => import('@/deployment-detail-page'), 'DeploymentDetailPage'),
})
/** 路由注册依赖真实访问范围，加载模块时不读取配置或发起页面请求。 */
export function createAppRouter() {
  const publicMode = runtimeConfig().access_mode === 'public_readonly'
  const routeTree = rootRoute.addChildren([
    ...(publicMode ? [loginRoute] : []),
    indexRoute,
    aboutRoute,
    docsIndexRoute,
    docsRoute,
    strategiesRoute,
    strategyDetailRoute,
    factorsRoute,
    factorDetailRoute,
    experimentsRoute,
    experimentDetailRoute,
    dataRoute,
    deploymentsRoute,
    deploymentDetailRoute,
    settingsRoute,
    marketWatchRoute,
    runRoute,
  ])
  return createRouter({
    routeTree,
    defaultPendingComponent: RoutePending,
    defaultErrorComponent: RouteError,
  })
}

declare module '@tanstack/react-router' {
  interface Register {
    router: ReturnType<typeof createAppRouter>
  }
}
