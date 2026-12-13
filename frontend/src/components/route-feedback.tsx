import { msg, useLocale } from '@/lib/i18n'
import { AlertCircle } from 'lucide-react'
import { Skeleton } from '@/components/ui/skeleton'
import { ZodError } from 'zod'

export function RoutePending() {
  useLocale()
  return (
    <div className="space-y-4 py-4" aria-label={msg('data.loadingPage')}>
      <Skeleton className="h-5 w-48" />
      <Skeleton className="h-12 w-full" />
      <Skeleton className="h-64 w-full" />
    </div>
  )
}

export function RouteError({ error }: { error: unknown }) {
  useLocale()
  const invalidSearch =
    error instanceof ZodError ||
    (error instanceof Error && (error.name === 'SearchParamError' || error.cause instanceof ZodError))
  const message = invalidSearch
    ? msg('data.invalidPageParametersOpenThePageFrom')
    : error instanceof Error
      ? error.message
      : msg('data.refreshAndTryAgain')
  return (
    <div className="flex items-start gap-2 border-l-2 border-destructive px-4 py-3 text-sm text-destructive">
      <AlertCircle className="mt-0.5 size-4 shrink-0" />
      {msg('data.pageFailedToLoad', { v0: message })}
    </div>
  )
}
