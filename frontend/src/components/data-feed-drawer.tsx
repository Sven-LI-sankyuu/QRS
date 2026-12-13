/** 标准源抽屉按精确版本读取口径、运行、历史和分页主体样本。 */
import { useDeferredValue, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import type { ColumnDef } from '@tanstack/react-table'
import { DataTable } from '@/components/data-table'
import {
  DescriptionTable,
  EmptyState,
  LoadingState,
  QueryError,
  Section,
} from '@/components/domain'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table'
import { api } from '@/lib/api'
import type { DataFeedDetail } from '@/lib/data-feed-schemas'
import { formatBeijingTime } from '@/lib/format'

type Version = DataFeedDetail['versions'][number]
type Run = DataFeedDetail['runs'][number]
const at = (value: string | null) => (value ? formatBeijingTime(value) : '—')
const states: Record<string, string> = {
  running: '运行中',
  succeeded: '成功',
  failed: '失败',
  superseded: '已被新成功替代',
  incomplete: '待接续',
}
const prices: Record<string, string> = {
  total_return: '股息与拆股调整',
  adjusted_close_only: '复权收盘序列',
  raw: '原始价格',
  split: '拆股调整',
  source_ohlc_adjclose: '原始开高低收与复权收盘',
  continuous_contract: '连续期货原始序列',
  none: '不适用',
  ibkr_trades_split_adjusted: '券商成交与拆股调整',
}
const timeLabels: Record<string, string> = {
  session_date: '当地交易日',
  bar_start: '行情起始时刻',
  reference_date: '参考交易日',
  available_at: '发布后可用时刻',
  observation_date: '观察日期',
  observed_at: '快照观察时刻',
}
const versionColumns: ColumnDef<Version>[] = [
  {
    accessorKey: 'revision',
    header: '版本',
    cell: ({ getValue }) => <code className="text-xs">{getValue<string>()}</code>,
  },
  {
    accessorKey: 'created_at',
    header: '发布时间（北京）',
    cell: ({ getValue }) => at(getValue<string>()),
  },
  { accessorKey: 'subject_count', header: '标的数', meta: { numeric: true } },
  { accessorKey: 'row_count', header: '记录数', meta: { numeric: true } },
  {
    id: 'change',
    header: '变更',
    cell: ({ row }) =>
      row.original.merge_summary.baseline
        ? '历史只读基线'
        : `新增 ${row.original.merge_summary.added_rows ?? 0} 行 · ${row.original.merge_summary.added_subjects ?? 0} 个标的 · 修订 ${row.original.merge_summary.changed_rows ?? 0} 行`,
  },
]
const runColumns: ColumnDef<Run>[] = [
  {
    accessorKey: 'started_at',
    header: '尝试时间（北京）',
    cell: ({ getValue }) => at(getValue<string>()),
  },
  {
    accessorKey: 'state',
    header: '结果',
    cell: ({ row }) => states[row.original.display_state] ?? row.original.display_state,
  },
  {
    accessorKey: 'error_summary',
    header: '原因',
    cell: ({ getValue }) => (
      <span className="block max-w-72 whitespace-normal">{getValue<string | null>() ?? '—'}</span>
    ),
  },
  {
    accessorKey: 'next_retry_at',
    header: '下次重试',
    cell: ({ getValue }) => at(getValue<string | null>()),
  },
]

export function DataFeedDrawer({ feedId }: { feedId: string }) {
  const [revision, setRevision] = useState('latest')
  const [search, setSearch] = useState('')
  const q = useDeferredValue(search)
  const [offset, setOffset] = useState(0)
  const [symbol, setSymbol] = useState('')
  const detail = useQuery({
    queryKey: ['data-feed-detail', feedId, revision, q, offset, symbol],
    queryFn: ({ signal }) =>
      api.dataFeedDetail(
        feedId,
        {
          ...(revision !== 'latest' ? { revision } : {}),
          q,
          offset,
          ...(symbol ? { symbol } : {}),
        },
        signal,
      ),
  })
  const value = detail.data
  const binance = value?.definition.provider === 'binance'
  const topic = value?.definition.topic
  const usage = topic === 'usdt_mark' ? '估值及保证金、强平模型的参考价格；不能用于成交撮合' : topic === 'usdt_funding' ? '已观察的市场结算费率；账户实际扣款须另行核对' : '成交行情；可用于研究和已支持交易适配器的撮合'
  const fields = value?.sample.length
    ? Object.keys(value.sample[0]).filter(
        (key) =>
          value.sample.every((row) => row[key] == null || typeof row[key] !== 'object') &&
          !['raw_fact_ids', 'derivation'].includes(key),
      )
    : []
  return (
    <div className="space-y-6 px-5 pb-6">
      {detail.isPending && <LoadingState>正在读取数据源详情…</LoadingState>}
      <QueryError error={detail.error} />
      {value && (
        <>
          <DescriptionTable
            rows={[
              ['数据源', value.definition.name],
              ['稳定标识', value.definition.feed_id],
              [
                '价格口径',
                binance && topic !== 'usdt_funding' ? '原始未复权价格' : prices[value.definition.price_adjustment] ?? value.definition.price_adjustment,
              ],
              ...(binance ? [
                ['市场与用途', topic === 'spot' ? '现货成交价' : topic === 'usdt_perpetual' ? 'USDT 永续成交价' : topic === 'usdt_mark' ? 'USDT 永续标记价' : 'USDT 永续实际结算费率'],
                ['用途边界', usage],
                ['UTC 时钟', topic === 'usdt_funding' ? '按实际结算时刻记录，结算间隔以原始记录为准' : 'UTC 全天连续；日线归属开盘日期，完整收盘后可用，研究决策延后一秒'],
              ] as [string, string][] : []),
              ['时间口径', timeLabels[value.definition.time_basis] ?? value.definition.time_basis],
              ['日历 / 时区', `${value.definition.calendar} / ${value.definition.timezone}`],
              [
                '币种',
                value.definition.currency === 'per_record'
                  ? '逐证券声明'
                  : value.definition.currency,
              ],
              ['查看版本', value.selected_revision ?? '暂无'],
              [
                '版本形态',
                value.selected_storage_kind === 'partitioned' ? '校验合并版本' : '历史只读基线',
              ],
            ]}
          />
          <Section title="最近运行">
            <DataTable
              columns={runColumns}
              data={value.runs}
              getRowId={(row) => row.run_id}
              searchPlaceholder="搜索运行与原因…"
            />
          </Section>
          {value.symbol_freshness && Object.keys(value.symbol_freshness).length > 0 &&
            <Section title="逐标的水位">
              <DataTable columns={[
                { accessorKey: 'symbol', header: '标的' },
                { accessorKey: 'status', header: '状态', cell: ({ row }) =>
                  row.original.status === 'current' ? '已更新' : '延后' },
                { accessorKey: 'actual_date', header: '实际日期' },
                { accessorKey: 'target_date', header: '目标日期' },
                { accessorKey: 'lag_sessions', header: '滞后交易日', meta: { numeric: true } },
                { accessorKey: 'provider_used', header: '实际供应商' },
              ]} data={Object.entries(value.symbol_freshness).map(([key, state]) => ({
                symbol: key, ...state,
              }))} />
            </Section>}
          <Section title="版本历史">
            <Select
              value={revision}
              onValueChange={(next) => {
                setRevision(String(next))
                setSymbol('')
                setOffset(0)
              }}
            >
              <SelectTrigger className="mb-4 w-full">
                <SelectValue>{revision === 'latest' ? '当前版本' : revision}</SelectValue>
              </SelectTrigger>
              <SelectContent>
                <SelectItem value="latest">当前版本</SelectItem>
                {value.versions.map((row) => (
                  <SelectItem key={row.revision} value={row.revision}>
                    {row.revision}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
            <DataTable
              columns={versionColumns}
              data={value.versions}
              getRowId={(row) => row.revision}
              onRowClick={(row) => {
                setRevision(row.revision)
                setSymbol('')
                setOffset(0)
              }}
              searchPlaceholder="搜索版本…"
            />
          </Section>
          <Section title="标的与样本">
            <Input
              aria-label="搜索数据源标的"
              placeholder="搜索标的…"
              value={search}
              onChange={(event) => {
                setSearch(event.target.value)
                setOffset(0)
                setSymbol('')
              }}
            />
            <div className="my-3 flex max-h-40 flex-wrap gap-2 overflow-auto">
              {value.subjects.items.map((item) => (
                <Button
                  key={item}
                  variant={symbol === item ? 'secondary' : 'outline'}
                  size="sm"
                  onClick={() => setSymbol(item)}
                >
                  {item}
                </Button>
              ))}
            </div>
            <div className="mb-4 flex items-center justify-between gap-2 text-sm">
              <span>{value.subjects.total.toLocaleString()} 个标的</span>
              <div className="flex gap-2">
                <Button
                  variant="outline"
                  size="sm"
                  disabled={offset === 0}
                  onClick={() => setOffset(Math.max(0, offset - 50))}
                >
                  上一页
                </Button>
                <Button
                  variant="outline"
                  size="sm"
                  disabled={offset + 50 >= value.subjects.total}
                  onClick={() => setOffset(offset + 50)}
                >
                  下一页
                </Button>
              </div>
            </div>
            {value.sample.length ? (
              <div className="overflow-auto">
                <Table>
                  <TableHeader>
                    <TableRow>
                      {fields.map((field) => (
                        <TableHead key={field}>{field}</TableHead>
                      ))}
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {value.sample.map((row, index) => (
                      <TableRow key={index}>
                        {fields.map((field) => (
                          <TableCell key={field} className="max-w-64 truncate font-mono text-xs">
                            {row[field] == null ? '—' : String(row[field])}
                          </TableCell>
                        ))}
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              </div>
            ) : (
              <EmptyState>暂无可预览样本。</EmptyState>
            )}
          </Section>
        </>
      )}
    </div>
  )
}
