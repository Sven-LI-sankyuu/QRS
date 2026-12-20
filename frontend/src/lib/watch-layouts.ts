import { businessFetch } from './public-return'
/** 命名布局仅在本机初始化。远程读者沿用浏览器自选和内置指标。 */
import { useState } from 'react'
import { useNavigate } from '@tanstack/react-router'
import { useQuery } from '@tanstack/react-query'
import { z } from 'zod'
import type { components } from './api-types.generated'
import { msg } from './i18n'
import { runtimeConfig } from './runtime-config'
import type { Layer } from './terminal'

type Api = components['schemas']
export type Layout = Api['Layout']
export type Slot = Api['Pane']
export type Setting = Api['Builtin'] | Api['Indicator']
export type Favorite = Api['Group']
export type Saved = Api['Saved']
export type Preview = Api['Result']
const storage = 'qrs.watch.v1'
const preferences = z.object({
  groups: z
    .array(
      z.object({
        name: z.string(),
        keys: z.array(z.string().regex(/^(spot|perp|mark|sh|sz|hk|yahoo):[A-Z0-9.^=-]+$/)),
      }),
    )
    .min(4),
  layers: z
    .array(
      z.object({
        kind: z.enum(['MA', 'EMA', 'BOLL', 'MACD', 'RSI', 'VOL']),
        period: z.number().int().min(2).max(500),
      }),
    )
    .max(8),
})
function legacy(local: boolean) {
  try {
    if (local && localStorage.getItem(storage + '.imported')) return null
    const raw = localStorage.getItem(storage)
    return raw ? preferences.parse(JSON.parse(raw)) : null
  } catch {
    return null
  }
}
const initial = [
  ['spot:BTCUSDT', 'spot:ETHUSDT', 'spot:SOLUSDT'],
  ['SPY', 'QQQ', 'AAPL', 'NVDA', 'TSLA', 'MSFT'].map((s) => 'yahoo:' + s),
  ['^GSPC', '^N225', 'GC=F', 'CL=F', '^TNX'].map((s) => 'yahoo:' + s),
  ['sh:000300', 'sh:600519', 'hk:0700.HK'],
].map((keys) => ({ keys, name: '' }))
export const uid = () =>
  'i' +
  Array.from(crypto.getRandomValues(new Uint32Array(4)), (n) => n.toString(16).padStart(8, '0')).join('')
export const builtin = (layer: Layer): Api['Builtin'] => ({
  ...layer,
  type: 'builtin',
  visible: true,
  layer_id: uid(),
})
export function slot(i: number): Slot {
  return {
    pane_id: uid(),
    key: ['spot:BTCUSDT', 'spot:ETHUSDT', 'yahoo:AAPL', 'sh:600519'][i],
    interval: '1d',
    range: 0,
    scale: 'linear',
    volume: true,
    layers: [],
    order: [],
    pane_ratios: {},
  }
}
function blank(): Layout {
  return {
    schema_version: 1,
    layout_id: '',
    name: '',
    description: '',
    grid: 1,
    active_slot: 1,
    sync_crosshair: false,
    watchlist_open: true,
    details_open: true,
    panes: [slot(0)],
  }
}
export async function request<T>(path: string, body?: unknown, signal?: AbortSignal): Promise<T> {
  const response = await businessFetch('/api/market-watch/' + path, {
    signal,
    cache: 'no-store',
    ...(body
      ? { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) }
      : {}),
  })
  if (!response.ok) throw Error(response.status === 409 ? msg('terminal.conflict') : msg('terminal.invalid'))
  return response.json()
}
export function useLayouts(pin?: string, symbol?: string) {
  const local = runtimeConfig().allow_writes
  const navigate = useNavigate({ from: '/market-watch' })
  const [old, setOld] = useState(() => legacy(local))
  const [base] = useState(() => {
    const layout = blank()
    if (!local) layout.panes[0].layers = old?.layers.map(builtin)
    return layout
  })
  const [draft, setDraft] = useState<{ layout: Layout; version: string | null }>()
  const [custom, setCustom] = useState<Favorite[]>()
  const [error, setError] = useState('')
  const [working, setWorking] = useState(false)
  const common = {
    enabled: local,
    retry: false,
    refetchInterval: 1000,
    refetchIntervalInBackground: true,
    gcTime: 0,
  }
  const snapshot = useQuery({
    ...common,
    enabled: local && !symbol,
    queryKey: ['watch-layout', pin],
    queryFn: ({ signal }) =>
      request<Api['Snapshot']>(
        'layouts' + (pin ? '?layout=' + encodeURIComponent(pin) : ''),
        undefined,
        signal,
      ),
  })
  const favorites = useQuery({
    ...common,
    queryKey: ['watch-favorites'],
    queryFn: ({ signal }) => request<Api['Favorites']>('watchlist', undefined, signal),
  })
  const selected = symbol ? undefined : snapshot.data?.selected
  const [temporary, setTemporary] = useState<{ key: string; layout: Layout }>()
  const layout = symbol
    ? temporary?.key === symbol
      ? temporary.layout
      : { ...base, panes: [{ ...base.panes[0], key: symbol }] }
    : (draft?.layout ?? selected?.layout ?? base)
  const version = draft ? draft.version : (selected?.version ?? null)
  const list = snapshot.data?.layouts ?? []
  const changed =
    !!draft &&
    (version !== (selected?.version ?? null) || layout.layout_id !== (selected?.layout.layout_id ?? ''))
  const groups = custom ?? favorites.data?.watchlist.groups ?? (!local && old ? old.groups : initial)
  const [focus, setFocus] = useState<{ key: string; index: number }>()
  const focusKey = symbol ?? layout.layout_id + version
  const active = focus?.key === focusKey && focus.index < layout.grid ? focus.index : layout.active_slot - 1
  const setActive = (index: number) => setFocus({ key: focusKey, index })
  const remote = (rows: Favorite[], pane: Slot) => {
    try {
      const layers =
        pane.layers?.filter((l) => l.type === 'builtin').map(({ kind, period }) => ({ kind, period })) ?? []
      localStorage.setItem(storage, JSON.stringify({ groups: rows, layers }))
    } catch {
      setError(msg('terminal.storage'))
    }
  }
  const edit = (patch: Partial<Layout>) => {
    const next = { ...layout, ...patch }
    if (symbol) setTemporary({ key: symbol, layout: next })
    else setDraft({ layout: next, version })
  }
  const patchPane = (index: number, patch: Partial<Slot>) => {
    const pane = { ...layout.panes[index], ...patch }
    if (patch.layers) {
      const names = new Set(['price', 'volume', ...patch.layers.map((l) => l.layer_id)])
      pane.order = pane.order?.filter((id) => names.has(id))
      pane.pane_ratios = Object.fromEntries(
        Object.entries(pane.pane_ratios ?? {}).filter(([key]) => names.has(key)),
      )
      if (!local && !symbol) remote(groups, pane)
    }
    edit({ panes: layout.panes.map((p, i) => (i === index ? pane : p)) })
  }
  async function perform(action: () => Promise<void>) {
    if (working) return
    setError('')
    setWorking(true)
    try {
      await action()
    } catch (e) {
      setError(e instanceof Error ? e.message : msg('terminal.invalid'))
    } finally {
      setWorking(false)
    }
  }
  const update = (rows: Favorite[]) => {
    if (!local) {
      setCustom(rows)
      remote(rows, layout.panes[active])
      return
    }
    if (working || custom) return
    setCustom(rows)
    void perform(async () => {
      await request('watchlist', { watchlist: { groups: rows }, version: favorites.data?.version ?? null })
      await favorites.refetch()
      setCustom(undefined)
    })
  }
  async function refresh() {
    if (!local) return
    await Promise.all([snapshot.refetch(), favorites.refetch()])
    setDraft(undefined)
    setCustom(undefined)
    setFocus(undefined)
  }
  const switchTo = (id: string | null) =>
    perform(async () => {
      if (draft && !window.confirm(msg('terminal.discard'))) return
      if (pin) await navigate({ search: id ? { layout: id } : {} })
      else await request('activate', { layout_id: id })
      await refresh()
    })
  async function saveAs(next: Layout, expected: string | null) {
    const saved = await request<Saved>('layouts', {
      layout: next,
      version: expected,
      activate: !pin && (!layout.layout_id || next.layout_id !== layout.layout_id),
    })
    if (pin && pin !== saved.layout.layout_id) await navigate({ search: { layout: saved.layout.layout_id } })
    await snapshot.refetch()
    setDraft(undefined)
    setFocus(undefined)
  }
  const save = (id: string, name: string, fresh = false, description = layout.description) =>
    perform(async () => {
      const next = fresh ? blank() : { ...layout, active_slot: active + 1 }
      await saveAs(
        { ...next, layout_id: id, name, description },
        fresh || id !== layout.layout_id ? null : version,
      )
    })
  const remove = () =>
    perform(async () => {
      if (!window.confirm(msg('terminal.confirmDelete', { v0: layout.name }))) return
      await request('delete', { layout_id: layout.layout_id, version })
      if (pin) await navigate({ search: {} })
      await refresh()
    })
  const importOld = () =>
    perform(async () => {
      if (!old || !window.confirm(msg('terminal.importConfirm'))) return
      if (!list.length && old.layers.length) {
        const next = blank()
        next.panes[0].layers = old.layers.map(builtin)
        await saveAs({ ...next, layout_id: 'imported', name: msg('terminal.imported') }, null)
      }
      if (!favorites.data?.version && old.groups.length) {
        await request('watchlist', { watchlist: { groups: old.groups }, version: null })
        await favorites.refetch()
      }
      setOld(null)
      localStorage.setItem(storage + '.imported', '1')
    })
  const issue = symbol
    ? favorites.isError
      ? msg('terminal.invalid')
      : ''
    : snapshot.data?.problem === 'missing'
      ? msg('terminal.deleted')
      : snapshot.isError || favorites.isError || snapshot.data?.problem
        ? msg('terminal.invalid')
        : changed
          ? msg('terminal.conflict')
          : ''
  return {
    local: local && !symbol,
    layout,
    version,
    groups,
    active,
    setActive,
    edit,
    patchPane,
    update,
    list,
    switchTo,
    save,
    remove,
    importOld,
    busy: working,
    dirty: !symbol && !!draft,
    loading: local && ((!symbol && snapshot.isPending) || favorites.isPending),
    error: error || issue,
    pinned: !!pin,
    activated: snapshot.data?.active.layout_id === layout.layout_id,
    canImport: !!old && ((!list.length && !!old.layers.length) || !favorites.data?.version),
    reload: () => perform(refresh),
    revisions: snapshot.data?.revisions ?? {},
    saved: selected?.layout,
  }
}
