/** 在仓位之后按交易员阅读顺序展示现场计算的回测诊断。 */
import { lazy, Suspense, useState } from 'react'
import {
  LoadingState,
  CollapsibleSection,
  DescriptionTable,
  EmptyState,
  QueryError,
} from '@/components/domain'
import { Button } from '@/components/ui/button'
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table'
import { api, experimentResults } from '@/lib/api'
import { useDeploymentQuery } from '@/lib/deployment-query'
import { formatBeijingTime, formatMoney, formatNumber, formatPercent, formatScalar, formatTrade } from '@/lib/format'
import type { AccountDiagnostics } from '@/lib/schemas'
import { marketChangeClass } from '@/lib/market-colors'

const TradePerformanceCharts = lazy(() => import('@/components/trade-performance-charts'))

function LoadPanel({
  label,
  loaded,
  loading,
  onLoad,
  children,
}: {
  label: string
  loaded: boolean
  loading: boolean
  onLoad: () => void
  children: React.ReactNode
}) {
  if (!loaded)
    return (
      <Button type="button" variant="outline" onClick={onLoad}>
        加载{label}
      </Button>
    )
  if (loading) return <LoadingState>正在计算{label}…</LoadingState>
  return children
}

function CapabilityUnavailable({ reason }: { reason: string | null }) {
  return <EmptyState>{reason ?? '当前 Run 不具备这项诊断所需的事实。'}</EmptyState>
}

export type DiagnosticTitle = '收益路径明细' | '交易表现与归因' | '风险与执行' | '逐笔交易复盘'

/** 部署页面已提供外层展开入口，研究页面在此呈现独立的折叠项。 */
function DiagnosticSection({ selected, title, children, onOpenChange }: {
  selected?: DiagnosticTitle, title: DiagnosticTitle, children: React.ReactNode, onOpenChange?: (open: boolean) => void
}) {
  if (selected) return selected === title ? children : null
  return <CollapsibleSection title={title} onOpenChange={onOpenChange}>{children}</CollapsibleSection>
}

/** 账户部分随首屏数据直接显示；交易、风险和逐笔事实在用户打开后查询。 */
export function BacktestDiagnostics({
  runId,
  account,
  currency,
  deploymentId,
  revision,
  historyVersion,
  experimentId,
  variant,
  selectedSection,
}: {
  selectedSection?: DiagnosticTitle
  experimentId?: string
  variant?: string
  runId: string
  account: AccountDiagnostics
  currency?: string | null
  deploymentId?: string
  revision?: number
  historyVersion?: string | number
}) {
  const [showPeriods, setShowPeriods] = useState(false)
  const [showTradePerformance, setShowTradePerformance] = useState(selectedSection === '交易表现与归因')
  const [showRisk, setShowRisk] = useState(selectedSection === '风险与执行')
  const [showTrades, setShowTrades] = useState(selectedSection === '逐笔交易复盘')
  const [tradeOffset, setTradeOffset] = useState(0)
  const scope = ['run-diagnostics', deploymentId ? 'trading' : 'run', deploymentId ?? runId]
  const version = historyVersion ?? 'frozen'
  const tradePerformance = useDeploymentQuery(
    [...scope, 'trade-performance'],
    version,
    (signal) =>
      deploymentId
        ? api.deploymentTradePerformance(deploymentId, revision!, signal)
        : experimentId
          ? experimentResults(experimentId, variant).tradePerformance(signal)
          : api.tradePerformanceDiagnostics(runId, signal),
    showTradePerformance,
    !!deploymentId,
  )
  const risk = useDeploymentQuery(
    [...scope, 'risk'],
    version,
    (signal) =>
      deploymentId
        ? api.deploymentRisk(deploymentId, revision!, signal)
        : experimentId
          ? experimentResults(experimentId, variant).risk(signal)
          : api.riskDiagnostics(runId, signal),
    showRisk,
    !!deploymentId,
  )
  const trades = useDeploymentQuery(
    [...scope, 'trades', tradeOffset],
    version,
    (signal) =>
      deploymentId
        ? api.tradingTrades(deploymentId, revision!, signal)
        : experimentId
          ? experimentResults(experimentId, variant).trades(signal, tradeOffset)
          : api.tradeReviewDiagnostics(runId, signal, tradeOffset),
    showTrades,
    !!deploymentId,
  )
  const periods = Object.entries(account.evaluation_periods)
  const summary = tradePerformance.data?.summary
  const slices = summary?.trade_count_basis === 'fifo_closed_slices'
  const reviewSlices = trades.data?.summary?.trade_count_basis === 'fifo_closed_slices'
  const showPrices = account.curve_basis != null || reviewSlices
  const countLabel = slices ? '闭合分片数' : '完整交易数'
  const winLabel = slices ? '分片胜率' : '交易胜率'
  const pnlLabel = slices ? '已闭合部分净损益' : '净损益'
  const money = (amount?: number | null) => formatMoney(amount, currency ?? null)

  return (
    <div className="space-y-8">
      {selectedSection === '收益路径明细' && account.curve_basis === 'realized_balance' && <EmptyState>已实现余额未提供净值回撤路径。</EmptyState>}
      {account.curve_basis !== 'realized_balance' && (
        <DiagnosticSection selected={selectedSection} title="收益路径明细">
          <div className="space-y-7">
            <div>
              <h3 className="mb-3 text-sm font-medium">主要回撤事件</h3>
              {account.drawdown_events.length ? (
                <div className="overflow-x-auto">
                  <Table>
                    <TableHeader>
                      <TableRow>
                        <TableHead>开始</TableHead>
                        <TableHead>谷底</TableHead>
                        <TableHead>恢复</TableHead>
                        <TableHead className="text-right">深度</TableHead>
                        <TableHead className="text-right">持续天数</TableHead>
                      </TableRow>
                    </TableHeader>
                    <TableBody>
                      {account.drawdown_events.map((row, index) => (
                        <TableRow key={`${row.start}-${index}`}>
                          <TableCell>{row.start}</TableCell>
                          <TableCell>{row.trough}</TableCell>
                          <TableCell>{row.recovery_date ?? '尚未恢复'}</TableCell>
                          <TableCell
                            className={`text-right font-mono tabular-nums ${marketChangeClass(row.depth_percent)}`}
                          >
                            {formatPercent(row.depth_percent)}
                          </TableCell>
                          <TableCell className="text-right font-mono tabular-nums">
                            {formatNumber(row.duration_days, 0)}
                          </TableCell>
                        </TableRow>
                      ))}
                    </TableBody>
                  </Table>
                </div>
              ) : (
                <EmptyState>
                  {account.capabilities.drawdown_events?.reason ?? '已保存期间没有形成回撤事件。'}
                </EmptyState>
              )}
            </div>
            <div>
              <h3 className="mb-3 text-sm font-medium">月度结果</h3>
              {account.capabilities.monthly_results?.status === 'unavailable' && (
                <CapabilityUnavailable reason={account.capabilities.monthly_results.reason} />
              )}
              <div className="overflow-x-auto">
                <Table>
                  <TableHeader>
                    <TableRow>
                      <TableHead>月份</TableHead>
                      <TableHead className="text-right">毛损益</TableHead>
                      <TableHead className="text-right">交易成本</TableHead>
                      <TableHead className="text-right">净损益</TableHead>
                      <TableHead className="text-right">成交额</TableHead>
                      <TableHead className="text-right">成交笔数</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {account.monthly_results.map((row) => (
                      <TableRow key={row.month}>
                        <TableCell>{row.month}</TableCell>
                        <TableCell className={`text-right font-mono tabular-nums ${marketChangeClass(row.gross_pnl)}`}>
                          {money(row.gross_pnl)}
                        </TableCell>
                        <TableCell className="text-right font-mono tabular-nums">
                          {money(row.transaction_cost)}
                        </TableCell>
                        <TableCell className={`text-right font-mono tabular-nums ${marketChangeClass(row.net_pnl)}`}>
                          {money(row.net_pnl)}
                        </TableCell>
                        <TableCell className="text-right font-mono tabular-nums">
                          {money(row.turnover)}
                        </TableCell>
                        <TableCell className="text-right font-mono tabular-nums">
                          {formatNumber(row.trade_count, 0)}
                        </TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              </div>
            </div>
            {periods.length > 0 && (
              <div>
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  aria-expanded={showPeriods}
                  onClick={() => setShowPeriods((value) => !value)}
                >
                  {showPeriods ? '收起历史时间切片' : '查看历史时间切片'}
                </Button>
                {showPeriods && (
                  <div className="mt-3 space-y-2">
                    <p className="text-xs text-muted-foreground">
                      这些名称来自历史冻结合同，只表示日期切片，不表示数据未参与策略开发。
                    </p>
                    <div className="overflow-x-auto">
                      <Table>
                        <TableHeader>
                          <TableRow>
                            <TableHead>原始切片</TableHead>
                            <TableHead>开始</TableHead>
                            <TableHead>结束（不含）</TableHead>
                            <TableHead className="text-right">交易日</TableHead>
                            <TableHead className="text-right">累计收益率</TableHead>
                            <TableHead className="text-right">最大回撤</TableHead>
                            <TableHead className="text-right">夏普比率</TableHead>
                          </TableRow>
                        </TableHeader>
                        <TableBody>
                          {periods.map(([name, row]) => (
                            <TableRow key={name}>
                              <TableCell>{name}</TableCell>
                              <TableCell>{formatScalar(row.start)}</TableCell>
                              <TableCell>{formatScalar(row.end_exclusive)}</TableCell>
                              <TableCell className="text-right font-mono">
                                {formatScalar(row.trading_days)}
                              </TableCell>
                              <TableCell
                                className={`text-right font-mono ${marketChangeClass(row.total_return_percent)}`}
                              >
                                {formatPercent(row.total_return_percent as number | undefined)}
                              </TableCell>
                              <TableCell
                                className={`text-right font-mono ${marketChangeClass(row.max_drawdown_percent)}`}
                              >
                                {formatPercent(row.max_drawdown_percent as number | undefined)}
                              </TableCell>
                              <TableCell className="text-right font-mono">
                                {formatNumber(row.sharpe_ratio as number | undefined)}
                              </TableCell>
                            </TableRow>
                          ))}
                        </TableBody>
                      </Table>
                    </div>
                  </div>
                )}
              </div>
            )}
          </div>
        </DiagnosticSection>
      )}

      <DiagnosticSection selected={selectedSection} title="交易表现与归因" onOpenChange={setShowTradePerformance}>
        <LoadPanel
          label="交易表现"
          loaded={showTradePerformance}
          loading={tradePerformance.isPending}
          onLoad={() => setShowTradePerformance(true)}
        >
          {tradePerformance.data ? (
            tradePerformance.data.capabilities.trade_edge?.status === 'unavailable' ? (
              <CapabilityUnavailable
                reason={tradePerformance.data.capabilities.trade_edge.reason}
              />
            ) : (
              <div className="space-y-7">
                <DescriptionTable
                  columns={2}
                  rows={[
                    ...(slices ? [
                      ['实际成交笔数', formatScalar(summary?.fill_count)],
                      ['盈利分片数', formatScalar(summary?.profitable_slice_count)],
                    ] as [string, string][] : []),
                    [countLabel, formatScalar(summary?.completed_trade_count)],
                    [
                      winLabel,
                      formatPercent(
                        tradePerformance.data.summary?.net_win_rate == null
                          ? null
                          : Number(tradePerformance.data.summary.net_win_rate) * 100,
                      ),
                    ],
                    [
                      '平均净 R',
                      <span className={marketChangeClass(tradePerformance.data.summary?.mean_net_r)}>
                        {formatNumber(tradePerformance.data.summary?.mean_net_r as number | undefined)}
                      </span>,
                    ],
                    [
                      '盈利因子',
                      formatNumber(
                        tradePerformance.data.summary?.profit_factor as number | undefined,
                      ),
                    ],
                    [
                      slices ? '最长连续亏损分片数' : '最长连续亏损',
                      formatScalar(tradePerformance.data.summary?.longest_net_loss_streak),
                    ],
                    [
                      pnlLabel,
                      <span className={marketChangeClass(tradePerformance.data.summary?.net_pnl)}>
                        {money(summary?.net_pnl as number | undefined)}
                      </span>,
                    ],
                  ]}
                />
                <Suspense fallback={<LoadingState>正在加载交易图表…</LoadingState>}>
                  <TradePerformanceCharts diagnostics={tradePerformance.data} />
                </Suspense>
                {tradePerformance.data.distribution_status.status === 'unavailable' && (
                  <p className="text-sm text-muted-foreground">
                    {tradePerformance.data.distribution_status.reason}
                  </p>
                )}
                {tradePerformance.data.rolling_status.status === 'unavailable' && (
                  <p className="text-sm text-muted-foreground">
                    {tradePerformance.data.rolling_status.reason}
                  </p>
                )}
                <div className="grid gap-8 xl:grid-cols-2">
                  <div>
                    <h3 className="mb-3 text-sm font-medium">退出原因</h3>
                    <Table>
                      <TableHeader>
                        <TableRow>
                          <TableHead>原因</TableHead>
                          <TableHead className="text-right">{countLabel}</TableHead>
                          <TableHead className="text-right">{pnlLabel}</TableHead>
                          <TableHead className="text-right">平均净 R</TableHead>
                          <TableHead className="text-right">{winLabel}</TableHead>
                        </TableRow>
                      </TableHeader>
                      <TableBody>
                        {tradePerformance.data.exit_reasons.map((row) => (
                          <TableRow key={row.exit_reason}>
                            <TableCell>{row.exit_reason}</TableCell>
                            <TableCell className="text-right font-mono">
                              {row.trade_count}
                            </TableCell>
                            <TableCell className={`text-right font-mono ${marketChangeClass(row.net_pnl)}`}>
                              {money(row.net_pnl)}
                            </TableCell>
                            <TableCell className={`text-right font-mono ${marketChangeClass(row.mean_net_r)}`}>
                              {formatNumber(row.mean_net_r)}
                            </TableCell>
                            <TableCell className="text-right font-mono">
                              {formatPercent(row.win_rate * 100)}
                            </TableCell>
                          </TableRow>
                        ))}
                      </TableBody>
                    </Table>
                  </div>
                  <div>
                    <h3 className="mb-3 text-sm font-medium">标的贡献</h3>
                    <div className="max-h-96 overflow-auto">
                      <Table>
                        <TableHeader className="sticky top-0 bg-background">
                          <TableRow>
                            <TableHead>标的</TableHead>
                            <TableHead className="text-right">{countLabel}</TableHead>
                            <TableHead className="text-right">{pnlLabel}</TableHead>
                            <TableHead className="text-right">平均净 R</TableHead>
                            <TableHead className="text-right">{winLabel}</TableHead>
                          </TableRow>
                        </TableHeader>
                        <TableBody>
                          {tradePerformance.data.symbol_contributions.map((row) => (
                            <TableRow key={row.vt_symbol}>
                              <TableCell>{row.vt_symbol}</TableCell>
                              <TableCell className="text-right font-mono">
                                {row.trade_count}
                              </TableCell>
                              <TableCell className={`text-right font-mono ${marketChangeClass(row.net_pnl)}`}>
                                {money(row.net_pnl)}
                              </TableCell>
                              <TableCell className={`text-right font-mono ${marketChangeClass(row.mean_net_r)}`}>
                                {formatNumber(row.mean_net_r)}
                              </TableCell>
                              <TableCell className="text-right font-mono">
                                {formatPercent(row.win_rate * 100)}
                              </TableCell>
                            </TableRow>
                          ))}
                        </TableBody>
                      </Table>
                    </div>
                  </div>
                </div>
              </div>
            )
          ) : null}
          <QueryError error={tradePerformance.error as Error | null} />
        </LoadPanel>
      </DiagnosticSection>

      <DiagnosticSection selected={selectedSection} title="风险与执行" onOpenChange={setShowRisk}>
        <LoadPanel
          label="风险与执行"
          loaded={showRisk}
          loading={risk.isPending}
          onLoad={() => setShowRisk(true)}
        >
          {risk.data ? (
            risk.data.capabilities.risk_activity?.status === 'unavailable' ? (
              <CapabilityUnavailable reason={risk.data.capabilities.risk_activity.reason} />
            ) : (
              <div className="space-y-6">
                <DescriptionTable
                  columns={2}
                  rows={[
                    [
                      '最大总敞口',
                      formatPercent(
                        risk.data.summary?.maximum_gross_exposure_percent as number | undefined,
                      ),
                    ],
                    ['最大持仓数', formatScalar(risk.data.summary?.maximum_active_positions)],
                    [
                      '最大单一仓位',
                      formatPercent(
                        risk.data.summary?.maximum_single_position_percent as number | undefined,
                      ),
                    ],
                    [
                      '日均双边换手率',
                      formatPercent(
                        risk.data.summary?.average_daily_turnover_percent as number | undefined,
                      ),
                    ],
                  ]}
                />
                <div>
                  <h3 className="mb-3 text-sm font-medium">高风险活动日期</h3>
                  <div className="overflow-x-auto">
                    <Table>
                      <TableHeader>
                        <TableRow>
                          <TableHead>日期</TableHead>
                          <TableHead className="text-right">总敞口</TableHead>
                          <TableHead className="text-right">净敞口</TableHead>
                          <TableHead className="text-right">持仓数</TableHead>
                          <TableHead className="text-right">最大单仓</TableHead>
                          <TableHead className="text-right">双边换手率</TableHead>
                        </TableRow>
                      </TableHeader>
                      <TableBody>
                        {risk.data.highest_risk_days.map((row) => (
                          <TableRow key={row.date}>
                            <TableCell>{row.date.slice(0, 10)}</TableCell>
                            <TableCell className="text-right font-mono">
                              {formatPercent(row.gross_exposure_percent)}
                            </TableCell>
                            <TableCell className="text-right font-mono">
                              {formatPercent(row.net_exposure_percent)}
                            </TableCell>
                            <TableCell className="text-right font-mono">
                              {formatNumber(row.active_positions, 0)}
                            </TableCell>
                            <TableCell className="text-right font-mono">
                              {formatPercent(row.largest_position_percent)}
                            </TableCell>
                            <TableCell className="text-right font-mono">
                              {formatPercent(row.turnover_ratio_percent)}
                            </TableCell>
                          </TableRow>
                        ))}
                      </TableBody>
                    </Table>
                  </div>
                </div>
                <div className="grid gap-5 xl:grid-cols-3">
                  <div>
                    <h3 className="mb-2 text-sm font-medium">成交质量</h3>
                    <CapabilityUnavailable reason={risk.data.execution_quality.reason} />
                  </div>
                  <div>
                    <h3 className="mb-2 text-sm font-medium">成交容量</h3>
                    <CapabilityUnavailable reason={risk.data.liquidity_capacity.reason} />
                  </div>
                  <div>
                    <h3 className="mb-2 text-sm font-medium">行业风险</h3>
                    {risk.data.sector_status.status === 'generated' ? (
                      <div className="overflow-x-auto">
                        <Table>
                          <TableHeader>
                            <TableRow>
                              <TableHead>日期</TableHead>
                              <TableHead>行业</TableHead>
                              <TableHead className="text-right">持仓数</TableHead>
                              <TableHead className="text-right">市值占比</TableHead>
                              <TableHead className="text-right">开放风险占比</TableHead>
                            </TableRow>
                          </TableHeader>
                          <TableBody>
                            {risk.data.sector_risk.map((row, index) => (
                              <TableRow
                                key={`${row.date ?? ''}-${row.risk_sector ?? row.sector ?? row.industry ?? index}`}
                              >
                                <TableCell>{row.date?.slice(0, 10) ?? '—'}</TableCell>
                                <TableCell>
                                  {row.risk_sector ?? row.sector ?? row.industry ?? '—'}
                                </TableCell>
                                <TableCell className="text-right font-mono">
                                  {formatNumber(row.position_count, 0)}
                                </TableCell>
                                <TableCell className="text-right font-mono">
                                  {row.market_value_fraction == null
                                    ? '—'
                                    : formatPercent(row.market_value_fraction * 100)}
                                </TableCell>
                                <TableCell className="text-right font-mono">
                                  {row.open_risk_fraction == null
                                    ? '—'
                                    : formatPercent(row.open_risk_fraction * 100)}
                                </TableCell>
                              </TableRow>
                            ))}
                          </TableBody>
                        </Table>
                      </div>
                    ) : (
                      <CapabilityUnavailable reason={risk.data.sector_status.reason} />
                    )}
                  </div>
                </div>
              </div>
            )
          ) : null}
          <QueryError error={risk.error as Error | null} />
        </LoadPanel>
      </DiagnosticSection>

      <DiagnosticSection selected={selectedSection} title="逐笔交易复盘" onOpenChange={setShowTrades}>
        <LoadPanel
          label="交易复盘"
          loaded={showTrades}
          loading={trades.isPending}
          onLoad={() => setShowTrades(true)}
        >
          {trades.data ? (
            trades.data.items.length ? (
              <div className="space-y-4">
                <div className="flex flex-wrap items-center gap-3 text-xs">
                  <span className="text-muted-foreground">
                    第 {tradeOffset + 1} 至 {tradeOffset + trades.data.items.length} 条，共{' '}
                    {trades.data.total} {reviewSlices ? '个闭合分片（先进先出）' : '笔完整交易'}
                  </span>
                  {!deploymentId && (
                    <>
                      <Button
                        size="sm"
                        variant="outline"
                        disabled={tradeOffset === 0}
                        onClick={() => setTradeOffset(Math.max(0, tradeOffset - 100))}
                      >
                        上一页
                      </Button>
                      <Button
                        size="sm"
                        variant="outline"
                        disabled={tradeOffset + trades.data.items.length >= trades.data.total}
                        onClick={() => setTradeOffset(tradeOffset + 100)}
                      >
                        下一页
                      </Button>
                    </>
                  )}
                </div>
                <div className="max-h-[32rem] overflow-auto">
                  <Table>
                    <TableHeader className="sticky top-0 bg-background">
                      <TableRow>
                        <TableHead>标的</TableHead>
                        <TableHead>入场（北京时间）</TableHead>
                        <TableHead>退出（北京时间）</TableHead>
                        <TableHead>原因</TableHead>
                        {showPrices && (
                          <>
                            <TableHead>方向／数量</TableHead>
                            <TableHead className="text-right">入场／退出价</TableHead>
                            <TableHead className="text-right">初始止损</TableHead>
                          </>
                        )}
                        <TableHead className="text-right">{reviewSlices ? '分片净损益' : '净损益'}</TableHead>
                        <TableHead className="text-right">净 R</TableHead>
                        <TableHead className="text-right">持有小时</TableHead>
                      </TableRow>
                    </TableHeader>
                    <TableBody>
                      {trades.data.items.map((row) => (
                        <TableRow key={row.outcome_id}>
                          <TableCell>{row.vt_symbol}</TableCell>
                          <TableCell>{formatBeijingTime(row.entry_at)}</TableCell>
                          <TableCell>{formatBeijingTime(row.exit_at)}</TableCell>
                          <TableCell>{row.exit_reason}</TableCell>
                          {showPrices && (
                            <>
                              <TableCell>
                                {row.side === 'long' ? '多' : row.side === 'short' ? '空' : '—'}{' '}
                                {formatTrade(row.volume)}
                              </TableCell>
                              <TableCell className="text-right font-mono">
                                <span title={String(row.entry_price ?? '—')}>{formatScalar(row.entry_price)}</span>
                                {' / '}
                                <span title={String(row.exit_price ?? '—')}>{formatScalar(row.exit_price)}</span>
                              </TableCell>
                              <TableCell className="text-right font-mono">
                                {formatNumber(row.initial_stop)}
                              </TableCell>
                            </>
                          )}
                          <TableCell className={`text-right font-mono ${marketChangeClass(row.net_pnl)}`}>
                            {money(row.net_pnl)}
                          </TableCell>
                          <TableCell className={`text-right font-mono ${marketChangeClass(row.net_r)}`}>
                            {formatNumber(row.net_r)}
                          </TableCell>
                          <TableCell className="text-right font-mono">
                            {formatNumber(row.holding_hours, 1)}
                          </TableCell>
                        </TableRow>
                      ))}
                    </TableBody>
                  </Table>
                </div>
                <p className="text-sm text-muted-foreground">
                  单笔行情：{trades.data.price_context.reason}
                </p>
              </div>
            ) : (
              <CapabilityUnavailable reason={trades.data.capabilities.trade_edge?.reason} />
            )
          ) : null}
          <QueryError error={trades.error as Error | null} />
        </LoadPanel>
      </DiagnosticSection>
    </div>
  )
}
