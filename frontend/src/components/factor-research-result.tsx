import { msg, useLocale } from '@/lib/i18n'
/** 编排因子成绩单、切片、核心表现、预测图、按需诊断和冻结定义。 */
import { useState, type ReactNode } from 'react'
import { Lineage } from '@/components/lineage'
import { ViewTabs } from '@/components/view-tabs'
import { FactorRelationsDiagnostic } from '@/components/factor-relations-diagnostic'
import { DataTable } from '@/components/data-table'
import { formatNumber } from '@/lib/format'
import { useQuery } from '@tanstack/react-query'
import { FactorContextBar } from '@/components/factor-context-bar'
import { FactorScoreboard } from '@/components/factor-scoreboard'
import { FactorCoreMetrics, FactorPredictionCharts } from '@/components/factor-prediction-charts'
import { FactorDiagnostics, QualityDiagnostic } from '@/components/factor-diagnostics'
import { FactorDefinitionsTable } from '@/components/factor-definitions-table'
import { LegacyFactorResult } from '@/components/factor-legacy-result'
import { FactorDeepResearch } from '@/components/factor-deep-research'
import { EmptyState, LoadingState, QueryError } from '@/components/domain'
import { Button } from '@/components/ui/button'
import { api, factorSummaryQuery, type factorScope } from '@/lib/api'
import {
  declaredFactorReportSchema,
  factorDates,
  matchesSlice,
  predictionQuery,
  factorName,
  factorOptions,
  type FactorSelection,
  type FactorScore,
  type FactorContext,
  type DeclaredFactorReport,
} from '@/lib/factor-report'

export type FactorResearchResultProps = {
  scope: ReturnType<typeof factorScope>
  audit: ReactNode
  experimentId: string
  variant: string
  variants: string[]
  runId: string
  outputKey?: string
  selectedStage?: string
  selectedLabel?: string
  selectedSegment?: string
  selectedDate?: string
  selectedAsset?: string
  onSelectionChange: (selection: FactorSelection) => void
  onVariantChange: (variant: string) => void
  onDateChange: (date: string) => void
  onAssetChange: (asset: string) => void
}

export function FactorResearchResult(props: FactorResearchResultProps) {
  useLocale()
  const query = useQuery(factorSummaryQuery(props.runId, props.scope))
  const legacy = (node: ReactNode) => (
    <>
      {node}
      {props.audit}
    </>
  )
  if (!query.data?.summary)
    return legacy(
      <>
        <QueryError error={query.error as Error | null} />
        {query.isPending && <LoadingState>{msg('factor.loadingFactorStatistics')}</LoadingState>}
      </>,
    )
  if (query.data.schema_version === '2.0' && query.data.summary.deep_research)
    return legacy(<FactorDeepResearch report={query.data.summary.deep_research} />)
  if (query.data.schema_version === '2.0')
    return legacy(<LegacyFactorResult {...props} summary={query.data.summary} />)
  const parsed = declaredFactorReportSchema.safeParse(query.data.summary)
  if (!parsed.success)
    return legacy(<QueryError error={new Error(msg('factor.invalidFrozenFactorReportCheckVersionAnd'))} />)
  const defaults = query.data.default_selection
  if (!defaults) return legacy(<EmptyState>{msg('factor.noEvaluationSegmentsInTheFrozenReport')}</EmptyState>)
  const candidates = query.data.scoreboard.filter(
    (row) =>
      row.output_key === (props.outputKey ?? defaults.output_key) &&
      (props.selectedStage == null || row.stage === props.selectedStage) &&
      (props.selectedLabel == null || row.label_key === props.selectedLabel) &&
      (props.selectedSegment == null || row.segment === props.selectedSegment),
  )
  const current = preferred(candidates, defaults)
  const selection: FactorSelection = current ?? {
    ...defaults,
    output_key: props.outputKey ?? defaults.output_key,
    stage: props.selectedStage ?? defaults.stage,
    label_key: props.selectedLabel ?? defaults.label_key,
    segment: props.selectedSegment ?? defaults.segment,
  }
  return (
    <DeclaredFactorResult
      key={props.runId}
      {...props}
      report={parsed.data}
      defaults={defaults}
      rows={query.data.scoreboard}
      selection={selection}
    />
  )
}

function preferred(rows: FactorScore[], defaults: FactorSelection): FactorScore | undefined {
  return [...rows].sort((left, right) => {
    const priority = (row: FactorScore) => [
      row.method === defaults.method
        ? 0
        : row.method === 'cross_sectional' || row.method === 'event_path'
          ? 1
          : 2,
      row.stage === defaults.stage ? 0 : row.stage === 'processed' ? 1 : 2,
      row.segment === defaults.segment
        ? 0
        : row.segment === 'validation'
          ? 1
          : row.segment === 'training'
            ? 2
            : 3,
      row.label_key === defaults.label_key ? 0 : 1,
    ]
    const a = priority(left)
    const b = priority(right)
    return a.map((value, index) => value - b[index]).find((value) => value !== 0) ?? 0
  })[0]
}

function DeclaredFactorResult(
  props: FactorResearchResultProps & {
    report: DeclaredFactorReport
    defaults: FactorSelection
    rows: FactorScore[]
    selection: FactorSelection
  },
) {
  useLocale()
  const { selection, report, rows } = props
  const [selectedTab, setTab] = useState<string>()
  const [view, setView] = useState('ranking')
  const hasRelations = report.evaluation.analyses.some(
    (a) =>
      a.kind === 'feature_relations' &&
      a.stages.includes(selection.stage) &&
      a.output_keys.includes(selection.output_key),
  )
  const score = rows.find(
    (row) =>
      row.output_key === selection.output_key &&
      row.stage === selection.stage &&
      row.segment === selection.segment &&
      row.label_key === selection.label_key &&
      row.method === selection.method,
  )
  const context: FactorContext = {
    runId: props.runId,
    scope: props.scope,
    selection,
  }
  const [expanded, setExpanded] = useState(Boolean(props.selectedDate || props.selectedAsset))
  const capabilities = report.diagnostics
  const label = selection.label_key ?? ''
  const hasTests =
    capabilities.screening.includes(label) || capabilities.persistence.some((r) => matchesSlice(r, selection))
  const hasComparison = capabilities.ablation.includes(label)
  const tab =
    selectedTab ?? (props.selectedDate || props.selectedAsset || !hasTests ? 'distribution' : 'tests')
  const options = { ...factorOptions(context), method: 'prediction_tests' }
  const plots = useQuery({
    queryKey: ['factor-plots', props.runId, props.scope, options],
    queryFn: ({ signal }) => api.factorView(props.runId, 'plots', options, signal, context.scope),
    enabled:
      Boolean(score) &&
      selection.method === 'cross_sectional' &&
      ((expanded && tab === 'tests' && hasTests) || (view === 'extra' && hasComparison)),
    retry: false,
    staleTime: Number.POSITIVE_INFINITY,
  })
  const prediction = Boolean(score) && selection.method === 'cross_sectional'
  const series = useQuery(predictionQuery(context, 'prediction_series', prediction))
  const groups = useQuery(predictionQuery(context, 'prediction_groups', prediction))
  const events = useQuery({
    queryKey: ['factor-event-summary', props.runId, props.scope, factorOptions(context)],
    queryFn: async ({ signal }) => {
      const result = await api.factorView(
        props.runId,
        'events',
        { ...factorOptions(context), limit: 1 },
        signal,
        context.scope,
      )
      if (score?.event_count != null && result.event_summary?.event_count !== score.event_count) {
        throw new Error(msg('factor.maturedEventCountsDifferBetweenChartAnd'))
      }
      return result
    },
    enabled: Boolean(score) && selection.method === 'event_path',
    retry: false,
    staleTime: Number.POSITIVE_INFINITY,
  })
  const diagnostic = plots.data?.plots?.screening
  const comparison = diagnostic?.ablation ?? []
  const activeView =
    (view === 'matrix' && !hasRelations) || (view === 'extra' && !hasComparison) ? 'ranking' : view
  const change = (patch: Partial<FactorSelection>) => {
    const output = patch.output_key ?? selection.output_key
    const candidates = rows.filter(
      (row) =>
        row.output_key === output &&
        Object.entries(patch).every(([key, value]) => row[key as keyof FactorScore] === value),
    )
    const requested = { ...selection, ...patch }
    // 合成与单项的可用阶段不相交。只在主动换输出时选同段、同期限的有效阶段。
    const compatible = candidates.filter(
      (row) =>
        (patch.output_key != null || row.stage === requested.stage) &&
        row.segment === requested.segment &&
        row.label_key === requested.label_key,
    )
    // 仅有质量检查的原值没有预测期限。显式切换阶段时按当前样本段取适用检验。
    const sameSegment = candidates.filter((row) => row.segment === requested.segment)
    const switchKind = patch.stage != null || patch.output_key != null
    const qualityOnly = sameSegment.every((row) => row.method === 'numeric_quality')
    const next = switchKind && (qualityOnly || selection.method === 'numeric_quality')
      ? preferred(sameSegment, props.defaults)
      : undefined
    props.onSelectionChange(preferred(compatible, requested) ?? next ?? requested)
  }
  const available = rows.filter((row) => row.output_key === selection.output_key)
  const labels = [...new Set(available.flatMap((row) => (row.label_key ? [row.label_key] : [])))]
  return (
    <div className="factor-research min-w-0 space-y-3">
      <FactorContextBar
        selection={selection}
        outputs={report.output_keys.map((value) => ({ value, label: factorName(report, value) }))}
        stages={[...new Set(available.map((row) => row.stage))]}
        labels={score?.method === 'numeric_quality' ? [] : labels}
        segments={[
          ...new Set(
            available.filter((row) => row.label_key === selection.label_key).map((row) => row.segment),
          ),
        ]}
        variants={props.variants.map((value) => ({ value, label: value }))}
        variant={props.variant}
        onVariantChange={props.onVariantChange}
        onChange={change}
      />
      {score && (hasRelations || hasComparison) && (
        <ViewTabs
          label={msg('factor.compareCandidates')}
          value={activeView}
          onChange={setView}
          options={[
            { value: 'ranking', label: msg('factor.ranking') },
            ...(hasRelations ? [{ value: 'matrix', label: msg('factor.correlation') }] : []),
            ...(hasComparison ? [{ value: 'extra', label: msg('factor.beforeAfter') }] : []),
          ]}
        />
      )}
      {score && activeView === 'matrix' && (
        <FactorRelationsDiagnostic
          context={context}
          report={report}
          relationSelection={selection}
          related
          combined={false}
        />
      )}
      {score && activeView === 'extra' && <QueryError error={plots.error} />}
      {score && activeView === 'extra' && plots.isFetching && (
        <LoadingState>{msg('factor.loadingTests')}</LoadingState>
      )}
      {score && activeView === 'extra' && comparison.length > 0 && (
        <DataTable
          data={comparison}
          showSearch={comparison.length > 10}
          showViewOptions={comparison.length > 10}
          showPagination={comparison.length > 10}
          getRowId={(row) => row.name}
          onRowClick={(row) => change({ output_key: row.name })}
          columns={[
            {
              accessorKey: 'name',
              header: msg('factor.candidate'),
              cell: ({ row }) => factorName(report, row.original.name),
            },
            ...(
              [
                'baseline_mean_ic',
                'augmented_mean_ic',
                'mean_ic_delta',
                'orthogonal_mean_ic',
                'net_sharpe_delta',
                'common_period_count',
              ] as const
            ).map((key, index) => ({
              accessorKey: key,
              header: [
                msg('factor.baselineIc'),
                msg('factor.icAfterAddition'),
                msg('factor.compositeIcDifference'),
                msg('factor.orthogonalResidualIc'),
                msg('factor.netSharpeDifference'),
                msg('factor.sharedPeriods'),
              ][index],
              cell: ({ row }: { row: { original: (typeof comparison)[number] } }) =>
                formatNumber(row.original[key], index === 5 ? 0 : 4),
            })),
            {
              id: 'excluded',
              header: msg('factor.periodsWithoutResiduals'),
              cell: ({ row }) => {
                const reasons: Record<string, string> = {
                  insufficient_or_constant_signal: msg('factor.insufficientOrConstantSample'),
                  no_residual_degrees_of_freedom: msg('factor.insufficientDegreesOfFreedom'),
                  redundant_candidate: msg('factor.duplicatesBaseline'),
                }
                return (
                  Object.entries(row.original.exclusions ?? {})
                    .map(([k, n]) => (reasons[k] ?? k) + ' ' + n)
                    .join('、') || '—'
                )
              },
            },
          ]}
        />
      )}
      <div hidden={!score || score.method === 'numeric_quality' || activeView !== 'ranking'}>
        <FactorScoreboard
          key={[selection.method, selection.stage, selection.label_key, selection.segment].join(':')}
          report={report}
          rows={rows}
          selection={selection}
          onSelect={(output_key) => change({ output_key })}
        />
      </div>
      {!score && (
        <EmptyState>
          {msg('factor.missingSelection')}
          <Button
            variant="outline"
            size="sm"
            className="ml-3"
            onClick={() => props.onSelectionChange(props.defaults)}
          >
            {msg('factor.showDefaultSelection')}
          </Button>
        </EmptyState>
      )}
      {score?.method === 'numeric_quality' && <QualityDiagnostic context={context} />}
      {score && score.method !== 'numeric_quality' && (
        <>
          <FactorCoreMetrics
            training={rows.find(
              (r) =>
                r.output_key === selection.output_key &&
                r.label_key === selection.label_key &&
                r.stage === selection.stage &&
                r.method === selection.method &&
                r.segment === 'training',
            )}
            score={score}
            plots={groups.data?.plots}
          />
          <FactorPredictionCharts
            key={[
              selection.output_key,
              selection.stage,
              selection.segment,
              selection.label_key,
              selection.method,
            ].join(':')}
            context={context}
            dates={factorDates(report, selection)}
            score={score}
            plots={series.data?.plots}
            groupPlots={groups.data?.plots}
            groupLoading={groups.isFetching}
            groupError={groups.error}
            eventSummary={events.data?.event_summary}
            loading={selection.method === 'event_path' ? events.isPending : series.isFetching}
            error={selection.method === 'event_path' ? events.error : series.error}
            method={selection.method}
          />
        </>
      )}
      <details
        hidden={!score}
        open={expanded}
        onToggle={(e) => setExpanded(e.currentTarget.open)}
        className="factor-advanced rounded-lg border p-3"
      >
        <summary className="cursor-pointer text-sm font-semibold">
          {msg('factor.advancedDiagnosticsAndDetails')}
        </summary>
        {score && expanded && (
          <div className="mt-2">
            <ViewTabs
              value={tab}
              label={msg('factor.advancedDiagnostics')}
              onChange={setTab}
              options={[
                { value: 'tests', label: msg('factor.decayAndTests') },
                { value: 'distribution', label: msg('factor.distributionAndDetails') },
                { value: 'audit', label: msg('factor.definitionsAndLineageAudit') },
              ]}
            />
            <div className="mt-3 min-w-0 space-y-4">
              {tab === 'tests' && (
                <>
                  <QueryError error={plots.error} />
                  {plots.isFetching ? (
                    <LoadingState>{msg('factor.loadingTests')}</LoadingState>
                  ) : (
                    !plots.error &&
                    !diagnostic &&
                    !plots.data?.plots?.persistence?.length && (
                      <EmptyState>{msg('factor.noDecayOrTestResultsForThis')}</EmptyState>
                    )
                  )}
                  {!!plots.data?.plots?.persistence?.length && (
                    <section className="space-y-2 text-sm">
                      <h4 className="font-medium">{msg('factor.factorAutocorrelation')}</h4>
                      <DataTable
                        data={plots.data.plots.persistence}
                        showSearch={false}
                        showPagination={plots.data.plots.persistence.length > 10}
                        showViewOptions={false}
                        columns={[
                          { accessorKey: 'lag', header: msg('factor.lag') },
                          {
                            accessorKey: 'mean',
                            header: msg('factor.meanCrossSectionalCorrelation'),
                            cell: ({ row }) => formatNumber(row.original.mean, 4),
                          },
                          { accessorKey: 'overlap_count', header: msg('factor.cumulativeSharedInstruments') },
                          { accessorKey: 'valid_periods', header: msg('factor.validPeriods') },
                          { accessorKey: 'period_total', header: msg('factor.gridPeriods') },
                        ]}
                      />
                    </section>
                  )}
                  {diagnostic && (
                    <section className="space-y-2 text-sm">
                      <h4 className="font-medium">{msg('factor.holdingPeriodDecayAndMultipleTesting')}</h4>
                      <p className="text-xs text-muted-foreground">
                        {msg('factor.completeCandidatesTestsRobustPValueAdjusted', {
                          v0: diagnostic.candidates,
                          v1: diagnostic.tests,
                          v2: ' ',
                          v3: formatNumber(diagnostic.pvalue, 4),
                          v4: formatNumber(diagnostic.qvalue, 4),
                        })}
                      </p>
                      <DataTable
                        data={diagnostic.decay}
                        showSearch={false}
                        showPagination={diagnostic.decay.length > 10}
                        showViewOptions={false}
                        columns={[
                          { accessorKey: 'horizon', header: msg('factor.holdingPeriod') },
                          {
                            accessorKey: 'mean_ic',
                            header: 'IC',
                            cell: ({ row }) => formatNumber(row.original.mean_ic, 4),
                          },
                          {
                            accessorKey: 'mean_rank_ic',
                            header: 'Rank IC',
                            cell: ({ row }) => formatNumber(row.original.mean_rank_ic, 4),
                          },
                          {
                            id: 'half',
                            header: msg('factor.icHalfLife'),
                            cell: ({ row }) =>
                              formatNumber(row.original.ic_half_life_days ?? row.original.ic_half_life_bars),
                          },
                        ]}
                      />
                    </section>
                  )}
                </>
              )}
              {tab === 'distribution' && (
                <FactorDiagnostics
                  context={context}
                  report={report}
                  date={props.selectedDate}
                  asset={props.selectedAsset}
                  onDateChange={props.onDateChange}
                  onAssetChange={props.onAssetChange}
                />
              )}
              {tab === 'audit' && (
                <>
                  <FactorDefinitionsTable summary={report} activeOutput={selection.output_key} />
                  <Lineage kind="run" identity={props.runId} inline />
                  {props.audit}
                </>
              )}
            </div>
          </div>
        )}
      </details>
    </div>
  )
}
