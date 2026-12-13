import { msg, useLocale } from '@/lib/i18n'
/** 策略和因子共用关联实验目录与原地对比。 */
import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Link } from '@tanstack/react-router'
import type { ColumnDef, RowSelectionState } from '@tanstack/react-table'
import { DataTable, DataTableColumnHeader } from '@/components/data-table'
import { ExperimentSelection } from '@/components/experiment-metrics'
import {
  experimentCompareColumn,
  backtestMetricColumns,
  experimentContextColumns,
  researchMetricColumns,
} from '@/lib/experiment-columns'
import { LoadingState, StatusBadge, QueryError } from '@/components/domain'
import { ComparisonView } from '@/experiments-page'
import { api } from '@/lib/api'
import { formatDate, humanLabel } from '@/lib/format'
import type { ExperimentSummary } from '@/lib/schemas'

const periodDateFields = [
  {
    id: 'backtest_start',
    key: 'start',
    get title() {
      return msg('common.backtestStart')
    },
  },
  {
    id: 'backtest_end',
    key: 'end_exclusive',
    get title() {
      return msg('common.backtestEnd')
    },
  },
] as const

/** 按实验模式组合关联表，保持身份、状态、表现与参数的阅读顺序。 */
function experimentColumns(
  mode: 'backtest' | 'research',
  historical = true,
): Array<ColumnDef<ExperimentSummary>> {
  return [
    {
      accessorKey: 'name',
      header: ({ column }) => <DataTableColumnHeader column={column} title={msg('terms.experiment')} />,
      cell: ({ row }) => (
        <div className="min-w-56 max-w-xl whitespace-normal">
          <Link
            className="font-medium hover:underline"
            to="/experiments/$experimentId"
            params={{ experimentId: row.original.experiment_id }}
          >
            {row.original.name}
          </Link>
          <div className="mt-1 line-clamp-2 text-xs text-muted-foreground">{row.original.hypothesis}</div>
        </div>
      ),
    },
    {
      accessorKey: 'status',
      header: msg('common.status'),
      cell: ({ row }) => <StatusBadge status={row.original.status} />,
      filterFn: (row, id, values: string[]) => values.includes(row.getValue<string>(id)),
    },
    ...(mode === 'backtest' ? backtestMetricColumns : researchMetricColumns),
    ...experimentContextColumns(true),
    ...periodDateFields.map(
      ({ id, key, title }): ColumnDef<ExperimentSummary> => ({
        id,
        accessorFn: (row) => row[key],
        header: ({ column }) => <DataTableColumnHeader column={column} title={title} />,
        cell: ({ row }) => <span className="font-mono tabular-nums">{row.original[key]}</span>,
        filterFn: (row, columnId, values: string[]) => values.includes(row.getValue<string>(columnId)),
      }),
    ),
    ...(historical
      ? [
          {
            id: 'selection',
            header: msg('experiment.selectStatus'),
            cell: ({ row }: { row: { original: ExperimentSummary } }) => (
              <ExperimentSelection experiment={row.original} />
            ),
          },
        ]
      : []),
    {
      accessorKey: 'variant_count',
      header: msg('experiment.parameterSet'),
      cell: ({ row }) => `${row.original.completed_variant_count}/${row.original.variant_count}`,
    },
    {
      accessorKey: 'created_at',
      header: ({ column }) => <DataTableColumnHeader column={column} title={msg('experiment.created')} />,
      cell: ({ row }) => formatDate(row.original.created_at),
    },
  ]
}

/** 同一策略、同一实验类别在原页面选择与比较，最多八项。 */
export function AssociatedExperiments({
  mode,
  experiments,
}: {
  mode: 'backtest' | 'research'
  experiments: ExperimentSummary[]
}) {
  useLocale()
  const [selection, setSelection] = useState<RowSelectionState>({})
  const selected = Object.keys(selection).filter((id) => selection[id])
  const comparison = useQuery({
    queryKey: ['comparison', selected],
    queryFn: ({ signal }) => api.comparison(selected, signal),
    enabled: selected.length > 0,
    staleTime: Number.POSITIVE_INFINITY,
  })
  return (
    <div className="space-y-6">
      <DataTable
        columns={[
          experimentCompareColumn,
          ...experimentColumns(
            mode,
            experiments.some((row) => row.variant_count > 1),
          ),
        ]}
        data={experiments}
        filters={[
          {
            columnId: 'status',
            title: msg('common.status'),
            options: [...new Set(experiments.map((row) => row.status))]
              .sort()
              .map((value) => ({ value, label: humanLabel(value) })),
          },
          ...periodDateFields.map(({ id, key, title }) => ({
            columnId: id,
            title,
            options: [...new Set(experiments.map((row) => row[key]))]
              .sort()
              .map((value) => ({ value, label: value })),
          })),
        ]}
        initialColumnVisibility={{ backtest_start: false, backtest_end: false }}
        searchPlaceholder={msg('experiment.searchRelatedExperiments')}
        getRowId={(row) => row.experiment_id}
        rowSelection={selection}
        onRowSelectionChange={(next) => setSelection(Object.fromEntries(Object.entries(next).slice(-8)))}
        canSelectRow={(row) =>
          row.integrity_status === 'ok' && Boolean(row.representative_variant ?? row.browser_variant)
        }
        initialSorting={[{ id: 'created_at', desc: true }]}
      />
      {selected.length > 0 && (
        <div className="space-y-4">
          <h3 className="text-sm font-medium">
            {msg('experiment.compareResults8', { v0: selected.length })}
          </h3>
          {comparison.data ? (
            <ComparisonView comparison={comparison.data} />
          ) : (
            <LoadingState>{msg('experiment.loadingComparison')}</LoadingState>
          )}
          <QueryError error={comparison.error as Error | null} />
        </div>
      )}
    </div>
  )
}
