import { msg, useLocale } from '@/lib/i18n'
/** 交易分布使用按需 ECharts，滚动交易优势复用标准 TradingView 图表。 */
import { useEffect, useRef } from 'react'
import { BarChart } from 'echarts/charts'
import { GridComponent, MarkLineComponent, TooltipComponent } from 'echarts/components'
import { init, use as registerEChartsModules } from 'echarts/core'
import { CanvasRenderer } from 'echarts/renderers'
import { TradingChart } from '@/components/trading-chart'
import { useAppearance } from '@/components/themes/theme-provider'
import type { TradePerformanceDiagnostics } from '@/lib/schemas'

registerEChartsModules([BarChart, GridComponent, MarkLineComponent, TooltipComponent, CanvasRenderer])

function EChart({ option, label }: { option: Record<string, unknown>; label: string }) {
  const container = useRef<HTMLDivElement>(null)
  const { resolvedTheme } = useAppearance()
  useEffect(() => {
    if (!container.current) return
    const chart = init(container.current, resolvedTheme)
    chart.setOption(option)
    const observer = new ResizeObserver(() => chart.resize())
    observer.observe(container.current)
    return () => {
      observer.disconnect()
      chart.dispose()
    }
  }, [option, resolvedTheme])
  return <div ref={container} className="h-80 w-full" role="img" aria-label={label} />
}

/** 两类数据始终使用固定图形，样本不足时由上层显示后端给出的原因。 */
export default function TradePerformanceCharts({
  diagnostics,
}: {
  diagnostics: TradePerformanceDiagnostics
}) {
  useLocale()
  const slices = diagnostics.summary?.trade_count_basis === 'fifo_closed_slices'
  const countLabel = slices ? msg('review.slices') : msg('review.trades')
  const winLabel = slices ? msg('review.sliceWinRate') : msg('review.tradeWinRate')
  const textColor = '#71717a'
  const gridColor = '#d4d4d833'
  return (
    <div className="grid gap-8 xl:grid-cols-2">
      {diagnostics.distribution_status.status === 'generated' && (
        <div className="min-w-0">
          <h3 className="mb-2 text-sm font-medium">{msg('review.netRDistribution')}</h3>
          <EChart
            label={
              slices
                ? msg('review.netRHistogramForClosedSlices')
                : msg('review.netRHistogramForCompleteTrades')
            }
            option={{
              animation: false,
              grid: { left: 54, right: 18, top: 18, bottom: 42 },
              tooltip: {
                trigger: 'axis',
                valueFormatter: (value: number) =>
                  `${value} ${slices ? msg('review.slices2') : msg('review.trades2')}`,
              },
              xAxis: {
                type: 'category',
                axisLabel: { color: textColor, rotate: 25 },
                data: diagnostics.net_r_distribution.map(
                  (bin) => `${bin.lower.toFixed(2)}～${bin.upper.toFixed(2)}`,
                ),
              },
              yAxis: {
                type: 'value',
                minInterval: 1,
                axisLabel: { color: textColor },
                splitLine: { lineStyle: { color: gridColor } },
              },
              series: [
                {
                  type: 'bar',
                  name: countLabel,
                  data: diagnostics.net_r_distribution.map((bin) => bin.count),
                  itemStyle: { color: '#5475a3' },
                  markLine: { silent: true, symbol: 'none', data: [] },
                },
              ],
            }}
          />
        </div>
      )}
      {diagnostics.rolling_status.status === 'generated' && (
        <div className="min-w-0">
          <h3 className="mb-2 text-sm font-medium">
            {slices
              ? msg('review.rollingStatistics20ClosedSlices')
              : msg('review.rollingStatistics20CompleteTrades')}
          </h3>
          <TradingChart
            tradeSequence={slices ? 'slice' : 'trade'}
            series={[
              ...(diagnostics.rolling_edge.some((row) => row.rolling_mean_net_r != null)
                ? [
                    {
                      name: msg('review.meanNetR'),
                      color: '#2563eb',
                      unit: 'R' as const,
                      data: diagnostics.rolling_edge.map((row, index) => ({
                        date: String(index + 20),
                        value: row.rolling_mean_net_r,
                      })),
                    },
                  ]
                : []),
              {
                name: winLabel,
                color: '#0f9f75',
                dashed: true,
                priceScaleId: 'left',
                unit: '%',
                data: diagnostics.rolling_edge.map((row, index) => ({
                  date: String(index + 20),
                  value: row.rolling_win_rate * 100,
                })),
              },
            ]}
          />
        </div>
      )}
    </div>
  )
}
