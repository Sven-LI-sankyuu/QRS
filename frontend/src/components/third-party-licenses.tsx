import { msg, useLocale } from '@/lib/i18n'
/** 发行物中的许可与版权原文按需读取，目录直接来自同一份证据文件。 */
import { useState } from 'react'
import { DataTable } from '@/components/data-table'
import { QueryError } from '@/components/domain'
import { Button } from '@/components/ui/button'
import { Dialog, DialogContent, DialogHeader, DialogTitle } from '@/components/ui/dialog'

const sources = import.meta.glob<string>('../../../release/licenses/**/*', {
  query: '?raw',
  import: 'default',
})
const rows = Object.keys(sources).map((path) => ({
  path,
  name: path.split('/release/licenses/')[1],
}))

export function ThirdPartyLicenses() {
  useLocale()
  const [document, setDocument] = useState<{ title: string; text: string } | null>(null)
  const [error, setError] = useState<Error | null>(null)
  return (
    <>
      <QueryError error={error} />
      <DataTable
        columns={[
          { accessorKey: 'name', header: msg('common.thirdPartyLicensesAndCopyrightNotices') },
          {
            id: 'read',
            header: msg('common.original'),
            cell: ({ row }) => (
              <Button
                variant="link"
                onClick={() => {
                  setError(null)
                  void sources[row.original.path]()
                    .then((text) => {
                      setDocument({ title: row.original.name, text })
                    })
                    .catch((failure: unknown) =>
                      setError(failure instanceof Error ? failure : new Error(String(failure))),
                    )
                }}
              >
                {msg('common.readMore')}
              </Button>
            ),
          },
        ]}
        data={rows}
        searchPlaceholder={msg('common.searchProjectsOrLicenseFiles')}
      />
      <Dialog
        open={document !== null}
        onOpenChange={(open) => {
          if (!open) setDocument(null)
        }}
      >
        <DialogContent className="max-h-[85vh] overflow-y-auto sm:max-w-4xl">
          <DialogHeader>
            <DialogTitle>{document?.title}</DialogTitle>
          </DialogHeader>
          <pre className="whitespace-pre-wrap break-words text-xs leading-6">{document?.text}</pre>
        </DialogContent>
      </Dialog>
    </>
  )
}
