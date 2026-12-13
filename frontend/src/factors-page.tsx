import { factorKind } from '@/lib/format'
import { msg, useMessages } from '@/lib/i18n'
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
  if (row.factor_id === 'expression') return 'expression'
  if (row.source_metadata.catalog === 'classic20') return 'classic20'
  return row.source_library ?? 'qrs'
}

function sourceName(code: string) {
  if (code === 'expression') return msg('factor.customExpression')
  if (code === 'classic20') return msg('factor.classic20')
  if (code === 'qrs') return msg('factor.qrsNative')
  return code
}

function tagColumn(key: 'theme' | 'source' | 'method', label: () => string): ColumnDef<FactorSummary> {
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
    header: () => msg('terms.factor'),
    cell: ({ row }) => (
      <div className="max-w-xl whitespace-normal">
        <Link
          className="font-medium hover:underline"
          to="/factors/$factorId"
          params={{ factorId: row.original.factor_id }}
        >
          {row.original.name}
        </Link>
        <div className="mt-1 line-clamp-2 text-xs text-muted-foreground">{row.original.description}</div>
        <code className="text-[11px] text-muted-foreground">{row.original.factor_id}</code>
      </div>
    ),
  },
  {
    accessorKey: 'primary_kind',
    header: () => msg('common.category'),
    cell: ({ row }) => <Badge variant="secondary">{factorKind(row.original.primary_kind)}</Badge>,
    filterFn: (row, id, values: string[]) => values.includes(row.getValue(id)),
  },
  tagColumn('theme', () => msg('common.theme')),
  {
    id: 'source_library',
    accessorFn: sourceCategory,
    header: () => msg('factor.originalFormulaSource'),
    filterFn: (row, id, values: string[]) => values.includes(row.getValue(id)),
    cell: ({ row }) => <Badge variant="outline">{sourceName(sourceCategory(row.original))}</Badge>,
  },
  {
    id: 'implementation',
    header: () => msg('factor.localImplementation'),
    cell: ({ row }) => (
      <Badge variant="secondary">
        {String(
          row.original.source_metadata.language ??
            (row.original.factor_id === 'expression' ? msg('factor.qrsExpression') : 'Python'),
        )}
      </Badge>
    ),
  },
  {
    id: 'researchStatus',
    accessorFn: (row) =>
      row.completed_run_count > 0 ? 'completed' : row.research_count > 0 ? 'registered' : 'unresearched',
    header: () => msg('factor.experimentStatus'),
    cell: ({ row }) => <StatusBadge status={row.getValue('researchStatus')} />,
    filterFn: (row, id, values: string[]) => values.includes(row.getValue(id)),
  },
  {
    accessorKey: 'research_count',
    header: ({ column }) => (
      <DataTableColumnHeader column={column} title={msg('common.relatedExperiments')} />
    ),
  },
  {
    id: 'frequency',
    accessorFn: (row) => `${row.input_frequency} → ${row.output_frequency}`,
    header: () => msg('factor.inputOutputFrequency'),
  },
  {
    accessorKey: 'latest_research_at',
    header: ({ column }) => <DataTableColumnHeader column={column} title={msg('common.latestExperiment')} />,
    cell: ({ row }) => formatDate(row.original.latest_research_at),
  },
  tagColumn('source', () => msg('common.source')),
  tagColumn('method', () => msg('factor.method')),
]

export function FactorsPage() {
  const msg = useMessages()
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
      title: { source: msg('common.source'), theme: msg('common.theme'), method: msg('factor.method') }[key],
      options: [...new Set(data.flatMap((row) => row.tags[key]))]
        .sort()
        .map((value) => ({ value, label: humanLabel(value) })),
    }))
    return [
      {
        columnId: 'source_library',
        title: msg('factor.formulaSource'),
        options: [...new Set(data.map(sourceCategory))]
          .sort()
          .map((value) => ({ value, label: sourceName(value) })),
      },
      {
        columnId: 'primary_kind',
        title: msg('common.category'),
        options: [...new Set(data.map((row) => row.primary_kind))]
          .sort()
          .map((value) => ({ value, label: factorKind(value) })),
      },
      ...tagFilters,
    ]
  }, [msg, data])
  return (
    <>
      <PageHeader
        title={msg('terms.factorLibrary')}
        actions={
          <Button
            variant="ghost"
            size="icon-sm"
            aria-label={msg('factor.refreshFactorCatalog')}
            disabled={query.isFetching}
            onClick={() => void query.refetch()}
          >
            <RefreshCw className={query.isFetching ? 'animate-spin' : undefined} />
          </Button>
        }
      />
      <QueryError error={query.error} />
      {query.isPending ? (
        <LoadingState>{msg('factor.loadingFactorDefinition')}</LoadingState>
      ) : query.isError && !query.data ? null : (
        <DataTable
          columns={columns}
          data={data}
          filters={filters}
          getRowId={(row) => row.factor_id}
          searchPlaceholder={msg('factor.searchNameDescriptionOrId')}
          initialSorting={[{ id: 'latest_research_at', desc: true }]}
          initialColumnVisibility={{ execution: false }}
          onRowClick={(row) => {
            void navigate({ to: '/factors/$factorId', params: { factorId: row.factor_id } })
          }}
        />
      )}
    </>
  )
}
