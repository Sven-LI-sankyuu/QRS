import { msg, useLocale } from '@/lib/i18n'
/** 部署目录和策略关联部署共享同一张表、筛选器和详情入口。 */
import { Link, useNavigate } from '@tanstack/react-router'
import type { ColumnDef } from '@tanstack/react-table'
import { DataTable, DataTableColumnHeader } from '@/components/data-table'
import { Badge } from '@/components/ui/badge'
import { formatDate, formatNumber, humanLabel } from '@/lib/format'
import { gateLabels, healthLabels, lifecycleLabels } from '@/lib/deployment-labels'
import type { DeploymentSummary } from '@/lib/deployment-schemas'

/** 用紧凑日期展示列表，悬停保留完整来源时刻。 */
function DeploymentDate({ value }: { value: string | null }) {
  return value ? (
    <time dateTime={value} title={value} className="font-mono tabular-nums">
      {formatDate(value)}
    </time>
  ) : (
    '—'
  )
}

const columns: ColumnDef<DeploymentSummary>[] = [
  {
    accessorKey: 'name',
    header: () => msg('terms.deployment'),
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
    header: () => msg('common.strategy'),
    cell: ({ row }) =>
      row.original.strategy_id ? (
        <Link
          className="block max-w-36 whitespace-normal"
          to="/strategies/$strategyId"
          params={{ strategyId: row.original.strategy_id }}
        >
          {row.original.strategy_name}
        </Link>
      ) : (
        <span>{msg('common.accountMonitoring')}</span>
      ),
    filterFn: (row, id, values: string[]) => values.includes(row.getValue(id)),
  },
  {
    accessorKey: 'venue_kind',
    header: () => msg('deployment.executionVenueAccount'),
    cell: ({ row }) => (
      <span className="block whitespace-nowrap">
        {humanLabel(row.original.venue_kind)}
        <code className="block">{String(row.original.account.account_digest ?? '').slice(0, 8) || '—'}</code>
      </span>
    ),
    filterFn: (row, id, values: string[]) => values.includes(row.getValue(id)),
  },
  {
    accessorKey: 'lifecycle',
    header: () => msg('deployment.lifecycle'),
    cell: ({ row }) => <Badge variant="secondary">{lifecycleLabels[row.original.lifecycle]}</Badge>,
    filterFn: (row, id, values: string[]) => values.includes(row.getValue(id)),
  },
  {
    id: 'gate',
    accessorFn: (row) => row.status.execution_gate.state,
    header: () => msg('deployment.orderPermissions'),
    cell: ({ row }) => gateLabels[row.original.status.execution_gate.state],
  },
  {
    id: 'health',
    accessorFn: (row) => row.status.health.status,
    header: () => msg('deployment.monitoringHealth'),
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
        <DataTableColumnHeader column={column} title={msg('terms.accountEquity')} />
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
    header: () => <div className="text-right">{msg('terms.cumulativeReturn')}</div>,
    cell: ({ row }) =>
      (!row.original.return_verified && row.original.return_status !== 'partial') ||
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
            {row.original.return_session_date ?? msg('common.returnsUnverified')}
          </span>
        </div>
      ),
  },
  {
    accessorKey: 'latest_fact_at',
    header: () => msg('common.latestRecord'),
    cell: ({ row }) => <DeploymentDate value={row.original.latest_fact_at} />,
  },
  {
    accessorKey: 'started_at',
    header: ({ column }) => <DataTableColumnHeader column={column} title={msg('common.start')} />,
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
  useLocale()
  const navigate = useNavigate()
  const filters = [
    {
      columnId: 'strategy_name',
      title: msg('terms.strategy'),
      options: [...new Set(deployments.map((row) => row.strategy_name))]
        .sort()
        .map((value) => ({ value, label: value })),
    },
    {
      columnId: 'lifecycle',
      title: msg('deployment.lifecycle'),
      options: [...new Set(deployments.map((row) => row.lifecycle))].map((value) => ({
        value,
        label: lifecycleLabels[value],
      })),
    },
    {
      columnId: 'health',
      title: msg('deployment.health'),
      options: [...new Set(deployments.map((row) => row.status.health.status))].map((value) => ({
        value,
        label: healthLabels[value],
      })),
    },
    {
      columnId: 'venue_kind',
      title: msg('deployment.executionVenue'),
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
          ? columns.filter((column) => !('accessorKey' in column && column.accessorKey === 'strategy_name'))
          : columns
      }
      data={deployments}
      filters={hideStrategyColumn ? filters.filter((filter) => filter.columnId !== 'strategy_name') : filters}
      getRowId={(row) => row.deployment_id}
      emptyText={msg('deployment.noDeploymentsInThisEnvironment')}
      initialSorting={[{ id: 'started_at', desc: true }]}
      initialColumnVisibility={{ started_at: false }}
      onRowClick={(row) => {
        void navigate({
          to: '/deployments/$deploymentId',
          params: { deploymentId: row.deployment_id },
        })
      }}
    />
  )
}
