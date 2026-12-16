/** 工作区终端。偏好按访问权限保存，切换视图时卸载全部行情请求。 */
import { useEffect, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { useNavigate } from '@tanstack/react-router'
import { Columns2, Grid2X2, List, Maximize2, Minimize2, Search, Square, Star, Table2 } from 'lucide-react'
import { slot, useLayouts } from '@/lib/watch-layouts'
import { LayoutMenu } from './layout-menu'
import { useLocale, msg } from '@/lib/i18n'
import { code, source, usePrices, read, type Item } from '@/lib/terminal'
import { ChartChoice } from '../chart-choice'
import { SidebarTrigger } from '../ui/sidebar'
import { Sheet, SheetContent, SheetTitle } from '../ui/sheet'
import { Panel, type Selection } from './panel'
import { SymbolSearch, Watchlist, type Details } from './watchlist'
import './watch.css'

export function Terminal({ pin, symbol }: { pin?: string; symbol?: string }) {
  useLocale()
  const desk = useLayouts(pin, symbol)
  const target = useQuery({
    queryKey: ['terminal-symbol', symbol],
    enabled: !!symbol,
    retry: false,
    queryFn: ({ signal }) => read<Item>('symbol', { key: symbol! }, signal),
  })
  if (symbol && (target.isError || (target.data && target.data.key !== symbol)))
    return (
      <div role="alert" className="m-auto text-sm text-destructive">
        {msg('guide.invalidSymbol')}
      </div>
    )
  if (desk.loading || (symbol && target.isPending))
    return <div className="grid h-full place-items-center text-xs">{msg('review.loading')}</div>
  return <Workbench desk={desk} />
}

function Workbench({ desk }: { desk: ReturnType<typeof useLayouts> }) {
  useLocale()
  const navigate = useNavigate({ from: '/market-watch' })
  const { layout, active, setActive, groups, update, edit, patchPane } = desk
  const { panes: slots, grid: count } = layout
  const [tools, setTools] = useState<HTMLDivElement | null>(null)
  const [info, report] = useState<Details>()
  const [search, setSearch] = useState<number | null>(null)
  const [drawer, setDrawer] = useState(false)
  const [focus, setFocus] = useState(false)
  const current = slots[active].key
  const keys = groups.flatMap((g) => g.keys)
  const quotes = usePrices([...new Set([...keys, ...slots.map((s) => s.key)])].join(','))
  const select = (value: Selection) =>
    patchPane(active, { key: value.key, interval: value.interval, range: value.days })
  const pick = (key: string) => {
    const interval = slots[active].interval
    select({ key, interval, days: 0 })
    setDrawer(false)
  }
  const toggle = (key: string, target: number) => {
    if (target < 0)
      target = /^(spot|perp|mark):/.test(key)
        ? 0
        : /^(hk|sh|sz):|\.HK$/.test(key)
          ? 3
          : /[=^]|\.T$/.test(key)
            ? 2
            : 1
    const remove = groups[target].keys.includes(key)
    update(
      groups.map((g, i) => ({
        ...g,
        keys: i === target && !remove ? [...g.keys, key] : g.keys.filter((k) => k !== key),
      })),
    )
  }
  useEffect(() => {
    const shortcut = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setFocus(false)
      if (e.target instanceof HTMLElement && e.target.closest('input,textarea,[contenteditable]')) return
      if (e.key === '/' || ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k')) {
        e.preventDefault()
        setSearch(-1)
      }
    }
    window.addEventListener('keydown', shortcut)
    return () => window.removeEventListener('keydown', shortcut)
  }, [])
  const list = (
    <Watchlist
      groups={groups}
      closed={!layout.details_open}
      setClosed={(closed) => edit({ details_open: !closed })}
      update={update}
      current={current}
      pick={pick}
      info={info?.item.key === current ? info : undefined}
      openSearch={setSearch}
      quotes={quotes}
    />
  )
  return (
    <div
      data-layout={layout.layout_id}
      data-dirty={desk.dirty}
      className={'terminal flex h-full min-h-0 flex-col bg-background ' + (focus ? 'fixed inset-0 z-40' : '')}
    >
      <div className="flex h-topbar shrink-0 items-center gap-1 border-b px-1">
        <SidebarTrigger aria-label={msg('common.toggleSidebar')} className="md:hidden" />
        <ChartChoice
          data-tour="mw-symbol-period"
          className="font-semibold text-foreground"
          title={source(current) + '  /'}
          onClick={() => setSearch(-1)}
        >
          <Search />
          {code(current)}
        </ChartChoice>
        <ChartChoice
          title={msg('terminal.watchlist')}
          className="hidden sm:flex"
          onClick={() =>
            toggle(
              current,
              Math.max(
                -1,
                groups.findIndex((g) => g.keys.includes(current)),
              ),
            )
          }
        >
          <Star className={keys.includes(current) ? 'fill-amber-400 text-amber-400' : ''} />
        </ChartChoice>
        <div ref={setTools} className="flex min-w-0 flex-1 items-center gap-1 overflow-x-auto" />
        <div data-tour="mw-layouts-grid" className="flex shrink-0 items-center gap-1">
          {desk.local && <LayoutMenu desk={desk} />}
          <ChartChoice
            className="hidden md:flex"
            title={msg('terminal.grid')}
            onClick={() => {
              const grid = count === 1 ? 2 : count === 2 ? 4 : 1
              edit({
                grid,
                active_slot: 1,
                panes: Array.from({ length: grid }, (_, i) => slots[i] ?? slot(i)),
              })
              setActive(0)
            }}
          >
            {count === 1 ? <Square /> : count === 2 ? <Columns2 /> : <Grid2X2 />}
          </ChartChoice>
          <ChartChoice
            title={focus ? msg('review.exitFullScreen') : msg('review.fullScreen')}
            onClick={() => setFocus(!focus)}
          >
            {focus ? <Minimize2 /> : <Maximize2 />}
          </ChartChoice>
          <ChartChoice
            title={msg('terminal.overview')}
            onClick={() => void navigate({ search: { market: 'cn' } })}
          >
            <Table2 />
            <span className="hidden xl:inline">{msg('terminal.overview')}</span>
          </ChartChoice>
        </div>
        <ChartChoice title={msg('terminal.watchlist')} className="lg:hidden" onClick={() => setDrawer(true)}>
          <List />
        </ChartChoice>
      </div>
      {desk.error && (
        <div
          role="alert"
          className="flex items-center justify-center gap-2 bg-destructive/10 px-2 text-xs text-destructive"
        >
          {desk.error}
          {desk.local && <ChartChoice onClick={desk.reload}>{msg('terminal.reload')}</ChartChoice>}
        </div>
      )}
      <div className="flex min-h-0 flex-1">
        <div
          className={
            'grid min-w-0 flex-1 auto-rows-fr gap-px bg-border ' +
            (count === 1 ? 'grid-cols-1' : 'grid-cols-2')
          }
        >
          {slots.slice(0, count).map((s, i) => (
            <div
              key={s.pane_id}
              className={
                'min-h-0 min-w-0 bg-background ' +
                (count > 1 && active === i ? 'ring-1 ring-inset ring-sky-500' : '')
              }
              onPointerDownCapture={() => setActive(i)}
            >
              <Panel
                key={[s.key, s.interval].join('/')}
                pane={s}
                changePane={(patch) => patchPane(i, patch)}
                select={select}
                tools={active === i ? tools : null}
                sync={layout.sync_crosshair}
                layoutId={layout.layout_id}
                original={
                  desk.saved?.layout_id === layout.layout_id
                    ? desk.saved?.panes.find((p) => p.pane_id === s.pane_id)
                    : undefined
                }
                revisions={desk.revisions}
                report={report}
                search={() => setSearch(-1)}
              />
            </div>
          ))}
        </div>
        {layout.watchlist_open && (
          <aside
            data-tour="mw-watchlist-details"
            className="hidden w-[24%] min-w-[260px] max-w-[400px] border-l lg:block"
          >
            {list}
          </aside>
        )}
      </div>
      <Sheet open={drawer} onOpenChange={setDrawer}>
        <SheetContent side="right" className="gap-0 pt-9">
          <SheetTitle className="sr-only">{msg('terminal.watchlist')}</SheetTitle>
          {list}
        </SheetContent>
      </Sheet>
      {search !== null && (
        <SymbolSearch
          close={() => setSearch(null)}
          pick={(item) => {
            if (search === -1) pick(item.key)
            else if (search === -2 ? !keys.includes(item.key) : !groups[search].keys.includes(item.key))
              toggle(item.key, search)
            setSearch(null)
          }}
        />
      )}
    </div>
  )
}
