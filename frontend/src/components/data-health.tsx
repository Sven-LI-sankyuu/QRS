import { msg, useLocale } from '@/lib/i18n'
/** 复用只读诊断，展示调度依赖、供应商配置状态与脱敏代理档案。 */
import { useQuery } from '@tanstack/react-query'
import { DataTable } from '@/components/data-table'
import { DescriptionTable, QueryError, Section } from '@/components/domain'
import { api } from '@/lib/api'

export function DataHealth() {
  useLocale()
  const query = useQuery({
    queryKey: ['data-health'],
    queryFn: ({ signal }) => api.dataHealth(signal),
    refetchInterval: 30_000,
  })
  const value = query.data
  return (
    <>
      <QueryError error={query.error} />
      {value && (
        <>
          <Section title={msg('data.dataAndNetworkHealth')}>
            <DescriptionTable
              columns={2}
              rows={[
                [
                  msg('data.dataDiagnostics'),
                  value.status === 'ok' ? msg('terms.passed') : msg('data.checkRequired'),
                ],
                [
                  msg('data.schedulerHeartbeat'),
                  value.scheduler.healthy ? msg('common.healthy') : msg('data.unconfirmed'),
                ],
                [msg('data.proxyProfile'), value.network_proxies.status],
                [msg('data.issue'), value.issues.map((row) => row.code).join('、') || msg('common.none')],
              ]}
            />
            <DataTable
              columns={[
                { accessorKey: 'name', header: msg('data.proxyProfile') },
                { accessorKey: 'mode', header: msg('data.management') },
                {
                  accessorKey: 'connected',
                  header: msg('data.connection'),
                  cell: ({ row }) =>
                    row.original.connected == null
                      ? msg('data.notChecked')
                      : row.original.connected
                        ? msg('data.reachable')
                        : msg('data.unreachable'),
                },
                {
                  accessorKey: 'providers',
                  header: msg('data.provider'),
                  cell: ({ row }) => row.original.providers.join('、'),
                },
              ]}
              data={value.network_proxies.profiles}
            />
          </Section>
          <Section title={msg('data.pendingDependencies')}>
            <DataTable
              columns={[
                { accessorKey: 'pipeline_id', header: msg('data.pipeline') },
                { accessorKey: 'target_date', header: msg('data.targetDate') },
                {
                  accessorKey: 'state',
                  header: msg('common.status'),
                  cell: () => msg('data.waitingForUpstreamDependencies'),
                },
                {
                  accessorKey: 'missing',
                  header: msg('data.pendingFeed'),
                  cell: ({ row }) => row.original.missing.join('、'),
                },
              ]}
              data={value.waiting_dependencies}
              emptyText={msg('data.noPendingDependencies')}
            />
          </Section>
        </>
      )}
    </>
  )
}
