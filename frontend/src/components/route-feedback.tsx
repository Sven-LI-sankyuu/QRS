import { AlertCircle } from 'lucide-react'
import { Skeleton } from '@/components/ui/skeleton'

export function RoutePending() {
  return (
    <div className="space-y-4 py-4" aria-label="正在加载页面">
      <Skeleton className="h-5 w-48" />
      <Skeleton className="h-12 w-full" />
      <Skeleton className="h-64 w-full" />
    </div>
  )
}

export function RouteError({ error }: { error: unknown }) {
  const message = error instanceof Error ? error.message : String(error)
  return (
    <div className="flex items-start gap-2 border-l-2 border-destructive px-4 py-3 text-sm text-destructive">
      <AlertCircle className="mt-0.5 size-4 shrink-0" />
      页面加载失败：{message}
    </div>
  )
}
