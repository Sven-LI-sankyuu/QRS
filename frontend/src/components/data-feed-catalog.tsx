/** 数据页首屏只列稳定数据源，来源快照、能力和运行记录放在次级视图。 */
import { useMemo, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import type { ColumnDef } from '@tanstack/react-table'
import { DataTable, DataTableColumnHeader } from '@/components/data-table'
import { LoadingState, QueryError, Section } from '@/components/domain'
import { DataFeedDrawer } from '@/components/data-feed-drawer'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Sheet, SheetContent, SheetHeader, SheetTitle } from '@/components/ui/sheet'
import { api } from '@/lib/api'
import type { DataFeed } from '@/lib/data-feed-schemas'
import { formatBeijingTime } from '@/lib/format'

const stateLabels = {
  idle: '静止',
  missing: '暂无数据',
  fresh: '最新',
  lagging: '滞后',
  failed: '更新失败',
  running: '更新中',
  incomplete: '待接续',
}
const kindLabels: Record<string, string> = {
  crypto_bars: '加密资产成交行情',
  mark_price_bars: '永续标记价',
  funding_rate: '实际结算费率',
  equity_bars: '股票行情',
  commodity_bars: '大宗商品行情',
  benchmark_series: '核心基准',
  macro_series: '宏观序列',
  industry_classification: '行业分类',
  financial_facts: '财务事实',
  security_master: '证券主档',
  option_chain_snapshot: '期权链快照',
}
const columns: ColumnDef<DataFeed>[] = [
  {
    accessorKey: 'name',
    header: ({ column }) => <DataTableColumnHeader column={column} title="数据源" />,
    cell: ({ row }) => (
      <span className="block min-w-44 max-w-64 whitespace-normal font-medium">
        {row.original.name}
      </span>
    ),
  },
  {
    accessorKey: 'provider',
    header: '供应商',
    filterFn: (row, id, values: string[]) => values.includes(row.getValue(id)),
  },
  {
    accessorKey: 'data_kind',
    header: '内容与频率',
    cell: ({ row }) => (
      <span className="whitespace-nowrap text-xs">
        {kindLabels[row.original.data_kind] ?? row.original.data_kind}
        <br />
        {row.original.frequency}
      </span>
    ),
    filterFn: (row, id, values: string[]) => values.includes(row.getValue(id)),
  },
  {
    accessorKey: 'update_mode',
    header: '更新模式',
    cell: ({ getValue }) => (getValue<string>() === 'scheduled' ? '定时' : '手工'),
    filterFn: (row, id, values: string[]) => values.includes(row.getValue(id)),
  },
  {
    accessorKey: 'schedule_label',
    header: '更新计划',
    cell: ({ getValue }) => (
      <span className="block min-w-28 max-w-44 whitespace-normal text-xs">
        {getValue<string>()}
      </span>
    ),
  },
  {
    accessorKey: 'next_run_at',
    header: '下次更新（北京）',
    cell: ({ getValue }) => {
      const at = getValue<string | null>()
      return at ? formatBeijingTime(at) : '—'
    },
  },
  {
    accessorKey: 'reused_bytes',
    header: '分区复用',
    meta: { numeric: true },
    cell: ({ getValue }) => {
      const bytes = getValue<number | null>()
      return bytes == null ? '—' : `${(bytes / 1_000_000).toFixed(2)} MB`
    },
  },
  {
    accessorKey: 'state',
    header: '运行状态',
    cell: ({ row }) => (
      <Badge variant={row.original.state === 'failed' ? 'destructive' : 'secondary'}>
        {stateLabels[row.original.state]}
      </Badge>
    ),
    filterFn: (row, id, values: string[]) => values.includes(row.getValue(id)),
  },
  {
    id: 'coverage',
    accessorFn: (row) => row.end_exclusive,
    header: ({ column }) => <DataTableColumnHeader column={column} title="覆盖区间" />,
    cell: ({ row }) => (
      <span className="whitespace-nowrap font-mono text-xs tabular-nums">
        {row.original.start ?? '—'}
        <br />
        {row.original.end_exclusive ? `至 ${row.original.end_exclusive}（不含）` : '—'}
      </span>
    ),
  },
  {
    accessorKey: 'subject_count',
    header: ({ column }) => <DataTableColumnHeader column={column} title="标的数" />,
    meta: { numeric: true },
    cell: ({ getValue }) => getValue<number | null>()?.toLocaleString() ?? '—',
  },
  {
    id: 'last_attempt',
    accessorFn: (row) => row.last_attempt_at ?? row.updated_at,
    header: ({ column }) => <DataTableColumnHeader column={column} title="最近更新与原因" />,
    cell: ({ row }) => (
      <div className="min-w-40 max-w-64 whitespace-normal text-xs">
        <span className="font-mono tabular-nums">
          {(row.original.last_attempt_at ?? row.original.updated_at)
            ? formatBeijingTime((row.original.last_attempt_at ?? row.original.updated_at)!)
            : '—'}
        </span>
        {row.original.last_summary && !row.original.last_error && (
          <div className="mt-1 text-muted-foreground">
            {({ succeeded: '更新完成', running: '更新中', failed: '更新失败' } as Record<string, string>)[
              row.original.last_summary
            ] ?? row.original.last_summary}
          </div>
        )}
        {row.original.last_error && (
          <div
            className={
              row.original.state === 'failed'
                ? 'mt-1 text-destructive'
                : 'mt-1 text-muted-foreground'
            }
          >
            {row.original.last_error}
          </div>
        )}
      </div>
    ),
  },
  {
    accessorKey: 'audit_state',
    header: '审计',
    cell: ({ getValue }) =>
      ({ passed: '通过', failed: '未通过', pending: '未审计' })[
        getValue<DataFeed['audit_state']>()
      ],
  },
  {
    id: 'symbol_freshness', header: '逐标的水位',
    cell: ({ row }) => {
      const value = row.original.symbol_freshness_summary
      return value.max_lag_sessions == null ? '未记录' : <div className="whitespace-nowrap text-xs">
        <span>已更新 {value.current} · 延后 {value.deferred}</span>
        <div>最大滞后 {value.max_lag_sessions} 个交易日</div>
        <div>{value.providers.join(' / ')}</div>
      </div>
    },
  },
]

export function DataFeedCatalog() {
  const [selected, setSelected] = useState<DataFeed | null>(null)
  const query = useQuery({
    queryKey: ['data-feeds'],
    queryFn: ({ signal }) => api.dataFeeds(signal),
    staleTime: 60_000,
    refetchInterval: (query) => query.state.data?.some((row) => row.state === 'running') ? 5000 : false,
  })
  const rows = useMemo(() => query.data ?? [], [query.data])
  const displayColumns = useMemo<ColumnDef<DataFeed>[]>(() => [
    {
      ...columns[0],
      cell: ({ row }: { row: { original: DataFeed } }) => (
        <Button
          variant="link"
          className="h-auto max-w-64 whitespace-normal p-0 text-left"
          onClick={() => setSelected(row.original)}
        >
          {row.original.name}
        </Button>
      ),
    },
    ...columns.slice(1),
  ], [])
  const filters = useMemo(() => {
  const options = (key: 'provider' | 'data_kind' | 'state' | 'update_mode') =>
    [...new Set(rows.map((row) => row[key]))].sort().map((value) => ({
      value,
      label:
        key === 'state'
          ? stateLabels[value as DataFeed['state']]
          : key === 'data_kind'
            ? (kindLabels[value] ?? value)
            : key === 'update_mode'
              ? value === 'scheduled'
                ? '定时'
                : '手工'
              : value,
    }))
    return [
              { columnId: 'provider', title: '供应商', options: options('provider') },
              { columnId: 'data_kind', title: '内容域', options: options('data_kind') },
              { columnId: 'update_mode', title: '更新模式', options: options('update_mode') },
              { columnId: 'state', title: '当前状态', options: options('state') },
            ]
  }, [rows])
  return (
    <>
      <Section title="数据源总表">
        {query.isPending ? (
          <LoadingState>正在读取数据源…</LoadingState>
        ) : query.isError && !query.data ? null : (
          <DataTable
            columns={displayColumns}
            data={rows}
            getRowId={(row) => row.feed_id}
            onRowClick={setSelected}
            initialPageSize={20}
            initialColumnVisibility={{ provider: false }}
            searchPlaceholder="搜索数据源…"
            filters={filters}
          />
        )}
        <QueryError error={query.error} />
      </Section>
      <Sheet
        open={selected !== null}
        onOpenChange={(open) => {
          if (!open) setSelected(null)
        }}
      >
        <SheetContent className="overflow-y-auto data-[side=right]:w-full data-[side=right]:sm:max-w-5xl">
          <SheetHeader>
            <SheetTitle>{selected?.name ?? '数据源'}</SheetTitle>
          </SheetHeader>
          {selected && <DataFeedDrawer key={selected.feed_id} feedId={selected.feed_id} />}
        </SheetContent>
      </Sheet>
    </>
  )
}
