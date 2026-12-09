/** 回测和持续交易共用扣费前路径、基准选择及可用性说明。 */
import { Button } from '@/components/ui/button'
import type { BenchmarkOverlay } from '@/lib/schemas'
import { benchmarkColors, strategyColor } from '@/lib/deployment-schemas'

export function PerformanceControls({
  strategyLabel = '策略',
  showGross,
  toggleGross,
  grossUnavailableReason,
  loaded,
  load,
  loading,
  benchmarks,
  active,
  toggle,
  refreshing = false,
}: {
  strategyLabel?: string
  showGross: boolean
  toggleGross: () => void
  grossUnavailableReason?: string
  loaded: boolean
  load: () => void
  loading: boolean
  benchmarks: BenchmarkOverlay[]
  active: string[]
  toggle: (item: BenchmarkOverlay) => void
  refreshing?: boolean
}) {
  return (
    <>
      <div className="flex h-8 min-w-0 items-center gap-2" data-testid="performance-controls">
        <div className="flex min-w-0 flex-1 items-center gap-2 overflow-x-auto whitespace-nowrap">
          <span className="mr-2 flex items-center gap-1.5 text-xs">
            <span className="size-2 rounded-full" style={{ backgroundColor: strategyColor }} />
            {strategyLabel}
          </span>
          <Button
            type="button"
            variant="ghost"
            size="sm"
            aria-pressed={showGross}
            disabled={!!grossUnavailableReason}
            title={grossUnavailableReason}
            aria-label={
              grossUnavailableReason ? `扣费前路径不可用：${grossUnavailableReason}` : '扣费前路径'
            }
            className={showGross ? 'bg-accent' : 'text-muted-foreground'}
            onClick={toggleGross}
          >
            扣费前路径
          </Button>
          <span className="mr-1 text-xs text-muted-foreground">对照基准</span>
          {!loaded && (
            <Button type="button" variant="outline" size="sm" onClick={load}>
              选择对照基准
            </Button>
          )}
          {benchmarks.map((item) => {
            const selected = active.includes(item.benchmark_id)
            return (
              <Button
                key={item.benchmark_id}
                type="button"
                variant="ghost"
                size="sm"
                aria-pressed={selected}
                disabled={!item.available}
                title={
                  item.available
                    ? `${item.instrument_name} · 截至 ${item.points.at(-1)?.date ?? '未知'} · 版本 ${item.revision}`
                    : (item.unavailable_reason ?? undefined)
                }
                className={
                  selected
                    ? 'border-0 bg-accent shadow-none'
                    : 'border-0 text-muted-foreground shadow-none'
                }
                style={
                  selected ? { color: benchmarkColors[item.benchmark_id] ?? '#71717a' } : undefined
                }
                onClick={() => toggle(item)}
              >
                <span className="size-2 rounded-full bg-current" />
                {item.name}
                <span className="font-mono text-[10px] opacity-70">{item.upstream_symbol}</span>
              </Button>
            )
          })}
        </div>
        <span
          role="status"
          aria-live="polite"
          className="ml-auto w-24 shrink-0 text-right text-xs text-muted-foreground"
        >
          {loading ? '读取基准库…' : refreshing ? '更新绩效…' : ''}
        </span>
      </div>
    </>
  )
}
