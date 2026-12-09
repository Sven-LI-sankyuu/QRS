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
  return (
    <Section title={title} description={description}>
      {!loaded ? (
        <Button type="button" variant="outline" onClick={onLoad}>
          加载{title}
        </Button>
      ) : loading ? (
        <LoadingState>正在读取{title}…</LoadingState>
      ) : error ? (
        <QueryError error={error} />
      ) : (
        children
      )}
    </Section>
  )
}

export function LazyAllocationChart(props: ComponentProps<typeof AllocationChart>) {
  return (
    <Suspense fallback={<LoadingState>正在加载仓位图表…</LoadingState>}>
      <Allocation {...props} />
    </Suspense>
  )
}
