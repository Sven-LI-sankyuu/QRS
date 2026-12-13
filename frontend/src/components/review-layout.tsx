import { msg } from '@/lib/i18n'
/** 只记忆三行和左右栏比例。切换专注模式时保持同一组图表、查询与锁定时点。 */
import { useEffect, useState, type PointerEvent, type KeyboardEvent, type CSSProperties } from 'react'
import { ChartChoice } from './chart-choice'
import { Maximize2, RotateCcw } from 'lucide-react'

const key = 'qrs.review.layout.v1'
const defaults = [39, 75, 66.67]
function initial() {
  try {
    const saved = JSON.parse(localStorage.getItem(key) ?? 'null')
    if (
      Array.isArray(saved) &&
      saved.every(Number.isFinite) &&
      saved.length === 3 &&
      saved[0] >= 18 &&
      saved[1] - saved[0] >= 22 &&
      saved[1] <= 82 &&
      saved[2] >= 50 &&
      saved[2] <= 80
    )
      return saved as number[]
  } catch {
    return defaults
  }
  return defaults
}
export function useReviewLayout(identity: string, closeDialog: boolean, accountOnly = false) {
  const [full, setFull] = useState(false)
  const [collapsed, setCollapsed] = useState(false)
  const [ratio, setRatio] = useState(initial)
  useEffect(() => {
    if (!full) return
    const previous = document.body.style.overflow
    document.body.style.overflow = 'hidden'
    const dismiss = (e: globalThis.KeyboardEvent) => {
      if (
        e.key === 'Escape' &&
        !e.defaultPrevented &&
        !closeDialog &&
        !document.querySelector('[role="dialog"],[role="listbox"]')
      )
        setFull(false)
    }
    document.addEventListener('keydown', dismiss)
    return () => {
      document.body.style.overflow = previous
      document.removeEventListener('keydown', dismiss)
    }
  }, [full, closeDialog])
  function change(index: number, value: number, remember: boolean) {
    const next = ratio.slice()
    next[index] = Math.min(
      [ratio[1] - 22, 82, 80][index],
      Math.max(accountOnly && index === 1 ? 22 : [18, ratio[0] + 22, 50][index], value),
    )
    setRatio(next)
    if (remember)
      try {
        localStorage.setItem(key, JSON.stringify(next))
      } catch {
        /* 浏览器禁用本地存储时保留本次调整。 */
      }
  }
  function resize(index: number, e: PointerEvent<HTMLDivElement>, remember = false) {
    if (!e.currentTarget.hasPointerCapture(e.pointerId)) return
    const rect = e.currentTarget.parentElement!.getBoundingClientRect()
    change(
      index,
      100 * (index === 2 ? (e.clientX - rect.left) / rect.width : (e.clientY - rect.top) / rect.height),
      remember,
    )
  }
  function keyboard(index: number, e: KeyboardEvent) {
    if (!['ArrowDown', 'ArrowRight', 'ArrowUp', 'ArrowLeft'].includes(e.key)) return
    e.preventDefault()
    change(index, ratio[index] + (['ArrowLeft', 'ArrowUp'].includes(e.key) ? -2 : 2), true)
  }
  function reset() {
    setRatio(defaults)
    setCollapsed(false)
    try {
      localStorage.removeItem(key)
    } catch {
      /* 同上 */
    }
  }
  return {
    full,
    collapsed: full && collapsed,
    style: {
      '--review-rows': accountOnly
        ? ratio[1] + '% ' + (100 - ratio[1]) + '%'
        : ratio[0] + '% ' + (ratio[1] - ratio[0]) + '% ' + (100 - ratio[1]) + '%',
      '--review-width': ratio[2] + '%',
    } as CSSProperties,
    buttons: !full && (
      <div className="flex shrink-0">
        <ChartChoice
          title={msg('review.resetProportions')}
          aria-label={msg('review.resetProportions')}
          onClick={reset}
        >
          <RotateCcw className="size-3" />
        </ChartChoice>
        <ChartChoice
          title={msg('review.fullScreen')}
          aria-label={msg('review.fullScreen')}
          onClick={() => setFull(true)}
        >
          <Maximize2 className="size-3.5" />
        </ChartChoice>
      </div>
    ),
    header: full && (
      <div className="flex shrink-0 flex-wrap items-center gap-1 border-b bg-background px-3 py-1 text-xs">
        <span className="mr-auto break-words">{identity}</span>
        <ChartChoice onClick={() => setCollapsed(!collapsed)}>
          {collapsed ? msg('review.expandSidebar') : msg('review.collapseSidebar')}
        </ChartChoice>
        <ChartChoice onClick={reset}>{msg('review.resetProportions')}</ChartChoice>
        <ChartChoice onClick={() => setFull(false)}>{msg('review.exitFullScreen')}</ChartChoice>
      </div>
    ),
    separators: ratio.map((value, index) =>
      (index === 0 && accountOnly) || (index === 2 && full && collapsed) ? null : (
        <div
          key={index}
          role="separator"
          tabIndex={0}
          aria-label={
            [
              msg('review.marketAccountSplit'),
              msg('review.accountPositionsSplit'),
              msg('review.chartSidebarSplit'),
            ][index]
          }
          aria-valuenow={Math.round(value)}
          aria-orientation={index === 2 ? 'vertical' : 'horizontal'}
          className="review-separator"
          style={index === 2 ? { left: value + '%' } : { top: value + '%' }}
          onKeyDown={(e) => keyboard(index, e)}
          onPointerDown={(e) => {
            e.preventDefault()
            e.currentTarget.setPointerCapture(e.pointerId)
          }}
          onPointerMove={(e) => resize(index, e)}
          onPointerUp={(e) => resize(index, e, true)}
        />
      ),
    ),
  }
}
