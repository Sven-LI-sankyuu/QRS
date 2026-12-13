import { msg, useLocale } from '@/lib/i18n'
/** 多因子成绩单按验证排序相关强度排列，单因子并列展示样本段。 */
import { useState } from 'react'
import { Input } from '@/components/ui/input'
import type { ColumnDef } from '@tanstack/react-table'
import { DataTable, DataTableColumnHeader } from '@/components/data-table'
import { ChartChoice } from '@/components/chart-choice'
import { Badge } from '@/components/ui/badge'
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table'
import {
  factorName,
  segmentLabels,
  type DeclaredFactorReport,
  type FactorScore,
  type FactorSelection,
} from '@/lib/factor-report'
import { formatNumber, formatPercent } from '@/lib/format'
import { marketMetricClass } from '@/lib/market-colors'

function scoreCell(row: FactorScore | undefined, key: keyof FactorScore, percent = false) {
  const value = row?.[key]
  return (
    <span title={row?.reasons[key]} className={marketMetricClass(key, value)}>
      {percent
        ? formatPercent(typeof value === 'number' ? value * 100 : null)
        : formatNumber(
            typeof value === 'number' ? value : null,
            ['period_count', 'event_count', 'trigger_count'].includes(key) ? 0 : 4,
          )}
    </span>
  )
}

export function FactorScoreboard({
  report,
  rows,
  selection,
  onSelect,
}: {
  report: DeclaredFactorReport
  rows: FactorScore[]
  selection: FactorSelection
  onSelect: (output: string) => void
}) {
  useLocale()
  const [strength, setStrength] = useState(true)
  const [minimum, setMinimum] = useState('')
  const [coverage, setCoverage] = useState('')
  const relevant = rows.filter(
    (row) => row.label_key === selection.label_key && row.method === selection.method,
  )
  if (report.output_keys.length === 1) {
    const currentStage = relevant.filter((row) => row.stage === selection.stage)
    const segments = ['training', 'validation', 'final_observation', 'all'].filter((segment) =>
      currentStage.some((row) => row.segment === segment),
    )
    const metrics: Array<[keyof FactorScore, string, boolean?]> = [
      ['mean_rank_ic', msg('terms.rankInformationCoefficientRankIc')],
      ['rank_icir', msg('factor.rankInformationCoefficientInformationRatioRankIcir')],
      ['mean_ic', msg('factor.linearInformationCoefficientIc')],
      ['icir', msg('factor.icInformationRatioIcir')],
      ['rank_ic_win_rate', msg('factor.rankIcDirectionalConsistency'), true],
      ['top_minus_bottom_return', msg('terms.topBottomSpread'), true],
      ['value_coverage', msg('terms.validCoverage'), true],
      ['period_count', msg('factor.validPeriods')],
    ]
    if (selection.method === 'event_path') {
      metrics.splice(
        0,
        metrics.length,
        ['event_count', msg('factor.maturedEvents')],
        ['trigger_count', msg('factor.triggerCount')],
        ['mean_forward_return', msg('factor.meanEventReturn'), true],
        ['median_forward_return', msg('factor.medianEventReturn'), true],
        ['mean_excess_return', msg('factor.excessOverUnconditionalMean'), true],
        ['positive_return_fraction', msg('factor.positiveReturnShare'), true],
        ['value_coverage', msg('terms.validCoverage'), true],
      )
    }
    return (
      <div className="border" aria-label={msg('factor.segmentComparison')}>
        <Table>
          <TableHeader>
            <TableRow>
              <TableHead>{msg('common.metric')}</TableHead>
              {segments.map((segment) => (
                <TableHead className="text-right" key={segment}>
                  {segmentLabels[segment]}
                </TableHead>
              ))}
            </TableRow>
          </TableHeader>
          <TableBody>
            {metrics.map(([key, label, percent]) => (
              <TableRow key={key}>
                <TableCell>{label}</TableCell>
                {segments.map((segment) => (
                  <TableCell className="text-right font-mono tabular-nums" key={segment}>
                    {scoreCell(
                      currentStage.find((row) => row.segment === segment),
                      key,
                      percent,
                    )}
                  </TableCell>
                ))}
              </TableRow>
            ))}
          </TableBody>
        </Table>
      </div>
    )
  }
  const segment = selection.segment
  const data = report.output_keys.flatMap((output) => {
    const available = relevant.filter((row) => row.output_key === output && row.segment === segment)
    const row = available.find((item) => item.stage === selection.stage)
    return row
      ? [
          {
            ...row,
            name: factorName(report, row.output_key),
            strength: row.mean_rank_ic == null ? undefined : Math.abs(row.mean_rank_ic),
            training: relevant.find(
              (item) =>
                item.output_key === row.output_key && item.stage === row.stage && item.segment === 'training',
            ),
          },
        ]
      : []
  })
  const tools = data.length > 10
  type Row = (typeof data)[number]
  const metricColumn = (key: keyof FactorScore, title: string, percent = false): ColumnDef<Row> => ({
    id: key,
    accessorFn: (row) => row[key] ?? undefined,
    sortUndefined: 'last',
    header: ({ column }) => <DataTableColumnHeader className="justify-end" column={column} title={title} />,
    cell: ({ row }) => (
      <div className="text-right font-mono tabular-nums">{scoreCell(row.original, key, percent)}</div>
    ),
  })
  const columns: Array<ColumnDef<Row>> = [
    {
      accessorKey: 'name',
      header: msg('terms.factor'),
      cell: ({ row }) => (
        <div className="flex items-center gap-2" title={row.original.name}>
          <span
            className={
              'block truncate ' +
              (row.original.output_key === selection.output_key ? 'font-semibold text-primary' : '')
            }
          >
            {row.original.name.endsWith(' · ' + row.original.output_key) ? (
              <>
                <span className="hidden sm:inline">
                  {row.original.name.slice(0, -row.original.output_key.length)}
                </span>
                {row.original.output_key}
              </>
            ) : (
              row.original.name
            )}
          </span>
          {row.original.output_key === selection.output_key && (
            <Badge variant="secondary">{msg('factor.current')}</Badge>
          )}
        </div>
      ),
    },
    {
      ...metricColumn('mean_rank_ic', 'Rank IC'),
      id: 'mean_rank_ic',
      accessorFn: (row) => (strength ? row.strength : (row.mean_rank_ic ?? undefined)),
      header: ({ column }) => (
        <div className="flex items-center justify-end gap-1">
          <DataTableColumnHeader column={column} title="Rank IC" />
          <ChartChoice
            className="h-5 border px-1 text-[11px]"
            aria-label={
              strength
                ? msg('factor.sortedByAbsoluteRankIcSwitchTo')
                : msg('factor.sortedBySignedRankIcSwitchTo')
            }
            title={
              strength
                ? msg('factor.sortBySignedValueInsteadOfMagnitude')
                : msg('factor.sortByMagnitudeInsteadOfSignedValue')
            }
            onClick={() => {
              setStrength(!strength)
              column.toggleSorting(true)
            }}
          >
            {strength ? msg('factor.magnitude') : msg('factor.signed')}
          </ChartChoice>
        </div>
      ),
    },
    metricColumn('rank_icir', 'Rank ICIR'),
    metricColumn('top_minus_bottom_return', msg('terms.topBottomSpread'), true),
    metricColumn('rank_ic_win_rate', msg('common.directionalConsistency'), true),
    {
      id: 'training',
      header: msg('factor.trainingRankIc'),
      cell: ({ row }) => (
        <div className="text-right font-mono tabular-nums">
          {scoreCell(row.original.training, 'mean_rank_ic')}
        </div>
      ),
    },
    metricColumn('value_coverage', msg('terms.validCoverage'), true),
  ]
  if (segment === 'training' || !data.some((row) => row.training?.mean_rank_ic != null)) {
    columns.splice(
      columns.findIndex((column) => column.id === 'training'),
      1,
    )
  }
  if (selection.method === 'event_path') {
    columns.splice(
      1,
      columns.length - 1,
      metricColumn('event_count', msg('factor.maturedEvents')),
      metricColumn('mean_forward_return', msg('factor.meanEventReturn'), true),
      metricColumn('mean_excess_return', msg('factor.excessOverUnconditionalMean'), true),
      metricColumn('positive_return_fraction', msg('factor.positiveReturnShare'), true),
      metricColumn('value_coverage', msg('terms.validCoverage'), true),
    )
  }
  return (
    <div aria-label={msg('factor.factorComparison')}>
      <div className="factor-ranking" data-paginated={tools}>
        <DataTable
          showSearch={tools}
          showViewOptions={tools}
          showPagination={tools}
          data={
            !tools
              ? data
              : data.filter(
                  (row) =>
                    (selection.method !== 'cross_sectional' ||
                      !minimum ||
                      (row.strength != null && row.strength >= Number(minimum))) &&
                    (!coverage ||
                      (row.value_coverage != null && row.value_coverage * 100 >= Number(coverage))),
                )
          }
          toolbarFilters={
            tools && (
              <>
                {selection.method === 'cross_sectional' && (
                  <Input
                    className="h-8 w-36"
                    type="number"
                    min={0}
                    max={1}
                    step="any"
                    placeholder={msg('factor.minimumAbsoluteRankIc')}
                    value={minimum}
                    onChange={(e) => setMinimum(e.target.value)}
                  />
                )}
                <Input
                  className="h-8 w-36"
                  type="number"
                  min={0}
                  max={100}
                  step="any"
                  placeholder={msg('factor.minCoverage')}
                  value={coverage}
                  onChange={(e) => setCoverage(e.target.value)}
                />
              </>
            )
          }
          onResetToolbarFilters={
            minimum || coverage
              ? () => {
                  setMinimum('')
                  setCoverage('')
                }
              : undefined
          }
          columns={columns}
          getRowId={(row) => row.output_key}
          initialPageSize={10}
          initialSorting={selection.method === 'event_path' ? [] : [{ id: 'mean_rank_ic', desc: true }]}
          onRowClick={(row) => onSelect(row.output_key)}
          rowSelection={{ [selection.output_key]: true }}
          canSelectRow={() => false}
          focusedRowId={selection.output_key}
          searchPlaceholder={msg('factor.searchFactors')}
        />
      </div>
    </div>
  )
}
