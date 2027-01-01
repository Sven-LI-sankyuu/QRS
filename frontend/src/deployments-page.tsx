import { msg, useLocale } from '@/lib/i18n'
/** 模拟与实盘部署共用目录，旧详情参数仅负责跳转。 */
import { useEffect } from 'react'
import { useQuery } from '@tanstack/react-query'
import { useNavigate, useSearch } from '@tanstack/react-router'
import { DeploymentTable } from '@/components/deployment-table'
import { ExecutionAccounts } from '@/components/execution-accounts'
import { LoadingState, MetricStrip, PageHeader, QueryError } from '@/components/domain'
import { deploymentsQuery, executionQuery } from '@/lib/page-queries'
import { runtimeConfig } from '@/lib/runtime-config'
export function DeploymentsPage() {
  useLocale()
  const search = useSearch({ from: '/deployments' })
  const navigate = useNavigate({ from: '/deployments' })
  const query = useQuery(deploymentsQuery(search.env))
  const local = runtimeConfig().access_mode === 'workspace'
  const execution = useQuery({ ...executionQuery, enabled: local })
  const accounts = local ? execution.data?.accounts.filter((a) => a.environment === search.env) : undefined
  useEffect(() => {
    if (search.deployment)
      void navigate({
        to: '/deployments/$deploymentId',
        params: { deploymentId: search.deployment },
        replace: true,
      })
  }, [search.deployment, navigate])
  const rows = query.data ?? []
  const empty = query.isSuccess && !rows.length && (!local || (
    execution.isSuccess && !accounts?.length && !execution.data.unavailable
  ))
  const summary = [
    { label: msg('deployment.deployments'), value: rows.length },
    {
      label: msg('deployment.activeDeployments'),
      value: rows.filter((row) => row.lifecycle === 'active').length,
    },
    {
      label: msg('deployment.healthyObservations'),
      value: rows.filter((row) => row.status.health.status === 'ok').length,
    },
    {
      label: msg('deployment.degradedObservations'),
      value: rows.filter((row) => row.status.health.active_issues.length > 0).length,
    },
  ]
  return (
    <>
      <PageHeader title={search.env === 'live' ? msg('terms.liveTrading') : msg('terms.paperTrading')} />
      {local && <ExecutionAccounts accounts={accounts} query={execution} />}
      <QueryError error={query.error} />
      {rows.length > 0 && <MetricStrip items={summary} />}
      {query.isPending ? (
        <LoadingState>{msg('deployment.loadingDeployments')}</LoadingState>
      ) : rows.length || empty ? <DeploymentTable deployments={rows} /> : null}
    </>
  )
}
