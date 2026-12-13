import { predictionOptions } from '@/lib/factor-report'
import { Popover, PopoverTrigger, PopoverContent } from '@/components/ui/popover'
import { Lineage } from '@/components/lineage'
import { experimentBreadcrumbs } from '@/lib/breadcrumbs'
/** 实验详情复用公共绩效工作台，按冻结引擎的账户与仓位事实展示研究结果。 */
import { runtimeConfig } from '@/lib/runtime-config'
import { ViewTabs } from '@/components/view-tabs'
import { useMemo, useState, type ReactNode } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Link, useNavigate, useParams, useSearch } from '@tanstack/react-router'
import { ChevronDown, ChevronUp } from 'lucide-react'
import { LazyAllocationChart as AllocationChart } from '@/components/result-section'
import { PerformanceControls } from '@/components/performance-controls'
import { benchmarkColors, strategyColor } from '@/lib/deployment-schemas'
import { BacktestDiagnostics } from '@/components/backtest-diagnostics'
import { FactorResearchResult } from '@/components/factor-research-result'
import {
  LoadingState,
  CollapsibleSection,
  DescriptionTable,
  DescriptionText,
  EmptyState,
  PageHeader,
  QueryError,
  RecordTable,
  StatusBadge,
} from '@/components/domain'
import { SYNC_LEFT_PRICE_SCALE_WIDTH } from '@/lib/chart-sync'
import { StrategyPerformance, type HeadlineMetric } from '@/components/strategy-performance'
import { Button } from '@/components/ui/button'
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table'
import { api, experimentResults } from '@/lib/api'
import type { ActivitySource } from '@/lib/activity'
import type { MarketReviewSource } from '@/lib/market-review'
import { formatDate, formatMetric, formatNumber, formatPercent, humanLabel } from '@/lib/format'
import type { BenchmarkOverlay, ExecutionSummary, ParameterVariant, ExperimentDetail } from '@/lib/schemas'

function ResultOverview({
  variant,
  engine,
  experimentId,
}: {
  experimentId: string
  variant: ParameterVariant
  engine: ExperimentDetail['engine']
}) {
  const results = experimentResults(experimentId, variant.variant_key)
  const runId = variant.result_run_id
  const activity = useMemo<ActivitySource>(
    () => ({
      key: `experiment:${experimentId}:${variant.variant_key}:${runId}`,
      read: (filters, signal) =>
        experimentResults(experimentId, variant.variant_key).activity(filters, signal),
    }),
    [experimentId, variant.variant_key, runId],
  )
  const marketReview = useMemo<MarketReviewSource>(
    () => ({
      key: `market:${experimentId}:${variant.variant_key}:${runId}`,
      ...experimentResults(experimentId, variant.variant_key).marketReview,
    }),
    [experimentId, variant.variant_key, runId],
  )
  const [activeBenchmarks, setActiveBenchmarks] = useState<string[]>([])
  const [loadBenchmarks, setLoadBenchmarks] = useState(false)
  const [showGross, setShowGross] = useState(false)
  const historyVersion = variant.metrics?.periods_per_year ?? 0
  const externalCosts = engine.capabilities.cost_attribution === 'known_only'
  const account = useQuery({
    queryKey: ['run-diagnostics', runId, 'account', historyVersion],
    queryFn: ({ signal }) => results.account(signal),
    enabled: Boolean(runId),
    staleTime: Number.POSITIVE_INFINITY,
  })
  const benchmarks = useQuery({
    queryKey: ['benchmarks', runId, historyVersion],
    queryFn: ({ signal }) => results.benchmarks(signal),
    enabled: Boolean(runId) && loadBenchmarks,
    staleTime: 5 * 60_000,
  })
  if (!runId) return <EmptyState>这个参数方案还没有成功结果。</EmptyState>
  const curves = account.data?.points ?? []
  const realized = account.data?.realized_balance ?? []
  const sampledAccount = account.data?.curve_basis === 'daily_equity'
  const realizedOnly = account.data?.curve_basis === 'realized_balance'
  const nativeMetrics: Array<[string, ReactNode]> = engine.extra_metrics
    .filter((item) => (variant.metrics as Record<string, unknown> | null)?.[item.key] != null)
    .map((item) => [
      item.label,
      item.kind === 'percent'
        ? formatPercent(Number((variant.metrics as unknown as Record<string, number>)[item.key]))
        : formatNumber(Number((variant.metrics as unknown as Record<string, number>)[item.key])),
    ])
  const observedPositions = account.data?.observed_allocations ?? []
  const cumulativeReturn = realizedOnly
    ? realized.map((point) => ({
        date: sampledAccount ? point.date.slice(0, 10) : point.date,
        value: point.return_pct,
      }))
    : curves.map((point) => ({
        date: sampledAccount ? point.date.slice(0, 10) : point.date,
        value: point.net_index - 100,
      }))
  const selectedBenchmarks = (benchmarks.data ?? []).filter(
    (item) => activeBenchmarks.includes(item.benchmark_id) && item.available,
  )
  const toggleBenchmark = (item: BenchmarkOverlay) => {
    if (!item.available) return
    setActiveBenchmarks((current) =>
      current.includes(item.benchmark_id)
        ? current.filter((id) => id !== item.benchmark_id)
        : [...current, item.benchmark_id],
    )
  }
  const returnSeries = [
    { id: 'strategy', name: '策略', color: strategyColor, data: cumulativeReturn },
    ...(showGross
      ? [
          {
            id: 'strategy-gross',
            name: '策略扣费前',
            color: '#0f9f75',
            dashed: true,
            data: curves.map((point) => ({
              date: sampledAccount ? point.date.slice(0, 10) : point.date,
              value: point.gross_index == null ? null : point.gross_index - 100,
            })),
          },
        ]
      : []),
    ...selectedBenchmarks.map((item) => ({
      id: item.benchmark_id,
      name: `${item.name}（${item.upstream_symbol}）`,
      color: benchmarkColors[item.benchmark_id] ?? '#71717a',
      data: item.points.map((point) => ({
        date: sampledAccount ? point.date.slice(0, 10) : point.date,
        value: point.cumulative_return_percent,
      })),
    })),
  ]
  const drawdownSeries = [
    {
      id: 'strategy',
      name: '策略',
      color: strategyColor,
      data: realizedOnly
        ? realized.map((point) => ({
            date: sampledAccount ? point.date.slice(0, 10) : point.date,
            value: point.drawdown_pct,
          }))
        : curves.map((point) => ({
            date: sampledAccount ? point.date.slice(0, 10) : point.date,
            value: point.net_drawdown_percent,
          })),
    },
    ...(showGross
      ? [
          {
            id: 'strategy-gross',
            name: '策略扣费前',
            color: '#0f9f75',
            dashed: true,
            data: curves.map((point) => ({
              date: sampledAccount ? point.date.slice(0, 10) : point.date,
              value: point.gross_drawdown_percent,
            })),
          },
        ]
      : []),
    ...selectedBenchmarks.map((item) => ({
      id: item.benchmark_id,
      name: `${item.name}（${item.upstream_symbol}）`,
      color: benchmarkColors[item.benchmark_id] ?? '#71717a',
      data: item.points.map((point) => ({
        date: sampledAccount ? point.date.slice(0, 10) : point.date,
        value: point.drawdown_percent,
      })),
    })),
  ]

  const externalHeadlines: HeadlineMetric[] | undefined = externalCosts
    ? [
        {
          key: 'total_return',
          label: '累计收益率',
          value: formatMetric(variant.metrics?.total_return, 'percent', variant.metrics?.currency ?? null),
          tone:
            variant.metrics?.total_return != null
              ? variant.metrics.total_return > 0
                ? 'positive'
                : variant.metrics.total_return < 0
                  ? 'negative'
                  : 'neutral'
              : 'neutral',
        },
        {
          key: 'annual_return',
          label: '年化收益率',
          value: formatMetric(variant.metrics?.annual_return, 'percent', variant.metrics?.currency ?? null),
          tone:
            variant.metrics?.annual_return != null
              ? variant.metrics.annual_return > 0
                ? 'positive'
                : variant.metrics.annual_return < 0
                  ? 'negative'
                  : 'neutral'
              : 'neutral',
        },
        {
          key: 'total_net_pnl',
          label: '净盈亏',
          value: formatMetric(variant.metrics?.total_net_pnl, 'money', variant.metrics?.currency ?? null),
          tone:
            variant.metrics?.total_net_pnl != null
              ? variant.metrics.total_net_pnl > 0
                ? 'positive'
                : variant.metrics.total_net_pnl < 0
                  ? 'negative'
                  : 'neutral'
              : 'neutral',
        },
        {
          key: 'max_ddpercent',
          label: sampledAccount ? '最大日终净值回撤' : '最大回撤',
          value: formatMetric(variant.metrics?.max_ddpercent, 'percent', variant.metrics?.currency ?? null),
          tone:
            variant.metrics?.max_ddpercent != null && variant.metrics.max_ddpercent < 0
              ? 'negative'
              : 'neutral',
        },
        {
          key: variant.metrics?.total_trade_count != null ? 'total_trade_count' : 'completed_trade_count',
          label: variant.metrics?.total_trade_count != null ? '总成交笔数' : '闭仓记录数',
          value: formatMetric(
            variant.metrics?.total_trade_count ?? variant.metrics?.completed_trade_count,
            'integer',
            variant.metrics?.currency ?? null,
          ),
        },
        {
          key: 'total_transaction_cost',
          label: sampledAccount ? '已知交易成本' : '总交易成本',
          value: formatMetric(
            variant.metrics?.total_transaction_cost,
            'money',
            variant.metrics?.currency ?? null,
          ),
        },
      ]
    : undefined

  const curvesLoading = account.isPending && !account.data
  const hasObservedAllocations = account.data?.observed_allocations !== undefined
  return (
    <div className="space-y-6">
      <StrategyPerformance
        identity={experimentId + ' · ' + runId}
        key={runId}
        activity={runtimeConfig().allow_review ? activity : undefined}
        marketReview={runtimeConfig().allow_review ? marketReview : undefined}
        syncLeftPriceScaleWidth={
          hasObservedAllocations && account.data?.position_series.length === 1
            ? SYNC_LEFT_PRICE_SCALE_WIDTH
            : 0
        }
        metrics={variant.metrics}
        headlineMetrics={externalHeadlines}
        availableOnlyMetrics={externalCosts}
        metricLabelOverrides={
          sampledAccount
            ? { total_transaction_cost: '已知交易成本', max_ddpercent: '最大日终净值回撤' }
            : undefined
        }
        extraReturnRows={nativeMetrics.length > 0 ? nativeMetrics : undefined}
        returns={returnSeries}
        drawdowns={drawdownSeries}
        returnsLoading={curvesLoading}
        drawdownsLoading={curvesLoading}
        returnsError={account.error as Error | null}
        drawdownsError={account.error as Error | null}
        returnLabel={
          sampledAccount ? '日终净值累计收益率' : realizedOnly ? '已实现余额累计收益率' : undefined
        }
        drawdownLabel={sampledAccount ? '日终净值回撤' : realizedOnly ? '已实现余额回撤' : '水下回撤'}
        notes={
          account.data?.curve_basis === 'realized_balance' ? (
            <p>该运行缺少已对账的日终权益与仓位，曲线按已实现余额展示。</p>
          ) : undefined
        }
        controls={
          !realizedOnly && (
            <PerformanceControls
              grossUnavailableReason={
                account.data?.cost_breakdown_unavailable_reason ??
                (engine.capabilities.has_daily_cost_breakdown === false
                  ? '日终未提供完整逐日费用拆分。'
                  : undefined)
              }
              showGross={showGross}
              toggleGross={() => setShowGross((value) => !value)}
              loaded={loadBenchmarks}
              load={() => setLoadBenchmarks(true)}
              loading={benchmarks.isLoading}
              benchmarks={benchmarks.data ?? []}
              active={activeBenchmarks}
              toggle={toggleBenchmark}
            />
          )
        }
        allocation={{
          title: hasObservedAllocations ? '仓位与合约敞口' : '仓位堆积图',
          dates: hasObservedAllocations
            ? [
                ...observedPositions.map((point) => point.date),
                ...(account.data?.position_series.flatMap((series) =>
                  series.points.map((point) => point.date),
                ) ?? []),
              ]
            : curves.map((point) => point.date.slice(0, 10)),
          loading: curvesLoading,
          error: account.error,

          emptyMessage: '这个历史结果没有可用仓位工件。',
          render: hasObservedAllocations
            ? (sync) => (
                <AllocationChart
                  embedded
                  fillHeight
                  snapshots={observedPositions}
                  positionSeries={account.data!.position_series}
                  window={sync.window}
                  resolution={sync.resolution}
                  scope="notional"
                  rightPriceScaleWidth={sync.rightPriceScaleWidth}
                  syncLeftPriceScaleWidth={sync.syncLeftPriceScaleWidth}
                  onLeftPriceScaleWidthChange={sync.onLeftPriceScaleWidthChange}
                  syncTimeline={sync.syncTimeline}
                  visibleTimeRange={sync.visibleTimeRange}
                  onVisibleTimeRangeChange={sync.onVisibleTimeRangeChange}
                  fitTrigger={sync.fitTrigger}
                  hoveredDate={sync.hoveredDate}
                  onHoverDate={sync.onHoverDate}
                  onPointSelect={sync.onDateSelect}
                  onInstrumentSelect={sync.onInstrumentSelect}
                  toolbarHost={sync.toolbarHost}
                  sidebarHost={sync.sidebarHost}
                />
              )
            : undefined,
        }}
      />
      {account.data && (
        <BacktestDiagnostics
          runId={runId}
          experimentId={experimentId}
          variant={variant.variant_key}
          account={account.data}
          currency={variant.metrics?.currency}
          historyVersion={historyVersion}
        />
      )}
      <QueryError error={benchmarks.error as Error | null} />
    </div>
  )
}

export function ExperimentDetailPage() {
  const { experimentId } = useParams({ from: '/experiments/$experimentId' })
  const [showHypothesis, setShowHypothesis] = useState(false)
  const [showContract, setShowContract] = useState(false)
  const query = useQuery({
    queryKey: ['experiment', experimentId],
    queryFn: ({ signal }) => api.experiment(experimentId, signal),
    staleTime: 30_000,
    refetchInterval: (current) =>
      current.state.data?.variants.some((variant) =>
        variant.executions.some((execution) => execution.artifact_state === 'rehydrating'),
      )
        ? 1500
        : 30_000,
  })
  const experiment = query.data
  const search = useSearch({ from: '/experiments/$experimentId' })
  const navigate = useNavigate({ from: '/experiments/$experimentId' })
  const selected = search.run
    ? experiment?.variants.find((item) => item.result_run_id === search.run)
    : search.variant
      ? experiment?.variants.find((item) => item.variant_key === search.variant)
      : (experiment?.representative_variant ?? experiment?.browser_variant ?? experiment?.variants[0])
  const researchOutputOptions = selected?.research_output_keys ?? []
  const selectedExecutions = selected?.executions ?? []
  if (experiment && search.run && !selected) {
    const historical = experiment.variants.find((v) => v.executions.some((e) => e.run_id === search.run))
    const execution = historical?.executions.find((e) => e.run_id === search.run)
    if (historical && execution && (!search.variant || search.variant === historical.variant_key)) {
      return (
        <div className="space-y-4">
          <h1>{experiment.name} · 历史运行</h1>
          <Lineage kind="run" identity={execution.run_id} />
          <ExecutionAudit
            execution={execution}
            experimentId={experimentId}
            variant={historical.variant_key}
          />
        </div>
      )
    }
  }
  if (experiment && search.run && (!selected || (search.variant && search.variant !== selected.variant_key)))
    return <QueryError error={new Error('所选运行与当前实验结果不匹配')} />
  if (experiment && search.variant && !selected)
    return <QueryError error={new Error(`无效参数方案：${search.variant}`)} />
  if (
    experiment &&
    search.output &&
    researchOutputOptions.length > 0 &&
    !researchOutputOptions.includes(search.output)
  )
    return <QueryError error={new Error(`无效输出：${search.output}`)} />

  const isBacktest = experiment?.mode === 'backtest'
  const predictionLabels =
    experiment && !isBacktest
      ? predictionOptions(experiment.research_targets)
          .map((o) => o.label)
          .join(' / ')
      : ''
  const factorLinks = experiment?.factors.map((factor) => (
    <Link
      key={factor.factor_id}
      className="font-medium hover:underline"
      to="/factors/$factorId"
      params={{ factorId: factor.factor_id }}
    >
      {factor.name}
    </Link>
  ))
  const contractRows: Array<[string, ReactNode]> = experiment
    ? [
        ...(experiment.description
          ? [
              [
                '研究思路',
                <DescriptionText
                  key={`${experiment.experiment_id}:${experiment.description}`}
                  text={experiment.description}
                />,
              ] as [string, ReactNode],
            ]
          : []),
        [
          '研究范围',
          `${experiment.start} 至 ${experiment.end_exclusive}（结束日不含），${experiment.symbol_count} 个标的`,
        ],
        [
          '数据版本',
          <span>
            {experiment.source_id} / {experiment.dataset_id} /{' '}
            <code>{experiment.dataset_revision ?? '暂缺'}</code>
          </span>,
        ],
        ['标的池版本', experiment.universe_revision ? <code>{experiment.universe_revision}</code> : '—'],
        [
          '参数方案',
          [
            `${experiment.completed_variant_count}/${experiment.variant_count} 个完成`,
            experiment.variant_count > 1 ? '，历史结果仅供切换浏览' : '',
          ].join(''),
        ],
        ...(experiment.plugin_snapshot
          ? ([['冻结插件版本', <code>{experiment.plugin_snapshot.slice(0, 12)}</code>]] as [
              string,
              React.ReactNode,
            ][])
          : []),
        ['代码版本', <code>{experiment.code_revision}</code>],
        ['运行模式', humanLabel(experiment.mode)],
        ...(experiment.strategy_id === 'binance_spot_rank' && selected
          ? [
              [
                '决策周期',
                selected.parameters.frequency === '4h'
                  ? '4h（1h 聚合）'
                  : String(selected.parameters.frequency),
              ] as [string, string],
            ]
          : []),
        ...experiment.engine.configuration.map(
          (item) => [item.label, String(item.value)] as [string, string],
        ),
        ...(isBacktest
          ? ([
              [
                '年化无风险收益率',
                experiment.performance
                  ? formatPercent(experiment.performance.annual_risk_free_rate * 100)
                  : '—',
              ],
              [
                '年化周期',
                experiment.performance ? `${experiment.performance.periods_per_year} 个观测期/年` : '—',
              ],
            ] as Array<[string, string]>)
          : ([
              ['声明目标', predictionLabels || '无标签或旧评价合同'],
              [
                '样本切分（结束日不含）',
                experiment.evaluation
                  ? [
                      `训练：${experiment.start} 至 ${String(experiment.evaluation.training_end_exclusive)}`,
                      '验证：' +
                        [
                          experiment.evaluation.training_end_exclusive,
                          experiment.evaluation.validation_end_exclusive,
                        ].join(' 至 '),
                      `终审：${String(experiment.evaluation.validation_end_exclusive)} 至 ${experiment.end_exclusive}`,
                    ].join('；')
                  : '完整研究区间',
              ],
              ...(experiment.variant_count > 1
                ? [
                    [
                      '历史选择规则',
                      experiment.selection
                        ? [
                            humanLabel(String(experiment.selection.metric)),
                            String(experiment.selection.stage ?? '旧路径'),
                            String(experiment.selection.label_key ?? '旧标签'),
                            '历史日期切片',
                            `至少 ${experiment.selection.min_samples} 有效期`,
                          ].join(' / ')
                        : '未经评优，仅浏览默认',
                    ],
                  ]
                : []),
            ] as Array<[string, string]>)),
      ]
    : []

  const audit = selected && (
    <CollapsibleSection title="执行审计">
      {selectedExecutions.length ? (
        selectedExecutions.map((execution) => (
          <ExecutionAudit
            key={execution.run_id}
            execution={execution}
            experimentId={experimentId}
            variant={selected.variant_key}
          />
        ))
      ) : (
        <EmptyState>该方案没有执行记录。</EmptyState>
      )}
    </CollapsibleSection>
  )
  return (
    <>
      <PageHeader
        title={experiment?.name ?? '实验结果详情'}
        breadcrumbs={
          experiment
            ? experimentBreadcrumbs(experiment)
            : [
                { label: '策略回测实验', href: '/experiments?mode=backtest' },
                { label: query.isError ? '实验详情' : '正在读取…' },
              ]
        }
        actions={experiment && <StatusBadge status={experiment.status} />}
      />
      {experiment && (
        <>
          {
            <div className="space-y-2" data-testid="experiment-identity-strip">
              <div className="flex flex-wrap items-center justify-between gap-3">
                <div className="flex flex-wrap items-center gap-x-1.5 gap-y-1 text-sm">
                  {experiment.strategy_id && experiment.strategy_detail_available ? (
                    <Link
                      className="font-medium hover:underline"
                      to="/strategies/$strategyId"
                      params={{ strategyId: experiment.strategy_id }}
                    >
                      {experiment.strategy_name}
                    </Link>
                  ) : experiment.strategy_id ? (
                    <Link className="font-medium hover:underline" to="/strategies">
                      策略库
                    </Link>
                  ) : experiment.factors.length ? (
                    experiment.factors.length > 3 ? (
                      <Popover>
                        <PopoverTrigger
                          className="font-medium hover:underline"
                          title={experiment.factors.map((factor) => factor.name).join('、')}
                        >
                          {experiment.factors.length} 项因子
                        </PopoverTrigger>
                        <PopoverContent align="start" className="grid max-h-80 gap-2 overflow-auto text-sm">
                          {factorLinks}
                        </PopoverContent>
                      </Popover>
                    ) : (
                      factorLinks
                    )
                  ) : (
                    <Link className="font-medium hover:underline" to="/factors">
                      因子库
                    </Link>
                  )}
                  <span className="text-muted-foreground">·</span>
                  <span className="font-mono text-xs text-muted-foreground">
                    {experiment.start} 至 {experiment.end_exclusive}（结束日不含）
                  </span>
                  <span className="text-muted-foreground">·</span>
                  <span className="text-xs text-muted-foreground">
                    {formatNumber(experiment.symbol_count, 0)} 个标的
                  </span>
                  <span className="text-muted-foreground">·</span>
                  <span className="text-xs text-muted-foreground">
                    {isBacktest ? experiment.engine.name : predictionLabels}
                    {experiment.strategy_id === 'binance_spot_rank' &&
                      selected?.parameters.frequency === '4h' &&
                      ' · 4h（1h 聚合）'}
                  </span>
                </div>
                <div className="flex flex-wrap items-center gap-2">
                  {selected?.result_run_id && <Lineage kind="run" identity={selected.result_run_id} />}
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    aria-expanded={showContract}
                    className="h-7 gap-1 px-2.5 text-xs"
                    onClick={() => setShowContract((open) => !open)}
                  >
                    {showContract ? <ChevronUp className="size-3.5" /> : <ChevronDown className="size-3.5" />}
                    {isBacktest
                      ? showContract
                        ? '收起合同与研究思路'
                        : '合同与研究思路'
                      : showContract
                        ? '收起实验设置与样本区间'
                        : '实验设置与样本区间'}
                  </Button>
                </div>
              </div>
              {(showContract || !isBacktest) && experiment.hypothesis && (
                <button
                  type="button"
                  className={
                    'text-left text-sm leading-5 text-muted-foreground ' +
                    (showHypothesis ? 'block' : 'line-clamp-2')
                  }
                  aria-expanded={showHypothesis}
                  onClick={() => setShowHypothesis((value) => !value)}
                >
                  {experiment.hypothesis}
                </button>
              )}
              {!isBacktest && showContract && (
                <div
                  className="flex flex-wrap gap-x-5 gap-y-1 font-mono text-xs text-muted-foreground"
                  data-testid="research-splits"
                >
                  {experiment.evaluation ? (
                    <>
                      <span>
                        训练 {experiment.start}–{String(experiment.evaluation.training_end_exclusive)}
                      </span>
                      <span>
                        验证 {String(experiment.evaluation.training_end_exclusive)}–
                        {String(experiment.evaluation.validation_end_exclusive)}
                      </span>
                      <span>
                        终审 {String(experiment.evaluation.validation_end_exclusive)}–
                        {experiment.end_exclusive}
                      </span>
                    </>
                  ) : (
                    <span>
                      完整区间 {experiment.start}–{experiment.end_exclusive}
                    </span>
                  )}
                </div>
              )}
              {showContract && <DescriptionTable columns={2} rows={contractRows} />}
            </div>
          }
          {experiment.compatibility_warnings.map((warning) => (
            <p className="text-sm text-amber-700 dark:text-amber-400" key={warning}>
              {warning}
            </p>
          ))}
          {experiment.variant_count > 1 && selected?.selection_reason && (
            <p className="text-sm text-muted-foreground">历史浏览说明：{selected.selection_reason}</p>
          )}
          {isBacktest ? (
            <div className="space-y-4">
              {experiment.variants.length > 1 && (
                <ViewTabs
                  value={selected?.variant_key ?? ''}
                  onChange={(variant) => {
                    void navigate({ search: { variant } })
                  }}
                  options={experiment.variants.map((variant) => ({
                    value: variant.variant_key,
                    label: variant.variant_key,
                  }))}
                />
              )}
              {selected ? (
                <ResultOverview
                  key={selected.result_run_id}
                  variant={selected}
                  engine={experiment.engine}
                  experimentId={experimentId}
                />
              ) : (
                <EmptyState>暂无成功结果。</EmptyState>
              )}
            </div>
          ) : (
            <>
              {selected ? (
                selected.result_run_id ? (
                  <FactorResearchResult
                    audit={audit}
                    runId={selected.result_run_id}
                    experimentId={experimentId}
                    variant={selected.variant_key}
                    variants={experiment.variants.map((item) => item.variant_key)}
                    outputKey={search.output}
                    selectedStage={search.stage}
                    selectedLabel={search.label}
                    selectedSegment={search.segment}
                    selectedDate={search.date}
                    selectedAsset={search.asset}
                    onDateChange={(date) => {
                      void navigate({ search: { ...search, date } })
                    }}
                    onAssetChange={(asset) => {
                      void navigate({ search: { ...search, asset } })
                    }}
                    onVariantChange={(variant) => {
                      void navigate({ search: { variant } })
                    }}
                    onSelectionChange={(selection) => {
                      void navigate({
                        search: {
                          ...search,
                          output: selection.output_key,
                          stage: selection.stage as 'raw' | 'processed' | 'combined',
                          label: selection.label_key ?? undefined,
                          segment: selection.segment as
                            | 'all'
                            | 'training'
                            | 'validation'
                            | 'final_observation',
                          view: undefined,
                          date: undefined,
                          asset: undefined,
                        },
                      })
                    }}
                  />
                ) : (
                  <EmptyState>该方案尚无成功统计结果，请查看执行详情与失败日志。</EmptyState>
                )
              ) : (
                <EmptyState>暂无成功结果。</EmptyState>
              )}
            </>
          )}
          {selected && isBacktest && (
            <CollapsibleSection title={`冻结策略参数（${Object.keys(selected.parameters).length} 项）`}>
              <RecordTable value={selected.parameters} />
            </CollapsibleSection>
          )}
          {(isBacktest || !selected?.result_run_id) && audit}
        </>
      )}
      <QueryError error={query.error as Error | null} />
    </>
  )
}

function RunRestoreButton({
  state,
  experimentId,
  variant,
}: {
  runId: string
  state: string
  experimentId: string
  variant: string
}) {
  const queryClient = useQueryClient()
  const mutation = useMutation({
    mutationFn: () => experimentResults(experimentId, variant).rehydrate(),
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: ['experiment', experimentId] })
    },
  })
  const running = state === 'rehydrating' || mutation.isPending
  if (runtimeConfig().access_mode === 'public_readonly') return null
  return (
    <div>
      <Button type="button" size="sm" variant="outline" disabled={running} onClick={() => mutation.mutate()}>
        {running ? '正在重算…' : '重新计算'}
      </Button>
      {mutation.error && (
        <div className="mt-1 max-w-72 text-xs text-destructive">{mutation.error.message}</div>
      )}
    </div>
  )
}

/** 按需载入当前执行的日志、完整配置、工件与冷态恢复入口。 */
function ExecutionAudit({
  execution,
  experimentId,
  variant,
}: {
  execution: ExecutionSummary
  experimentId: string
  variant: string
}) {
  const [open, setOpen] = useState(false)
  const runId = execution.run_id
  const run = useQuery({
    queryKey: ['run', runId],
    queryFn: ({ signal }) => api.run(runId, signal),
    enabled: open && runtimeConfig().allow_writes,
    staleTime: 30_000,
  })
  const logs = useQuery({
    queryKey: ['logs', runId],
    queryFn: ({ signal }) => api.logs(runId, signal),
    enabled: open && runtimeConfig().allow_writes,
    staleTime: Number.POSITIVE_INFINITY,
  })
  if (!runtimeConfig().allow_writes) return null
  return (
    <details className="border-b py-3" onToggle={(event) => setOpen(event.currentTarget.open)}>
      <summary className="cursor-pointer text-sm">
        执行日志、配置与工件 · {humanLabel(execution.status)} ·{' '}
        {formatDate(execution.finished_at ?? execution.created_at)}
      </summary>
      {open && (
        <div className="space-y-6 pt-4">
          <DescriptionTable
            rows={[
              ['执行标识', <code>{runId}</code>],
              ['错误', execution.rehydrate_error ?? execution.error ?? '—'],
              ['重试来源', execution.retry_of ?? '—'],
            ]}
          />
          {execution.artifact_state && (
            <div className="flex items-center gap-3 text-sm">
              <span>{humanLabel(execution.artifact_state)}</span>
              <RunRestoreButton
                runId={runId}
                state={execution.artifact_state}
                experimentId={experimentId}
                variant={variant}
              />
            </div>
          )}
          <div>
            <h3 className="mb-2 text-sm font-medium">执行日志</h3>
            {logs.data ? (
              <>
                <pre className="max-h-96 overflow-auto whitespace-pre-wrap break-words text-xs">
                  {logs.data.text}
                </pre>
                {logs.data.truncated && (
                  <p className="text-xs text-muted-foreground">当前显示前 100,000 字符。</p>
                )}
              </>
            ) : (
              <LoadingState>正在读取日志…</LoadingState>
            )}
          </div>
          {run.data && (
            <>
              <div>
                <h3 className="mb-2 text-sm font-medium">解析后的配置</h3>
                <RecordTable value={run.data.resolved_config} />
              </div>
              <div>
                <h3 className="mb-2 text-sm font-medium">结果工件</h3>
                {run.data.manifest?.files.length ? (
                  <div className="overflow-x-auto">
                    <Table>
                      <TableHeader>
                        <TableRow>
                          <TableHead>文件</TableHead>
                          <TableHead>行数</TableHead>
                          <TableHead>大小</TableHead>
                          <TableHead>内容摘要</TableHead>
                        </TableRow>
                      </TableHeader>
                      <TableBody>
                        {run.data.manifest.files.map((file) => (
                          <TableRow key={file.path}>
                            <TableCell>{file.path}</TableCell>
                            <TableCell>{file.rows ?? '—'}</TableCell>
                            <TableCell>{formatNumber(file.bytes, 0)} B</TableCell>
                            <TableCell>
                              <code className="text-xs">{file.sha256}</code>
                            </TableCell>
                          </TableRow>
                        ))}
                      </TableBody>
                    </Table>
                  </div>
                ) : (
                  <EmptyState>该执行没有工件清单。</EmptyState>
                )}
              </div>
            </>
          )}
          <QueryError error={(run.error ?? logs.error) as Error | null} />
        </div>
      )}
    </details>
  )
}
