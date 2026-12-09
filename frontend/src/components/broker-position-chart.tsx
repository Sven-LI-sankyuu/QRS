/** 按实际同币种市值展示持仓构成，和报告表格共用数值。 */
import { useEffect, useRef } from 'react'
import { init, use as registerECharts } from 'echarts/core'
import { BarChart } from 'echarts/charts'
import { GridComponent, TooltipComponent } from 'echarts/components'
import { CanvasRenderer } from 'echarts/renderers'
import { useAppearance } from '@/components/themes/theme-provider'

registerECharts([BarChart, GridComponent, TooltipComponent, CanvasRenderer])

export function BrokerPositionChart({
  rows,
  currency,
}: {
  rows: Array<{ label: string; value: number }>
  currency: string
}) {
  const element = useRef<HTMLDivElement>(null)
  const { resolvedTheme } = useAppearance()
  useEffect(() => {
    if (!element.current || !rows.length) return
    const chart = init(element.current, resolvedTheme === 'dark' ? 'dark' : undefined)
    const ordered = [...rows].sort((a, b) => a.value - b.value)
    chart.setOption({
      backgroundColor: 'transparent',
      tooltip: {
        trigger: 'axis',
        valueFormatter: (value: number) =>
          `${value.toLocaleString(undefined, { maximumFractionDigits: 2 })} ${currency}`,
      },
      grid: { left: 70, right: 24, top: 18, bottom: 30 },
      xAxis: { type: 'value', name: currency },
      yAxis: { type: 'category', data: ordered.map((row) => row.label) },
      series: [
        {
          type: 'bar',
          data: ordered.map((row) => row.value),
          itemStyle: { color: '#3b82f6' },
          barMaxWidth: 34,
        },
      ],
    })
    const resize = new ResizeObserver(() => chart.resize())
    resize.observe(element.current)
    return () => {
      resize.disconnect()
      chart.dispose()
    }
  }, [rows, currency, resolvedTheme])
  return (
    <div
      aria-label="实际证券市值构成"
      ref={element}
      style={{ height: Math.max(220, Math.min(rows.length, 12) * 40) }}
    />
  )
}
