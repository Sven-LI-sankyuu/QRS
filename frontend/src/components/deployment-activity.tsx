/** 部署活动、候选与报告在用户展开后读取，同一观察版本贯穿明细。 */
import { useMemo, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import type { ColumnDef } from '@tanstack/react-table'
import {
  DescriptionTable,
  EmptyState,
  MetricStrip,
  QueryError,
  Section,
  StatusBadge,
} from '@/components/domain'
import { ViewTabs } from '@/components/view-tabs'
import { DataTable } from '@/components/data-table'
import { TradingReportContent } from '@/components/trading-report'
import { TradingChart } from '@/components/trading-chart'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import { Sheet, SheetContent, SheetHeader, SheetTitle } from '@/components/ui/sheet'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { api } from '@/lib/api'
import { useDeploymentQuery } from '@/lib/deployment-query'
import { formatBeijingTime, formatNumber, formatScalar, humanLabel } from '@/lib/format'
import type {
  BrokerCandidate,
  BrokerEvent,
  BrokerView,
  NotificationDelivery,
} from '@/lib/deployment-schemas'
export function Events({ view }: { view: BrokerView }) {
  const [cursor, setCursor] = useState(0)
  const [activeTab, setActiveTab] = useState('decisions')
  const [pinned, setPinned] = useState<number>()
  const [selected, setSelected] = useState<BrokerEvent>()
  const revision = pinned ?? view.source_sequence
  const query = useDeploymentQuery(
    ['deployment-events', view.deployment_id!, cursor],
    pinned ?? view.history_version ?? revision,
    (signal) => api.tradingEvents(view.deployment_id!, undefined, cursor, revision, signal),
  )
  const columns: ColumnDef<BrokerEvent>[] = [
    { accessorKey: 'recorded_at', header: '时间' },
    { accessorKey: 'symbol', header: '标的' },
    { accessorKey: 'kind', header: '事件类型' },
    { accessorKey: 'reason', header: '原因或结果' },
    { accessorKey: 'source_run_id', header: 'Release 来源' },
    { accessorKey: 'source_sequence', header: '事件序号' },
  ]
  return (
    <>
      {query.data?.execution && (
        <ViewTabs
          value={activeTab}
          onChange={setActiveTab}
          label="策略活动"
          options={[
            { value: 'decisions', label: '决策事件' },
            { value: 'orders', label: '订单记录' },
            { value: 'executions', label: '券商成交' },
          ]}
        />
      )}
      {activeTab === 'decisions' && (
        <>
          <DataTable columns={columns} data={query.data?.rows ?? []} onRowClick={setSelected} />
          <div className="mt-3 flex flex-wrap items-center justify-between gap-3 border-t pt-3">
            <span className="text-xs text-muted-foreground">
              共 {query.data?.total ?? 0} 条 · 第 {Math.floor(cursor / 100) + 1} 页
            </span>
            <div className="flex gap-2">
              <Button
                variant="outline"
                disabled={!cursor}
                onClick={() => setCursor(Math.max(0, cursor - 100))}
              >
                上一页
              </Button>
              <Button
                variant="outline"
                disabled={query.data?.next_cursor == null}
                onClick={() => {
                  setPinned(query.data!.source_sequence)
                  setCursor(query.data!.next_cursor!)
                }}
              >
                下一页
              </Button>
              <Button
                variant="ghost"
                disabled={pinned == null}
                onClick={() => {
                  setPinned(undefined)
                  setCursor(0)
                }}
              >
                查看最新
              </Button>
            </div>
          </div>
        </>
      )}
      <QueryError error={query.error} />
      {query.data?.execution && (
        <div className="mt-4">
          {activeTab === 'orders' && (
            <DataTable
              columns={[
                { accessorKey: 'instrument_id', header: '标的' },
                { accessorKey: 'purpose', header: '用途' },
                { accessorKey: 'side', header: '方向' },
                { accessorKey: 'quantity', header: '数量' },
                { accessorKey: 'submitted', header: '已提交' },
                { accessorKey: 'status', header: '券商状态' },
              ]}
              data={query.data.execution.orders}
            />
          )}
          {activeTab === 'executions' && (
            <DataTable
              columns={[
                { accessorKey: 'broker_at', header: '成交时间' },
                { accessorKey: 'con_id', header: '合约身份' },
                { accessorKey: 'side', header: '方向' },
                { accessorKey: 'quantity', header: '成交数量' },
                { accessorKey: 'price', header: '成交价' },
                { accessorKey: 'currency', header: '币种' },
              ]}
              data={query.data.execution.executions}
            />
          )}
        </div>
      )}
      <Sheet
        open={!!selected}
        onOpenChange={(open) => {
          if (!open) setSelected(undefined)
        }}
      >
        <SheetContent className="overflow-auto sm:max-w-2xl">
          <SheetHeader>
            <SheetTitle>事件依据</SheetTitle>
          </SheetHeader>
          {selected && (
            <div className="p-5">
              <DescriptionTable
                rows={Object.entries({
                  recorded_at: '记录时间',
                  decision_at: '决策时间',
                  symbol: '标的',
                  kind: '事件类型',
                  reason: '原因',
                  source_run_id: '执行来源',
                  source_sequence: '事件序号',
                  instrument_id: '标的身份',
                  session_date: '交易日',
                  rank: '排名',
                  price: '价格',
                  previous_close: '前收盘',
                  change_percent: '涨跌（%）',
                  observed: '实际观察',
                  price_at: '报价时间',
                })
                  .filter(([key]) => selected[key as keyof typeof selected] !== undefined)
                  .map(([key, label]) => [
                    label,
                    formatScalar(selected[key as keyof typeof selected]),
                  ])}
              />
            </div>
          )}
        </SheetContent>
      </Sheet>
    </>
  )
}

export function Candidates({ view }: { view: BrokerView }) {
  const candidates = useDeploymentQuery(
    ['deployment-candidates', view.deployment_id!],
    view.history_version ?? view.source_sequence,
    (signal) =>
      api.deploymentCandidates(
        view.deployment_id!,
        view.history_version ?? view.source_sequence,
        signal,
      ),
  )
  const market = candidates.data?.market
  const [selected, setSelected] = useState<BrokerCandidate>()
  const query = useDeploymentQuery(
    ['deployment-prices', view.deployment_id!, selected?.instrument_id ?? ''],
    view.history_version ?? view.source_sequence,
    (signal) =>
      api.tradingPrices(
        view.deployment_id!,
        selected!.session_date,
        selected!.instrument_id,
        view.source_sequence,
        signal,
      ),
    !!selected,
  )
  const columns: ColumnDef<BrokerCandidate>[] = [
    { accessorKey: 'symbol', header: '标的' },
    {
      accessorKey: 'rank',
      header: () => <div className="text-right">排名</div>,
      cell: ({ row }) => (
        <div className="text-right font-mono tabular-nums">{row.original.rank ?? '—'}</div>
      ),
    },
    {
      accessorKey: 'observed',
      header: '实际观察',
      cell: ({ row }) => (row.original.observed ? '是' : '否'),
    },
    {
      accessorKey: 'price',
      header: () => <div className="text-right">价格</div>,
      cell: ({ row }) => (
        <div className="text-right font-mono tabular-nums">{formatNumber(row.original.price)}</div>
      ),
    },
    {
      accessorKey: 'change_percent',
      header: () => <div className="text-right">相对前收涨跌（%）</div>,
      cell: ({ row }) => {
        const value = row.original.change_percent
        return (
          <div
            className={`text-right font-mono tabular-nums ${
              value != null && value > 0
                ? 'text-market-up'
                : value != null && value < 0
                  ? 'text-market-down'
                  : ''
            }`}
          >
            {value != null && value > 0 ? '+' : ''}
            {formatNumber(value)}
          </div>
        )
      },
    },
    { accessorKey: 'price_at', header: '报价时刻' },
  ]
  const series = useMemo(
    () => [
      {
        name: selected?.symbol ?? '',
        color: '#2563eb',
        data: (query.data?.rows ?? []).map((row) => ({ date: row.at!, value: row.price ?? null })),
      },
    ],
    [query.data, selected?.symbol],
  )
  return (
    <>
      {market && (
        <MetricStrip
          items={[
            { label: '市场事实日期', value: market.session_date },
            {
              label: '强势比例',
              value: formatNumber(market.strong_breadth * 100) + '%',
            },
            {
              label: '强势／有效标的',
              value: `${market.strong_count} / ${market.eligible_count}`,
            },
            { label: '开仓许可', value: market.allow_new_entries ? '允许' : '禁止' },
            { label: '风险倍率', value: market.risk_multiplier },
            {
              label: '市场定义',
              value: <span className="text-xs font-normal">{market.definition}</span>,
            },
          ]}
        />
      )}
      <QueryError error={candidates.error} />
      <DataTable columns={columns} data={candidates.data?.rows ?? []} onRowClick={setSelected} />
      <Sheet
        open={!!selected}
        onOpenChange={(open) => {
          if (!open) setSelected(undefined)
        }}
      >
        <SheetContent className="overflow-auto sm:max-w-3xl">
          <SheetHeader>
            <SheetTitle>{selected?.symbol}</SheetTitle>
          </SheetHeader>
          <div className="p-5">
            <QueryError error={query.error} />
            {query.data?.rows.length ? (
              <TradingChart intraday series={series} />
            ) : (
              <EmptyState>暂无对应的本地分钟记录。</EmptyState>
            )}
            {selected && (
              <DescriptionTable
                rows={Object.entries({
                  recorded_at: '记录时间',
                  decision_at: '决策时间',
                  symbol: '标的',
                  kind: '事件类型',
                  reason: '原因',
                  source_run_id: '执行来源',
                  source_sequence: '事件序号',
                  instrument_id: '标的身份',
                  session_date: '交易日',
                  rank: '排名',
                  price: '价格',
                  previous_close: '前收盘',
                  change_percent: '涨跌（%）',
                  observed: '实际观察',
                  price_at: '报价时间',
                })
                  .filter(([key]) => selected[key as keyof typeof selected] !== undefined)
                  .map(([key, label]) => [
                    label,
                    formatScalar(selected[key as keyof typeof selected]),
                  ])}
              />
            )}
          </div>
        </SheetContent>
      </Sheet>
    </>
  )
}

const currentReportValue = '__default__'

/** 人工核对入口生成明确的命令；网页保持只读，不直接确认或重新发送消息。 */
function DeliveryReview({ delivery }: { delivery: NotificationDelivery }) {
  const [reviewer, setReviewer] = useState('')
  const [error, setError] = useState<Error | null>(null)
  const quotedReviewer = `'${reviewer.trim().replaceAll("'", "'\\''")}'`
  const acknowledge = `qrs notifications ack ${delivery.delivery_id} --by ${quotedReviewer}`
  const retry = `qrs notifications retry ${delivery.delivery_id}`
  const copy = async (command: string) => {
    try {
      await navigator.clipboard.writeText(command)
      setError(null)
    } catch (cause) {
      setError(cause instanceof Error ? cause : new Error(String(cause)))
    }
  }
  return (
    <div className="space-y-4 p-5">
      <DescriptionTable
        rows={[
          ['发送结果', humanLabel(delivery.state)],
          ['内容', delivery.summary],
          ['投递编号', delivery.delivery_id],
          ['传输记录', delivery.error_type ?? '—'],
          ['自动重发', '已禁止'],
        ]}
      />
      <Input
        aria-label="核对人"
        placeholder="核对人"
        value={reviewer}
        onChange={(event) => setReviewer(event.target.value)}
      />
      <code className="block break-all rounded border bg-muted/40 px-3 py-2 font-mono text-xs">
        {acknowledge}
      </code>
      <Button disabled={!reviewer.trim()} onClick={() => void copy(acknowledge)}>
        复制人工确认命令
      </Button>
      <code className="block break-all rounded border bg-muted/40 px-3 py-2 font-mono text-xs">
        {retry}
      </code>
      <Button variant="outline" onClick={() => void copy(retry)}>
        复制手动重发命令
      </Button>
      <QueryError error={error} />
    </div>
  )
}

export function Reports({ view }: { view: BrokerView }) {
  const [selected, setSelected] = useState('')
  const [cursor, setCursor] = useState(0)
  const [review, setReview] = useState<NotificationDelivery>()
  const reports = useQuery({
    queryKey: ['deployment-reports', view.deployment_id],
    queryFn: ({ signal }) => api.deploymentReports(view.deployment_id!, signal),
    refetchInterval: 30_000,
  })
  const preview = useDeploymentQuery(
    ['deployment-preview', view.deployment_id!],
    view.history_version ?? view.source_sequence,
    (signal) => api.deploymentReportPreview(view.deployment_id!, view.source_sequence, signal),
    !selected,
  )
  const deliveries = useQuery({
    queryKey: ['deployment-deliveries', view.deployment_id, cursor],
    queryFn: ({ signal }) => api.notifications(signal, cursor, view.deployment_id),
    refetchInterval: 30_000,
  })
  const pipeline = deliveries.data?.pipeline
  const report = selected ? reports.data?.find((row) => row.report_id === selected) : preview.data
  const reportOptions = [
    { value: currentReportValue, label: '当前摘要' },
    ...(reports.data ?? []).map((row) => ({ value: row.report_id, label: row.title })),
  ]
  return (
    <>
      <div className="flex flex-wrap items-start gap-3 border-b pb-3">
        <Select
          value={selected || currentReportValue}
          items={reportOptions}
          onValueChange={(value) =>
            setSelected(value === currentReportValue ? '' : String(value ?? ''))
          }
        >
          <SelectTrigger aria-label="报告" className="min-w-40 max-w-full">
            <SelectValue placeholder="当前摘要" />
          </SelectTrigger>
          <SelectContent>
            {reportOptions.map((option) => (
              <SelectItem key={option.value} value={option.value}>
                {option.label}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
        {report && (
          <details className="min-w-0 flex-1 py-1 text-sm">
            <summary className="cursor-pointer font-medium">{report.title}</summary>
            <TradingReportContent report={report} />
          </details>
        )}
      </div>
      <Section title="提醒投递">
        {pipeline && (
          <DescriptionTable
            columns={2}
            rows={[
              ['通知订阅', pipeline.enabled ? '已启用' : '已关闭'],
              ['通知状态', humanLabel(pipeline.status)],
              ['事实生产', humanLabel(String(pipeline.source?.state ?? '尚无首次心跳'))],
              ['发送服务', humanLabel(String(pipeline.sender?.state ?? '尚无首次心跳'))],
              [
                '来源更新时间（北京）',
                typeof pipeline.source?.updated_at === 'string'
                  ? formatBeijingTime(pipeline.source.updated_at)
                  : '—',
              ],
              [
                '发送更新时间（北京）',
                typeof pipeline.sender?.updated_at === 'string'
                  ? formatBeijingTime(pipeline.sender.updated_at)
                  : '—',
              ],
              ['当前待发', formatNumber(pipeline.current_counts?.pending ?? 0, 0)],
              [
                '当前失败 / 未知',
                `${pipeline.current_counts?.failed ?? 0} / ${pipeline.current_counts?.unknown ?? 0}`,
              ],
              ['历史未知回执', formatNumber(pipeline.historical_counts?.unknown ?? 0, 0)],
              ['未匹配渠道', formatNumber(pipeline.disposition_counts?.unmatched ?? 0, 0)],
              ...(pipeline.source?.extension && typeof pipeline.source.extension === 'object'
                ? [['工作区摘要', formatScalar(pipeline.source.extension)] as [string, string]]
                : []),
              ...(pipeline.configuration_error
                ? [['配置错误', pipeline.configuration_error] as [string, string]]
                : []),
            ]}
          />
        )}
        <QueryError error={deliveries.error} />
        <DataTable
          columns={[
            {
              accessorKey: 'title',
              header: '事件',
              cell: ({ row }) => (
                <div className="max-w-md whitespace-normal">
                  <div>{row.original.title}</div>
                  <div className="text-xs text-muted-foreground">{row.original.summary}</div>
                </div>
              ),
            },
            {
              accessorKey: 'category',
              header: '类型',
              cell: ({ row }) => humanLabel(row.original.category),
            },
            {
              accessorKey: 'state',
              header: '发送结果',
              cell: ({ row }) => <StatusBadge status={row.original.outcome ?? row.original.state} />,
            },
            {
              accessorKey: 'attempt_count',
              header: '尝试次数',
              cell: ({ row }) => (
                <span className="font-mono tabular-nums">{row.original.attempt_count}</span>
              ),
            },
            { accessorKey: 'updated_at', header: '更新时间' },
            { accessorKey: 'error_type', header: '失败说明' },
            {
              id: 'review',
              header: '核对',
              cell: ({ row }) =>
                row.original.legacy ? (
                  '历史归档'
                ) : row.original.state === 'unknown' ? (
                  <Button variant="outline" size="sm" onClick={() => setReview(row.original)}>
                    人工核对
                  </Button>
                ) : (
                  (row.original.ack_by ?? '—')
                ),
            },
          ]}
          data={deliveries.data?.rows ?? []}
        />
        <div className="mt-3 flex gap-3">
          <Button
            variant="outline"
            disabled={!cursor}
            onClick={() => setCursor(Math.max(0, cursor - 50))}
          >
            上一页
          </Button>
          <Button
            variant="outline"
            disabled={deliveries.data?.next_cursor == null}
            onClick={() => setCursor(deliveries.data!.next_cursor!)}
          >
            下一页
          </Button>
        </div>
      </Section>
      <Sheet
        open={!!review}
        onOpenChange={(open) => {
          if (!open) setReview(undefined)
        }}
      >
        <SheetContent className="overflow-auto sm:max-w-2xl">
          <SheetHeader>
            <SheetTitle>{review?.title}</SheetTitle>
          </SheetHeader>
          {review && <DeliveryReview key={review.delivery_id} delivery={review} />}
        </SheetContent>
      </Sheet>
      <QueryError error={reports.error ?? preview.error ?? deliveries.error} />
    </>
  )
}
