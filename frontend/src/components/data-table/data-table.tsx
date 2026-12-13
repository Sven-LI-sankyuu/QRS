import { msg, useLocale } from '@/lib/i18n'
import { useState, type ReactNode } from 'react'
import {
  type ColumnDef,
  type ColumnFiltersState,
  type PaginationState,
  type RowSelectionState,
  type SortingState,
  type Updater,
  type VisibilityState,
  flexRender,
  getCoreRowModel,
  getFacetedRowModel,
  getFacetedUniqueValues,
  getFilteredRowModel,
  getPaginationRowModel,
  getSortedRowModel,
  useReactTable,
} from '@tanstack/react-table'
import { cn } from '@/lib/utils'
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table'
import { DataTablePagination } from './pagination'
import { DataTableToolbar } from './toolbar'
import { Button } from '@/components/ui/button'

export type DataTableFilter = {
  columnId: string
  title: string
  options: Array<{ label: string; value: string }>
}

export type ServerTableState = {
  total: number
  pagination: PaginationState
  sorting: SortingState
  columnFilters: ColumnFiltersState
  globalFilter: string
  onPaginationChange: (next: PaginationState) => void
  onSortingChange: (next: SortingState) => void
  onColumnFiltersChange: (next: ColumnFiltersState) => void
  onGlobalFilterChange: (next: string) => void
}

type DataTableProps<TData> = {
  columns: Array<ColumnDef<TData>>
  server?: ServerTableState
  data: TData[]
  filters?: DataTableFilter[]
  toolbarFilters?: ReactNode
  onResetToolbarFilters?: () => void
  searchPlaceholder?: string
  showPagination?: boolean
  showSearch?: boolean
  showViewOptions?: boolean
  emptyText?: string
  getRowId?: (row: TData) => string
  rowSelection?: RowSelectionState
  onRowSelectionChange?: (selection: RowSelectionState) => void
  onRowClick?: (row: TData) => void
  canSelectRow?: (row: TData) => boolean
  initialSorting?: SortingState
  initialPageSize?: number
  initialColumnVisibility?: VisibilityState
  focusedRowId?: string
}

export function DataTable<TData>({
  columns,
  data,
  filters = [],
  toolbarFilters,
  onResetToolbarFilters,
  searchPlaceholder = msg('data.search'),
  showPagination = true,
  showSearch = true,
  showViewOptions = true,
  emptyText = msg('data.noMatchingData'),
  getRowId,
  rowSelection,
  onRowSelectionChange,
  onRowClick,
  canSelectRow,
  initialSorting = [],
  initialPageSize = 10,
  initialColumnVisibility = {},
  server,
  focusedRowId,
}: DataTableProps<TData>) {
  useLocale()
  const [sorting, setSorting] = useState<SortingState>(initialSorting)
  const [columnVisibility, setColumnVisibility] = useState<VisibilityState>(initialColumnVisibility)
  const [globalFilter, setGlobalFilter] = useState('')
  const [columnFilters, setColumnFilters] = useState<Array<{ id: string; value: unknown }>>([])
  const [pagination, setPagination] = useState({ pageIndex: 0, pageSize: initialPageSize })
  const [internalSelection, setInternalSelection] = useState<RowSelectionState>({})
  const activeSelection = rowSelection ?? internalSelection
  const updateSelection = (updater: Updater<RowSelectionState>) => {
    const next = typeof updater === 'function' ? updater(activeSelection) : updater
    if (onRowSelectionChange) onRowSelectionChange(next)
    else setInternalSelection(next)
  }
  const table = useReactTable({
    data,
    columns,
    getRowId,
    state: {
      sorting: server?.sorting ?? sorting,
      columnVisibility,
      globalFilter: server?.globalFilter ?? globalFilter,
      columnFilters: server?.columnFilters ?? columnFilters,
      pagination: server?.pagination ?? pagination,
      rowSelection: activeSelection,
    },
    manualPagination: Boolean(server),
    manualFiltering: Boolean(server),
    manualSorting: Boolean(server),
    rowCount: server?.total,
    enableRowSelection: canSelectRow
      ? (row) => canSelectRow(row.original)
      : Boolean(rowSelection || onRowSelectionChange),
    onSortingChange: server
      ? (next) => server.onSortingChange(typeof next === 'function' ? next(server.sorting) : next)
      : setSorting,
    onColumnVisibilityChange: setColumnVisibility,
    onGlobalFilterChange: server
      ? (next) => server.onGlobalFilterChange(typeof next === 'function' ? next(server.globalFilter) : next)
      : setGlobalFilter,
    onColumnFiltersChange: server
      ? (next) => server.onColumnFiltersChange(typeof next === 'function' ? next(server.columnFilters) : next)
      : setColumnFilters,
    onPaginationChange: server
      ? (next) => server.onPaginationChange(typeof next === 'function' ? next(server.pagination) : next)
      : setPagination,
    onRowSelectionChange: updateSelection,
    globalFilterFn: (row, _columnId, filterValue) =>
      JSON.stringify(row.original).toLocaleLowerCase().includes(String(filterValue).toLocaleLowerCase()),
    getCoreRowModel: getCoreRowModel(),
    getFilteredRowModel: getFilteredRowModel(),
    getPaginationRowModel: getPaginationRowModel(),
    getSortedRowModel: getSortedRowModel(),
    getFacetedRowModel: getFacetedRowModel(),
    getFacetedUniqueValues: getFacetedUniqueValues(),
  })
  const numericColumn = (id: string) =>
    table.getPreFilteredRowModel().rows.some((row) => typeof row.getValue(id) === 'number')
  return (
    <div className="flex flex-col gap-4">
      {(showSearch || showViewOptions || filters.length > 0 || toolbarFilters) && (
        <DataTableToolbar
          table={table}
          searchPlaceholder={searchPlaceholder}
          showSearch={showSearch}
          showViewOptions={showViewOptions}
          filters={filters}
          extraFilters={toolbarFilters}
          onResetExtraFilters={onResetToolbarFilters}
        />
      )}
      {focusedRowId && !table.getFilteredRowModel().rows.some((row) => row.id === focusedRowId) && (
        <div className="flex flex-wrap items-center gap-2 text-sm" role="status">
          {msg('data.currentItemIsOutsideTheFilter')}
          <Button
            variant="outline"
            size="sm"
            disabled={!table.getSortedRowModel().rows.length}
            onClick={() => {
              const first = table.getSortedRowModel().rows[0]
              if (first) onRowClick?.(first.original)
            }}
          >
            {msg('data.goToFirstRow')}
          </Button>
        </div>
      )}
      <div className="overflow-hidden rounded-md border">
        <Table>
          <TableHeader>
            {table.getHeaderGroups().map((group) => (
              <TableRow key={group.id}>
                {group.headers.map((header) => (
                  <TableHead
                    key={header.id}
                    colSpan={header.colSpan}
                    className={numericColumn(header.column.id) ? 'text-right' : undefined}
                  >
                    {header.isPlaceholder
                      ? null
                      : flexRender(header.column.columnDef.header, header.getContext())}
                  </TableHead>
                ))}
              </TableRow>
            ))}
          </TableHeader>
          <TableBody>
            {table.getRowModel().rows.length ? (
              table.getRowModel().rows.map((row) => (
                <TableRow
                  key={row.id}
                  data-state={row.getIsSelected() ? 'selected' : undefined}
                  className={cn(onRowClick && 'cursor-pointer')}
                  onClick={(event) => {
                    if (!onRowClick || (event.target as HTMLElement).closest('button,a,input')) return
                    onRowClick(row.original)
                  }}
                >
                  {row.getVisibleCells().map((cell) => (
                    <TableCell
                      key={cell.id}
                      className={
                        numericColumn(cell.column.id) ? 'text-right font-mono tabular-nums' : undefined
                      }
                    >
                      {flexRender(cell.column.columnDef.cell, cell.getContext())}
                    </TableCell>
                  ))}
                </TableRow>
              ))
            ) : (
              <TableRow>
                <TableCell colSpan={columns.length} className="h-24 text-center text-muted-foreground">
                  {emptyText}
                </TableCell>
              </TableRow>
            )}
          </TableBody>
        </Table>
      </div>
      {showPagination && <DataTablePagination table={table} />}
    </div>
  )
}
