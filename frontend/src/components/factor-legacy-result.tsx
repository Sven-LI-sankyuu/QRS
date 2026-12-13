import { msg, useLocale } from '@/lib/i18n'
/** 旧版报告保留原始指标与事件路径，缺少的冻结维度明确显示。 */
import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import {
  CollapsibleSection,
  EmptyState,
  LoadingState,
  QueryError,
  RecordTable,
  Section,
} from '@/components/domain'
import { FactorDefinitionsTable } from '@/components/factor-definitions-table'
import { FactorSelect } from '@/components/factor-context-bar'
import { FactorDetailTable } from '@/components/factor-detail-table'
import { FactorEventChart } from '@/components/factor-prediction-charts'
import { TradingChart } from '@/components/trading-chart'
import { api } from '@/lib/api'
import type { FactorResearchResultProps } from '@/components/factor-research-result'
import type { FactorContext } from '@/lib/factor-report'

export function LegacyFactorResult(props: FactorResearchResultProps & { summary: Record<string, unknown> }) {
  useLocale()
  const outputs = (props.summary.outputs ?? {}) as Record<string, Record<string, unknown>>
  const keys = Object.keys(outputs)
  const output = props.outputKey ?? keys[0]
  const selected = outputs[output]
  const event = selected?.evaluation_method === 'event_path'
  const stage = props.selectedStage ?? 'raw'
  const [details, setDetails] = useState(false)
  const [values, setValues] = useState(false)
  const [relations, setRelations] = useState(false)
  const [horizon, setHorizon] = useState<string>()
  const context: FactorContext = {
    runId: props.runId,
    scope: { experimentId: props.experimentId, variant: props.variant },
    selection: {
      output_key: output,
      stage,
      label_key: null,
      segment: 'all',
      method: event ? 'event_path' : 'cross_sectional',
    },
  }
  const main = useQuery({
    queryKey: ['factor-legacy-main', props.runId, output, event],
    queryFn: ({ signal }) =>
      api.factorView(
        props.runId,
        event ? 'events' : 'periods',
        { outputKey: output, limit: event ? 1 : 1000 },
        signal,
        context.scope,
      ),
    staleTime: Number.POSITIVE_INFINITY,
    retry: false,
  })
  if (!selected) return <QueryError error={new Error(msg('factor.theLegacyReportLacksTheRequestedOutput'))} />
  const periods = main.data?.periods ?? []
  const horizonMetrics = (selected?.horizons ?? {}) as Record<string, Record<string, unknown>>
  const horizons = Object.keys(horizonMetrics).length
    ? Object.keys(horizonMetrics)
    : [...new Set(periods.map((row) => String(row.horizon)))]
  const currentHorizon = horizon ?? horizons[0]
  const currentMetrics = horizonMetrics[currentHorizon] ?? {}
  const costs = (currentMetrics.cost_scenarios ?? []) as Array<{
    cost_bps: number
    curve: Array<{ date: string; cumulative_net_return: number }>
  }>
  const compactSummary = {
    ...Object.fromEntries(Object.entries(selected).filter(([key]) => key !== 'horizons')),
    ...currentMetrics,
    cost_scenarios: costs.map((scenario) =>
      Object.fromEntries(Object.entries(scenario).filter(([key]) => key !== 'curve')),
    ),
  }
  const options = { outputKey: output }
  const specification = (props.summary.output_specification ?? {}) as {
    outputs?: { relations?: boolean; combinations?: boolean }
  }
  return (
    <div className="space-y-6">
      <p className="text-sm text-muted-foreground">
        {msg('factor.thisLegacyReportLacksCompleteSegmentsAnd')}
      </p>
      <div className="flex flex-wrap gap-5">
        {props.variants.length > 1 && (
          <FactorSelect
            title={msg('factor.configuration')}
            value={props.variant}
            options={props.variants.map((value) => ({ value, label: value }))}
            onChange={props.onVariantChange}
          />
        )}
        <FactorSelect
          title={msg('factor.focusFactor')}
          value={output}
          options={keys.map((value) => ({ value, label: value }))}
          onChange={(output_key) => props.onSelectionChange({ ...context.selection, output_key })}
        />
        {!event && (
          <FactorSelect
            title={msg('factor.forecastWindow')}
            value={currentHorizon ?? ''}
            options={horizons.map((value) => ({
              value,
              label: msg('factor.periods', { count: Number(value) }),
            }))}
            onChange={setHorizon}
          />
        )}
      </div>
      <CollapsibleSection title={msg('factor.statistics')}>
        <RecordTable value={compactSummary} />
      </CollapsibleSection>
      <Section title={event ? msg('factor.meanEventWindowReturnPath') : msg('factor.historicalIcByPeriod')}>
        <QueryError error={main.error as Error | null} />
        {main.isPending && <LoadingState>{msg('factor.loadingHistoricalEvaluation')}</LoadingState>}
        {event && main.data?.event_summary && <FactorEventChart summary={main.data.event_summary} />}
        {!event && periods.length > 0 && (
          <>
            {main.data && main.data.total_rows > main.data.returned_rows && (
              <p className="text-sm text-amber-700">
                {msg('factor.showingTheFirstRowsOfSummaryStatistics', {
                  v0: main.data.returned_rows,
                  v1: main.data.total_rows,
                  v2: ' ',
                })}
              </p>
            )}
            <TradingChart
              correlation
              series={[
                {
                  name: 'Rank IC',
                  color: '#2563eb',
                  data: periods
                    .filter((row) => String(row.horizon) === currentHorizon)
                    .map((row) => ({ date: row.date, value: row.rank_ic })),
                },
              ]}
            />
          </>
        )}
      </Section>
      {!event && costs.length > 0 && (
        <Section title={msg('factor.cumulativeLabelReturnAfterFees')}>
          <TradingChart
            percentage
            series={costs.map((scenario, index) => ({
              name: `${scenario.cost_bps} bps`,
              color: ['#2563eb', '#d97706', '#059669', '#7c3aed'][index % 4],
              data: scenario.curve.map((point) => ({
                date: point.date,
                value: point.cumulative_net_return * 100,
              })),
            }))}
          />
        </Section>
      )}
      <CollapsibleSection title={msg('factor.coverageAndValueQuality')}>
        <RecordTable
          value={
            (selected.raw_quality ??
              selected.quality ?? { status: msg('factor.noSeparateQualityMetricsInThisReport') }) as Record<
              string,
              unknown
            >
          }
        />
      </CollapsibleSection>
      <CollapsibleSection
        title={msg('factor.crossSectionalDistributionAndInstrumentHistory')}
        onOpenChange={setValues}
      >
        {values && (
          <div className="space-y-3">
            <FactorSelect
              title={msg('factor.valueStage')}
              value={stage}
              options={[
                { value: 'raw', label: msg('common.rawValue') },
                { value: 'processed', label: msg('factor.processed') },
              ]}
              onChange={(next) => props.onSelectionChange({ ...context.selection, stage: next })}
            />
            <FactorDetailTable
              key={`${output}:${stage}`}
              context={context}
              view="values"
              options={{ ...options, stage }}
              columns={[
                ['date', msg('common.date')],
                ['instrument_id', msg('factor.asset')],
                ['stage', msg('factor.stage')],
                ['value', msg('factor.value')],
                ['status', msg('common.status')],
              ]}
            />
          </div>
        )}
      </CollapsibleSection>
      {(specification.outputs?.relations || specification.outputs?.combinations) && (
        <CollapsibleSection
          title={msg('factor.factorCorrelationsAndContributions')}
          onOpenChange={setRelations}
        >
          {relations && (
            <div className="space-y-5">
              {specification.outputs.relations && (
                <FactorDetailTable
                  context={context}
                  view="relations"
                  options={{ stage }}
                  columns={[
                    ['decision_at', msg('factor.time')],
                    ['left_output_key', msg('terms.factor')],
                    ['right_output_key', msg('factor.comparisonFactor')],
                    ['pearson', 'Pearson'],
                    ['spearman', 'Spearman'],
                    ['status', msg('common.status')],
                  ]}
                />
              )}
              {specification.outputs.combinations && (
                <FactorDetailTable
                  context={context}
                  view="combination"
                  options={{}}
                  columns={[
                    ['date', msg('common.date')],
                    ['instrument_id', msg('factor.asset')],
                    ['output_key', msg('common.portfolio')],
                    ['component_key', msg('factor.component')],
                    ['weight', msg('common.weight')],
                    ['contribution', msg('factor.contribution')],
                  ]}
                />
              )}
            </div>
          )}
        </CollapsibleSection>
      )}
      <CollapsibleSection
        title={event ? msg('factor.eventDetails') : msg('factor.periodAndGroupDetails')}
        onOpenChange={setDetails}
      >
        {details && (
          <div className="space-y-5">
            {event ? (
              <FactorDetailTable
                key={output}
                context={context}
                view="events"
                options={options}
                columns={[
                  ['event_id', msg('common.event')],
                  ['instrument_id', msg('factor.asset')],
                  ['event_at', msg('factor.triggeredAt')],
                  ['relative_period', msg('factor.relativePeriod')],
                  ['path_return', msg('factor.pathReturn')],
                  ['overlap_policy', msg('factor.overlapRule')],
                ]}
              />
            ) : (
              <>
                <FactorDetailTable
                  key={`periods:${output}`}
                  context={context}
                  view="periods"
                  options={options}
                  columns={[
                    ['date', msg('common.date')],
                    ['horizon', msg('factor.window')],
                    ['ic', 'IC'],
                    ['rank_ic', 'Rank IC'],
                    ['evaluable_count', msg('factor.validAssets')],
                  ]}
                />
                <FactorDetailTable
                  key={`groups:${output}`}
                  context={context}
                  view="quantiles"
                  options={options}
                  columns={[
                    ['date', msg('common.date')],
                    ['horizon', msg('factor.window')],
                    ['quantile', msg('factor.group')],
                    ['mean_return', msg('factor.meanReturn')],
                    ['asset_count', msg('factor.assets')],
                  ]}
                />
              </>
            )}
          </div>
        )}
      </CollapsibleSection>
      {!main.isPending && !main.data && !main.error && (
        <EmptyState>{msg('factor.noHistoricalEvaluationArtifact')}</EmptyState>
      )}
      <FactorDefinitionsTable summary={props.summary} activeOutput={output} />
    </div>
  )
}
