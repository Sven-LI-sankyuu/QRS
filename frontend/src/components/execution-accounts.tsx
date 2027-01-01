/** 展示最近一次已提交的账户事实。权限、策略和核对进度分开，页面没有交易控制。 */
import type { UseQueryResult } from '@tanstack/react-query'
import { DescriptionTable, LoadingState, QueryError, Section } from '@/components/domain'
import { Badge } from '@/components/ui/badge'
import { formatMoney, zonedTime } from '@/lib/format'
import { msg, useLocale } from '@/lib/i18n'
import type { components } from '@/lib/api-types.generated'

const brokers = { paper_sim: 'PaperSim', ibkr: 'IBKR', alpaca: 'Alpaca' }

type Directory = components['schemas']['ExecutionDirectory']

function gapWindow(since: string, deadline: string) {
  const start = zonedTime(since)
  const end = zonedTime(deadline)
  return start + ' → ' + (start.slice(0, 10) === end.slice(0, 10) ? end.slice(11) : end) + ' UTC'
}

export function ExecutionAccounts({ accounts, query }: {
  accounts: Directory['accounts'] | undefined
  query: UseQueryResult<Directory>
}) {
  useLocale()
  if (query.isPending) return <LoadingState>{msg('deployment.loadingDeployments')}</LoadingState>
  if (query.isError) return <QueryError error={query.error} />
  const { unavailable } = query.data
  const mode = {
    ACTIVE: msg('deployment.execution.ACTIVE'),
    REDUCE_ONLY: msg('deployment.execution.REDUCE_ONLY'),
    HALTED: msg('deployment.execution.HALTED'),
  }
  if (!accounts || (!accounts.length && !unavailable)) return null
  return (
    <Section title={msg('deployment.latestAccountRecords')}>
      {unavailable > 0 && (
        <p role="alert" className="mb-3 text-sm text-destructive">
          {msg('deployment.execution.unavailable', { n: unavailable })}
        </p>
      )}
      <div className="divide-y">
        {accounts.map((item) => (
          <article key={item.release} className="min-w-0 space-y-3 py-3 first:pt-0">
            <div className="flex flex-wrap items-center gap-x-3 gap-y-2 text-sm">
              <strong className="break-all font-medium">{item.name}</strong>
              <span className="break-all text-muted-foreground">{brokers[item.broker]} · {item.strategy}</span>
              <time className="text-xs tabular-nums text-muted-foreground md:ml-auto" dateTime={item.as_of}>
                {zonedTime(item.as_of)} UTC
              </time>
            </div>
            <div className="flex flex-wrap items-center gap-2">
              <Badge variant="outline">{mode[item.mode]}</Badge>
              {item.all_stopped && <Badge variant="destructive">{msg('deployment.execution.veto')}</Badge>}
              {item.paused && <Badge variant="secondary">{msg('deployment.execution.paused')}</Badge>}
              <Badge variant={item.matched ? 'outline' : 'destructive'}>
                {item.matched ? msg('deployment.execution.checked') : msg('deployment.execution.mismatch')}
              </Badge>
              <span className="text-xs tabular-nums">{msg('deployment.execution.pending', { n: item.pending })}</span>
              {item.unknown > 0 && (
                <Badge variant="destructive">{msg('deployment.execution.unknown', { n: item.unknown })}</Badge>
              )}
              <span className="text-xs tabular-nums">{msg('deployment.execution.fills', { n: item.fills })}</span>
              {item.unpriced_fees > 0 && (
                <Badge variant="secondary">{msg('deployment.execution.fees', { n: item.unpriced_fees })}</Badge>
              )}
              {item.unassigned_fees > 0 && (
                <Badge variant="secondary">{msg('deployment.execution.unassigned', { n: item.unassigned_fees })}</Badge>
              )}
            </div>
            {item.holdings.map((holding) => (
              <div key={holding.owner + '/' + holding.symbol} className="flex flex-wrap items-center gap-2 text-sm tabular-nums">
                <strong>{holding.symbol}</strong>
                <span>{msg('deployment.execution.units', { n: holding.quantity })}</span>
                <span className="break-all text-muted-foreground">{holding.owner}</span>
                {holding.stop !== null && (
                  <span>{msg('deployment.execution.protected', { n: holding.protected, price: formatMoney(Number(holding.stop)) })}</span>
                )}
                {holding.revoked && <Badge variant="destructive">{msg('deployment.execution.revoked')}</Badge>}
                {holding.gap > 0 && (
                  <span className="text-destructive">
                    {msg('deployment.execution.gap', { n: holding.gap })}
                    {holding.since && holding.deadline && (
                      <time dateTime={holding.since} title={holding.since + ' → ' + holding.deadline}>
                        {' · '}{gapWindow(holding.since, holding.deadline)}
                      </time>
                    )}
                  </span>
                )}
              </div>
            ))}
            <details className="text-sm">
              <summary className="w-fit cursor-pointer text-muted-foreground">
                {msg('deployment.execution.details')} · <code>{item.release.slice(0, 12)}</code>
              </summary>
              <div className="mt-2 tabular-nums">
                <DescriptionTable columns={2} rows={[
                  [msg('deployment.latestEquity'), formatMoney(Number(item.equity))],
                  [msg('deployment.cash', { v0: 'USD' }), formatMoney(Number(item.cash))],
                  [msg('deployment.execution.buy'), formatMoney(Number(item.spent))],
                  [msg('deployment.execution.budget'), formatMoney(Number(item.remaining))],
                  [msg('deployment.execution.reserved'), formatMoney(Number(item.reserved))],
                  [msg('deployment.execution.held'), formatMoney(Number(item.fee_hold))],
                  [msg('deployment.readiness.accountTime'), zonedTime(item.snapshot_at) + ' UTC'],
                  [msg('deployment.execution.indices'), item.revision + ' / ' + item.sequence],
                ]} />
              </div>
            </details>
          </article>
        ))}
      </div>
    </Section>
  )
}
