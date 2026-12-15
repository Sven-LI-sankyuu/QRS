import { createChart } from '@/lib/lightweight-chart'
/** 复盘和看盘共用价格画布、手势、主题与时间格式。 */
import { ColorType, PriceScaleMode, type Time, type ISeriesApi, type IChartApi } from 'lightweight-charts'
import { readMarketPalette } from './market-colors'
import { localeTag } from './i18n'
import { formatChartAxisTime, intradayTicks, UNIFIED_CHART_INTERACTION } from './chart-sync'
export function candleCanvas(container: HTMLDivElement, review: boolean) {
  const chart = createChart(container, {
    ...UNIFIED_CHART_INTERACTION,
    autoSize: true,
    layout: { background: { type: ColorType.Solid, color: 'transparent' } },
    rightPriceScale: {
      minimumWidth: review ? 84 : 70,
      borderVisible: false,
      scaleMargins: { top: 0.18, bottom: 0.18 },
    },
    leftPriceScale: { visible: review, minimumWidth: 58, borderVisible: false },
    timeScale: { borderVisible: false, minBarSpacing: 0.001 },
  })
  return chart
}
export function styleCandles(
  chart: IChartApi,
  series: ISeriesApi<'Candlestick'>,
  resolvedTheme: string,
  daily: boolean,
  timezone: string,
  log: boolean,
) {
  const palette = readMarketPalette()
  const dark = resolvedTheme === 'dark'
  chart.priceScale('right').applyOptions({
    mode: log ? PriceScaleMode.Logarithmic : PriceScaleMode.Normal,
  })
  chart.applyOptions({
    layout: {
      panes: { separatorColor: dark ? '#333338' : '#e4e4e7' },
      textColor: dark ? '#a1a1aa' : '#52525b',
      fontSize: 11,
    },
    grid: {
      vertLines: { color: dark ? '#ffffff0a' : '#00000009' },
      horzLines: { color: dark ? '#ffffff0a' : '#00000009' },
    },
    timeScale: {
      timeVisible: !daily,
      secondsVisible: false,
      tickMarkFormatter: intradayTicks(daily ? 'UTC' : timezone),
    },
    localization: {
      locale: localeTag(),
      timeFormatter: (value: Time) => formatChartAxisTime(value, timezone),
    },
  })
  series.applyOptions({
    upColor: palette.up,
    downColor: palette.down,
    borderUpColor: palette.up,
    borderDownColor: palette.down,
    wickUpColor: palette.up,
    wickDownColor: palette.down,
  })
}
