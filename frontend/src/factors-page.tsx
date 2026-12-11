import { RefreshCw } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { useMemo } from 'react'
/** 因子目录与策略目录共享表格范式，字段筛选均位于工具栏。 */
import { useQuery } from '@tanstack/react-query'
import { Link, useNavigate } from '@tanstack/react-router'
import type { ColumnDef } from '@tanstack/react-table'
import { DataTable, DataTableColumnHeader } from '@/components/data-table'
import { LoadingState, PageHeader, QueryError, StatusBadge, TagList } from '@/components/domain'
import { Badge } from '@/components/ui/badge'
import { api } from '@/lib/api'
import { formatDate, humanLabel } from '@/lib/format'
import type { FactorSummary } from '@/lib/schemas'

function sourceCategory(row: FactorSummary): string {
  if (row.factor_id === 'expression') return '自定义表达式'
  if (row.source_metadata.catalog === 'classic20') return '经典 20 项'
  return row.source_library ?? 'QRS 自有'
}

function tagColumn(key: 'theme' | 'source' | 'method', label: string): ColumnDef<FactorSummary> {
  return {
    id: key,
    accessorFn: (row) => row.tags[key].join('、'),
    getUniqueValues: (row) => row.tags[key],
    header: label,
    cell: ({ row }) => <TagList values={row.original.tags[key]} />,
    filterFn: (row, id, values: string[]) =>
      values.some((value) => String(row.getValue(id)).split('、').includes(value)),
  }
}
const columns: ColumnDef<FactorSummary>[] = [
  {
    accessorKey: 'name',
    header: '因子',
    cell: ({ row }) => (
      <div className="max-w-xl whitespace-normal">
        <Link
          className="font-medium hover:underline"
          to="/factors/$factorId"
          params={{ factorId: row.original.factor_id }}
        >
          {row.original.name}
        </Link>
        <div className="mt-1 line-clamp-2 text-xs text-muted-foreground">
          {row.original.description}
        </div>
        <code className="text-[11px] text-muted-foreground">{row.original.factor_id}</code>
      </div>
    ),
  },
  {
    accessorKey: 'primary_kind',
    header: '主类',
    cell: ({ row }) => <Badge variant="secondary">{humanLabel(row.original.primary_kind)}</Badge>,
    filterFn: (row, id, values: string[]) => values.includes(row.getValue(id)),
  },
  tagColumn('theme', '主题'),
  {
    id: 'source_library',
    accessorFn: sourceCategory,
    header: '公式来源',
    filterFn: (row, id, values: string[]) => values.includes(row.getValue(id)),
    cell: ({ row }) => <Badge variant="outline">{sourceCategory(row.original)}</Badge>,
  },
  {
    id: 'execution', header: '方言 / 执行后端',
    cell: ({ row }) => <div className="flex max-w-60 flex-wrap gap-1">
      <Badge variant="secondary">{String(row.original.source_metadata.language ?? row.original.source_library ??
        (row.original.factor_id === 'expression' ? 'qrs_expression' : 'python'))}</Badge>
      {(Array.isArray(row.original.source_metadata.execution_backends)
        ? row.original.source_metadata.execution_backends : ['numpy_f64']).map((backend) =>
        <Badge variant="outline" key={String(backend)}>{String(backend)}</Badge>)}
    </div>,
  },
  {
    id: 'researchStatus',
    accessorFn: (row) =>
      row.completed_run_count > 0
        ? 'completed'
        : row.research_count > 0
          ? 'registered'
          : 'unresearched',
    header: '实验状态',
    cell: ({ row }) => <StatusBadge status={row.getValue('researchStatus')} />,
    filterFn: (row, id, values: string[]) => values.includes(row.getValue(id)),
  },
  {
    accessorKey: 'research_count',
    header: ({ column }) => <DataTableColumnHeader column={column} title="关联实验数" />,
  },
  {
    id: 'frequency',
    accessorFn: (row) => `${row.input_frequency} → ${row.output_frequency}`,
    header: '输入 → 输出频率',
  },
  {
    accessorKey: 'latest_research_at',
    header: ({ column }) => <DataTableColumnHeader column={column} title="最近实验" />,
    cell: ({ row }) => formatDate(row.original.latest_research_at),
  },
  tagColumn('source', '来源'),
  tagColumn('method', '方法'),
]

export function FactorsPage() {
  const navigate = useNavigate()
  const query = useQuery({
    queryKey: ['factors'],
    queryFn: ({ signal }) => api.factors(signal),
    staleTime: 300000,
  })
  const data = useMemo(() => query.data ?? [], [query.data])
  const filters = useMemo(() => {
  const tagFilters = (['source', 'theme', 'method'] as const).map((key) => ({
    columnId: key,
    title: { source: '来源', theme: '主题', method: '方法' }[key],
    options: [...new Set(data.flatMap((row) => row.tags[key]))]
      .sort()
      .map((value) => ({ value, label: humanLabel(value) })),
  }))
  return [
    {
      columnId: 'source_library',
      title: '公式来源',
      options: [...new Set(data.map(sourceCategory))]
        .sort()
        .map((value) => ({ value, label: value })),
    },
    {
      columnId: 'primary_kind',
      title: '主类',
      options: [...new Set(data.map((row) => row.primary_kind))]
        .sort()
        .map((value) => ({ value, label: humanLabel(value) })),
    },
    ...tagFilters,
  ]
  }, [data])
  return (
    <>
      <PageHeader title="因子库" actions={
        <Button variant="ghost" size="icon-sm" aria-label="刷新因子目录"
          disabled={query.isFetching} onClick={() => void query.refetch()}>
          <RefreshCw className={query.isFetching ? 'animate-spin' : undefined} />
        </Button>
      } />
      <QueryError error={query.error} />
      {query.isPending ? (
        <LoadingState>正在读取因子定义…</LoadingState>
      ) : query.isError && !query.data ? null : (
        <DataTable
          columns={columns}
          data={data}
          filters={filters}
          getRowId={(row) => row.factor_id}
          searchPlaceholder="按名称、说明或 ID 搜索…"
          initialSorting={[{ id: 'latest_research_at', desc: true }]}
          onRowClick={(row) => {
            void navigate({ to: '/factors/$factorId', params: { factorId: row.factor_id } })
          }}
        />
      )}
    </>
  )
}
