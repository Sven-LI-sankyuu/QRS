/** 原包文件名供检索。首次阅读时按需加载本地汇编，按原始字节截取正文。 */
import { skipToken, useQuery } from '@tanstack/react-query'
import { useState } from 'react'
import { DataTable } from '@/components/data-table'
import { LoadingState, QueryError } from '@/components/domain'
import { Button } from '@/components/ui/button'
import { Dialog, DialogContent, DialogHeader, DialogTitle } from '@/components/ui/dialog'
import { msg, useLocale } from '@/lib/i18n'
import index from '../../../release/licenses/index.json'
import nodeBook from '../../../release/licenses/node.txt?url'
import pythonBook from '../../../release/licenses/python.txt?url'

const standards = import.meta.glob<string>('../../../release/licenses/standard/*.txt', {
  query: '?url',
  import: 'default',
  eager: true,
})
const rows = [
  ...Object.entries(index).map(([name, [offset, length]]) => ({
    name,
    url: name.startsWith('node/') ? nodeBook : pythonBook,
    offset,
    length,
  })),
  ...Object.entries(standards).map(([path, url]) => ({
    name: path.split('/release/licenses/')[1],
    url,
    offset: 0,
    length: undefined,
  })),
]

async function loadText(url: string) {
  const response = await fetch(url)
  if (!response.ok) throw new Error(`HTTP ${response.status}`)
  if (response.headers.get('content-type')?.includes('text/html')) throw new Error(url)
  return new Uint8Array(await response.arrayBuffer())
}

export function ThirdPartyLicenses() {
  useLocale()
  const [selected, setSelected] = useState<(typeof rows)[number] | null>(null)
  const url = selected?.url
  const document = useQuery({
    queryKey: ['license-text', url],
    staleTime: Infinity,
    queryFn: url ? () => loadText(url) : skipToken,
    select: (bytes) => {
      if (!selected) return ''
      const { offset, length = bytes.length } = selected
      if (offset + length > bytes.length) throw new RangeError(selected.name)
      return new TextDecoder('utf-8', { fatal: true, ignoreBOM: true }).decode(
        bytes.subarray(offset, offset + length),
      )
    },
  })
  return (
    <>
      <DataTable
        columns={[
          { accessorKey: 'name', header: msg('common.thirdPartyLicensesAndCopyrightNotices') },
          {
            id: 'read',
            header: msg('common.original'),
            cell: ({ row }) => (
              <Button variant="link" onClick={() => setSelected(row.original)}>
                {msg('common.readMore')}
              </Button>
            ),
          },
        ]}
        data={rows}
        searchPlaceholder={msg('common.searchProjectsOrLicenseFiles')}
      />
      <Dialog open={selected !== null} onOpenChange={(open) => !open && setSelected(null)}>
        <DialogContent className="max-h-[85vh] overflow-y-auto sm:max-w-4xl">
          <DialogHeader>
            <DialogTitle>{selected?.name}</DialogTitle>
          </DialogHeader>
          {document.isPending && selected && (
            <LoadingState>{msg('common.loading', { v0: selected.name })}</LoadingState>
          )}
          <QueryError error={document.error} />
          <pre className="whitespace-pre-wrap break-words text-xs leading-6">{document.data}</pre>
        </DialogContent>
      </Dialog>
    </>
  )
}
