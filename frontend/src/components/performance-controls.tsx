import { msg, useLocale } from '@/lib/i18n'
/** 回测和持续交易共用扣费前路径、基准选择及可用性说明。 */
import { Check, ChevronDown, LoaderCircle, TriangleAlert } from 'lucide-react'
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover'
import { ChartChoice } from '@/components/chart-choice'
import type { BenchmarkOverlay } from '@/lib/schemas'
import { benchmarkColors, strategyColor } from '@/lib/deployment-schemas'

export function PerformanceControls({
  strategyLabel = msg('terms.strategy'),
  showGross,
  toggleGross,
  grossUnavailableReason,
  catalogError,
  retryCatalog,
  seriesStatus,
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
  catalogError: Error | null
  retryCatalog: () => void
  seriesStatus?: ReadonlyMap<
    string,
    {
      isFetching: boolean
      error: Error | null
      data?: BenchmarkOverlay
      refetch: () => Promise<unknown>
    }
  >
  load: () => void
  loading: boolean
  benchmarks: BenchmarkOverlay[]
  active: string[]
  toggle: (item: BenchmarkOverlay) => void
  refreshing?: boolean
}) {
  useLocale()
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
            aria-label={
              grossUnavailableReason
                ? msg('review.grossPathUnavailable', { v0: grossUnavailableReason })
                : msg('review.beforeCosts')
            }
            onClick={toggleGross}
          >
            {msg('review.beforeCosts')}
          </ChartChoice>
          <Popover
            onOpenChange={(open) => {
              if (open) load()
            }}
          >
            <PopoverTrigger
              render={<ChartChoice onPointerEnter={load} onFocus={load} />}
              aria-label={msg('review.selectBenchmark')}
            >
              {msg('review.selectBenchmark')}
              <ChevronDown className="size-3" />
            </PopoverTrigger>
            <PopoverContent align="start" className="w-64 gap-0.5 p-1 text-xs">
              {loading ? (
                <span role="status" className="p-2 text-muted-foreground">
                  {msg('review.loadingBenchmarks')}
                </span>
              ) : catalogError ? (
                <ChartChoice onClick={retryCatalog}>
                  {msg('review.failedToLoadQuotes')} · {msg('common.retry')}
                </ChartChoice>
              ) : benchmarks.length === 0 ? (
                <span className="p-2 text-muted-foreground">{msg('review.quotesUnavailable')}</span>
              ) : (
                benchmarks.map((item) => {
                  const id = item.benchmark_id
                  const status = seriesStatus?.get(id)
                  const selected = active.includes(id)
                  const last = status?.data?.points.at(-1)
                  return (
                    <div key={id} className="flex items-center gap-1">
                      <ChartChoice
                        className="h-8 min-w-0 flex-1 justify-start gap-2 px-2"
                        selected={selected}
                        disabled={!item.available}
                        title={
                          last
                            ? msg('review.throughVersion', {
                                v0: item.instrument_name,
                                v1: last.date,
                                v2: status?.data?.revision ?? item.revision,
                              })
                            : (item.unavailable_reason ?? item.instrument_name)
                        }
                        onClick={() => toggle(item)}
                      >
                        <span
                          className="size-2 rounded-full"
                          style={{ backgroundColor: benchmarkColors[id] ?? '#71717a' }}
                        />
                        <span className="truncate">{item.name}</span>
                        <span className="ml-auto font-mono text-[10px] opacity-70">
                          {item.upstream_symbol}
                        </span>
                        {status?.isFetching ? (
                          <LoaderCircle className="size-3 animate-spin" />
                        ) : selected ? (
                          <Check className="size-3" />
                        ) : (
                          <span className="size-3" />
                        )}
                      </ChartChoice>
                      {status?.error && (
                        <ChartChoice title={status.error.message} onClick={() => void status.refetch()}>
                          {msg('common.retry')}
                        </ChartChoice>
                      )}
                    </div>
                  )
                })
              )}
            </PopoverContent>
          </Popover>
          {benchmarks
            .filter((item) => active.includes(item.benchmark_id))
            .map((item) => {
              const status = seriesStatus?.get(item.benchmark_id)
              return (
                <ChartChoice
                  key={item.benchmark_id}
                  selected
                  onClick={() => toggle(item)}
                  title={status?.error?.message ?? item.name}
                  aria-busy={status?.isFetching}
                  style={{ color: benchmarkColors[item.benchmark_id] ?? '#71717a' }}
                >
                  {status?.isFetching ? (
                    <LoaderCircle className="size-3 animate-spin" />
                  ) : status?.error ? (
                    <TriangleAlert className="size-3" />
                  ) : (
                    <span className="size-2 rounded-full bg-current" />
                  )}
                  {item.upstream_symbol}
                  {status?.error && <span role="alert">{msg('review.failedToLoadQuotes')}</span>}
                </ChartChoice>
              )
            })}
        </div>
        <span
          role="status"
          aria-live="polite"
          className="shrink-0 text-xs text-muted-foreground empty:hidden"
        >
          {refreshing ? msg('review.updatingPerformance') : ''}
        </span>
      </div>
    </>
  )
}
