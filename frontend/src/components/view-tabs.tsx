import { cn } from '@/lib/utils'
/** 复用 vendor 标签控件，统一页面内视图切换。 */
import { Tabs, TabsList, TabsTrigger } from '@/components/ui/tabs'
export function ViewTabs({
  value,
  onChange,
  options,
  label,
}: {
  value: string
  onChange: (value: string) => void
  options: Array<{ value: string; label: string }>
  label?: string
}) {
  return (
    <Tabs value={value} onValueChange={(value) => onChange(String(value))}>
      <TabsList
        variant="line"
        aria-label={label}
        className={cn(
          'w-full justify-start gap-5 border-b rounded-none px-0 pb-1',
          '[&_[data-slot=tabs-trigger]]:flex-none [&_[data-slot=tabs-trigger]]:rounded-none',
          '[&_[data-slot=tabs-trigger]]:px-0 [&_[data-slot=tabs-trigger]]:after:bottom-[-5px]',
          '[&_[data-slot=tabs-trigger]]:after:rounded-full [&_[data-slot=tabs-trigger]]:after:bg-primary',
        )}
      >
        {options.map((option) => (
          <TabsTrigger key={option.value} value={option.value}>
            {option.label}
          </TabsTrigger>
        ))}
      </TabsList>
    </Tabs>
  )
}
