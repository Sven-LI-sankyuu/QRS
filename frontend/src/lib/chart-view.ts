/** 为所有金融图表恢复完整时间范围与各面板的自动纵轴范围。 */
import type { IChartApi } from 'lightweight-charts'

export function resetPriceScales(chart: IChartApi) {
  for (const pane of chart.panes()) {
    const scales = new Set(pane.getSeries().map((series) => series.options().priceScaleId))
    for (const scale of scales) pane.priceScale(scale ?? 'right').applyOptions({ autoScale: true })
  }
}

export function resetChartView(chart: IChartApi | null) {
  if (!chart) return
  // 联动组接管复位时，单图不能再按本图的数据边界覆盖共享范围。
  const reset = new Event('qrs-chart-reset', { cancelable: true })
  if (!chart.chartElement().dispatchEvent(reset)) return
  resetPriceScales(chart)
  chart.timeScale().fitContent()
}
