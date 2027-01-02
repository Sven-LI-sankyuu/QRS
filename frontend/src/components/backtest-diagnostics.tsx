import { diagnosticLabels, type DiagnosticId } from '@/lib/deployment-labels'
import { msg, useLocale } from '@/lib/i18n'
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
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table'
import { api, experimentResults } from '@/lib/api'
import { useDeploymentQuery } from '@/lib/deployment-query'
import {
  formatBeijingTime,
  formatMoney,
  formatNumber,
  formatPercent,
  formatScalar,
  formatTrade,
} from '@/lib/format'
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
  useLocale()
  if (!loaded)
    return (
      <Button type="button" variant="outline" onClick={onLoad}>
        {msg('common.load', { v0: label })}
      </Button>
    )
  if (loading) return <LoadingState>{msg('review.calculating', { v0: label })}</LoadingState>
  return children
}

function CapabilityUnavailable({ reason }: { reason: string | null }) {
  useLocale()
  return <EmptyState>{reason ?? msg('review.thisRunLacksTheRecordsRequiredFor')}</EmptyState>
}

/** 部署页面已提供外层展开入口，研究页面在此呈现独立的折叠项。 */
function DiagnosticSection({
  selected,
  title,
  children,
  onOpenChange,
}: {
  selected?: DiagnosticId
  title: DiagnosticId
  children: React.ReactNode
  onOpenChange?: (open: boolean) => void
}) {
  if (selected) return selected === title ? children : null
  return (
    <CollapsibleSection title={diagnosticLabels[title]} onOpenChange={onOpenChange}>
      {children}
    </CollapsibleSection>
  )
}

/** 账户部分随首屏数据直接显示；交易、风险和逐笔事实在用户打开后查询。 */
export function BacktestDiagnostics({
  runId,
  serverClock = false,
  account,
  currency,
  deploymentId,
  revision,
  historyVersion,
  experimentId,
  variant,
  selectedSection,
}: {
  serverClock?: boolean
  selectedSection?: DiagnosticId
  experimentId?: string
  variant?: string
  runId: string
  account: AccountDiagnostics
  currency?: string | null
  deploymentId?: string
  revision?: number
  historyVersion?: string | number
}) {
  useLocale()
  const [showPeriods, setShowPeriods] = useState(false)
  const [showTradePerformance, setShowTradePerformance] = useState(selectedSection === 'performance')
  const [showRisk, setShowRisk] = useState(selectedSection === 'risk')
  const [showTrades, setShowTrades] = useState(selectedSection === 'trades')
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
  )
  const periods = Object.entries(account.evaluation_periods)
  const summary = tradePerformance.data?.summary
  const slices = summary?.trade_count_basis === 'fifo_closed_slices'
  const reviewSlices = trades.data?.summary?.trade_count_basis === 'fifo_closed_slices'
  const showPrices = account.curve_basis != null || reviewSlices
  const countLabel = slices ? msg('review.closedSlices') : msg('review.completeTrades')
  const winLabel = slices ? msg('review.sliceWinRate') : msg('review.tradeWinRate')
  const pnlLabel = slices ? msg('review.netPLOnClosedPortions') : msg('review.netPL')
  const money = (amount?: number | null) => formatMoney(amount, currency ?? null)

  return (
    <div className="space-y-8">
      {selectedSection === 'account' && account.curve_basis === 'realized_balance' && (
        <EmptyState>{msg('review.noEquityDrawdownPathIsAvailableFor')}</EmptyState>
      )}
      {account.curve_basis !== 'realized_balance' && (
        <DiagnosticSection selected={selectedSection} title="account">
          <div className="space-y-7">
            <div>
              <h3 className="mb-3 text-sm font-medium">{msg('review.majorDrawdowns')}</h3>
              {account.drawdown_events.length ? (
                <div className="overflow-x-auto">
                  <Table>
                    <TableHeader>
                      <TableRow>
                        <TableHead>{msg('review.start')}</TableHead>
                        <TableHead>{msg('review.trough')}</TableHead>
                        <TableHead>{msg('review.recovery')}</TableHead>
                        <TableHead className="text-right">{msg('review.depth')}</TableHead>
                        <TableHead className="text-right">{msg('review.days')}</TableHead>
                      </TableRow>
                    </TableHeader>
                    <TableBody>
                      {account.drawdown_events.map((row, index) => (
                        <TableRow key={`${row.start}-${index}`}>
                          <TableCell>{row.start}</TableCell>
                          <TableCell>{row.trough}</TableCell>
                          <TableCell>{row.recovery_date ?? msg('review.unrecovered')}</TableCell>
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
                  {account.capabilities.drawdown_events?.reason ?? msg('review.noDrawdownsInTheSavedPeriod')}
                </EmptyState>
              )}
            </div>
            <div>
              <h3 className="mb-3 text-sm font-medium">{msg('review.monthlyResults')}</h3>
              {account.capabilities.monthly_results?.status === 'unavailable' && (
                <CapabilityUnavailable reason={account.capabilities.monthly_results.reason} />
              )}
              <div className="overflow-x-auto">
                <Table>
                  <TableHeader>
                    <TableRow>
                      <TableHead>{msg('review.month')}</TableHead>
                      <TableHead className="text-right">{msg('review.grossPL')}</TableHead>
                      <TableHead className="text-right">{msg('terms.transactionCosts')}</TableHead>
                      <TableHead className="text-right">{msg('review.netPL')}</TableHead>
                      <TableHead className="text-right">{msg('terms.tradedValue')}</TableHead>
                      <TableHead className="text-right">{msg('terms.fillCount')}</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {account.monthly_results.map((row) => (
                      <TableRow key={row.month}>
                        <TableCell>{row.month}</TableCell>
                        <TableCell
                          className={`text-right font-mono tabular-nums ${marketChangeClass(row.gross_pnl)}`}
                        >
                          {money(row.gross_pnl)}
                        </TableCell>
                        <TableCell className="text-right font-mono tabular-nums">
                          {money(row.transaction_cost)}
                        </TableCell>
                        <TableCell
                          className={`text-right font-mono tabular-nums ${marketChangeClass(row.net_pnl)}`}
                        >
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
                  {showPeriods ? msg('review.hideHistoricalPeriods') : msg('review.showHistoricalPeriods')}
                </Button>
                {showPeriods && (
                  <div className="mt-3 space-y-2">
                    <p className="text-xs text-muted-foreground">
                      {msg('review.theseNamesIdentifyFrozenDateRangesThe')}
                    </p>
                    <div className="overflow-x-auto">
                      <Table>
                        <TableHeader>
                          <TableRow>
                            <TableHead>{msg('review.originalPeriod')}</TableHead>
                            <TableHead>{msg('review.start')}</TableHead>
                            <TableHead>{msg('review.endExclusive')}</TableHead>
                            <TableHead className="text-right">{msg('terms.tradingDay')}</TableHead>
                            <TableHead className="text-right">{msg('terms.cumulativeReturn')}</TableHead>
                            <TableHead className="text-right">{msg('terms.maximumDrawdown')}</TableHead>
                            <TableHead className="text-right">{msg('terms.sharpeRatio')}</TableHead>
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

      <DiagnosticSection
        selected={selectedSection}
        title="performance"
        onOpenChange={setShowTradePerformance}
      >
        <LoadPanel
          label={msg('review.tradePerformance')}
          loaded={showTradePerformance}
          loading={tradePerformance.isPending}
          onLoad={() => setShowTradePerformance(true)}
        >
          {tradePerformance.data ? (
            tradePerformance.data.capabilities.trade_edge?.status === 'unavailable' ? (
              <CapabilityUnavailable reason={tradePerformance.data.capabilities.trade_edge.reason} />
            ) : (
              <div className="space-y-7">
                <DescriptionTable
                  columns={2}
                  rows={[
                    ...(slices
                      ? ([
                          [msg('review.actualFills2'), formatScalar(summary?.fill_count)],
                          [msg('review.winningSlices'), formatScalar(summary?.profitable_slice_count)],
                        ] as [string, string][])
                      : []),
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
                      msg('review.meanNetR'),
                      <span className={marketChangeClass(tradePerformance.data.summary?.mean_net_r)}>
                        {formatNumber(tradePerformance.data.summary?.mean_net_r as number | undefined)}
                      </span>,
                    ],
                    [
                      msg('review.profitFactor'),
                      formatNumber(tradePerformance.data.summary?.profit_factor as number | undefined),
                    ],
                    [
                      slices ? msg('review.longestLosingStreakSlices') : msg('review.longestLosingStreak'),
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
                <Suspense fallback={<LoadingState>{msg('review.loadingTradeCharts')}</LoadingState>}>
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
                    <h3 className="mb-3 text-sm font-medium">{msg('review.exitReason')}</h3>
                    <Table>
                      <TableHeader>
                        <TableRow>
                          <TableHead>{msg('common.reason')}</TableHead>
                          <TableHead className="text-right">{countLabel}</TableHead>
                          <TableHead className="text-right">{pnlLabel}</TableHead>
                          <TableHead className="text-right">{msg('review.meanNetR')}</TableHead>
                          <TableHead className="text-right">{winLabel}</TableHead>
                        </TableRow>
                      </TableHeader>
                      <TableBody>
                        {tradePerformance.data.exit_reasons.map((row) => (
                          <TableRow key={row.exit_reason}>
                            <TableCell>{row.exit_reason}</TableCell>
                            <TableCell className="text-right font-mono">{row.trade_count}</TableCell>
                            <TableCell className={`text-right font-mono ${marketChangeClass(row.net_pnl)}`}>
                              {money(row.net_pnl)}
                            </TableCell>
                            <TableCell
                              className={`text-right font-mono ${marketChangeClass(row.mean_net_r)}`}
                            >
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
                    <h3 className="mb-3 text-sm font-medium">{msg('review.contributionByInstrument')}</h3>
                    <div className="max-h-96 overflow-auto">
                      <Table>
                        <TableHeader className="sticky top-0 bg-background">
                          <TableRow>
                            <TableHead>{msg('terms.instrument')}</TableHead>
                            <TableHead className="text-right">{countLabel}</TableHead>
                            <TableHead className="text-right">{pnlLabel}</TableHead>
                            <TableHead className="text-right">{msg('review.meanNetR')}</TableHead>
                            <TableHead className="text-right">{winLabel}</TableHead>
                          </TableRow>
                        </TableHeader>
                        <TableBody>
                          {tradePerformance.data.symbol_contributions.map((row) => (
                            <TableRow key={row.vt_symbol}>
                              <TableCell>{row.vt_symbol}</TableCell>
                              <TableCell className="text-right font-mono">{row.trade_count}</TableCell>
                              <TableCell className={`text-right font-mono ${marketChangeClass(row.net_pnl)}`}>
                                {money(row.net_pnl)}
                              </TableCell>
                              <TableCell
                                className={`text-right font-mono ${marketChangeClass(row.mean_net_r)}`}
                              >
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

      <DiagnosticSection selected={selectedSection} title="risk" onOpenChange={setShowRisk}>
        <LoadPanel
          label={msg('review.riskAndExecution')}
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
                      msg('review.peakGrossExposure'),
                      formatPercent(risk.data.summary?.maximum_gross_exposure_percent as number | undefined),
                    ],
                    [
                      msg('review.peakPositionCount'),
                      formatScalar(risk.data.summary?.maximum_active_positions),
                    ],
                    [
                      msg('review.largestPosition'),
                      formatPercent(risk.data.summary?.maximum_single_position_percent as number | undefined),
                    ],
                    [
                      msg('common.averageDailyTwoWayTurnover'),
                      formatPercent(risk.data.summary?.average_daily_turnover_percent as number | undefined),
                    ],
                  ]}
                />
                <div>
                  <h3 className="mb-3 text-sm font-medium">{msg('review.highRiskDates')}</h3>
                  <div className="overflow-x-auto">
                    <Table>
                      <TableHeader>
                        <TableRow>
                          <TableHead>{msg('common.date')}</TableHead>
                          <TableHead className="text-right">{msg('terms.grossExposure')}</TableHead>
                          <TableHead className="text-right">{msg('terms.netExposure')}</TableHead>
                          <TableHead className="text-right">{msg('review.positions')}</TableHead>
                          <TableHead className="text-right">{msg('review.largestPosition2')}</TableHead>
                          <TableHead className="text-right">{msg('terms.twoWayTurnover')}</TableHead>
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
                    <h3 className="mb-2 text-sm font-medium">{msg('review.executionQuality')}</h3>
                    <CapabilityUnavailable reason={risk.data.execution_quality.reason} />
                  </div>
                  <div>
                    <h3 className="mb-2 text-sm font-medium">{msg('review.tradingCapacity')}</h3>
                    <CapabilityUnavailable reason={risk.data.liquidity_capacity.reason} />
                  </div>
                  <div>
                    <h3 className="mb-2 text-sm font-medium">{msg('review.sectorRisk')}</h3>
                    {risk.data.sector_status.status === 'generated' ? (
                      <div className="overflow-x-auto">
                        <Table>
                          <TableHeader>
                            <TableRow>
                              <TableHead>{msg('common.date')}</TableHead>
                              <TableHead>{msg('review.sector')}</TableHead>
                              <TableHead className="text-right">{msg('review.positions')}</TableHead>
                              <TableHead className="text-right">{msg('review.shareOfMarketValue')}</TableHead>
                              <TableHead className="text-right">{msg('review.shareOfOpenRisk')}</TableHead>
                            </TableRow>
                          </TableHeader>
                          <TableBody>
                            {risk.data.sector_risk.map((row, index) => (
                              <TableRow
                                key={`${row.date ?? ''}-${row.risk_sector ?? row.sector ?? row.industry ?? index}`}
                              >
                                <TableCell>{row.date?.slice(0, 10) ?? '—'}</TableCell>
                                <TableCell>{row.risk_sector ?? row.sector ?? row.industry ?? '—'}</TableCell>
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

      <DiagnosticSection selected={selectedSection} title="trades" onOpenChange={setShowTrades}>
        <LoadPanel
          label={msg('review.tradeReview2')}
          loaded={showTrades}
          loading={trades.isPending}
          onLoad={() => setShowTrades(true)}
        >
          {trades.data ? (
            trades.data.items.length ? (
              <div className="space-y-4">
                <div className="flex flex-wrap items-center gap-3 text-xs">
                  <span className="text-muted-foreground">
                    {msg('review.rowsToOf', {
                      v0: tradeOffset + 1,
                      v1: tradeOffset + trades.data.items.length,
                      v2: ' ',
                      v3: trades.data.total,
                      v4: reviewSlices ? msg('review.closedSlicesFifo') : msg('review.completeTrades2'),
                    })}
                  </span>
                  {!deploymentId && (
                    <>
                      <Button
                        size="sm"
                        variant="outline"
                        disabled={tradeOffset === 0}
                        onClick={() => setTradeOffset(Math.max(0, tradeOffset - 100))}
                      >
                        {msg('common.previousPage')}
                      </Button>
                      <Button
                        size="sm"
                        variant="outline"
                        disabled={tradeOffset + trades.data.items.length >= trades.data.total}
                        onClick={() => setTradeOffset(tradeOffset + 100)}
                      >
                        {msg('common.nextPage')}
                      </Button>
                    </>
                  )}
                </div>
                <div className="max-h-[32rem] overflow-auto">
                  <Table>
                    <TableHeader className="sticky top-0 bg-background">
                      <TableRow>
                        <TableHead>{msg('terms.instrument')}</TableHead>
                        <TableHead>
                          {serverClock ? msg('review.entryServer') : msg('review.entryBeijing')}
                        </TableHead>
                        <TableHead>
                          {serverClock ? msg('review.exitServer') : msg('review.exitBeijing')}
                        </TableHead>
                        <TableHead>{msg('common.reason')}</TableHead>
                        {showPrices && (
                          <>
                            <TableHead>{msg('review.sideQuantity')}</TableHead>
                            <TableHead className="text-right">{msg('review.entryExitPrice')}</TableHead>
                            <TableHead className="text-right">{msg('review.initialStop')}</TableHead>
                          </>
                        )}
                        <TableHead className="text-right">
                          {reviewSlices ? msg('review.netPLBySlice') : msg('review.netPL')}
                        </TableHead>
                        <TableHead className="text-right">{msg('review.netR')}</TableHead>
                        <TableHead className="text-right">{msg('review.hoursHeld')}</TableHead>
                      </TableRow>
                    </TableHeader>
                    <TableBody>
                      {trades.data.items.map((row) => (
                        <TableRow key={row.outcome_id}>
                          <TableCell>{row.vt_symbol}</TableCell>
                          <TableCell>
                            {serverClock ? row.entry_at.replace('T', ' ') : formatBeijingTime(row.entry_at)}
                          </TableCell>
                          <TableCell>
                            {serverClock ? row.exit_at.replace('T', ' ') : formatBeijingTime(row.exit_at)}
                          </TableCell>
                          <TableCell>{row.exit_reason}</TableCell>
                          {showPrices && (
                            <>
                              <TableCell>
                                {row.side === 'long'
                                  ? msg('review.long2')
                                  : row.side === 'short'
                                    ? msg('review.short2')
                                    : '—'}{' '}
                                {formatTrade(row.volume)}
                              </TableCell>
                              <TableCell className="text-right font-mono">
                                <span title={String(row.entry_price ?? '—')}>
                                  {formatScalar(row.entry_price)}
                                </span>
                                {' / '}
                                <span title={String(row.exit_price ?? '—')}>
                                  {formatScalar(row.exit_price)}
                                </span>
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
                  {msg('review.tradeQuotes', { v0: trades.data.price_context.reason })}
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
