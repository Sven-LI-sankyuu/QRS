/** 四组诊断保持默认折叠，仅挂载已经展开的明细与图表。 */
import { lazy, Suspense, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { CollapsibleSection, DescriptionTable, LoadingState, QueryError } from '@/components/domain'
import { TradingChart } from '@/components/trading-chart'
import { FactorSelect } from '@/components/factor-context-bar'
import { FactorDetailTable } from '@/components/factor-detail-table'
import { FactorRelationsDiagnostic } from '@/components/factor-relations-diagnostic'
import { api } from '@/lib/api'
import { factorOptions, type DeclaredFactorReport, type FactorContext } from '@/lib/factor-report'
import { formatNumber, humanLabel } from '@/lib/format'

const FactorEChart = lazy(() => import('@/components/factor-echart'))

function QualityDiagnostic({ context }: { context: FactorContext }) {
  const options = { ...factorOptions(context), method: 'quality', label: undefined }
  const query = useQuery({
    queryKey: ['factor-plots', context.runId, options],
    queryFn: ({ signal }) => api.factorView(context.runId, 'plots', options, signal, context.scope),
    staleTime: Number.POSITIVE_INFINITY,
    retry: false,
  })
  const plots = query.data?.plots
  return (
    <>
      <QueryError error={query.error as Error | null} />
      {query.isPending && <LoadingState>正在读取覆盖时序…</LoadingState>}
      {plots && (
        <div className="space-y-4">
          <TradingChart
            height={260}
            series={[
              {
                name: '有效覆盖率',
                color: '#2563eb',
                unit: '%',
                data: plots.series.map((row) => ({
                  date: row.date,
                  value: row.value_coverage == null ? null : row.value_coverage * 100,
                })),
              },
              {
                name: '有效标的数',
                color: '#0f9f75',
                priceScaleId: 'left',
                data: plots.series.map((row) => ({
                  date: row.date,
                  value: row.valid_count ?? null,
                })),
              },
            ]}
          />
          {plots.quality?.map((row, index) => (
            <DescriptionTable
              key={index}
              columns={2}
              rows={[
                ...Object.entries((row.status_counts ?? {}) as Record<string, number>).map(
                  ([key, count]): [string, number] => [humanLabel(key), count],
                ),
                ['更新格数', String(row.update_count)],
                ['均值', formatNumber(row.value_mean as number | null, 6)],
              ]}
            />
          ))}
        </div>
      )}
    </>
  )
}

function ValuesDiagnostic({
  context,
  report,
  date,
  asset,
  onDateChange,
  onAssetChange,
}: {
  context: FactorContext
  report: DeclaredFactorReport
  date?: string
  asset?: string
  onDateChange: (value: string) => void
  onAssetChange: (value: string) => void
}) {
  const dates = report.quality_series
    .filter(
      (row) =>
        row.output_key === context.selection.output_key &&
        row.stage === context.selection.stage &&
        row.segment === context.selection.segment,
    )
    .map((row) => row.date)
    .sort()
  const currentDate = date ?? dates[0]
  const identities = useQuery({
    queryKey: [
      'factor-assets',
      context.runId,
      context.selection.output_key,
      context.selection.stage,
    ],
    queryFn: ({ signal }) =>
      api.factorView(
        context.runId,
        'plots',
        {
          ...factorOptions(context),
          label: undefined,
          method: 'quality',
        },
        signal,
        context.scope,
      ),
    staleTime: Number.POSITIVE_INFINITY,
    retry: false,
  })
  const assets = identities.data?.plots?.assets ?? []
  const currentAsset = asset ?? assets[0]
  const options = {
    ...factorOptions(context),
    label: undefined,
    method: 'values',
    start: currentDate,
    instrumentId: currentAsset,
  }
  const query = useQuery({
    queryKey: ['factor-plots', context.runId, options],
    queryFn: ({ signal }) => api.factorView(context.runId, 'plots', options, signal, context.scope),
    enabled: Boolean(currentDate && currentAsset),
    staleTime: Number.POSITIVE_INFINITY,
    retry: false,
  })
  const plots = query.data?.plots
  const valueOptions = {
    outputKey: context.selection.output_key,
    stage: context.selection.stage,
    start: currentDate,
    end: currentDate ? nextDay(currentDate) : undefined,
  }
  return (
    <div className="space-y-4">
      <div className="flex flex-wrap gap-5">
        <FactorSelect
          title="分布日期"
          value={currentDate ?? ''}
          options={dates.map((value) => ({ value, label: value }))}
          onChange={onDateChange}
        />
        <FactorSelect
          title="时序标的"
          value={currentAsset ?? ''}
          options={assets.map((value) => ({ value, label: value.slice(value.indexOf(':') + 1) }))}
          onChange={onAssetChange}
        />
      </div>
      <QueryError error={(identities.error ?? query.error) as Error | null} />
      {(identities.isPending || (currentAsset && query.isPending)) && (
        <LoadingState>正在读取数值分布…</LoadingState>
      )}
      {plots && (
        <div className="grid gap-6 xl:grid-cols-2">
          <Suspense fallback={<LoadingState>正在加载分布图…</LoadingState>}>
            <FactorEChart
              label="当日因子值分布"
              option={{
                grid: { left: 60, right: 20, top: 20, bottom: 68, containLabel: true },
                tooltip: { trigger: 'axis' },
                xAxis: {
                  type: 'category',
                  data: plots.histogram.map(
                    (bin) => `${formatNumber(bin.lower, 2)}～${formatNumber(bin.upper, 2)}`,
                  ),
                  axisLabel: { rotate: 25 },
                },
                yAxis: { type: 'value', minInterval: 1, name: '标的数' },
                series: [
                  {
                    type: 'bar',
                    data: plots.histogram.map((bin) => bin.count),
                    itemStyle: { color: '#2563eb' },
                  },
                ],
              }}
            />
          </Suspense>
          <TradingChart
            height={320}
            series={[
              {
                name: currentAsset?.slice(currentAsset.indexOf(':') + 1) ?? '因子值',
                color: '#2563eb',
                data: plots.series.map((row) => ({ date: row.date, value: row.value ?? null })),
              },
            ]}
          />
        </div>
      )}
      {currentDate && (
        <FactorDetailTable
          key={currentDate}
          context={context}
          view="values"
          options={valueOptions}
          columns={[
            ['date', '日期'],
            ['instrument_id', '标的'],
            ['value', '数值'],
            ['status', '状态'],
            ['observed_at', '观察时刻'],
            ['available_at', '可用时刻'],
          ]}
        />
      )}
    </div>
  )
}

function nextDay(date: string): string {
  return new Date(new Date(date).getTime() + 86400000).toISOString().slice(0, 10)
}

export function FactorDiagnostics({
  context,
  report,
  date,
  asset,
  onDateChange,
  onAssetChange,
}: {
  context: FactorContext
  report: DeclaredFactorReport
  date?: string
  asset?: string
  onDateChange: (value: string) => void
  onAssetChange: (value: string) => void
}) {
  const [quality, setQuality] = useState(false)
  const [values, setValues] = useState(false)
  const [relations, setRelations] = useState(false)
  const [details, setDetails] = useState(false)
  const declarations = report.evaluation.analyses.filter(
    (item) =>
      item.output_keys.includes(context.selection.output_key) &&
      item.stages.includes(context.selection.stage),
  )
  const relationDeclaration =
    declarations.find((item) => item.kind === 'feature_relations') ??
    report.evaluation.analyses.find((item) => item.kind === 'feature_relations')
  // 当前切片的矩阵由页首比较标签展示，其他阶段的关联分析仍可从这里进入。
  const related = Boolean(relationDeclaration) && !declarations.some((item) => item.kind === 'feature_relations')
  const relationSelection = relationDeclaration
    ? {
        ...context.selection,
        output_key: relationDeclaration.output_keys[0],
        stage: relationDeclaration.stages.includes(context.selection.stage)
          ? context.selection.stage
          : relationDeclaration.stages[0],
      }
    : context.selection
  const combined = report.required_outputs.includes('combinations')
  const prediction = context.selection.method === 'cross_sectional'
  const grouped = declarations.some(
    (item) =>
      item.kind === 'cross_sectional' &&
      item.quantiles != null &&
      item.label_keys.includes(context.selection.label_key ?? ''),
  )
  const options = factorOptions(context)
  return (
    <div className="space-y-3">
      <CollapsibleSection title="覆盖与数值质量" onOpenChange={setQuality}>
        {quality && <QualityDiagnostic context={context} />}
      </CollapsibleSection>
      <CollapsibleSection title="横截面分布与单标的时序" onOpenChange={setValues}>
        {values && (
          <ValuesDiagnostic
            context={context}
            report={report}
            date={date}
            asset={asset}
            onDateChange={onDateChange}
            onAssetChange={onAssetChange}
          />
        )}
      </CollapsibleSection>
      {(related || combined) && (
        <CollapsibleSection
          title={related && combined ? '因子相关性与组合贡献' : related ? '因子相关性' : '组合贡献'}
          onOpenChange={setRelations}
        >
          {relations && (
            <FactorRelationsDiagnostic
              context={context}
              report={report}
              relationSelection={relationSelection}
              combined={combined}
              related={related}
            />
          )}
        </CollapsibleSection>
      )}
      <CollapsibleSection title={prediction ? '逐期与分组明细' : '评价明细'} onOpenChange={setDetails}>
        {details && (
          <div className="space-y-5">
            {prediction && (
              <FactorDetailTable
                context={context}
                view="periods"
                options={options}
                columns={[
                  ['date', '日期'],
                  ['ic', 'IC'],
                  ['rank_ic', 'Rank IC'],
                  ['evaluable_count', '有效标的数'],
                  ['correlation_status', '相关状态'],
                  ['quantile_status', '分组状态'],
                ]}
              />
            )}
            {grouped && (
              <FactorDetailTable
                context={context}
                view="quantiles"
                options={options}
                columns={[
                  ['date', '日期'],
                  ['quantile', '组'],
                  ['mean_return', '平均收益'],
                  ['asset_count', '标的数'],
                ]}
              />
            )}
          </div>
        )}
      </CollapsibleSection>
    </div>
  )
}
