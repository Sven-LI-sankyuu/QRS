/** 图表顶部共用紧凑选择按钮，图例、显示集合及周期使用相同选中状态。 */
import type { ComponentProps } from 'react'
import { Button } from '@/components/ui/button'
import { cn } from '@/lib/utils'

export function ChartChoice({
  selected,
  className,
  ...props
}: ComponentProps<typeof Button> & {
  selected?: boolean
}) {
  return (
    <Button
      type="button"
      variant="ghost"
      size="sm"
      aria-pressed={selected}
      className={cn(
        'h-6 shrink-0 gap-1.5 rounded-sm px-1.5 text-xs',
        selected ? 'bg-accent text-accent-foreground' : 'text-muted-foreground',
        className,
      )}
      {...props}
    />
  )
}
