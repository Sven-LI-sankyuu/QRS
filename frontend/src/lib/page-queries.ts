/** 路由和页面共用首屏请求。路由只启动读取，页面逐块消费，重试和中止沿用同一查询。 */
import { useEffect, useState } from 'react'
import { queryOptions } from '@tanstack/react-query'
import { api, queryClient } from './api'
import { runtimeConfig } from './runtime-config'
import type { WatchMarket } from './market-watch-schemas'

export const overviewQuery = queryOptions({
  queryKey: ['overview'],
  queryFn: ({ signal }) => api.overview(AbortSignal.any([signal, AbortSignal.timeout(30_000)])),
  staleTime: 30_000,
})

export const overviewSummaryQuery = queryOptions({
  queryKey: ['overview-summary'],
  queryFn: ({ signal }) => api.overview(signal, true),
  retry: false,
  staleTime: 30_000,
})

export function startOverview() {
  if (runtimeConfig().allow_writes && !queryClient.getQueryData(overviewQuery.queryKey))
    void queryClient.prefetchQuery(overviewSummaryQuery)
  void queryClient.prefetchQuery(overviewQuery)
}

export const strategiesQuery = queryOptions({
  queryKey: ['strategies'],
  queryFn: ({ signal }) => api.strategies(signal),
  staleTime: 300_000,
})

export const factorsQuery = queryOptions({
  queryKey: ['factors'],
  queryFn: ({ signal }) => api.factors(signal),
  staleTime: 300_000,
})

export const strategyQuery = (id: string) => queryOptions({
  queryKey: ['strategy', id],
  queryFn: ({ signal }) => api.strategy(id, signal),
  staleTime: 300_000,
})

export const factorQuery = (id: string) => queryOptions({
  queryKey: ['factor', id],
  queryFn: ({ signal }) => api.factor(id, signal),
  staleTime: 300_000,
})

export function experimentsQuery(mode: 'research' | 'backtest', filters: Record<string, string | number> = {}) {
  const params = {
    offset: 0, limit: 20, q: '', group: '', tag: '', start: '', end_exclusive: '',
    sort_by: 'created_at', sort_desc: 'true', ...filters,
  }
  return queryOptions({
    queryKey: ['experiments', mode, params],
    queryFn: ({ signal }) => api.experiments(signal, mode, params),
    staleTime: 60_000,
  })
}

export const dataStatusQuery = () => queryOptions({
  queryKey: ['data-status', runtimeConfig().access_mode],
  queryFn: ({ signal }) => api.dataStatus(signal),
  staleTime: 60_000,
})

export const executionQuery = queryOptions({
  queryKey: ['execution'],
  queryFn: ({ signal }) => api.execution(signal),
  staleTime: 3_000,
  refetchInterval: 5_000,
})

export const deploymentsQuery = (env: 'paper' | 'live') => queryOptions({
  queryKey: ['deployments', env],
  queryFn: ({ signal }) => api.deploymentInstances(signal, env),
  staleTime: 30_000,
})

export const deploymentStatusQuery = (id: string) => queryOptions({
  queryKey: ['deployment-status', id],
  queryFn: ({ signal }) => api.deploymentStatus(id, signal),
  staleTime: 5_000,
})

export const marketSessionsQuery = (market: WatchMarket, dataset?: string, source?: string) => queryOptions({
  queryKey: ['market-sessions', market, dataset, source],
  queryFn: ({ signal }) => api.marketSessions(market, signal, { dataset, source }),
  staleTime: 60_000,
})

/** 首屏绘制后再启动大历史查询。快速切走时连请求都不发，避免服务端留下无消费者的计算。 */
export function useAfterFirstPaint() {
  const [ready, setReady] = useState(false)
  useEffect(() => {
    let frame = requestAnimationFrame(() => {
      frame = requestAnimationFrame(() => setReady(true))
    })
    return () => cancelAnimationFrame(frame)
  }, [])
  return ready
}
