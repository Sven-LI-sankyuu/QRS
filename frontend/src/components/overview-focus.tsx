/** 首页只消费有界目录。行情快照独立读取，只有用户主动联网时才向终端询价。 */
import { useEffect, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Link } from '@tanstack/react-router'
import { ArrowUpRight, Check, Copy } from 'lucide-react'
import { msg, useLocale } from '@/lib/i18n'
import { formatPercent, formatNumber, formatBeijingTime, humanLabel, formatTrade } from '@/lib/format'
import { marketChangeClass } from '@/lib/market-colors'
import { runtimeConfig } from '@/lib/runtime-config'
import type { Overview } from '@/lib/schemas'
import type { components } from '@/lib/api-types.generated'
import { code, read, source, quoteBatches, quoteSources, type Quote } from '@/lib/terminal'
import { request } from '@/lib/watch-layouts'
import { Button } from './ui/button'
import { StatusBadge } from './domain'

type Result = Overview['recent_backtest_experiments'][number]
const tile = 'flex min-w-0 flex-col justify-between gap-1 p-4 hover:bg-muted/50'
const big = 'text-xl font-semibold tabular-nums sm:text-2xl'
const small = 'text-xs text-muted-foreground'

export function Metrics({ summary }: { summary: Overview }) {
  useLocale()
  const { counts: c } = summary
  const local = runtimeConfig().allow_writes
  const first = summary.recent_backtest_experiments[0]
  return (
    <div
      data-testid="overview-assets"
      className="grid grid-cols-2 overflow-hidden rounded-lg border bg-border text-sm gap-px lg:grid-cols-4 [&>*]:bg-background"
    >
      <div className="flex flex-col">
        <div className="px-4 pt-4">
          {msg('terms.deployments')} · {local ? msg('guide.active') : msg('common.status')}
          {!!c.deployment_issues && (
            <span className="ml-2 text-destructive">
              {msg('common.issues2', { v0: c.deployment_issues })}
            </span>
          )}
        </div>
        <div className="flex flex-1">
          {(['paper', 'live'] as const).map((env) => {
            const paper = env === 'paper'
            const active = paper ? c.active_paper : c.active_live
            return (
              <Link key={env} to="/deployments" search={{ env }} className={tile + ' flex-1 pt-1'}>
                <span className={big}>
                  {(local ? active : paper ? c.paper_deployments : c.live_deployments) ?? '—'}
                </span>
                <span className={small}>{paper ? msg('common.paper') : msg('common.live')}</span>
              </Link>
            )
          })}
        </div>
      </div>
      <Link to="/experiments" search={{ mode: 'backtest' }} className={tile}>
        <span>{msg('terms.strategyBacktests')}</span>
        <span className={big}>
          {c.completed_backtests ?? '—'} <span className={small}>{msg('common.completed')}</span>
        </span>
        <span className={small}>
          {msg('guide.latest')}{' '}
          <span className={marketChangeClass(first?.total_return ?? null)}>
            {formatPercent(first?.total_return)}
          </span>
        </span>
      </Link>
      <Link to="/experiments" search={{ mode: 'research' }} className={tile}>
        <span>{msg('terms.factorResearch')}</span>
        <span className={big}>
          {c.factors ?? '—'} <span className={small}>{msg('terms.factor')}</span>
        </span>
        <span className={small}>
          {msg('terms.factorExperiments')} · {c.factor_experiments ?? '—'}
        </span>
      </Link>
      <Link to="/data" className={tile}>
        <span>{local ? msg('guide.local') : msg('terms.data')}</span>
        {local ? (
          <>
            <span className={big}>
              {c.research_feeds ?? '—'} <span className={small}>{msg('guide.ready')}</span>
            </span>
            <span className={small}>{c.latest_feed_at ? formatBeijingTime(c.latest_feed_at) : '—'}</span>
          </>
        ) : (
          <span className="flex items-center gap-1">
            {msg('guide.catalog')}
            <ArrowUpRight className="size-4" />
          </span>
        )}
      </Link>
    </div>
  )
}

function Sparkline({ points }: { points: Result['trend'] }) {
  const times = points.map(([t]) => Date.parse(t))
  const values = points.flatMap(([, v]) => (v == null ? [] : [v]))
  if (values.length < 2 || !times.every(Number.isFinite) || times.at(-1)! <= times[0]) return null
  const min = Math.min(...values),
    delta = Math.max(...values) - min
  const path = points
    .map(([, v], i) => {
      if (v == null) return ''
      const x = 2 + (108 * (times[i] - times[0])) / (times.at(-1)! - times[0])
      const y = delta ? 33 - (30 * (v - min)) / delta : 18
      return (points[i - 1]?.[1] == null ? 'M' : 'L') + x + ' ' + y
    })
    .join(' ')
  return (
    <svg aria-hidden viewBox="0 0 112 36" className="h-9 w-28 shrink-0 text-sky-600 dark:text-sky-400">
      <path d={path} fill="none" stroke="currentColor" strokeWidth="1.65" strokeLinejoin="round" />
    </svg>
  )
}

function Prompts() {
  useLocale()
  const [status, show] = useState('')
  const prompts = [msg('guide.prompt0'), msg('guide.prompt1'), msg('guide.prompt2')]
  return (
    <div className="space-y-2">
      <p className="text-sm font-medium">{msg('guide.start')}</p>
      {prompts.map((text) => (
        <Button
          key={text}
          variant="outline"
          className="h-auto w-full justify-between whitespace-normal p-3 text-left text-xs leading-relaxed"
          onClick={async () => {
            try {
              await navigator.clipboard.writeText(text)
              show(text)
            } catch {
              show('error')
            }
          }}
        >
          {text}
          {status === text ? (
            <Check aria-label={msg('common.copied')} />
          ) : (
            <Copy aria-label={msg('common.copy')} />
          )}
        </Button>
      ))}
      {status === 'error' && <p role="alert">{msg('terminal.copyError')}</p>}
    </div>
  )
}

export function Focus({ summary }: { summary: Overview }) {
  useLocale()
  const results = [...summary.recent_backtest_experiments, ...summary.recent_factor_experiments].sort(
    (a, b) => b.created_at.localeCompare(a.created_at) || b.experiment_id.localeCompare(a.experiment_id),
  )
  const local = runtimeConfig().allow_writes
  const pending = summary.recent_experiments
    .filter((x) => x.status !== 'completed')
    .slice(0, results.length ? 1 : 3)
  return (
    <div className="@container min-w-0 rounded-lg border px-4 py-3">
      <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
        <h2 className="font-semibold">{msg('guide.focus')}</h2>
        <div className="flex flex-wrap gap-3 text-xs text-muted-foreground">
          <Link className="hover:underline" to="/experiments" search={{ mode: 'backtest' }}>
            {msg('common.allStrategyBacktests')} ↗
          </Link>
          <Link className="hover:underline" to="/experiments" search={{ mode: 'research' }}>
            {msg('common.allFactorExperiments')} ↗
          </Link>
        </div>
      </div>
      {local && summary.experiment_count === 0 ? (
        <Prompts />
      ) : (
        <div className="divide-y">
          {results.map((item) => {
            const research = summary.recent_factor_experiments.includes(item)
            const metric = item.research_preview[0]
            return (
              <Link
                key={item.experiment_id}
                to="/experiments/$experimentId"
                params={{ experimentId: item.experiment_id }}
                className="flex flex-wrap items-center justify-between gap-2 py-3 text-sm hover:bg-muted/40 @lg:flex-nowrap"
              >
                <div className="min-w-0 flex-auto">
                  <div className="font-medium">{item.name}</div>
                  <div className={small + ' mt-1 break-all'}>
                    {research ? msg('terms.factorResearch') : item.engine} · {item.scope}
                    {research && metric && (
                      <>
                        {' '}
                        · {metric.output_key} / {humanLabel(metric.stage)} / {metric.label_key}{' '}
                        {item.trend_horizon != null && msg('guide.days', { v0: item.trend_horizon })}
                      </>
                    )}
                  </div>
                  {item.result_note && (
                    <div className="text-xs text-amber-700 dark:text-amber-400">{item.result_note}</div>
                  )}
                </div>
                <Sparkline points={item.trend} />
                <div className="ml-auto shrink-0 text-right tabular-nums">
                  {research ? (
                    metric ? (
                      <>
                        <div>
                          {humanLabel(metric.metric)}{' '}
                          {metric.unit === 'ratio' || metric.unit === 'decimal_return'
                            ? formatPercent(metric.value == null ? null : metric.value * 100)
                            : formatNumber(metric.value, 4)}
                        </div>
                        <div className={small}>
                          {metric.sample_count}/{metric.sample_total} ·{' '}
                          {metric.reason
                            ? humanLabel(metric.reason)
                            : metric.sample_unit === 'periods'
                              ? msg('common.validPeriods')
                              : metric.sample_unit === 'asset_time_cells'
                                ? msg('common.validInstrumentObservations')
                                : humanLabel(metric.sample_unit)}
                        </div>
                      </>
                    ) : (
                      msg('common.noSummaryStatistics')
                    )
                  ) : (
                    <>
                      <div className={marketChangeClass(item.total_return)}>
                        {formatPercent(item.total_return)}
                      </div>
                      <div className={small}>
                        {msg('terms.maximumDrawdown')} {formatPercent(item.max_ddpercent)}
                      </div>
                    </>
                  )}
                </div>
              </Link>
            )
          })}
          {!results.length && summary.experiment_count != null && (
            <p className="py-3 text-sm text-muted-foreground">{msg('guide.unready')}</p>
          )}
          {pending.map((item) => (
            <Link
              key={item.experiment_id}
              to="/experiments/$experimentId"
              params={{ experimentId: item.experiment_id }}
              className="flex justify-between gap-2 py-2 text-sm"
            >
              <span>{item.name}</span>
              <StatusBadge status={item.status} />
            </Link>
          ))}
        </div>
      )}
    </div>
  )
}

export function Pulse() {
  useLocale()
  const [batchKeys, requestQuotes] = useState<string[]>()
  const [responses, update] = useState<Record<string, Quote | string>>({})
  useEffect(() => {
    if (!batchKeys) return
    const controller = new AbortController()
    const { signal } = controller
    const run = async (batches: string[][]) => {
      for (const batch of batches) {
        if (signal.aborted) return
        const timeout = AbortSignal.timeout(8000)
        let results: Record<string, Quote | string>
        try {
          const rows = await read<Quote[]>(
            'quotes',
            { keys: batch.join(',') },
            AbortSignal.any([signal, timeout]),
          )
          results = Object.fromEntries(
            batch.map((k) => [k, rows.find((r) => r.key === k) ?? msg('guide.missing')]),
          )
        } catch (error) {
          const message = timeout.aborted
            ? msg('terminal.timeout')
            : error instanceof Error && !(error instanceof TypeError)
              ? error.message
              : msg('terminal.failure')
          results = Object.fromEntries(batch.map((k) => [k, message]))
        }
        if (!signal.aborted) update((old) => ({ ...old, ...results }))
      }
    }
    for (const work of quoteSources(quoteBatches(batchKeys))) void run(work)
    return () => controller.abort()
  }, [batchKeys])
  const snapshot = useQuery({
    queryKey: ['overview-pulse'],
    retry: false,
    refetchOnWindowFocus: false,
    queryFn: ({ signal }) =>
      request<components['schemas']['Pulse']>(
        'pulse',
        undefined,
        AbortSignal.any([signal, AbortSignal.timeout(5000)]),
      ),
  })
  const keys = snapshot.data?.keys ?? []
  return (
    <div className="@container min-w-0 rounded-lg border px-4 py-3">
      <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
        <Link to="/market-watch" className="font-semibold hover:underline">
          {msg('guide.pulse')} ↗
        </Link>
        {keys.length > 0 && (
          <Button
            size="sm"
            variant="ghost"
            className="h-6 text-xs text-muted-foreground"
            onClick={() => {
              update({})
              requestQuotes([...keys])
            }}
          >
            {msg('guide.fetch')}
          </Button>
        )}
      </div>
      {snapshot.isError && (
        <p role="alert" className="text-sm text-destructive">
          {msg('terminal.invalid')}
        </p>
      )}
      <div className="divide-y">
        {keys.map((key) => {
          const response = batchKeys ? responses[key] : snapshot.data?.quotes.find((r) => r.key === key)
          const row = typeof response === 'string' ? undefined : response
          const change =
            row?.previous != null && row.previous !== 0 ? (row.price / row.previous - 1) * 100 : null
          return (
            <Link
              to="/market-watch"
              search={{ symbol: key }}
              key={key}
              className="flex flex-wrap items-center justify-between gap-1 py-2 text-xs hover:bg-muted/40"
            >
              <span className="font-medium" title={source(key)}>
                {code(key)}{' '}
                {key.startsWith('mark:')
                  ? msg('terminal.mark')
                  : key.startsWith('perp:')
                    ? msg('terminal.perp')
                    : ''}
              </span>
              {row ? (
                <>
                  <span className="ml-auto tabular-nums">{formatTrade(row.price)}</span>
                  <span className={marketChangeClass(change)}>{formatPercent(change)}</span>
                  <span className="w-full text-right text-[11px] text-muted-foreground">
                    {formatBeijingTime(new Date(row.at * 1000).toISOString())} ·{' '}
                    {row.basis === 'previous' ? msg('common.previousClose') : row.basis}{' '}
                    {row.status === 'delayed'
                      ? msg('terminal.delayed')
                      : row.status === 'closed'
                        ? msg('terminal.closed')
                        : ''}
                  </span>
                </>
              ) : (
                <span className="text-muted-foreground">
                  {typeof response === 'string'
                    ? response
                    : batchKeys?.includes(key)
                      ? msg('common.pending')
                      : msg('guide.missing')}
                </span>
              )}
            </Link>
          )
        })}
      </div>
    </div>
  )
}
