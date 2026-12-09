/** 用参考组件库原生右键菜单统一提供金融图表的视图重置。 */
import type { CSSProperties, ReactNode, RefObject } from 'react'
import type { IChartApi } from 'lightweight-charts'
import {
  ContextMenu,
  ContextMenuContent,
  ContextMenuItem,
  ContextMenuTrigger,
} from '@/components/ui/context-menu'
import { resetChartView } from '@/lib/chart-view'

import { cn } from '@/lib/utils'

export function ChartContextMenu({
  chartRef,
  className,
  style,
  children,
}: {
  chartRef: RefObject<IChartApi | null>
  className?: string
  style?: CSSProperties
  children: ReactNode
}) {
  return (
    <ContextMenu>
      <ContextMenuTrigger
        className={cn('relative block', className)}
        style={style}
        data-chart-context-menu=""
      >
        {children}
      </ContextMenuTrigger>
      <ContextMenuContent>
        <ContextMenuItem onClick={() => resetChartView(chartRef.current)}>重置视图</ContextMenuItem>
      </ContextMenuContent>
    </ContextMenu>
  )
}
