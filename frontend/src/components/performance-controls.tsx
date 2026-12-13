/** 回测和持续交易共用扣费前路径、基准选择及可用性说明。 */
import { ChartChoice } from '@/components/chart-choice'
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
      <div className="flex min-w-0 flex-1 items-center gap-1" data-testid="performance-controls">
        <div className="flex min-w-0 flex-1 items-center gap-1 overflow-x-auto whitespace-nowrap">
          <span className="mr-1 flex shrink-0 items-center gap-1.5 text-xs">
            <span className="size-2 rounded-full" style={{ backgroundColor: strategyColor }} />
            {strategyLabel}
          </span>
          <ChartChoice
            type="button"
            selected={showGross}
            disabled={!!grossUnavailableReason}
            title={grossUnavailableReason}
            aria-label={grossUnavailableReason ? `扣费前路径不可用：${grossUnavailableReason}` : '扣费前路径'}
            onClick={toggleGross}
          >
            扣费前路径
          </ChartChoice>
          <span className="mr-1 text-xs text-muted-foreground">对照基准</span>
          {!loaded && (
            <ChartChoice type="button" onClick={load}>
              选择对照基准
            </ChartChoice>
          )}
          {benchmarks.map((item) => {
            const selected = active.includes(item.benchmark_id)
            return (
              <ChartChoice
                key={item.benchmark_id}
                type="button"
                selected={selected}
                disabled={!item.available}
                title={
                  item.available
                    ? `${item.instrument_name} · 截至 ${item.points.at(-1)?.date ?? '未知'} · 版本 ${item.revision}`
                    : (item.unavailable_reason ?? undefined)
                }
                style={selected ? { color: benchmarkColors[item.benchmark_id] ?? '#71717a' } : undefined}
                onClick={() => toggle(item)}
              >
                <span className="size-2 rounded-full bg-current" />
                {item.name}
                <span className="font-mono text-[10px] opacity-70">{item.upstream_symbol}</span>
              </ChartChoice>
            )
          })}
        </div>
        <span
          role="status"
          aria-live="polite"
          className="shrink-0 text-xs text-muted-foreground empty:hidden"
        >
          {loading ? '读取基准库…' : refreshing ? '更新绩效…' : ''}
        </span>
      </div>
    </>
  )
}
