import { AlertCircle } from 'lucide-react'
import { Skeleton } from '@/components/ui/skeleton'
import { ZodError } from 'zod'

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
  const invalidSearch = error instanceof ZodError || (error instanceof Error && (error.name === 'SearchParamError' || error.cause instanceof ZodError))
  const message = invalidSearch ? '页面参数无效，请从导航重新进入。' : error instanceof Error ? error.message : '请刷新后重试。'
  return (
    <div className="flex items-start gap-2 border-l-2 border-destructive px-4 py-3 text-sm text-destructive">
      <AlertCircle className="mt-0.5 size-4 shrink-0" />
      页面加载失败：{message}
    </div>
  )
}
