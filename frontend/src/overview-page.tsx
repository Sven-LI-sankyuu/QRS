/** 聚合首页五段纵览，共用一次摘要请求并把异常送入顶栏浮层。 */
import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Link } from '@tanstack/react-router'
import { AlertCircle, ArrowRight, RefreshCw } from 'lucide-react'
import { AlertRibbon } from '@/components/alert-ribbon'
import { DescriptionTable, PageHeader, QueryError, Section } from '@/components/domain'
import {
  OverviewDeployments,
  OverviewExperiments,
  OverviewResearch,
} from '@/components/overview-tables'
import { Button } from '@/components/ui/button'
import { Skeleton } from '@/components/ui/skeleton'
import { ViewTabs } from '@/components/view-tabs'
import { formatBeijingTime } from '@/lib/format'
import { api } from '@/lib/api'

const marketLabels = { cn: 'A 股', us: '美股', commodities: '大宗商品' }

function OverviewSkeleton() {
  return (
    <div className="space-y-6" aria-label="正在读取概览">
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
        title="概览"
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
                {overview.alerts.length} 项异常
              </Button>
            )}
            <Button
              variant="ghost"
              size="icon-sm"
              aria-label="刷新概览"
              disabled={query.isFetching}
              onClick={() => void query.refetch()}
            >
              <RefreshCw className={query.isFetching ? 'animate-spin' : undefined} />
            </Button>
          </div>
        }
      />
      {overview && (
        <AlertRibbon
          alerts={overview.alerts}
          collapsed={collapsed}
          onCollapse={() => setDismissed(keys)}
        />
      )}
      <div className="pt-6 lg:pt-2">
        {query.isError && overview && (
          <p role="alert" className="text-sm text-destructive">
            刷新失败，上次成功 {formatBeijingTime(overview.generated_at)}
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
              <DescriptionTable
                columns={2}
                rows={[
                  [
                    '策略部署',
                    <Link to="/deployments" search={{ env: 'paper' }} className="hover:underline">
                      模拟 {counts.paper_deployments ?? '—'} / 实盘 {counts.live_deployments ?? '—'}
                      {counts.deployment_issues != null && counts.deployment_issues > 0 && (
                        <span className="ml-2 text-destructive">
                          {counts.deployment_issues} 异常
                        </span>
                      )}
                    </Link>,
                  ],
                  [
                    '研究实验',
                    <Link
                      to="/experiments"
                      search={{ mode: 'backtest' }}
                      className="hover:underline"
                    >
                      回测 {counts.backtest_experiments ?? '—'} / 因子统计 {counts.factor_experiments ?? '—'}
                    </Link>,
                  ],
                  [
                    '策略库',
                    <Link to="/strategies" className="hover:underline">
                      {counts.strategies ?? '—'} 个已登记策略
                    </Link>,
                  ],
                  [
                    '因子库',
                    <Link to="/factors" className="hover:underline">
                      {counts.factors ?? '—'} 个已登记因子
                    </Link>,
                  ],
                  [
                    '数据资产',
                    <Link to="/data" className="hover:underline">
                      {counts.datasets ?? '—'} 个数据集 / {counts.dataset_versions ?? '—'} 个版本
                    </Link>,
                  ],
                  [
                    '看盘状态',
                    <Link to="/market-watch" className="hover:underline">
                      {lagging ? `${lagging} 个市场滞后` : markets.length === 3 && markets.every((m) => m.target_session) ? '三市场正常' : '覆盖未核实'} · {published ?? '暂无发布'}
                    </Link>,
                  ],
                ]}
              />
            </div>
            {overview.deployments.length > 0 && (
              <Section title="部署运行态势">
                <OverviewDeployments items={overview.deployments} />
              </Section>
            )}
            {!overview.errors["研究索引"] && <>
            <Section title="近期实验结论">
              <ViewTabs
                value={experimentMode}
                onChange={setExperimentMode}
                label="实验类别"
                options={[
                  { value: 'backtest', label: '策略回测' },
                  { value: 'research', label: '因子统计' },
                ]}
              />
              <OverviewExperiments
                research={research}
                items={
                  research
                    ? overview.recent_factor_experiments
                    : overview.recent_backtest_experiments
                }
              />
              <Link
                to="/experiments"
                search={{ mode: research ? 'research' : 'backtest' }}
                className="mt-3 inline-flex items-center gap-2 text-sm hover:underline"
              >
                {research ? '查看全部因子统计实验' : '查看全部策略回测实验'}
                <ArrowRight className="size-4" />
              </Link>
            </Section>
            <Section title="近期活跃研究">
              <ViewTabs
                value={researchMode}
                onChange={setResearchMode}
                label="研究类别"
                options={[
                  { value: 'strategies', label: '活跃策略' },
                  { value: 'factors', label: '活跃因子' },
                ]}
              />
              <OverviewResearch overview={overview} factors={factors} />
              <Link
                to={factors ? '/factors' : '/strategies'}
                className="mt-3 inline-flex items-center gap-2 text-sm hover:underline"
              >
                {factors ? '查看全部因子' : '查看全部策略'}
                <ArrowRight className="size-4" />
              </Link>
            </Section>
            </>}
            <Section title="基础设施快览">
              <DescriptionTable
                rows={[
                  [
                    '看盘三市场',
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
                            {item.last_published_session ?? '暂无发布'}
                          </span>
                          <span
                            className={
                              item.lagging
                                ? 'ml-2 text-amber-700 dark:text-amber-400'
                                : 'ml-2 text-muted-foreground'
                            }
                          >
                            {item.target_session === null ? '未配置' : item.lagging ? '滞后' : '正常'}
                          </span>
                        </Link>
                      ))}
                    </div>,
                  ],
                  [
                    '数据与作业',
                    <Link to="/data" className="hover:underline">
                      {jobs ? <>最近 {jobs.total} 项作业：成功{' '}
                      {jobs.succeeded} / 失败{' '}
                      {jobs.failed} · 已审计 {counts.audited_datasets ?? '—'}{' '}
                      个数据集</> : '作业不可用'}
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
