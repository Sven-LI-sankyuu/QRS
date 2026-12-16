import { factorKind } from '@/lib/format'
import { msg, useLocale } from '@/lib/i18n'
import { formatBeijingTime } from '@/lib/format'
/** 首页有界摘要表，只呈现聚合接口返回的事实，不发起逐行请求。 */
import type { ReactNode } from 'react'
import { Link } from '@tanstack/react-router'
import { EmptyState } from '@/components/domain'
import { Badge } from '@/components/ui/badge'
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table'
import { gateLabels, healthLabels, lifecycleLabels } from '@/lib/deployment-labels'
import { formatDate, formatMetric, formatNumber, humanLabel } from '@/lib/format'
import type { Overview } from '@/lib/schemas'
import { marketChangeClass } from '@/lib/market-colors'

const numeric = 'text-right font-mono tabular-nums'

function SummaryTable({
  headers,
  children,
}: {
  headers: Array<{ title: string; numeric?: boolean }>
  children: ReactNode
}) {
  return (
    <div className="overflow-x-auto">
      <Table>
        <TableHeader>
          <TableRow>
            {headers.map((item) => (
              <TableHead key={item.title} className={item.numeric ? numeric : undefined}>
                {item.title}
              </TableHead>
            ))}
          </TableRow>
        </TableHeader>
        <TableBody>{children}</TableBody>
      </Table>
    </div>
  )
}

export function OverviewDeployments({ items }: { items: Overview['deployments'] }) {
  useLocale()
  return (
    <SummaryTable
      headers={[
        { title: msg('terms.deployment') },
        { title: msg('common.strategy') },
        { title: msg('common.deploymentStatus') },
        { title: msg('terms.accountEquity'), numeric: true },
        { title: msg('terms.cumulativeReturn'), numeric: true },
        { title: msg('common.latestRecord') },
      ]}
    >
      {items.map((item) => (
        <TableRow key={item.deployment_id}>
          <TableCell className="min-w-48 max-w-64">
            <Link
              to="/deployments/$deploymentId"
              params={{ deploymentId: item.deployment_id }}
              className="font-medium hover:underline"
            >
              {item.name}
            </Link>
            <Badge variant="outline" className="ml-2">
              {item.environment === 'paper' ? msg('common.paper') : msg('common.live')}
            </Badge>
            {item.first_issue && (
              <p className="mt-1 truncate text-xs text-destructive" title={item.first_issue}>
                {item.first_issue}
              </p>
            )}
          </TableCell>
          <TableCell className="max-w-36 whitespace-normal">
            {item.strategy_id ? (
              <Link
                to="/strategies/$strategyId"
                params={{ strategyId: item.strategy_id }}
                className="hover:underline"
              >
                {item.strategy_name}
              </Link>
            ) : (
              <span>{msg('common.accountMonitoring')}</span>
            )}
          </TableCell>
          <TableCell>
            <div className="flex max-w-56 flex-wrap gap-1">
              <Badge variant="secondary">{lifecycleLabels[item.lifecycle]}</Badge>
              <Badge variant="outline">{gateLabels[item.execution_gate]}</Badge>
              <Badge variant={item.first_issue ? 'destructive' : 'secondary'}>
                {healthLabels[item.health]}
              </Badge>
            </div>
          </TableCell>
          <TableCell className={numeric}>
            {item.latest_equity == null ? '—' : `${formatNumber(item.latest_equity)} ${item.currency}`}
          </TableCell>
          <TableCell className={`${numeric} ${marketChangeClass(item.change_percent)}`}>
            {formatMetric(item.change_percent, 'percent')}
            <div className="text-xs text-muted-foreground">
              {item.return_session_date ?? msg('common.returnsUnverified')}
            </div>
          </TableCell>
          <TableCell className="font-mono text-xs tabular-nums" title={item.latest_fact_at ?? undefined}>
            {item.latest_fact_at ? formatBeijingTime(item.latest_fact_at).slice(0, 16) : '—'}
          </TableCell>
        </TableRow>
      ))}
    </SummaryTable>
  )
}

export function OverviewResearch({ overview, factors }: { overview: Overview; factors: boolean }) {
  useLocale()
  const items = factors ? overview.recent_factors : overview.recent_strategies
  if (!items.length) return <EmptyState>{msg('common.noResearchYet')}</EmptyState>
  return (
    <SummaryTable
      headers={[
        { title: factors ? msg('terms.factor') : msg('terms.strategy') },
        { title: factors ? msg('common.category') : msg('common.function') },
        { title: factors ? msg('common.theme') : msg('common.engine') },
        { title: msg('common.relatedExperiments'), numeric: true },
        ...(!factors ? [{ title: msg('common.relatedDeployments'), numeric: true }] : []),
        { title: msg('common.recentResearch') },
      ]}
    >
      {items.map((item) => (
        <TableRow key={'factor_id' in item ? item.factor_id : item.strategy_id}>
          <TableCell className="min-w-48 max-w-80">
            {'factor_id' in item ? (
              <Link
                to="/factors/$factorId"
                params={{ factorId: item.factor_id }}
                className="font-medium hover:underline"
              >
                {item.name}
              </Link>
            ) : (
              <Link
                to="/strategies/$strategyId"
                params={{ strategyId: item.strategy_id }}
                className="font-medium hover:underline"
              >
                {item.name}
              </Link>
            )}
            <p className="mt-1 line-clamp-1 text-xs text-muted-foreground" title={item.description}>
              {item.description}
            </p>
          </TableCell>
          <TableCell>
            {'primary_kind' in item
              ? factorKind(item.primary_kind)
              : humanLabel(item.strategy_functional_kind)}
          </TableCell>
          <TableCell>
            {'themes' in item
              ? item.themes.map(humanLabel).join('、')
              : item.backtest_engines.map((engine) => humanLabel(engine)).join('、')}
          </TableCell>
          <TableCell className={numeric}>
            {'research_count' in item ? item.research_count : item.experiment_count}
          </TableCell>
          {'deployment_count' in item && (
            <TableCell className={numeric}>{item.deployment_count ?? '—'}</TableCell>
          )}
          <TableCell className="font-mono text-xs tabular-nums">
            {formatDate('latest_research_at' in item ? item.latest_research_at : item.last_experiment_at)}
          </TableCell>
        </TableRow>
      ))}
    </SummaryTable>
  )
}
