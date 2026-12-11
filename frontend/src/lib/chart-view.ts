/** 为所有金融图表恢复完整时间范围与各面板的自动纵轴范围。 */
import type { IChartApi } from 'lightweight-charts'

export function resetChartView(chart: IChartApi | null) {
  if (!chart) return
  for (const pane of chart.panes()) {
    const scales = new Set(pane.getSeries().map((series) => series.options().priceScaleId))
    for (const scale of scales) pane.priceScale(scale ?? 'right').applyOptions({ autoScale: true })
  }
  chart.timeScale().fitContent()
  chart.chartElement().dispatchEvent(new Event('qrs-chart-reset'))
}
