/** 因子统计图按需注册 ECharts 模块并随容器和主题变化调整。 */
import { useEffect, useRef } from 'react'
import { BarChart, HeatmapChart, LineChart } from 'echarts/charts'
import {
  GridComponent,
  LegendComponent,
  MarkLineComponent,
  TooltipComponent,
  VisualMapComponent,
} from 'echarts/components'
import { init, use as registerModules } from 'echarts/core'
import { CanvasRenderer } from 'echarts/renderers'
import { useAppearance } from '@/components/themes/theme-provider'

registerModules([
  BarChart,
  LineChart,
  HeatmapChart,
  GridComponent,
  LegendComponent,
  TooltipComponent,
  MarkLineComponent,
  VisualMapComponent,
  CanvasRenderer,
])

export default function FactorEChart({
  option,
  label,
  onClick,
  fillHeight = false,
  minHeight = 260,
}: {
  option: Record<string, unknown>
  label: string
  onClick?: (index: number) => void
  fillHeight?: boolean
  minHeight?: number
}) {
  const instance = useRef<ReturnType<typeof init> | null>(null)
  const container = useRef<HTMLDivElement>(null)
  const { resolvedTheme } = useAppearance()
  useEffect(() => {
    if (!container.current) return
    const chart = init(container.current, resolvedTheme)
    instance.current = chart
    const observer = new ResizeObserver(() => chart.resize())
    observer.observe(container.current)
    return () => {
      observer.disconnect()
      instance.current = null
      chart.dispose()
    }
  }, [resolvedTheme])
  useEffect(() => {
    const chart = instance.current
    if (!chart) return
    chart.setOption(
      { animation: false, backgroundColor: 'transparent', ...option },
      { replaceMerge: ['series'] },
    )
    chart.off('click')
    if (onClick)
      chart.on('click', (event) => {
        if (event.dataIndex != null) onClick(event.dataIndex)
      })
  }, [option, resolvedTheme, onClick])
  return (
    <div
      ref={container}
      role="img"
      aria-label={label}
      className={fillHeight ? 'w-full min-w-0 flex-1' : 'h-80 w-full min-w-0'}
      style={{ minHeight }}
    />
  )
}
