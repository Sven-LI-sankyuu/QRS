/** 复用只读诊断，展示调度依赖、供应商配置状态与脱敏代理档案。 */
import { useQuery } from '@tanstack/react-query'
import { DataTable } from '@/components/data-table'
import { DescriptionTable, QueryError, Section } from '@/components/domain'
import { api } from '@/lib/api'

export function DataHealth() {
  const query = useQuery({
    queryKey: ['data-health'], queryFn: ({ signal }) => api.dataHealth(signal),
    refetchInterval: 30_000,
  })
  const value = query.data
  return <>
    <QueryError error={query.error} />
    {value && <>
      <Section title="数据与网络健康">
        <DescriptionTable columns={2} rows={[
          ['数据诊断', value.status === 'ok' ? '通过' : '需要检查'],
          ['调度心跳', value.scheduler.healthy ? '正常' : '未确认'],
          ['代理档案', value.network_proxies.status],
          ['问题', value.issues.map((row) => row.code).join('、') || '无'],
        ]} />
        <DataTable columns={[
          { accessorKey: 'name', header: '代理档案' },
          { accessorKey: 'mode', header: '管理方式' },
          { accessorKey: 'connected', header: '连接状态', cell: ({ row }) =>
            row.original.connected == null ? '未探测' : row.original.connected ? '可连接' : '不可连接' },
          { accessorKey: 'providers', header: '供应商', cell: ({ row }) => row.original.providers.join('、') },
        ]} data={value.network_proxies.profiles} />
      </Section>
      <Section title="调度依赖等待">
        <DataTable columns={[
          { accessorKey: 'pipeline_id', header: '流水线' },
          { accessorKey: 'target_date', header: '目标日期' },
          { accessorKey: 'state', header: '状态', cell: () => '等待上游依赖' },
          { accessorKey: 'missing', header: '等待的数据源', cell: ({ row }) => row.original.missing.join('、') },
        ]} data={value.waiting_dependencies} emptyText="暂无依赖等待" />
      </Section>
    </>}
  </>
}
