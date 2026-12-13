import { msg, useLocale } from '@/lib/i18n'
/** 回测与持续交易共用按需加载分区和仓位图模块。 */
import { lazy, Suspense, type ComponentProps, type ReactNode } from 'react'
import type { AllocationChart } from '@/components/allocation-chart'
import { LoadingState, QueryError, Section } from '@/components/domain'
import { Button } from '@/components/ui/button'

const Allocation = lazy(() =>
  import('@/components/allocation-chart').then((module) => ({ default: module.AllocationChart })),
)

export function DeferredResultSection({
  title,
  description,
  loaded,
  loading,
  error,
  onLoad,
  children,
}: {
  title: string
  description?: string
  loaded: boolean
  loading: boolean
  error?: Error | null
  onLoad: () => void
  children: ReactNode
}) {
  useLocale()
  return (
    <Section title={title} description={description}>
      {!loaded ? (
        <Button type="button" variant="outline" onClick={onLoad}>
          {msg('common.load', { v0: title })}
        </Button>
      ) : loading ? (
        <LoadingState>{msg('common.loading', { v0: title })}</LoadingState>
      ) : error ? (
        <QueryError error={error} />
      ) : (
        children
      )}
    </Section>
  )
}

export function LazyAllocationChart(props: ComponentProps<typeof AllocationChart>) {
  useLocale()
  return (
    <Suspense fallback={<LoadingState>{msg('common.loadingPositionChart')}</LoadingState>}>
      <Allocation {...props} />
    </Suspense>
  )
}
