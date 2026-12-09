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

export function LegacyFactorResult(
  props: FactorResearchResultProps & { summary: Record<string, unknown> },
) {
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
  if (!selected) return <QueryError error={new Error('旧报告不存在 URL 指定的输出。')} />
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
        旧版报告未冻结完整样本段和标签维度，信息系数比率与分段对照保持缺失。
      </p>
      <div className="flex flex-wrap gap-5">
        {props.variants.length > 1 && (
          <FactorSelect
            title="方案"
            value={props.variant}
            options={props.variants.map((value) => ({ value, label: value }))}
            onChange={props.onVariantChange}
          />
        )}
        <FactorSelect
          title="聚焦因子"
          value={output}
          options={keys.map((value) => ({ value, label: value }))}
          onChange={(output_key) => props.onSelectionChange({ ...context.selection, output_key })}
        />
        {!event && (
          <FactorSelect
            title="预测窗口"
            value={currentHorizon ?? ''}
            options={horizons.map((value) => ({ value, label: `${value} 期` }))}
            onChange={setHorizon}
          />
        )}
      </div>
      <CollapsibleSection title="统计指标">
        <RecordTable value={compactSummary} />
      </CollapsibleSection>
      <Section title={event ? '事件窗口平均收益路径' : '历史逐期信息系数'}>
        <QueryError error={main.error as Error | null} />
        {main.isPending && <LoadingState>正在读取历史评价…</LoadingState>}
        {event && main.data?.event_summary && (
          <FactorEventChart summary={main.data.event_summary} />
        )}
        {!event && periods.length > 0 && (
          <>
            {main.data && main.data.total_rows > main.data.returned_rows && (
              <p className="text-sm text-amber-700">
                历史时序仅显示前 {main.data.returned_rows} 行，共 {main.data.total_rows}{' '}
                行；汇总仍采用原报告口径。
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
        <Section title="费用后累计标签收益">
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
      <CollapsibleSection title="覆盖与数值质量">
        <RecordTable
          value={
            (selected.raw_quality ??
              selected.quality ?? { status: '旧报告未单列质量统计' }) as Record<string, unknown>
          }
        />
      </CollapsibleSection>
      <CollapsibleSection title="横截面分布与单标的时序" onOpenChange={setValues}>
        {values && (
          <div className="space-y-3">
            <FactorSelect
              title="数值阶段"
              value={stage}
              options={[
                { value: 'raw', label: '原值' },
                { value: 'processed', label: '处理后' },
              ]}
              onChange={(next) => props.onSelectionChange({ ...context.selection, stage: next })}
            />
            <FactorDetailTable
              key={`${output}:${stage}`}
              context={context}
              view="values"
              options={{ ...options, stage }}
              columns={[
                ['date', '日期'],
                ['instrument_id', '资产'],
                ['stage', '阶段'],
                ['value', '数值'],
                ['status', '状态'],
              ]}
            />
          </div>
        )}
      </CollapsibleSection>
      {(specification.outputs?.relations || specification.outputs?.combinations) && (
        <CollapsibleSection title="因子相关性与组合贡献" onOpenChange={setRelations}>
          {relations && (
            <div className="space-y-5">
              {specification.outputs.relations && (
                <FactorDetailTable
                  context={context}
                  view="relations"
                  options={{ stage }}
                  columns={[
                    ['decision_at', '时刻'],
                    ['left_output_key', '因子'],
                    ['right_output_key', '对照因子'],
                    ['pearson', 'Pearson'],
                    ['spearman', 'Spearman'],
                    ['status', '状态'],
                  ]}
                />
              )}
              {specification.outputs.combinations && (
                <FactorDetailTable
                  context={context}
                  view="combination"
                  options={{}}
                  columns={[
                    ['date', '日期'],
                    ['instrument_id', '资产'],
                    ['output_key', '组合'],
                    ['component_key', '组件'],
                    ['weight', '权重'],
                    ['contribution', '贡献'],
                  ]}
                />
              )}
            </div>
          )}
        </CollapsibleSection>
      )}
      <CollapsibleSection title={event ? '事件明细' : '逐期与分组明细'} onOpenChange={setDetails}>
        {details && (
          <div className="space-y-5">
            {event ? (
              <FactorDetailTable
                key={output}
                context={context}
                view="events"
                options={options}
                columns={[
                  ['event_id', '事件'],
                  ['instrument_id', '资产'],
                  ['event_at', '触发时刻'],
                  ['relative_period', '相对期'],
                  ['path_return', '路径收益'],
                  ['overlap_policy', '重叠规则'],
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
                    ['date', '日期'],
                    ['horizon', '窗口'],
                    ['ic', 'IC'],
                    ['rank_ic', 'Rank IC'],
                    ['evaluable_count', '有效资产数'],
                  ]}
                />
                <FactorDetailTable
                  key={`groups:${output}`}
                  context={context}
                  view="quantiles"
                  options={options}
                  columns={[
                    ['date', '日期'],
                    ['horizon', '窗口'],
                    ['quantile', '组'],
                    ['mean_return', '平均收益'],
                    ['asset_count', '资产数'],
                  ]}
                />
              </>
            )}
          </div>
        )}
      </CollapsibleSection>
      {!main.isPending && !main.data && !main.error && <EmptyState>没有历史评价工件。</EmptyState>}
      <FactorDefinitionsTable summary={props.summary} activeOutput={output} />
    </div>
  )
}
