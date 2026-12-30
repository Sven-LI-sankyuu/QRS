import { msg, useLocale } from '@/lib/i18n'
/** 研究摘要先到先显示，告警和运行状态只采用完整查询。 */
import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Link } from '@tanstack/react-router'
import { alertEntries } from '@/lib/alerts'
import { ArrowRight, RefreshCw } from 'lucide-react'
import { AlertRibbon } from '@/components/alert-ribbon'
import { DescriptionTable, PageHeader, QueryError, Section } from '@/components/domain'
import { OverviewDeployments, OverviewResearch } from '@/components/overview-tables'
import { Button } from '@/components/ui/button'
import { Skeleton } from '@/components/ui/skeleton'
import { ViewTabs } from '@/components/view-tabs'
import { formatBeijingTime } from '@/lib/format'
import { Metrics, Focus, Pulse } from '@/components/overview-focus'
import { runtimeConfig } from '@/lib/runtime-config'
import { overviewQuery, overviewSummaryQuery } from '@/lib/page-queries'

const marketLabels = {
  get cn() {
    return msg('common.chinaAShares')
  },
  get us() {
    return msg('common.usEquities')
  },
  get commodities() {
    return msg('common.commodities')
  },
}

function OverviewSkeleton() {
  useLocale()
  return (
    <div className="space-y-6" aria-label={msg('common.loadingOverview')}>
      <Skeleton className="h-36 w-full" />
      {Array.from({ length: 4 }, (_, index) => (
        <div key={index} className="space-y-3 border-t pt-5">
          <Skeleton className="h-5 w-32" />
          <Skeleton className="h-32 w-full" />
        </div>
      ))}
    </div>
  )
}

export function OverviewPage() {
  useLocale()
  const local = runtimeConfig().allow_writes
  const [researchMode, setResearchMode] = useState('strategies')
  const query = useQuery(overviewQuery)
  const preview = useQuery({ ...overviewSummaryQuery, enabled: local && !query.data })
  const overview = query.data ?? (local && (!preview.isStale || query.isError) ? preview.data : undefined)
  const [lastGood, remember] = useState<string>()
  if (query.data && !Object.keys(query.data.errors).length && query.data.generated_at !== lastGood)
    remember(query.data.generated_at)
  const counts = overview?.counts
  const jobs = overview?.infrastructure.data_jobs
  const markets = overview?.infrastructure.markets ?? []
  const urgent = overview?.alerts.some(
    (item) => item.phase === 'current' && (item.severity === 'error' || item.source.startsWith('deployment:')),
  )
  const deployments =
    local &&
    query.data && overview &&
    (overview.deployments.length > 0 ? (
      <Section title={msg('common.deploymentStatus2')}>
        <OverviewDeployments items={overview.deployments} />
      </Section>
    ) : counts?.paper_deployments === 0 && counts.live_deployments === 0 ? (
      <Link
        to="/deployments"
        search={{ env: 'paper' }}
        className="border-y py-2 text-sm text-muted-foreground hover:underline"
      >
        {msg('guide.empty')}
      </Link>
    ) : null)
  const factors = researchMode === 'factors'
  return (
    <>
      <PageHeader
        title={msg('terms.overview')}
        actions={
          <div className="flex items-center gap-2">
            {local && !query.data && (
              <span role="status" className="text-xs text-muted-foreground">{msg('common.alertsPending')}</span>
            )}
            <AlertRibbon
              complete={!!query.data && !query.isError && !Object.keys(query.data.errors).length}
              alerts={alertEntries(query.data?.alerts ?? [])}
            />
            <Button
              variant="ghost"
              size="icon-sm"
              aria-label={msg('common.refreshOverview')}
              disabled={query.isFetching}
              onClick={() => void query.refetch()}
            >
              <RefreshCw className={query.isFetching ? 'animate-spin' : undefined} />
            </Button>
          </div>
        }
      />
      <div className="empty:hidden">
        {query.isError && query.data && (
          <p role="alert" className="text-sm text-destructive">
            {msg('common.refreshFailedLastSuccess', { v0: formatBeijingTime(query.data.generated_at) })}
          </p>
        )}
        <QueryError error={query.error as Error | null} />
        {lastGood && overview && Object.keys(overview.errors).length > 0 && (
          <p className="text-sm text-destructive">
            {msg('common.refreshFailedLastSuccess', { v0: formatBeijingTime(lastGood) })}
          </p>
        )}
        {Object.entries(overview?.errors ?? {}).map(([area, reason]) => (
          <p key={area} role="alert" className="text-sm text-destructive">
            {area} · {reason}
          </p>
        ))}
      </div>
      {query.isPending && !overview ? (
        <OverviewSkeleton />
      ) : (
        overview &&
        counts && (
          <>
            <Metrics summary={overview} />
            {urgent && deployments}
            <div className={local ? 'grid gap-4 xl:grid-cols-[minmax(0,1.63fr)_minmax(0,1fr)]' : ''}>
              <Focus summary={overview} />
              {local && <Pulse />}
            </div>
            {!urgent && deployments}
            {overview.strategy_count != null && (
              <>
                <Section title={msg('common.recentResearch2')}>
                  <ViewTabs
                    value={researchMode}
                    onChange={setResearchMode}
                    label={msg('common.researchType')}
                    options={[
                      { value: 'strategies', label: msg('common.activeStrategies') },
                      { value: 'factors', label: msg('common.activeFactors') },
                    ]}
                  />
                  <OverviewResearch overview={overview} factors={factors} />
                  <Link
                    to={factors ? '/factors' : '/strategies'}
                    className="mt-3 inline-flex items-center gap-2 text-sm hover:underline"
                  >
                    {factors ? msg('common.allFactors') : msg('common.allStrategies')}
                    <ArrowRight className="size-4" />
                  </Link>
                </Section>
              </>
            )}
            {local && query.isPending && <Skeleton className="h-28 w-full" />}
            {local && query.data && (
              <Section title={msg('common.infrastructureOverview')}>
                <DescriptionTable
                  rows={[
                    [
                      msg('common.threeMarkets'),
                      <div className="flex flex-wrap gap-x-6 gap-y-2">
                        {markets.map((item) => (
                          <Link
                            key={item.market}
                            to="/market-watch"
                            search={{ market: item.market }}
                            className="hover:underline"
                          >
                            {marketLabels[item.market]}{' '}
                            <span className="font-mono tabular-nums">
                              {item.last_published_session ?? msg('common.unpublished')}
                            </span>
                            <span
                              className={
                                item.lagging
                                  ? 'ml-2 text-amber-700 dark:text-amber-400'
                                  : 'ml-2 text-muted-foreground'
                              }
                            >
                              {item.target_session === null
                                ? msg('common.notConfigured')
                                : item.lagging
                                  ? msg('common.delayed')
                                  : msg('common.healthy')}
                            </span>
                          </Link>
                        ))}
                      </div>,
                    ],
                    [
                      msg('common.dataAndJobs'),
                      <Link to="/data" className="hover:underline">
                        {jobs ? (
                          <>
                            {msg('common.lastJobsSucceededFailedAuditedDatasets', {
                              v0: jobs.total,
                              v1: ' ',
                              v2: jobs.succeeded,
                              v3: ' ',
                              v4: jobs.failed,
                              v5: counts.audited_datasets ?? '—',
                              v6: ' ',
                            })}
                          </>
                        ) : (
                          msg('common.jobsUnavailable')
                        )}
                      </Link>,
                    ],
                  ]}
                />
              </Section>
            )}
          </>
        )
      )}
    </>
  )
}
