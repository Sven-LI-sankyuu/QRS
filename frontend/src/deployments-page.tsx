/** 模拟与实盘部署共用目录，旧详情参数仅负责跳转。 */
import { useEffect } from 'react'
import { useQuery } from '@tanstack/react-query'
import { useNavigate, useSearch } from '@tanstack/react-router'
import { DeploymentTable } from '@/components/deployment-table'
import { LoadingState, MetricStrip, PageHeader, QueryError } from '@/components/domain'
import { api } from '@/lib/api'
import { formatNumber } from '@/lib/format'
export function DeploymentsPage() {
  const search = useSearch({ from: '/deployments' })
  const navigate = useNavigate({ from: '/deployments' })
  const query = useQuery({
    queryKey: ['deployments', search.env],
    queryFn: ({ signal }) => api.deploymentInstances(signal, search.env),
    staleTime: 30000,
    refetchInterval: 30000,
  })
  useEffect(() => {
    if (search.deployment)
      void navigate({
        to: '/deployments/$deploymentId',
        params: { deploymentId: search.deployment },
        replace: true,
      })
  }, [search.deployment, navigate])
  const rows = query.data ?? []
  const currencies = new Set(rows.map((row) => row.currency))
  const equities = rows.flatMap((row) => (row.latest_equity == null ? [] : [row.latest_equity]))
  const summary = [
    { label: '部署数', value: rows.length },
    { label: '持续交易数', value: rows.filter((row) => row.lifecycle === 'active').length },
    { label: '观察正常数', value: rows.filter((row) => row.status.health.status === 'ok').length },
    {
      label: '存在故障数',
      value: rows.filter((row) => row.status.health.active_issues.length > 0).length,
    },
    ...(currencies.size === 1 && equities.length > 0
      ? [
          {
            label: `合计权益（${rows[0].currency}）`,
            value: formatNumber(equities.reduce((total, value) => total + value, 0)),
          },
        ]
      : []),
  ]
  return (
    <>
      <PageHeader title={search.env === 'live' ? '实盘交易' : '模拟交易'} />
      <QueryError error={query.error} />
      {rows.length > 0 && <MetricStrip items={summary} />}
      {query.isPending ? (
        <LoadingState>正在读取部署目录…</LoadingState>
      ) : (
        <DeploymentTable deployments={query.data ?? []} />
      )}
    </>
  )
}
