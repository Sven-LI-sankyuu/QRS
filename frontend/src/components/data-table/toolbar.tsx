import { msg, useLocale } from '@/lib/i18n'
import type { ReactNode } from 'react'
import { Cross2Icon } from '@radix-ui/react-icons'
import { type Table } from '@tanstack/react-table'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { DataTableFacetedFilter } from './faceted-filter'
import { DataTableViewOptions } from './view-options'

type DataTableToolbarProps<TData> = {
  table: Table<TData>
  extraFilters?: ReactNode
  onResetExtraFilters?: () => void
  searchPlaceholder?: string
  showSearch?: boolean
  showViewOptions?: boolean
  searchKey?: string
  filters?: {
    columnId: string
    title: string
    options: {
      label: string
      value: string
      icon?: React.ComponentType<{ className?: string }>
    }[]
  }[]
}

export function DataTableToolbar<TData>({
  table,
  searchPlaceholder = 'Filter...',
  showSearch = true,
  showViewOptions = true,
  searchKey,
  filters = [],
  extraFilters,
  onResetExtraFilters,
}: DataTableToolbarProps<TData>) {
  useLocale()
  const isFiltered =
    table.getState().columnFilters.length > 0 || table.getState().globalFilter || Boolean(onResetExtraFilters)

  return (
    <div data-table-toolbar className="flex flex-wrap items-center justify-between gap-3">
      <div className="flex min-w-0 basis-full flex-wrap items-center gap-2 sm:basis-auto sm:flex-1">
        {showSearch &&
          (searchKey ? (
            <Input
              placeholder={searchPlaceholder}
              value={(table.getColumn(searchKey)?.getFilterValue() as string) ?? ''}
              onChange={(event) => table.getColumn(searchKey)?.setFilterValue(event.target.value)}
              className="h-8 w-full min-w-0 sm:w-37.5 lg:w-62.5"
            />
          ) : (
            <Input
              placeholder={searchPlaceholder}
              value={table.getState().globalFilter ?? ''}
              onChange={(event) => table.setGlobalFilter(event.target.value)}
              className="h-8 w-full min-w-0 sm:w-37.5 lg:w-62.5"
            />
          ))}
        <div className="flex flex-wrap gap-2">
          {filters.map((filter) => {
            const column = table.getColumn(filter.columnId)
            if (!column) return null
            return (
              <DataTableFacetedFilter
                key={filter.columnId}
                column={column}
                title={filter.title}
                options={filter.options}
              />
            )
          })}
        </div>
        {isFiltered && (
          <Button
            variant="ghost"
            onClick={() => {
              table.resetColumnFilters()
              table.setGlobalFilter('')
              onResetExtraFilters?.()
            }}
            className="h-8 px-2 lg:px-3"
          >
            {msg('data.clearFilters')}
            <Cross2Icon className="ms-2 h-4 w-4" />
          </Button>
        )}
      </div>
      {showViewOptions && <DataTableViewOptions table={table} />}
      {extraFilters && <div className="flex basis-full flex-wrap items-end gap-3">{extraFilters}</div>}
    </div>
  )
}
