import { useLocale } from '@/lib/i18n'
import { useEffect, useRef, useState } from 'react'
import { LoaderCircle, Info } from 'lucide-react'
import { Tooltip, TooltipTrigger, TooltipContent } from './ui/tooltip'

/** 用图表已有空间表达进度，悬停或聚焦时才展开详细信息。 */
export function MarketProgress({ message, busy }: { message: string; busy: boolean }) {
  useLocale()
  const icon = useRef<HTMLButtonElement>(null)
  const [hover, setHover] = useState(false)
  const [focus, setFocus] = useState(false)
  useEffect(() => {
    const node = icon.current
    const chart = node?.parentElement
    if (!chart || !node) return
    // 图标自身不参与命中测试，左轴缩放与图表拖动仍交给原生画布。
    const move = (event: PointerEvent) => {
      const rect = node.getBoundingClientRect()
      setHover(
        event.clientX >= rect.left &&
          event.clientX <= rect.right &&
          event.clientY >= rect.top &&
          event.clientY <= rect.bottom,
      )
    }
    const leave = () => setHover(false)
    chart.addEventListener('pointermove', move, true)
    chart.addEventListener('pointerleave', leave)
    return () => {
      chart.removeEventListener('pointermove', move, true)
      chart.removeEventListener('pointerleave', leave)
    }
  }, [])
  return (
    <Tooltip open={hover || focus}>
      <TooltipTrigger
        ref={icon}
        onFocus={() => setFocus(true)}
        onBlur={() => setFocus(false)}
        aria-label={message}
        className="pointer-events-none absolute left-1.5 top-1.5 z-10 rounded-sm text-muted-foreground/70 focus-visible:ring-1"
      >
        {busy ? <LoaderCircle className="size-3.5 animate-spin" /> : <Info className="size-3.5" />}
      </TooltipTrigger>
      <TooltipContent className="pointer-events-none" side="right">
        {message}
      </TooltipContent>
    </Tooltip>
  )
}
