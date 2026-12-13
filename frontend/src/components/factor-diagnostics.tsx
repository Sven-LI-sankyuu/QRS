import { msg, useLocale } from '@/lib/i18n'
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
  useLocale()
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
      {query.isPending && <LoadingState>{msg('factor.loadingCoverageHistory')}</LoadingState>}
      {plots && (
        <div className="space-y-4">
          <TradingChart
            height={260}
            series={[
              {
                name: msg('terms.validCoverage'),
                color: '#2563eb',
                unit: '%',
                data: plots.series.map((row) => ({
                  date: row.date,
                  value: row.value_coverage == null ? null : row.value_coverage * 100,
                })),
              },
              {
                name: msg('factor.validInstruments'),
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
                [msg('factor.updatedCells'), String(row.update_count)],
                [msg('factor.mean'), formatNumber(row.value_mean as number | null, 6)],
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
  useLocale()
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
    queryKey: ['factor-assets', context.runId, context.selection.output_key, context.selection.stage],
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
          title={msg('factor.distributionDate')}
          value={currentDate ?? ''}
          options={dates.map((value) => ({ value, label: value }))}
          onChange={onDateChange}
        />
        <FactorSelect
          title={msg('factor.timeSeriesInstrument')}
          value={currentAsset ?? ''}
          options={assets.map((value) => ({ value, label: value.slice(value.indexOf(':') + 1) }))}
          onChange={onAssetChange}
        />
      </div>
      <QueryError error={(identities.error ?? query.error) as Error | null} />
      {(identities.isPending || (currentAsset && query.isPending)) && (
        <LoadingState>{msg('factor.loadingDistribution')}</LoadingState>
      )}
      {plots && (
        <div className="grid gap-6 xl:grid-cols-2">
          <Suspense fallback={<LoadingState>{msg('factor.loadingDistributionChart')}</LoadingState>}>
            <FactorEChart
              label={msg('factor.dailyFactorDistribution')}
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
                yAxis: { type: 'value', minInterval: 1, name: msg('common.instruments') },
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
                name: currentAsset?.slice(currentAsset.indexOf(':') + 1) ?? msg('common.factorValue'),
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
            ['date', msg('common.date')],
            ['instrument_id', msg('terms.instrument')],
            ['value', msg('factor.value')],
            ['status', msg('common.status')],
            ['observed_at', msg('factor.observedAt')],
            ['available_at', msg('factor.availableAt')],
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
  useLocale()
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
  const related =
    Boolean(relationDeclaration) && !declarations.some((item) => item.kind === 'feature_relations')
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
      <CollapsibleSection title={msg('factor.coverageAndValueQuality')} onOpenChange={setQuality}>
        {quality && <QualityDiagnostic context={context} />}
      </CollapsibleSection>
      <CollapsibleSection
        title={msg('factor.crossSectionalDistributionAndInstrumentHistory')}
        onOpenChange={setValues}
      >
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
          title={
            related && combined
              ? msg('factor.factorCorrelationsAndContributions')
              : related
                ? msg('factor.factorCorrelations')
                : msg('factor.compositeContributions')
          }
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
      <CollapsibleSection
        title={prediction ? msg('factor.periodAndGroupDetails') : msg('factor.evaluationDetails')}
        onOpenChange={setDetails}
      >
        {details && (
          <div className="space-y-5">
            {prediction && (
              <FactorDetailTable
                context={context}
                view="periods"
                options={options}
                columns={[
                  ['date', msg('common.date')],
                  ['ic', 'IC'],
                  ['rank_ic', 'Rank IC'],
                  ['evaluable_count', msg('factor.validInstruments')],
                  ['correlation_status', msg('factor.correlationStatus')],
                  ['quantile_status', msg('factor.groupStatus')],
                ]}
              />
            )}
            {grouped && (
              <FactorDetailTable
                context={context}
                view="quantiles"
                options={options}
                columns={[
                  ['date', msg('common.date')],
                  ['quantile', msg('factor.group')],
                  ['mean_return', msg('factor.meanReturn')],
                  ['asset_count', msg('common.instruments')],
                ]}
              />
            )}
          </div>
        )}
      </CollapsibleSection>
    </div>
  )
}
