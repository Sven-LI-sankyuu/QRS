import { msg } from '@/lib/i18n'
/** 为实验列表和策略关联表提供同一组指标列及数值排序规则。 */
import { Checkbox } from '@/components/ui/checkbox'
import type { ColumnDef } from '@tanstack/react-table'
import { DataTableColumnHeader } from '@/components/data-table'
import { BacktestMetric, ResearchStatistics } from '@/components/experiment-metrics'
import { displayMetrics, formatScalar, metricDefinitions } from '@/lib/format'
import type { ExperimentSummary } from '@/lib/schemas'

export const backtestMetricColumns: Array<ColumnDef<ExperimentSummary>> = [
  'total_return',
  'annual_return',
  'sharpe_ratio',
  'max_ddpercent',
  'native_sharpe_ratio',
].map((key) => {
  const metric = metricDefinitions.find((item) => item.key === key)!
  return {
    id: key,
    accessorFn: (row) =>
      displayMetrics((row.representative_variant ?? row.browser_variant)?.metrics)?.[metric.key] ?? undefined,
    sortUndefined: 'last',
    header: ({ column }) => (
      <DataTableColumnHeader
        column={column}
        title={metric.short ?? metric.label}
        description={metric.label}
      />
    ),
    cell: ({ row }) => <BacktestMetric experiment={row.original} metricKey={metric.key} />,
  }
})

export const researchMetricColumns: Array<ColumnDef<ExperimentSummary>> = [
  {
    id: 'researchMetric',
    header: () => msg('experiment.statisticsValidSamples'),
    cell: ({ row }) => <ResearchStatistics experiment={row.original} />,
  },
  {
    id: 'researchContext',
    header: () => msg('experiment.evaluationBasis'),
    cell: ({ row }) => <ResearchStatistics experiment={row.original} view="context" />,
  },
]

/** 在目录中直接区分冻结区间、标的、来源和参数；关联表可按区间年数排序。 */
export function experimentContextColumns(sortablePeriod = false): Array<ColumnDef<ExperimentSummary>> {
  return [
    {
      id: 'period',
      accessorFn: (row) => (Date.parse(row.end_exclusive) - Date.parse(row.start)) / (86_400_000 * 365.25),
      enableSorting: sortablePeriod,
      header: ({ column }) => (
        <DataTableColumnHeader column={column} title={msg('common.backtestPeriod')} className="justify-end" />
      ),
      cell: ({ row }) => (
        <span className="block min-w-44 text-xs text-right">
          <span className="font-mono tabular-nums">
            {row.getValue<number>('period').toFixed(2)} {msg('experiment.yr')}
          </span>
          <span className="block text-muted-foreground">
            {msg('experiment.to', { v0: row.original.start, v1: row.original.end_exclusive })}
          </span>
          <span className="block text-muted-foreground">
            {msg('experiment.endExclusiveInstruments', {
              v0: row.original.symbol_count,
              v1: row.original.symbols.length > 0 ? ` · ${row.original.symbols.join('、')}` : '',
            })}
          </span>
        </span>
      ),
    },
    { accessorKey: 'source_id', header: msg('experiment.dataSource') },
    {
      id: 'parameters',
      header: msg('experiment.parameterSummary'),
      cell: ({ row }) => {
        const parameters = Object.keys(row.original.parameters_summary).length
          ? row.original.parameters_summary
          : (row.original.representative_variant ?? row.original.browser_variant)?.parameters
        return (
          <span
            className="line-clamp-2 max-w-64 whitespace-normal text-xs"
            title={JSON.stringify(parameters)}
          >
            {parameters
              ? Object.entries(parameters)
                  .slice(0, 4)
                  .map(([key, value]) => `${key}=${formatScalar(value)}`)
                  .join(' · ')
              : msg('experiment.noResultSeeFrozenParameters')}
          </span>
        )
      },
    },
  ]
}

/** 全局目录与策略详情共用成功结果的多选条件。 */
export const experimentCompareColumn: ColumnDef<ExperimentSummary> = {
  id: 'select',
  header: ({ table }) => (
    <Checkbox
      aria-label={msg('experiment.selectPage')}
      checked={table.getIsAllPageRowsSelected()}
      indeterminate={table.getIsSomePageRowsSelected()}
      onCheckedChange={(checked) => table.toggleAllPageRowsSelected(Boolean(checked))}
    />
  ),
  cell: ({ row }) => (
    <Checkbox
      aria-label={msg('experiment.select', { v0: row.original.name })}
      disabled={
        !row.getCanSelect() ||
        row.original.integrity_status !== 'ok' ||
        !(row.original.representative_variant ?? row.original.browser_variant)
      }
      checked={row.getIsSelected()}
      onCheckedChange={(checked) => row.toggleSelected(Boolean(checked))}
      onClick={(event) => event.stopPropagation()}
    />
  ),
  enableSorting: false,
  enableHiding: false,
}
