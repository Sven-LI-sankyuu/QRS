/** 工作台和看盘共用一个引导。只观察当前路由、已有摘要和可见控件。 */
import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { useNavigate, useRouterState, Link } from '@tanstack/react-router'
import { useQuery } from '@tanstack/react-query'
import { ArrowRight, CircleHelp } from 'lucide-react'
import { useLocale, msg } from '@/lib/i18n'
import { runtimeConfig } from '@/lib/runtime-config'
import type { Overview } from '@/lib/schemas'
import { SidebarMenuButton, useSidebar } from './ui/sidebar'
import { Button } from './ui/button'
import { Kbd } from './ui/kbd'
import './guide.css'

type Tour = 'workspaceDone' | 'marketWatchDone'
const key = 'qrs.onboarding.v1'
const workspace: Tour = 'workspaceDone'
const market: Tour = 'marketWatchDone'
function load() {
  try {
    const value = JSON.parse(localStorage.getItem(key) ?? '{}')
    return { workspaceDone: value?.workspaceDone === true, marketWatchDone: value?.marketWatchDone === true }
  } catch {
    return { workspaceDone: false, marketWatchDone: false }
  }
}

function steps(tour: Tour, overview: Overview | undefined, temporary: boolean) {
  const { allow_writes: local, allow_review: review } = runtimeConfig()
  if (tour === market)
    return [
      {
        target: 'mw-symbol-period',
        title: msg('guide.title5'),
        body: local ? msg('guide.body5') : msg('guide.search'),
        keys: true,
      },
      {
        target: 'mw-indicators-agent',
        title: msg('guide.title6'),
        body: local ? msg('guide.body6') : msg('guide.indicators'),
      },
      {
        target: 'mw-layouts-grid',
        title: local && !temporary ? msg('guide.title7') : msg('guide.grid'),
        body: local && !temporary ? msg('guide.body7') : msg('guide.gridBody'),
        hint: msg('guide.panes'),
      },
      {
        target: 'mw-watchlist-details',
        title: msg('guide.title8'),
        body: local ? msg('guide.body8') : msg('guide.details'),
      },
    ]
  const items = [
    {
      target: '',
      title: local ? msg('guide.title0') : msg('guide.review'),
      body: local ? msg('guide.body0') : msg('guide.reader'),
    },
    {
      target: 'nav-strategy',
      title: review ? msg('guide.title1') : msg('terms.strategyBacktests'),
      body: review ? msg('guide.body1') : msg('guide.publicStrategy'),
      hint: review ? msg('guide.compare') : undefined,
      link: review
        ? overview?.recent_backtest_experiments.find((x) => x.guide_example)?.experiment_id
        : undefined,
    },
    {
      target: 'nav-factor',
      title: review ? msg('guide.title2') : msg('terms.factorExperiments'),
      body: review ? msg('guide.body2') : msg('guide.publicFactor'),
      hint: review ? msg('guide.fees') : undefined,
      link: review
        ? overview?.recent_factor_experiments.find((x) => x.guide_example)?.experiment_id
        : undefined,
    },
    {
      target: 'nav-ops',
      title: local ? msg('guide.title3') : msg('guide.remoteOps'),
      body: local ? msg('guide.body3') : msg('guide.readonly'),
      hint: local ? msg('guide.locked') : undefined,
    },
  ]
  if (review)
    items.push({
      target: 'nav-market-watch',
      title: msg('guide.title4'),
      body: local ? msg('guide.body4') : msg('guide.explore'),
    })
  return items
}

function Intro() {
  return (
    <svg className="my-3 w-full text-sky-500" viewBox="0 0 332 84" aria-hidden>
      <rect x="1" y="18" width="150" height="48" rx="8" className="fill-muted" />
      <text x="76" y="46" fontSize="11" textAnchor="middle" className="fill-foreground guide-type">
        {msg('guide.type')}
      </text>
      <path d="M160 42h19m-5-5 5 5-5 5" stroke="currentColor" fill="none" />
      <path d="M190 62H331" className="stroke-border" />
      <path
        d="M191 57l14 -9 11 11 25 -29 18 10 26 -23 20 12 22 -11"
        strokeWidth="2"
        stroke="currentColor"
        fill="none"
        pathLength="1"
        className="guide-path"
      />
      <circle cx="216" cy="59" r="4" fill="#16a34a" className="guide-buy" />
      <circle cx="285" cy="17" r="4" fill="#ef4444" className="guide-sell" />
    </svg>
  )
}

function Spotlight({ target, children }: { target: string; children: React.ReactNode }) {
  const card = useRef<HTMLDivElement>(null)
  const hole = useRef<HTMLDivElement>(null)
  const locale = useLocale()
  useLayoutEffect(() => {
    const box = card.current!
    const previous = document.activeElement
    box.focus({ preventScroll: true })
    const overflow = document.body.style.overflow
    document.body.style.overflow = 'hidden'
    return () => {
      document.body.style.overflow = overflow
      if (previous instanceof HTMLElement && previous.isConnected) previous.focus({ preventScroll: true })
    }
  }, [])
  useLayoutEffect(() => {
    const box = card.current!
    const frame = hole.current!
    const place = () => {
      const { innerWidth: w, innerHeight: h } = window
      const nodes = target ? [...document.querySelectorAll<HTMLElement>('[data-tour="' + target + '"]')] : []
      const rects = nodes
        .map((node) => node.getBoundingClientRect())
        .filter((r) => r.width && r.height && r.left < w && r.right > 0 && r.bottom > 0 && r.top < h)
      const width = box.offsetWidth,
        height = box.offsetHeight
      let x = (w - width) / 2,
        y = (h - height) / 2
      frame.hidden = true
      box.dataset.arrow = ''
      if (rects.length && !(w < 768 && target.startsWith('nav-'))) {
        const left = Math.max(0, Math.min(...rects.map((r) => r.left)) - 8)
        const right = Math.min(w, Math.max(...rects.map((r) => r.right)) + 8)
        const top = Math.max(0, Math.min(...rects.map((r) => r.top)) - 8)
        const bottom = Math.min(h, Math.max(...rects.map((r) => r.bottom)) + 8)
        const cx = (left + right) / 2,
          cy = (top + bottom) / 2
        const side = target.startsWith('nav-') ? 'left' : target === 'mw-watchlist-details' ? 'right' : 'top'
        if (side === 'top' && bottom + height + 24 <= h) {
          x =
            target === 'mw-symbol-period'
              ? left
              : target === 'mw-layouts-grid'
                ? right - width
                : cx - width / 2
          y = bottom + 12
        } else if (side === 'left' && right + width + 24 <= w) {
          x = right + 12
          y = target === 'nav-market-watch' ? cy - height / 3 : top + 8
        } else if (side === 'right' && left >= width + 24) {
          x = left - width - 12
          y = cy - height / 2
        } else {
          box.style.left = x + 'px'
          box.style.top = y + 'px'
          return
        }
        frame.hidden = false
        Object.assign(frame.style, {
          left: left + 'px',
          top: top + 'px',
          width: right - left + 'px',
          height: bottom - top + 'px',
        })
        box.dataset.arrow = side
        x = Math.max(12, Math.min(w - width - 12, x))
        y = Math.max(12, Math.min(h - height - 12, y))
        const arrow = side === 'top' ? Math.min(width - 22, cx - x) : Math.min(height - 22, cy - y)
        box.style.setProperty('--guide-arrow', Math.max(22, arrow) + 'px')
      }
      box.style.left = x + 'px'
      box.style.top = y + 'px'
    }
    place()
    const observer = new ResizeObserver(place)
    observer.observe(box)
    const observeTargets = () => {
      document.querySelectorAll('[data-tour]').forEach((n) => observer.observe(n))
      place()
    }
    observeTargets()
    const changes = new MutationObserver(observeTargets)
    changes.observe(document.querySelector('main')!, { childList: true, subtree: true })
    window.addEventListener('resize', place)
    window.addEventListener('scroll', place, true)
    return () => {
      observer.disconnect()
      changes.disconnect()
      window.removeEventListener('resize', place)
      window.removeEventListener('scroll', place, true)
    }
  }, [target, locale])
  return createPortal(
    <div className="guide fixed inset-0 z-[100]">
      <div ref={hole} hidden className="guide-hole fixed rounded-lg" />
      <div
        ref={card}
        role="dialog"
        aria-modal="true"
        aria-labelledby="guide-title"
        tabIndex={-1}
        className="guide-card fixed max-w-[calc(100vw-24px)] rounded-xl border border-border bg-popover text-popover-foreground shadow-lg outline-none"
        style={{ width: target ? 340 : 380 }}
      >
        <div className="max-h-[calc(100dvh-24px)] overflow-y-auto p-5">{children}</div>
      </div>
    </div>,
    document.body,
  )
}

export function Guide({ children }: { children: (trigger: React.ReactNode) => React.ReactNode }) {
  useLocale()
  const location = useRouterState({ select: (s) => s.location })
  const navigate = useNavigate()
  const { setOpenMobile } = useSidebar()
  const home = location.pathname === '/'
  const terminal =
    runtimeConfig().allow_review && location.pathname === '/market-watch' && !location.search.market
  const [done, setDone] = useState(load)
  const [active, setActive] = useState<{ href: string; tour: Tour; index: number }>()
  const visited = useRef('')
  const overview = useQuery<Overview>({ queryKey: ['overview'], enabled: false })
  const summary = home ? overview.data : undefined
  const tour = active?.tour ?? (terminal ? market : workspace)
  const items = steps(tour, summary, !!location.search.symbol)
  const index = active?.index ?? 0
  const step = items[index]
  const last = index === items.length - 1
  const visible = active?.href === location.href
  const urgent = summary?.alerts
    .filter((a) => a.severity === 'error')
    .map((a) => a.occurrence)
    .join(',')
  const previousUrgent = useRef(urgent)
  useEffect(() => {
    if (visible && urgent && urgent !== previousUrgent.current) setActive(undefined)
    previousUrgent.current = urgent
  }, [urgent, visible])
  if (active && !visible) setActive(undefined)
  useEffect(() => {
    if (visited.current === location.href) return
    if (home && (overview.isPending || overview.isFetching)) return
    const frame = requestAnimationFrame(() => {
      visited.current = location.href
      if (active || document.querySelector('[role="dialog"],[role="alertdialog"]')) return
      if (
        home &&
        !done.workspaceDone &&
        summary &&
        !overview.isError &&
        !summary.alerts.length &&
        !Object.keys(summary.errors).length
      )
        setActive({ href: location.href, tour: workspace, index: 0 })
      if (terminal && !done.marketWatchDone && !location.searchStr)
        setActive({ href: location.href, tour: market, index: 0 })
    })
    return () => cancelAnimationFrame(frame)
  }, [
    active,
    location,
    home,
    terminal,
    done,
    overview.isPending,
    overview.isFetching,
    overview.isError,
    summary,
  ])
  const start = (kind: Tour) => {
    setOpenMobile(false)
    setActive({ href: location.href, tour: kind, index: 0 })
  }
  const close = () => {
    const next = { ...done, [tour]: true }
    setDone(next)
    try {
      localStorage.setItem(key, JSON.stringify(next))
    } catch {
      /* 当前页面保留记忆。 */
    }
    setActive(undefined)
  }
  const move = (by: number) =>
    setActive((old) =>
      old ? { ...old, index: Math.min(items.length - 1, Math.max(0, old.index + by)) } : undefined,
    )
  const next = () => {
    if (!last) return move(1)
    close()
    if (tour === workspace && runtimeConfig().allow_review) {
      if (terminal) start(market)
      else
        void navigate({ to: '/market-watch', search: {} }).then(() =>
          setActive({ href: '/market-watch', tour: market, index: 0 }),
        )
    }
  }
  useEffect(() => {
    if (!visible) return
    const keyboard = (event: KeyboardEvent) => {
      if (event.key === 'Tab') {
        const buttons = [...document.querySelectorAll<HTMLElement>('.guide-card :is(a,button)')]
        const i = buttons.indexOf(document.activeElement as HTMLElement)
        buttons[
          ((i < 0 ? 0 : i) + (event.shiftKey ? -1 : i < 0 ? 0 : 1) + buttons.length) % buttons.length
        ]?.focus()
      } else if (event.key === 'Escape') close()
      else if (event.key === 'ArrowRight') next()
      else if (event.key === 'ArrowLeft') move(-1)
      else if (event.key !== '/' && !(event.key.toLowerCase() === 'k' && (event.ctrlKey || event.metaKey)))
        return
      event.preventDefault()
      event.stopImmediatePropagation()
    }
    window.addEventListener('keydown', keyboard, true)
    return () => window.removeEventListener('keydown', keyboard, true)
  })
  return (
    <>
      {' '}
      {children(
        <SidebarMenuButton
          aria-label={msg('guide.help')}
          tooltip={msg('guide.help')}
          data-tour="help-trigger"
          onClick={() => start(terminal ? market : workspace)}
        >
          <CircleHelp />
          <span>{msg('guide.help')}</span>
          {!home && !done.workspaceDone && (
            <i className="absolute top-1.5 left-5 size-1.5 rounded-full bg-sky-500" />
          )}
        </SidebarMenuButton>,
      )}
      {visible && step && (
        <Spotlight target={step.target}>
          <div className="mb-3 flex items-center gap-3">
            <div className="flex gap-1">
              {items.map((item, i) => (
                <span
                  key={item.target}
                  className={'h-1 w-5 rounded-full ' + (i <= index ? 'bg-sky-500' : 'bg-muted')}
                />
              ))}
            </div>
            <span className="font-mono text-xs text-muted-foreground">
              {index + 1}/{items.length}
            </span>
          </div>
          <h2 id="guide-title" className="text-base font-semibold">
            {step.title}
          </h2>
          {!step.target && runtimeConfig().allow_writes && <Intro />}
          <p className="mt-2 text-sm leading-relaxed text-muted-foreground">{step.body}</p>
          {step.hint && <div className="mt-3 rounded-md bg-muted px-2 py-1.5 text-xs">{step.hint}</div>}
          {'keys' in step && (
            <div className="mt-3 flex gap-2 text-xs">
              {['/', 'Ctrl/Cmd+K'].map((k) => (
                <kbd key={k} className="rounded border bg-muted px-2 py-1">
                  {k}
                </kbd>
              ))}
            </div>
          )}
          {'link' in step && step.link && (
            <Link
              className="mt-3 block text-sm text-sky-600 hover:underline dark:text-sky-400"
              to="/experiments/$experimentId"
              params={{ experimentId: step.link }}
              onClick={close}
            >
              {index === 1 ? msg('guide.sample') : msg('guide.factor')}
            </Link>
          )}
          <div className="mt-5 flex flex-wrap items-center gap-1">
            {(!last || runtimeConfig().allow_review) && (
              <Button
                size="sm"
                variant="ghost"
                aria-keyshortcuts={!last ? 'Escape' : undefined}
                onClick={() => {
                  close()
                  if (last && tour === market) start(workspace)
                }}
              >
                {!last ? msg('guide.skip') : tour === market ? msg('guide.workspace') : msg('guide.stay')}
                {!last && <Kbd aria-hidden="true">Esc</Kbd>}
              </Button>
            )}
            <div className="ml-auto flex gap-1">
              {!last && index > 0 && (
                <Button variant="outline" size="sm" aria-keyshortcuts="ArrowLeft" onClick={() => move(-1)}>
                  <Kbd aria-hidden="true">←</Kbd>
                  {msg('guide.back')}
                </Button>
              )}
              <Button size="sm" aria-keyshortcuts="ArrowRight" onClick={next}>
                {!last ? (
                  <>
                    {msg('guide.next')}
                    <Kbd aria-hidden="true" className="bg-primary-foreground/15 text-primary-foreground">
                      →
                    </Kbd>
                  </>
                ) : tour === market || !runtimeConfig().allow_review ? (
                  msg('guide.done')
                ) : (
                  <>
                    {msg('guide.watch')}
                    <ArrowRight />
                  </>
                )}
              </Button>
            </div>
          </div>
        </Spotlight>
      )}
    </>
  )
}
