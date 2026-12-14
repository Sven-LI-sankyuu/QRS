import { msg, useLocale } from '@/lib/i18n'
/** 聚合首页五段纵览，共用一次摘要请求并把异常送入顶栏浮层。 */
import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Link } from '@tanstack/react-router'
import { AlertCircle, ArrowRight, RefreshCw } from 'lucide-react'
import { AlertRibbon } from '@/components/alert-ribbon'
import { DescriptionTable, PageHeader, QueryError, Section } from '@/components/domain'
import { OverviewDeployments, OverviewExperiments, OverviewResearch } from '@/components/overview-tables'
import { Button } from '@/components/ui/button'
import { Skeleton } from '@/components/ui/skeleton'
import { ViewTabs } from '@/components/view-tabs'
import { formatBeijingTime } from '@/lib/format'
import { api } from '@/lib/api'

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
  const [dismissed, setDismissed] = useState<string[]>([])
  const [experimentMode, setExperimentMode] = useState('backtest')
  const [researchMode, setResearchMode] = useState('strategies')
  const query = useQuery({
    queryKey: ['overview'],
    queryFn: ({ signal }) => api.overview(AbortSignal.any([signal, AbortSignal.timeout(30_000)])),
    staleTime: 30_000,
    refetchInterval: 30_000,
  })
  const overview = query.data
  const stalePaper = overview?.deployments.some(
    (item) => item.environment === 'paper' && item.health === 'stale',
  )
  const keys = overview?.alerts.map((item) => item.occurrence + '/' + item.severity) ?? []
  const collapsed = keys.length > 0 && keys.every((key) => dismissed.includes(key))
  // 成功刷新后剔除已解除的对象，同一问题再次出现时重新展开。
  if (overview && dismissed.some((key) => !keys.includes(key))) {
    setDismissed(dismissed.filter((key) => keys.includes(key)))
  }
  const counts = overview?.counts
  const jobs = overview?.infrastructure.data_jobs
  const markets = overview?.infrastructure.markets ?? []
  const lagging = markets.filter((item) => item.lagging).length
  const published = markets
    .map((item) => item.last_published_session)
    .filter(Boolean)
    .sort()
    .at(-1)
  const research = experimentMode === 'research'
  const factors = researchMode === 'factors'
  return (
    <>
      <PageHeader
        title={msg('terms.overview')}
        actions={
          <div className="flex items-center gap-2">
            {collapsed && !!overview?.alerts.length && (
              <Button
                variant="outline"
                size="sm"
                onClick={() => setDismissed([])}
                className="text-destructive"
              >
                <AlertCircle />
                {msg('common.issues', { v0: overview.alerts.length })}
              </Button>
            )}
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
      {overview && (
        <AlertRibbon alerts={overview.alerts} collapsed={collapsed} onCollapse={() => setDismissed(keys)} />
      )}
      <div className="pt-6 lg:pt-2">
        {query.isError && overview && (
          <p role="alert" className="text-sm text-destructive">
            {msg('common.refreshFailedLastSuccess', { v0: formatBeijingTime(overview.generated_at) })}
          </p>
        )}
        <QueryError error={query.error as Error | null} />
        {Object.entries(overview?.errors ?? {}).map(([area, reason]) => (
          <p key={area} role="alert" className="text-sm text-destructive">
            {area} · {reason}
          </p>
        ))}
      </div>
      {query.isPending ? (
        <OverviewSkeleton />
      ) : (
        overview &&
        counts && (
          <>
            <div data-testid="overview-assets">
              {stalePaper && !!counts.backtest_experiments && (
                <Link to="/experiments" search={{ mode: 'backtest' }} className="mb-3 block text-sm underline">
                  {msg('experiment.paperScope')}
                </Link>
              )}
              <DescriptionTable
                columns={2}
                rows={[
                  [
                    msg('terms.deployments'),
                    <Link to="/deployments" search={{ env: 'paper' }} className="hover:underline">
                      {msg('common.paperLive', {
                        v0: counts.paper_deployments ?? '—',
                        v1: counts.live_deployments ?? '—',
                      })}
                      {counts.deployment_issues != null && counts.deployment_issues > 0 && (
                        <span className="ml-2 text-destructive">
                          {msg('common.issues2', { v0: counts.deployment_issues })}
                        </span>
                      )}
                    </Link>,
                  ],
                  [
                    msg('common.experiments'),
                    <Link to="/experiments" search={{ mode: 'backtest' }} className="hover:underline">
                      {msg('common.backtestsFactorStudies', {
                        v0: counts.backtest_experiments ?? '—',
                        v1: counts.factor_experiments ?? '—',
                      })}
                    </Link>,
                  ],
                  [
                    msg('terms.strategyLibrary'),
                    <Link to="/strategies" className="hover:underline">
                      {msg('common.registeredStrategies', { v0: counts.strategies ?? '—' })}
                    </Link>,
                  ],
                  [
                    msg('terms.factorLibrary'),
                    <Link to="/factors" className="hover:underline">
                      {msg('common.registeredFactors', { v0: counts.factors ?? '—' })}
                    </Link>,
                  ],
                  [
                    msg('common.dataAssets'),
                    <Link to="/data" className="hover:underline">
                      {msg('common.datasetsVersions', {
                        v0: counts.datasets ?? '—',
                        v1: counts.dataset_versions ?? '—',
                      })}
                    </Link>,
                  ],
                  [
                    msg('common.marketStatus'),
                    <Link to="/market-watch" className="hover:underline">
                      {lagging
                        ? msg('common.marketsDelayed', { v0: lagging })
                        : markets.length === 3 && markets.every((m) => m.target_session)
                          ? msg('common.allThreeMarketsHealthy')
                          : msg('common.coverageUnverified')}{' '}
                      · {published ?? msg('common.unpublished')}
                    </Link>,
                  ],
                ]}
              />
            </div>
            {overview.deployments.length > 0 && (
              <Section title={msg('common.deploymentStatus2')}>
                <OverviewDeployments items={overview.deployments} />
              </Section>
            )}
            {overview.strategy_count != null && (
              <>
                <Section title={msg('common.recentResults')}>
                  <ViewTabs
                    value={experimentMode}
                    onChange={setExperimentMode}
                    label={msg('common.experimentType')}
                    options={[
                      { value: 'backtest', label: msg('common.strategyBacktests') },
                      { value: 'research', label: msg('common.factorStudies') },
                    ]}
                  />
                  <OverviewExperiments
                    research={research}
                    items={
                      research ? overview.recent_factor_experiments : overview.recent_backtest_experiments
                    }
                  />
                  <Link
                    to="/experiments"
                    search={{ mode: research ? 'research' : 'backtest' }}
                    className="mt-3 inline-flex items-center gap-2 text-sm hover:underline"
                  >
                    {research ? msg('common.allFactorExperiments') : msg('common.allStrategyBacktests')}
                    <ArrowRight className="size-4" />
                  </Link>
                </Section>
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
          </>
        )
      )}
    </>
  )
}
