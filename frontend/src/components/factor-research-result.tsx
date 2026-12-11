/** 编排因子成绩单、切片、核心表现、预测图、按需诊断和冻结定义。 */
import { useQuery } from '@tanstack/react-query'
import { FactorContextBar } from '@/components/factor-context-bar'
import { FactorScoreboard } from '@/components/factor-scoreboard'
import { FactorCoreMetrics, FactorPredictionCharts } from '@/components/factor-prediction-charts'
import { FactorDiagnostics } from '@/components/factor-diagnostics'
import { FactorDefinitionsTable } from '@/components/factor-definitions-table'
import { LegacyFactorResult } from '@/components/factor-legacy-result'
import { FactorDeepResearch } from '@/components/factor-deep-research'
import { EmptyState, LoadingState, QueryError } from '@/components/domain'
import { api } from '@/lib/api'
import {
  declaredFactorReportSchema,
  factorName,
  factorOptions,
  type FactorSelection,
  type FactorScore,
  type FactorContext,
  type DeclaredFactorReport,
} from '@/lib/factor-report'

export type FactorResearchResultProps = {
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
  const scope = { experimentId: props.experimentId, variant: props.variant }
  const query = useQuery({
    queryKey: ['factor-view', props.runId, 'summary'],
    queryFn: ({ signal }) => api.factorView(props.runId, 'summary', {}, signal, scope),
    staleTime: Number.POSITIVE_INFINITY,
    retry: false,
  })
  if (!query.data?.summary)
    return (
      <>
        <QueryError error={query.error as Error | null} />
        {query.isPending && <LoadingState>正在读取因子统计…</LoadingState>}
      </>
    )
  if (query.data.summary.deep_research)
    return <FactorDeepResearch report={query.data.summary.deep_research} />
  if (query.data.schema_version === '2.0')
    return <LegacyFactorResult {...props} summary={query.data.summary} />
  const parsed = declaredFactorReportSchema.safeParse(query.data.summary)
  if (!parsed.success)
    return <QueryError error={new Error(`冻结因子报告格式无效：${parsed.error.message}`)} />
  const defaults = query.data.default_selection
  if (!defaults) return <EmptyState>冻结报告没有可供浏览的评价切片。</EmptyState>
  const candidates = query.data.scoreboard.filter(
    (row) =>
      row.output_key === (props.outputKey ?? defaults.output_key) &&
      (props.selectedStage == null || row.stage === props.selectedStage) &&
      (props.selectedLabel == null || row.label_key === props.selectedLabel) &&
      (props.selectedSegment == null || row.segment === props.selectedSegment),
  )
  const current = preferred(candidates, defaults)
  if (!current)
    return <QueryError error={new Error('URL 指定的因子、阶段、标签和样本段没有共同冻结结果。')} />
  const selection: FactorSelection = current
  return (
    <DeclaredFactorResult
      key={`${props.runId}:${current.output_key}:${current.stage}:${current.label_key}:${current.segment}`}
      {...props}
      report={parsed.data}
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
        : row.method === 'cross_sectional' || row.method === 'event_path' ? 1 : 2,
      row.stage === defaults.stage ? 0 : row.stage === 'processed' ? 1 : 2,
      row.segment === defaults.segment
        ? 0
        : row.segment === 'validation' ? 1 : row.segment === 'training' ? 2 : 3,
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
    rows: FactorScore[]
    selection: FactorSelection
  },
) {
  const { selection, report, rows } = props
  const context: FactorContext = {
    runId: props.runId,
    scope: { experimentId: props.experimentId, variant: props.variant },
    selection,
  }
  const options = { ...factorOptions(context), method: 'prediction' }
  const plots = useQuery({
    queryKey: ['factor-plots', props.runId, options],
    queryFn: ({ signal }) => api.factorView(props.runId, 'plots', options, signal, context.scope),
    enabled: selection.method === 'cross_sectional',
    retry: false,
    staleTime: Number.POSITIVE_INFINITY,
  })
  const events = useQuery({
    queryKey: ['factor-event-summary', props.runId, factorOptions(context)],
    queryFn: ({ signal }) =>
      api.factorView(
        props.runId,
        'events',
        { ...factorOptions(context), limit: 1 },
        signal,
        context.scope,
      ),
    enabled: selection.method === 'event_path',
    retry: false,
    staleTime: Number.POSITIVE_INFINITY,
  })
  const change = (patch: Partial<FactorSelection>) => {
    const output = patch.output_key ?? selection.output_key
    const candidates = rows.filter(
      (row) =>
        row.output_key === output &&
        Object.entries(patch).every(([key, value]) => row[key as keyof FactorScore] === value),
    )
    const next = preferred(candidates, { ...selection, ...patch })
    if (next) props.onSelectionChange(next)
  }
  const available = rows.filter((row) => row.output_key === selection.output_key)
  const stageRows = available.filter((row) => row.stage === selection.stage)
  const labels = [...new Set(stageRows.flatMap((row) => (row.label_key ? [row.label_key] : [])))]
  return (
    <div className="min-w-0 space-y-6">
      <FactorScoreboard
        report={report}
        rows={rows}
        selection={selection}
        onSelect={(output_key) => change({ output_key })}
      />
      <FactorContextBar
        selection={selection}
        outputs={report.output_keys.map((value) => ({ value, label: factorName(report, value) }))}
        stages={[...new Set(available.map((row) => row.stage))]}
        labels={labels}
        segments={[
          ...new Set(
            stageRows
              .filter((row) => row.label_key === selection.label_key)
              .map((row) => row.segment),
          ),
        ]}
        variants={props.variants.map((value) => ({ value, label: value }))}
        variant={props.variant}
        onVariantChange={props.onVariantChange}
        onChange={change}
      />
      <FactorCoreMetrics
        score={
          rows.find(
            (row) =>
              row.output_key === selection.output_key &&
              row.stage === selection.stage &&
              row.segment === selection.segment &&
              row.label_key === selection.label_key &&
              row.method === selection.method,
          )!
        }
        plots={plots.data?.plots}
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
        dates={report.quality_series
          .filter(
            (row) =>
              row.output_key === selection.output_key &&
              row.stage === selection.stage &&
              row.segment === selection.segment,
          )
          .map((row) => row.date)
          .sort()}
        score={
          rows.find(
            (row) =>
              row.output_key === selection.output_key &&
              row.stage === selection.stage &&
              row.segment === selection.segment &&
              row.label_key === selection.label_key &&
              row.method === selection.method,
          )!
        }
        plots={plots.data?.plots}
        eventSummary={events.data?.event_summary}
        loading={selection.method === 'event_path' ? events.isPending : plots.isFetching}
        error={(plots.error ?? events.error) as Error | null}
        method={selection.method}
      />
      <FactorDiagnostics
        context={context}
        report={report}
        date={props.selectedDate}
        asset={props.selectedAsset}
        onDateChange={props.onDateChange}
        onAssetChange={props.onAssetChange}
      />
      <FactorDefinitionsTable summary={report} activeOutput={selection.output_key} />
    </div>
  )
}
