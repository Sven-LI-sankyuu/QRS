import { msg, useLocale } from '@/lib/i18n'
/** 直接读取冻结的深度评价工件，表格和曲线均保留原有统计口径。 */
import { lazy, Suspense, useState } from 'react'
import { z } from 'zod'
import { DataTable } from '@/components/data-table'
import { DescriptionTable, QueryError, Section } from '@/components/domain'
import { ViewTabs } from '@/components/view-tabs'
import { formatNumber } from '@/lib/format'

const FactorEchart = lazy(() => import('@/components/factor-echart'))

/** 网络边界已验证数值；表格统一保留四位小数，缺失事实显示破折号。 */
const metricCell = ({ getValue }: { getValue: () => unknown }) => formatNumber(getValue() as number | null, 4)

const number = z.number().nullable()
const horizonSchema = z.object({
  mean_ic: number,
  mean_rank_ic: number,
  rank_ic_nw_tstat: number,
  ic_nw_tstat: number,
  long_turnover: number,
  short_turnover: number,
  long_short_turnover: number,
  breakeven_cost_bps: number,
  cost_scenarios: z.array(
    z.object({
      cost_bps: z.number(),
      total_net_return: number,
      net_sharpe: number,
      curve: z.array(z.object({ date: z.string(), cumulative_net_return: z.number() })),
    }),
  ),
})
const reportSchema = z.object({
  factors: z.record(z.string(), z.object({ horizons: z.record(z.string(), horizonSchema) })),
  screening: z.array(
    z.object({
      factor_key: z.string(),
      horizon: z.number(),
      pvalue: number,
      qvalue: number,
    }),
  ),
  ablation: z
    .object({
      candidates: z.record(
        z.string(),
        z.object({
          orthogonal_mean_ic: number,
          orthogonal_nw_tstat: number,
          ic_ir_delta: number,
          net_sharpe_delta: number,
        }),
      ),
    })
    .optional(),
})

export function FactorDeepResearch({ report }: { report: unknown }) {
  useLocale()
  const parsed = reportSchema.safeParse(report)
  const [selected, setSelected] = useState('')
  if (!parsed.success)
    return (
      <QueryError error={new Error(msg('factor.invalidEvaluationArtifact', { v0: parsed.error.message }))} />
    )
  const value = parsed.data
  const keys = Object.keys(value.factors)
  const key = keys.includes(selected) ? selected : keys[0]
  const rows = Object.entries(value.factors[key].horizons).map(([horizon, metrics]) => ({
    horizon: Number(horizon),
    ...metrics,
  }))
  const costs = rows.flatMap((row) =>
    row.cost_scenarios.map((scenario) => ({
      horizon: row.horizon,
      ...scenario,
    })),
  )
  return (
    <>
      <ViewTabs
        value={key}
        onChange={setSelected}
        options={keys.map((item) => ({ value: item, label: item }))}
        label={msg('factor.detailedFactorEvaluation')}
      />
      <Section title={msg('factor.icDecayAcrossHorizonsAndNeweyWest')}>
        <DataTable
          columns={[
            { accessorKey: 'horizon', header: msg('factor.holdingPeriod'), meta: { numeric: true } },
            ...(['mean_ic', 'mean_rank_ic', 'ic_nw_tstat', 'rank_ic_nw_tstat'] as const).map((field) => ({
              accessorKey: field,
              meta: { numeric: true },
              cell: metricCell,
              header: {
                mean_ic: 'IC',
                mean_rank_ic: 'Rank IC',
                ic_nw_tstat: 'Newey-West t（IC）',
                rank_ic_nw_tstat: 'Newey-West t（Rank IC）',
              }[field],
            })),
          ]}
          data={rows}
        />
      </Section>
      <Section title={msg('factor.longShortTurnoverAndBreakEvenCosts')}>
        <DataTable
          columns={[
            { accessorKey: 'horizon', header: msg('factor.holdingPeriod'), meta: { numeric: true } },
            {
              accessorKey: 'long_turnover',
              header: msg('factor.longTurnover'),
              cell: metricCell,
              meta: { numeric: true },
            },
            {
              accessorKey: 'short_turnover',
              header: msg('factor.shortTurnover'),
              cell: metricCell,
              meta: { numeric: true },
            },
            {
              accessorKey: 'long_short_turnover',
              header: msg('factor.longShortTurnover'),
              cell: metricCell,
              meta: { numeric: true },
            },
            {
              accessorKey: 'breakeven_cost_bps',
              header: msg('factor.breakEvenFeeBps'),
              cell: metricCell,
              meta: { numeric: true },
            },
          ]}
          data={rows}
        />
        <Suspense>
          <FactorEchart
            label={msg('factor.feesAndCumulativeNetReturns')}
            option={{
              tooltip: { trigger: 'axis' },
              legend: {},
              xAxis: {
                type: 'category',
                name: msg('factor.oneWayFeeBps'),
                data: [...new Set(costs.map((row) => row.cost_bps))],
              },
              yAxis: { type: 'value', name: msg('factor.cumulativeNetReturn') },
              series: rows.map((row) => ({
                name: msg('factor.holdingPeriod2', { v0: row.horizon }),
                type: 'line',
                data: row.cost_scenarios.map((scenario) => scenario.total_net_return),
              })),
            }}
          />
        </Suspense>
      </Section>
      <Section title={msg('factor.multipleTestingAdjustmentFdrQValue')}>
        <DataTable
          columns={[
            { accessorKey: 'factor_key', header: msg('terms.factor') },
            { accessorKey: 'horizon', header: msg('factor.holdingPeriod'), meta: { numeric: true } },
            {
              accessorKey: 'pvalue',
              header: msg('factor.pValue'),
              cell: metricCell,
              meta: { numeric: true },
            },
            {
              accessorKey: 'qvalue',
              header: msg('factor.qValue'),
              cell: metricCell,
              meta: { numeric: true },
            },
          ]}
          data={value.screening}
        />
      </Section>
      {value.ablation && (
        <Section title={msg('factor.incrementalAblation')}>
          {Object.entries(value.ablation.candidates).map(([candidate, metrics]) => (
            <DescriptionTable
              key={candidate}
              columns={2}
              rows={[
                [msg('factor.candidate'), candidate],
                [msg('factor.orthogonalIc'), formatNumber(metrics.orthogonal_mean_ic)],
                ['Newey-West t', formatNumber(metrics.orthogonal_nw_tstat)],
                [msg('factor.changeInIcir'), formatNumber(metrics.ic_ir_delta)],
                [msg('factor.changeInNetSharpe'), formatNumber(metrics.net_sharpe_delta)],
              ]}
            />
          ))}
        </Section>
      )}
    </>
  )
}
