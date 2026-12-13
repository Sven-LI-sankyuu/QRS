import { msg, useLocale } from '@/lib/i18n'
/** 相关矩阵、组件对下钻、共同样本对照和组合贡献按需读取。 */
import { lazy, Suspense, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { LoadingState, QueryError } from '@/components/domain'
import { FactorDetailTable } from '@/components/factor-detail-table'
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table'
import { api } from '@/lib/api'
import {
  factorOptions,
  nextFactorDate,
  type FactorContext,
  type DeclaredFactorReport,
} from '@/lib/factor-report'
import { formatNumber } from '@/lib/format'
import { marketMetricClass } from '@/lib/market-colors'

const FactorEChart = lazy(() => import('@/components/factor-echart'))

export function FactorRelationsDiagnostic({
  context,
  report,
  relationSelection,
  combined,
  related,
}: {
  context: FactorContext
  report: DeclaredFactorReport
  relationSelection: FactorContext['selection']
  combined: boolean
  related: boolean
}) {
  useLocale()
  const [pair, setPair] = useState<[string, string]>()
  const options = {
    ...factorOptions({ ...context, selection: relationSelection }),
    method: 'relations',
    label: context.selection.label_key ?? undefined,
  }
  const query = useQuery({
    queryKey: ['factor-plots', context.runId, options],
    queryFn: ({ signal }) => api.factorView(context.runId, 'plots', options, signal, context.scope),
    enabled: related,
    staleTime: Number.POSITIVE_INFINITY,
    retry: false,
  })
  const pairs = query.data?.plots?.matrix ?? []
  const matrix = pairs.flatMap((row) =>
    row.left === row.right ? [row] : [row, { ...row, left: row.right, right: row.left, source: row }],
  )
  const outputs = [...new Set(matrix.flatMap((row) => [row.left, row.right]))]
  const dates = report.quality_series
    .filter(
      (row) =>
        row.output_key === context.selection.output_key &&
        row.stage === context.selection.stage &&
        row.segment === context.selection.segment,
    )
    .map((row) => row.date)
    .sort()
  const comparisons = report.results.filter(
    (row) =>
      ['static_comparison_own', 'static_comparison_common'].includes(row.method) &&
      row.segment === context.selection.segment &&
      row.label_key === context.selection.label_key &&
      ['mean_ic', 'mean_rank_ic'].includes(row.metric),
  )
  return (
    <div className="space-y-5">
      <QueryError error={query.error as Error | null} />
      {query.isFetching && <LoadingState>{msg('factor.readingCorrelationMatrix')}</LoadingState>}
      {matrix.length > 0 && (
        <div className="overflow-x-auto">
          <div style={{ minWidth: Math.max(360, outputs.length * 90 + 160) }}>
            <Suspense fallback={<LoadingState>{msg('factor.loadingCorrelationMatrix')}</LoadingState>}>
              <FactorEChart
                minHeight={Math.max(320, outputs.length * 48 + 120)}
                label={msg('factor.factorRankCorrelationMatrix')}
                onClick={(index) => {
                  const match = matrix[index]
                  const row = 'source' in match ? match.source : match
                  setPair([row.left, row.right])
                }}
                option={{
                  grid: { left: 140, right: 24, top: 24, bottom: 95 },
                  tooltip: { position: 'top' },
                  xAxis: { type: 'category', data: outputs, axisLabel: { rotate: 25 } },
                  yAxis: { type: 'category', data: outputs },
                  visualMap: {
                    min: -1,
                    max: 1,
                    orient: 'horizontal',
                    left: 'center',
                    bottom: 0,
                    inRange: { color: ['#f97316', '#f4f4f5', '#2563eb'] },
                  },
                  series: [
                    {
                      type: 'heatmap',
                      data: matrix.map((row) => [
                        outputs.indexOf(row.left),
                        outputs.indexOf(row.right),
                        row.spearman,
                      ]),
                      label: {
                        show: true,
                        formatter: ({
                          value,
                          dataIndex,
                        }: {
                          value: [number, number, number | null]
                          dataIndex: number
                        }) =>
                          msg('factor.shared', {
                            v0: formatNumber(value[2], 3),
                            v1: matrix[dataIndex].overlap_count,
                          }),
                      },
                    },
                  ],
                }}
              />
            </Suspense>
          </div>
        </div>
      )}
      {pair && (
        <FactorDetailTable
          key={pair.join('|')}
          context={context}
          view="relations"
          options={{
            stage: relationSelection.stage,
            segment: context.selection.segment,
            leftOutputKey: pair[0],
            rightOutputKey: pair[1],
          }}
          columns={[
            ['decision_at', msg('factor.time')],
            ['pearson', 'Pearson'],
            ['spearman', 'Spearman'],
            ['overlap_count', msg('factor.sharedAssets')],
            ['status', msg('common.status')],
          ]}
        />
      )}
      {comparisons.length > 0 && (
        <Table>
          <TableHeader>
            <TableRow>
              <TableHead>{msg('factor.output')}</TableHead>
              <TableHead>{msg('factor.sampleBasis')}</TableHead>
              <TableHead>{msg('common.metric')}</TableHead>
              <TableHead className="text-right">{msg('factor.value')}</TableHead>
              <TableHead className="text-right">{msg('factor.validPeriods')}</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {comparisons.map((row) => (
              <TableRow key={`${row.output_key}:${row.method}:${row.metric}`}>
                <TableCell>{row.output_key}</TableCell>
                <TableCell>
                  {row.method === 'static_comparison_own'
                    ? msg('factor.ownSample')
                    : msg('factor.sharedSample')}
                </TableCell>
                <TableCell>{row.metric === 'mean_rank_ic' ? 'Rank IC' : 'IC'}</TableCell>
                <TableCell
                  title={row.reason ?? undefined}
                  className={`text-right font-mono tabular-nums ${marketMetricClass(row.metric, row.value)}`}
                >
                  {formatNumber(row.value, 4)}
                </TableCell>
                <TableCell className="text-right font-mono tabular-nums">{row.sample_count}</TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      )}
      {combined && (
        <FactorDetailTable
          context={context}
          view="combination"
          options={{
            outputKey: context.selection.stage === 'combined' ? context.selection.output_key : undefined,
            start: dates[0],
            end: dates.length ? nextFactorDate(dates[dates.length - 1]) : undefined,
          }}
          columns={[
            ['date', msg('common.date')],
            ['instrument_id', msg('factor.asset')],
            ['output_key', msg('common.portfolio')],
            ['component_key', msg('factor.component')],
            ['component_value', msg('factor.componentValue')],
            ['weight', msg('common.weight')],
            ['contribution', msg('factor.contribution')],
            ['fit_cutoff', msg('factor.fitThrough')],
          ]}
        />
      )}
    </div>
  )
}
