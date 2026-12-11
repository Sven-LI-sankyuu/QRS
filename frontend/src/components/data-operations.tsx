/** 数据页将固定维护任务与分页手工、历史运行分别展示，所有状态由后端投影。 */
import { useState } from 'react'
import { keepPreviousData, useQuery } from '@tanstack/react-query'
import type {
  ColumnDef,
  ColumnFiltersState,
  PaginationState,
  SortingState,
} from '@tanstack/react-table'
import { DataTable, DataTableColumnHeader } from '@/components/data-table'
import { LoadingState, QueryError, Section } from '@/components/domain'
import { Badge } from '@/components/ui/badge'
import { ViewTabs } from '@/components/view-tabs'
import { api } from '@/lib/api'
import { DataHealth } from '@/components/data-health'
import { formatBeijingTime } from '@/lib/format'
import type { DataPipeline, DataRun } from '@/lib/data-operations-schemas'

const freshnessLabels = { fresh: '数据最新', lagging: '数据滞后', missing: '暂无数据' }
const stateLabels = {
  running: '运行中',
  succeeded: '成功',
  failed: '失败',
  superseded: '已被新成功替代',
  incomplete: '待接续',
}
const at = (value: string | null | undefined) => (value ? formatBeijingTime(value) : '—')

const pipelineColumns: ColumnDef<DataPipeline>[] = [
  {
    accessorKey: 'label',
    header: '流水线',
    cell: ({ row }) => (
      <div className="min-w-28">
        <span className="font-medium">{row.original.label}</span>
        <div className="text-xs text-muted-foreground">{row.original.source_id}</div>
      </div>
    ),
  },
  {
    accessorKey: 'dataset_key',
    header: '数据集',
    cell: ({ getValue }) => (
      <span className="block max-w-64 whitespace-normal break-words text-xs">
        {getValue<string>()}
      </span>
    ),
  },
  {
    id: 'dates',
    header: '数据截至 / 目标日',
    cell: ({ row }) => (
      <span className="font-mono text-xs tabular-nums">
        {row.original.data_end_date ?? '暂无'}
        <br />
        {row.original.expected_session}
      </span>
    ),
  },
  {
    accessorKey: 'freshness',
    header: '状态',
    cell: ({ row }) => (
      <div className="space-y-1">
        <Badge variant="secondary">{freshnessLabels[row.original.freshness]}</Badge>
        <div className="text-xs text-muted-foreground">
          {row.original.scheduler_status === 'running' ? '调度运行中' : '调度已停止'}
        </div>
      </div>
    ),
  },
  {
    id: 'attempt',
    header: '最近尝试与原因',
    cell: ({ row }) => {
      const run = row.original.last_run
      return run ? (
        <div className="min-w-48 max-w-80 whitespace-normal text-xs">
          <div className="font-mono tabular-nums">{at(run.finished_at ?? run.started_at)}</div>
          <div
            className={
              run.state === 'failed' ? 'mt-1 text-destructive' : 'mt-1 text-muted-foreground'
            }
          >
            {run.error_summary ?? stateLabels[run.state]}
          </div>
        </div>
      ) : (
        '暂无尝试'
      )
    },
  },
  {
    id: 'retry',
    header: '下次重试',
    cell: ({ row }) => (
      <span className="font-mono text-xs tabular-nums">
        {at(row.original.last_run?.next_retry_at)}
      </span>
    ),
  },
]
const runColumns: ColumnDef<DataRun>[] = [
  {
    accessorKey: 'dataset_key',
    header: '数据集',
    cell: ({ getValue }) => (
      <span className="block max-w-64 whitespace-normal break-words">{getValue<string>()}</span>
    ),
  },
  { accessorKey: 'source_id', header: '采集源' },
  {
    id: 'state',
    accessorFn: (row) => row.display_state,
    header: '状态',
    cell: ({ row }) => (
      <Badge variant={row.original.display_state === 'failed' ? 'destructive' : 'secondary'}>
        {stateLabels[row.original.display_state]}
      </Badge>
    ),
  },
  {
    accessorKey: 'started_at',
    header: ({ column }) => <DataTableColumnHeader column={column} title="尝试时间（北京）" />,
    cell: ({ getValue }) => (
      <span className="font-mono text-xs tabular-nums">{at(getValue<string>())}</span>
    ),
  },
  {
    accessorKey: 'error_summary',
    header: '原因',
    cell: ({ getValue }) => (
      <span className="block max-w-96 whitespace-normal text-xs">
        {getValue<string | null>() ?? '—'}
      </span>
    ),
  },
]

export function DataOperations() {
  const [view, setView] = useState('manual')
  const [pagination, setPagination] = useState<PaginationState>({ pageIndex: 0, pageSize: 20 })
  const [sorting, setSorting] = useState<SortingState>([{ id: 'started_at', desc: true }])
  const [columnFilters, setColumnFilters] = useState<ColumnFiltersState>([])
  const [globalFilter, setGlobalFilter] = useState('')
  const pipelines = useQuery({
    queryKey: ['data-pipelines'],
    queryFn: ({ signal }) => api.dataPipelines(signal),
    staleTime: 60_000,
    refetchInterval: (query) => query.state.data?.pipelines.some((row) => row.last_run?.state === 'running') ? 5000 : false,
  })
  const filters = {
    ...(view === 'manual' ? { recent_days: 30 } : {}),
    active_only: view !== 'history',
    manual_only: view === 'manual',
    offset: pagination.pageIndex * pagination.pageSize,
    limit: pagination.pageSize,
    sort_by: sorting[0]?.id ?? 'started_at',
    sort_desc: sorting[0]?.desc ?? true,
    q: globalFilter,
    state:
      (columnFilters.find((item) => item.id === 'state')?.value as string[] | undefined)?.join(
        ',',
      ) ?? '',
  }
  const runs = useQuery({
    queryKey: ['data-runs', filters],
    queryFn: ({ signal }) => api.dataRuns(filters, signal),
    staleTime: 60_000,
    refetchInterval: (query) => query.state.data?.items.some((row) => row.state === 'running') ? 5000 : false,
    placeholderData: keepPreviousData,
  })
  const resetPage = () => setPagination((current) => ({ ...current, pageIndex: 0 }))
  return (
    <>
      <DataHealth />
      <Section title="定时维护流水线">
        {pipelines.isPending ? (
          <LoadingState>正在读取流水线…</LoadingState>
        ) : pipelines.isError && !pipelines.data ? null : (
          <DataTable
            columns={pipelineColumns}
            data={pipelines.data?.pipelines ?? []}
            getRowId={(row) => row.pipeline_id}
            searchPlaceholder="搜索流水线…"
          />
        )}
        <QueryError error={pipelines.error} />
      </Section>
      <Section title="数据采集记录">
        <ViewTabs
          label="采集记录范围"
          value={view}
          onChange={(value) => {
            setView(value)
            setColumnFilters([])
            resetPage()
          }}
          options={[
            { value: 'manual', label: '近期手工采集' },
            { value: 'history', label: '历史记录' },
          ]}
        />
        {runs.isPending ? (
          <LoadingState>正在读取采集记录…</LoadingState>
        ) : runs.isError && !runs.data ? null : (
          <DataTable
            columns={runColumns}
            data={runs.data?.items ?? []}
            getRowId={(row) => row.run_id}
            searchPlaceholder="搜索数据集与原因…"
            filters={[
              {
                columnId: 'state',
                title: '状态',
                options: (runs.data?.facets.states ?? []).map((value) => ({
                  value,
                  label: stateLabels[value as keyof typeof stateLabels],
                })),
              },
            ]}
            server={{
              total: runs.data?.total ?? 0,
              pagination,
              sorting,
              columnFilters,
              globalFilter,
              onPaginationChange: (next) =>
                setPagination({
                  ...next,
                  pageIndex: next.pageSize === pagination.pageSize ? next.pageIndex : 0,
                }),
              onSortingChange: (next) => {
                setSorting(next)
                resetPage()
              },
              onColumnFiltersChange: (next) => {
                setColumnFilters(next)
                resetPage()
              },
              onGlobalFilterChange: (next) => {
                setGlobalFilter(next)
                resetPage()
              },
            }}
          />
        )}
        <QueryError error={runs.error} />
      </Section>
    </>
  )
}
