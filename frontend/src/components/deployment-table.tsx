/** 部署目录和策略关联部署共享同一张表、筛选器和详情入口。 */
import { Link, useNavigate } from '@tanstack/react-router'
import type { ColumnDef } from '@tanstack/react-table'
import { DataTable, DataTableColumnHeader } from '@/components/data-table'
import { Badge } from '@/components/ui/badge'
import { formatNumber, humanLabel } from '@/lib/format'
import { gateLabels, healthLabels, lifecycleLabels } from '@/lib/deployment-labels'
import type { DeploymentSummary } from '@/lib/deployment-schemas'

const dateFormatter = new Intl.DateTimeFormat('zh-CN', {
  year: 'numeric',
  month: '2-digit',
  day: '2-digit',
})

/** 用紧凑日期展示列表，悬停保留完整来源时刻。 */
function DeploymentDate({ value }: { value: string | null }) {
  return value ? (
    <time dateTime={value} title={value} className="font-mono tabular-nums">
      {dateFormatter.format(new Date(value)).replaceAll('/', '-')}
    </time>
  ) : (
    '—'
  )
}

const columns: ColumnDef<DeploymentSummary>[] = [
  {
    accessorKey: 'name',
    header: '部署',
    cell: ({ row }) => (
      <Link
        className="block max-w-36 whitespace-normal font-medium hover:underline"
        to="/deployments/$deploymentId"
        params={{ deploymentId: row.original.deployment_id }}
      >
        {row.original.name}
      </Link>
    ),
  },
  {
    accessorKey: 'strategy_name',
    header: '所属策略',
    cell: ({ row }) => (
      row.original.strategy_id ? <Link
        className="block max-w-36 whitespace-normal"
        to="/strategies/$strategyId"
        params={{ strategyId: row.original.strategy_id }}
      >
        {row.original.strategy_name}
      </Link> : <span>账户观察</span>
    ),
    filterFn: (row, id, values: string[]) => values.includes(row.getValue(id)),
  },
  {
    accessorKey: 'venue_kind',
    header: '执行端／账户',
    cell: ({ row }) => (
      <span title={String(row.original.account.account_digest ?? "")} className="block whitespace-nowrap">
        {humanLabel(row.original.venue_kind)}
        <code className="block">{String(row.original.account.account_digest ?? "").slice(0, 8) || "—"}</code>
      </span>
    ),
    filterFn: (row, id, values: string[]) => values.includes(row.getValue(id)),
  },
  {
    accessorKey: 'broker_kind',
    header: '券商适配器',
    cell: ({ row }) => <Badge variant="outline">{row.original.broker_kind ?? '历史未记录'}</Badge>,
  },
  {
    accessorKey: 'environment', header: '账户模式',
    cell: ({ row }) => row.original.environment === 'paper' ? '模拟账户' : '实盘账户',
  },
  {
    id: 'account',
    accessorFn: (row) => String(row.account.account_digest ?? ""),
    header: '账户摘要',
    cell: ({ row }) => (
      <code title={String(row.original.account.account_digest ?? "")}>
        {String(row.original.account.account_digest ?? "").slice(0, 8) || "—"}
      </code>
    ),
  },
  {
    accessorKey: 'lifecycle',
    header: '生命周期',
    cell: ({ row }) => <Badge variant="secondary">{lifecycleLabels[row.original.lifecycle]}</Badge>,
    filterFn: (row, id, values: string[]) => values.includes(row.getValue(id)),
  },
  {
    id: 'gate',
    accessorFn: (row) => row.status.execution_gate.state,
    header: '下单门禁',
    cell: ({ row }) => gateLabels[row.original.status.execution_gate.state],
  },
  {
    id: 'health',
    accessorFn: (row) => row.status.health.status,
    header: '观察健康',
    cell: ({ row }) => (
      <Badge variant={row.original.status.health.status === 'ok' ? 'secondary' : 'destructive'}>
        {healthLabels[row.original.status.health.status]}
      </Badge>
    ),
    filterFn: (row, id, values: string[]) => values.includes(row.getValue(id)),
  },
  {
    accessorKey: 'latest_equity',
    header: ({ column }) => (
      <div className="flex justify-end">
        <DataTableColumnHeader column={column} title="账户权益" />
      </div>
    ),
    cell: ({ row }) => (
      <div className="text-right font-mono tabular-nums">
        {row.original.latest_equity == null
          ? '—'
          : `${formatNumber(row.original.latest_equity)} ${row.original.currency}`}
      </div>
    ),
  },
  {
    accessorKey: 'change_percent',
    header: () => <div className="text-right">收益／净资产变化</div>,
    cell: ({ row }) =>
      row.original.change_percent == null ? (
        <div className="text-right">—</div>
      ) : (
        <div
          className={`text-right font-mono tabular-nums ${
            row.original.change_percent > 0
              ? 'text-market-up'
              : row.original.change_percent < 0
                ? 'text-market-down'
                : ''
          }`}
        >
          {row.original.change_percent > 0 ? '+' : ''}
          {formatNumber(row.original.change_percent)}%
          <span className="block text-xs text-muted-foreground">
            {row.original.return_verified ? '累计收益率' : '净资产变化率'}
          </span>
        </div>
      ),
  },
  {
    accessorKey: 'latest_fact_at',
    header: '最新事实',
    cell: ({ row }) => <DeploymentDate value={row.original.latest_fact_at} />,
  },
  {
    accessorKey: 'started_at',
    header: ({ column }) => <DataTableColumnHeader column={column} title="业务起点" />,
    cell: ({ row }) => <DeploymentDate value={row.original.started_at} />,
  },
]

export function DeploymentTable({
  deployments,
  hideStrategyColumn = false,
}: {
  deployments: DeploymentSummary[]
  hideStrategyColumn?: boolean
}) {
  const navigate = useNavigate()
  const filters = [
    {
      columnId: 'strategy_name',
      title: '策略',
      options: [...new Set(deployments.map((row) => row.strategy_name))]
        .sort()
        .map((value) => ({ value, label: value })),
    },
    {
      columnId: 'lifecycle',
      title: '生命周期',
      options: [...new Set(deployments.map((row) => row.lifecycle))].map((value) => ({
        value,
        label: lifecycleLabels[value],
      })),
    },
    {
      columnId: 'health',
      title: '健康状态',
      options: [...new Set(deployments.map((row) => row.status.health.status))].map((value) => ({
        value,
        label: healthLabels[value],
      })),
    },
    {
      columnId: 'venue_kind',
      title: '执行端',
      options: [...new Set(deployments.map((row) => row.venue_kind))].map((value) => ({
        value,
        label: humanLabel(value),
      })),
    },
  ]
  return (
    <DataTable
      columns={
        hideStrategyColumn
          ? columns.filter(
              (column) => !('accessorKey' in column && column.accessorKey === 'strategy_name'),
            )
          : columns
      }
      data={deployments}
      filters={
        hideStrategyColumn
          ? filters.filter((filter) => filter.columnId !== 'strategy_name')
          : filters
      }
      getRowId={(row) => row.deployment_id}
      emptyText="该环境暂无部署。"
      initialSorting={[{ id: 'started_at', desc: true }]}
      initialColumnVisibility={{ account: false, started_at: false }}
      onRowClick={(row) => {
        void navigate({
          to: '/deployments/$deploymentId',
          params: { deploymentId: row.deployment_id },
        })
      }}
    />
  )
}
