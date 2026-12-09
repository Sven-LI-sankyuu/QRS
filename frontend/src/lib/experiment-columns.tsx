/** 为实验列表和策略关联表提供同一组指标列及数值排序规则。 */
import { Checkbox } from '@/components/ui/checkbox'
import type { ColumnDef } from '@tanstack/react-table'
import { DataTableColumnHeader } from '@/components/data-table'
import { BacktestMetric, ResearchStatistics } from '@/components/experiment-metrics'
import { formatScalar, metricDefinitions } from '@/lib/format'
import type { ExperimentSummary } from '@/lib/schemas'

export const backtestMetricColumns: Array<ColumnDef<ExperimentSummary>> = [
  'total_return',
  'annual_return',
  'sharpe_ratio',
  'max_ddpercent',
].map((key) => {
  const metric = metricDefinitions.find((item) => item.key === key)!
  return {
    id: key,
    accessorFn: (row) =>
      (row.representative_variant ?? row.browser_variant)?.metrics?.[metric.key] ?? undefined,
    sortUndefined: 'last',
    header: ({ column }) => <DataTableColumnHeader column={column} title={metric.label.split('（')[0]} />,
    cell: ({ row }) => <BacktestMetric experiment={row.original} metricKey={metric.key} />,
  }
})

export const researchMetricColumns: Array<ColumnDef<ExperimentSummary>> = [
  {
    id: 'researchMetric',
    header: '统计表现 / 有效样本',
    cell: ({ row }) => <ResearchStatistics experiment={row.original} />,
  },
  {
    id: 'researchContext',
    header: '评价口径',
    cell: ({ row }) => <ResearchStatistics experiment={row.original} view="context" />,
  },
]

/** 在目录中直接区分冻结区间、标的、来源和参数；关联表可按区间年数排序。 */
export function experimentContextColumns(
  sortablePeriod = false,
): Array<ColumnDef<ExperimentSummary>> {
  return [
    {
      id: 'period',
      accessorFn: (row) =>
        (Date.parse(row.end_exclusive) - Date.parse(row.start)) / (86_400_000 * 365.25),
      enableSorting: sortablePeriod,
      header: ({ column }) => (
        <DataTableColumnHeader column={column} title="回测区间" className="justify-end" />
      ),
      cell: ({ row }) => (
        <span className="block min-w-44 text-xs text-right">
          <span className="font-mono tabular-nums">
            {row.getValue<number>('period').toFixed(2)} 年
          </span>
          <span className="block text-muted-foreground">
            {row.original.start} 至 {row.original.end_exclusive}
          </span>
          <span className="block text-muted-foreground">
            结束日不含 · {row.original.symbol_count} 个标的
            {row.original.symbols.length > 0 ? ` · ${row.original.symbols.join('、')}` : ''}
          </span>
        </span>
      ),
    },
    { accessorKey: 'source_id', header: '数据来源' },
    {
      id: 'parameters',
      header: '参数摘要',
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
              : '尚无结果，参数见冻结合同'}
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
      aria-label="选择当前页"
      checked={table.getIsAllPageRowsSelected()}
      indeterminate={table.getIsSomePageRowsSelected()}
      onCheckedChange={(checked) => table.toggleAllPageRowsSelected(Boolean(checked))}
    />
  ),
  cell: ({ row }) => (
    <Checkbox
      aria-label={`选择 ${row.original.name}`}
      disabled={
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
