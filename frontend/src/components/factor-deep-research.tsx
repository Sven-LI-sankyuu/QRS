/** 直接读取冻结的深度评价工件，表格和曲线均保留原有统计口径。 */
import { lazy, Suspense, useState } from 'react'
import { z } from 'zod'
import { DataTable } from '@/components/data-table'
import { DescriptionTable, QueryError, Section } from '@/components/domain'
import { ViewTabs } from '@/components/view-tabs'
import { formatNumber } from '@/lib/format'

const FactorEchart = lazy(() => import('@/components/factor-echart'))

/** 网络边界已验证数值；表格统一保留四位小数，缺失事实显示破折号。 */
const metricCell = ({ getValue }: { getValue: () => unknown }) =>
  formatNumber(getValue() as number | null, 4)

const number = z.number().nullable()
const horizonSchema = z.object({
  mean_ic: number, mean_rank_ic: number, rank_ic_nw_tstat: number,
  ic_nw_tstat: number, long_turnover: number, short_turnover: number,
  long_short_turnover: number, breakeven_cost_bps: number,
  cost_scenarios: z.array(z.object({
    cost_bps: z.number(), total_net_return: number, net_sharpe: number,
    curve: z.array(z.object({ date: z.string(), cumulative_net_return: z.number() })),
  })),
})
const reportSchema = z.object({
  factors: z.record(z.string(), z.object({ horizons: z.record(z.string(), horizonSchema) })),
  screening: z.array(z.object({
    factor_key: z.string(), horizon: z.number(), pvalue: number, qvalue: number,
  })),
  ablation: z.object({ candidates: z.record(z.string(), z.object({
    orthogonal_mean_ic: number, orthogonal_nw_tstat: number,
    ic_ir_delta: number, net_sharpe_delta: number,
  })) }).optional(),
})

export function FactorDeepResearch({ report }: { report: unknown }) {
  const parsed = reportSchema.safeParse(report)
  const [selected, setSelected] = useState('')
  if (!parsed.success) return <QueryError error={new Error(`深度评价工件无效：${parsed.error.message}`)} />
  const value = parsed.data
  const keys = Object.keys(value.factors)
  const key = keys.includes(selected) ? selected : keys[0]
  const rows = Object.entries(value.factors[key].horizons).map(([horizon, metrics]) => ({
    horizon: Number(horizon), ...metrics,
  }))
  const costs = rows.flatMap((row) => row.cost_scenarios.map((scenario) => ({
    horizon: row.horizon, ...scenario,
  })))
  return <>
    <ViewTabs value={key} onChange={setSelected}
      options={keys.map((item) => ({ value: item, label: item }))} label="深度评价因子" />
    <Section title="多持有期 IC 衰减与 Newey-West 检验">
      <DataTable columns={[
        { accessorKey: 'horizon', header: '持有期', meta: { numeric: true } },
        ...(['mean_ic', 'mean_rank_ic', 'ic_nw_tstat', 'rank_ic_nw_tstat'] as const).map((field) => ({
          accessorKey: field, meta: { numeric: true },
          cell: metricCell,
          header: ({ mean_ic: 'IC', mean_rank_ic: 'Rank IC', ic_nw_tstat: 'Newey-West t（IC）',
            rank_ic_nw_tstat: 'Newey-West t（Rank IC）' })[field],
        })),
      ]} data={rows} />
    </Section>
    <Section title="多空换手与费用盈亏平衡">
      <DataTable columns={[
        { accessorKey: 'horizon', header: '持有期', meta: { numeric: true } },
        { accessorKey: 'long_turnover', header: '多头换手', cell: metricCell, meta: { numeric: true } },
        { accessorKey: 'short_turnover', header: '空头换手', cell: metricCell, meta: { numeric: true } },
        { accessorKey: 'long_short_turnover', header: '多空换手', cell: metricCell, meta: { numeric: true } },
        { accessorKey: 'breakeven_cost_bps', header: '盈亏平衡费率（基点）', cell: metricCell, meta: { numeric: true } },
      ]} data={rows} />
      <Suspense><FactorEchart label="费率与累计净收益" option={{
        tooltip: { trigger: 'axis' }, legend: {},
        xAxis: { type: 'category', name: '单边费率（基点）', data: [...new Set(costs.map((row) => row.cost_bps))] },
        yAxis: { type: 'value', name: '累计净收益' },
        series: rows.map((row) => ({
          name: `持有期 ${row.horizon}`, type: 'line',
          data: row.cost_scenarios.map((scenario) => scenario.total_net_return),
        })),
      }} /></Suspense>
    </Section>
    <Section title="多重检验校正（FDR q 值）">
      <DataTable columns={[
        { accessorKey: 'factor_key', header: '因子' },
        { accessorKey: 'horizon', header: '持有期', meta: { numeric: true } },
        { accessorKey: 'pvalue', header: 'p 值', cell: metricCell, meta: { numeric: true } },
        { accessorKey: 'qvalue', header: 'q 值', cell: metricCell, meta: { numeric: true } },
      ]} data={value.screening} />
    </Section>
    {value.ablation && <Section title="增量消融">
      {Object.entries(value.ablation.candidates).map(([candidate, metrics]) =>
        <DescriptionTable key={candidate} columns={2} rows={[
          ['候选', candidate], ['正交 IC', formatNumber(metrics.orthogonal_mean_ic)],
          ['Newey-West t', formatNumber(metrics.orthogonal_nw_tstat)],
          ['IC 信息比率增量', formatNumber(metrics.ic_ir_delta)],
          ['净夏普增量', formatNumber(metrics.net_sharpe_delta)],
        ]} />)}
    </Section>}
  </>
}
