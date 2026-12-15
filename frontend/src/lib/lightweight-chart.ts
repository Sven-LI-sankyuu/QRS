/** 图内署名只占宿主的绘图区。使用公共轴尺寸，分隔条和多个副图共用一份。 */
import { createChart as createNativeChart } from 'lightweight-charts'

export function createChart(host: HTMLElement, options?: Parameters<typeof createNativeChart>[1]) {
  const chart = createNativeChart(host, {
    ...options,
    layout: { ...options?.layout, attributionLogo: false },
  })
  host.dataset.tradingview = 'Lightweight Charts™ by TradingView'
  const axis = chart.timeScale()
  function sync() {
    host.style.setProperty('--credit-left', chart.priceScale('left').width() + 'px')
    host.style.setProperty('--credit-bottom', axis.height() + 'px')
    host.style.setProperty('--credit-right', chart.priceScale('right').width() + 'px')
  }
  axis.subscribeSizeChange(sync)
  sync()
  return chart
}
