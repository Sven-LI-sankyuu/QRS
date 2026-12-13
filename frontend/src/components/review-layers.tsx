/** 冻结图层只读原记录；参考图层由用户显式添加，按窗口和来源隔离缓存。 */
import { useState } from 'react'
import { useQueries } from '@tanstack/react-query'
import { ChartChoice } from './chart-choice'
import type { MarketReviewSource, CandleBar, IndicatorLine } from '@/lib/market-review'
import { quantity, reviewTime } from '@/lib/review-comparison'

const options = {
  MA: '移动平均',
  EMA: '指数移动平均',
  BOLL: '布林带',
  RSI: '相对强弱指数',
  MACD: '异同移动平均',
  VOL: '成交量均线',
  factor: '已发布因子',
}
const colors = ['#8b5cf6', '#0891b2', '#ec4899', '#64748b', '#c084fc', '#0284c7']
export type PlotLine = IndicatorLine & { color: string; id: string; group: string }
export function useReviewLayers(
  source: MarketReviewSource | undefined,
  instrument: string | null | undefined,
  interval: string,
  bars: CandleBar[],
  active: CandleBar | undefined,
  zone: string,
) {
  const [added, setAdded] = useState<string[]>([])
  const [hidden, setHidden] = useState<string[]>([])
  const [panes, setPanes] = useState(true)
  const [period, setPeriod] = useState(20)
  const [kind, setKind] = useState('MA')
  const start = bars[0]?.open_at,
    end = bars.at(-1)?.close_at
  const types = ['strategy', ...added]
  const results = useQueries({
    queries: types.map((type) => {
      const [kind, period] = type.split(':')
      const filter = {
        instrument_id: instrument!,
        interval,
        start,
        end: end!,
        kind,
        period: period ? Number(period) : undefined,
      }
      return {
        queryKey: ['review-indicators', source?.key, filter],
        queryFn: ({ signal }: { signal: AbortSignal }) => source!.indicators(filter, signal),
        enabled: !!source && !!instrument && !!start && !!end,
        staleTime: Infinity,
        retry: false,
      }
    }),
  })
  const lines: PlotLine[] = results.flatMap(
    (r, i) =>
      r.data?.lines.map((line, j) => ({
        ...line,
        id: types[i] + ':' + line.key,
        group: types[i],
        color: colors[(i * 2 + j) % colors.length],
      })) ?? [],
  )
  const visible = lines.filter((l) => !hidden.includes(l.id) && (panes || l.pane === 'overlay'))
  const toggle = (id: string) =>
    setHidden(hidden.includes(id) ? hidden.filter((k) => k !== id) : [...hidden, id])
  const code = kind === 'factor' ? kind : kind + ':' + period
  const at = active && Date.parse(active.close_at)
  const current = (l: IndicatorLine) => l.points.filter((p) => at && Date.parse(p.at) === at)
  const control = (
    <details className="review-picker shrink-0">
      <summary>指标 {visible.length || ''}</summary>
      <div className="space-y-1">
        <div className="flex items-center justify-between">
          策略实际使用
          <ChartChoice selected={panes} onClick={() => setPanes(!panes)}>
            附图
          </ChartChoice>
        </div>
        {results[0]?.data?.lines.length === 0 && (
          <div className="text-muted-foreground">该窗口无冻结指标</div>
        )}
        {types.map((t, i) => (
          <div key={t}>
            {i > 0 && (
              <div className="flex justify-between">
                临时参考 · {t}
                <ChartChoice onClick={() => setAdded(added.filter((a) => a !== t))}>移除</ChartChoice>
              </div>
            )}
            {results[i]?.error && <div role="status">{results[i].error.message}</div>}
            {lines
              .filter((l) => l.group === t)
              .map((l) => (
                <ChartChoice key={l.id} onClick={() => toggle(l.id)} selected={!hidden.includes(l.id)}>
                  <i className="size-2 rounded-full" style={{ background: l.color }} />
                  {l.name}
                </ChartChoice>
              ))}
          </div>
        ))}
        <div className="border-t pt-1">临时参考</div>
        <select
          className="w-full bg-background"
          aria-label="参考指标"
          value={kind}
          onChange={(e) => {
            setKind(e.target.value)
            setPeriod(e.target.value === 'MACD' ? 9 : e.target.value === 'RSI' ? 14 : 20)
          }}
        >
          {Object.entries(options).map(([k, v]) => (
            <option key={k} value={k}>
              {v}
            </option>
          ))}
        </select>
        {kind !== 'factor' && (
          <label>
            {kind === 'MACD' ? '12 / 26 · 信号周期' : '周期'}{' '}
            <input
              className="w-14 border px-1"
              type="number"
              min={2}
              max={500}
              value={period}
              onChange={(e) => setPeriod(Number(e.target.value))}
            />
          </label>
        )}
        <ChartChoice
          disabled={
            added.includes(code) ||
            added.length >= 5 ||
            !Number.isInteger(period) ||
            period < 2 ||
            period > 500
          }
          onClick={() => setAdded([...added, code])}
        >
          添加
        </ChartChoice>
      </div>
    </details>
  )
  const details = (
    <>
      {results.some((r) => r.error) && (
        <div role="status" className="text-muted-foreground">
          {results
            .filter((r) => r.error)
            .map((r) => r.error!.message)
            .join(' · ')}
        </div>
      )}
      {visible.length > 0 && (
        <details>
          <summary>指标读数与来源</summary>
          {visible.map((l) => (
            <div key={l.id}>
              <i className="mr-1 inline-block size-2 rounded-full" style={{ background: l.color }} />
              {l.group === 'strategy' ? '策略实际使用' : '临时参考'} · {l.name} {l.version}
              {current(l).map((p, i) => (
                <div key={i} className="font-mono">
                  {quantity(p.value)} · 可知 {reviewTime(p.available_at, zone, true)}{' '}
                  {p.used_at && ' · 使用 ' + reviewTime(p.used_at, zone, true)} {p.decision_id} {p.release_id}
                </div>
              ))}
            </div>
          ))}
        </details>
      )}
    </>
  )
  return { control, visible, details }
}
