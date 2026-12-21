/** 行情归并及指标请求范围。只保留修订标记，不跨面板保存报价。 */
import type { Bar, Layer } from './terminal'

// 修订链只保存标记和位置，不持有旧行情。错过过多修订时重新计算完整历史。
type Revision = {
  token: object
  changes: { parent: object; from: number }[]
  gaps: number
  missing: number
}
const revisions = new WeakMap<Bar[], Revision>()

function revision(bars: Bar[]) {
  let state = revisions.get(bars)
  if (!state) {
    state = { token: {}, changes: [], gaps: 0, missing: 0 }
    for (const b of bars) {
      state.gaps += Number(b.gap)
      state.missing += Number(b.volume === null)
    }
    revisions.set(bars, state)
  }
  return state
}

/** 仅当完整前缀可追溯且全局状态允许时截取预热段，递推公式始终从头计算。 */
export function layerWindow(bars: Bar[], layers: Layer[], previous?: Bar[]) {
  const state = revision(bars)
  const full = { start: 0, from: 0 }
  if (!previous || layers.some((l) => !['MA', 'BOLL', 'VOL'].includes(l.kind))) return full
  const before = revision(previous)
  if (
    state.gaps > 255 !== before.gaps > 255 ||
    (Boolean(before.missing) !== Boolean(state.missing) && layers.some((l) => l.kind === 'VOL'))
  )
    return full
  let from = bars.length
  for (const change of state.changes) {
    from = Math.min(from, change.from)
    if (change.parent === before.token) {
      const period = Math.max(...layers.map((l) => l.period))
      return { start: Math.max(0, from - period + 1), from }
    }
  }
  return full
}

/** 同一柱按来源事件时间修订，已关闭不可重开，累计成交量不相加。 */
export function mergeBars(bars: Bar[], page: Bar[], repair = false) {
  if (!page.length) return bars
  if (!bars.length) return page
  const tail = bars.at(-1)!
  if (page.at(-1)!.time < bars[0].time) return [...page, ...bars].slice(-20000)
  const next = bars.slice()
  const before = revisions.get(bars)
  let from = bars.length
  let gaps = 0
  let missing = 0
  let inserted = false
  const first = page[0].time
  let i = first >= tail.time ? bars.length - 1 : next.findIndex((b) => b.time >= first)
  for (const bar of page) {
    while (i < next.length && next[i].time < bar.time) i++
    const old = next[i]
    if (!old) next.push(bar)
    else if (old.time > bar.time) {
      next.splice(i, 0, bar)
      inserted = true
    } else if (
      !(old.closed && !bar.closed) &&
      ((bar.closed && !old.closed) ||
        (bar.event ?? -1) > (old.event ?? -1) ||
        (bar.event === null && old.event === null && bar.received > old.received))
    ) {
      // 实时单柱不证明历史缺口已补齐。补数页须同时包含紧邻的上一根。
      const repaired = repair && bar !== page[0] && next[i - 1]?.end === bar.time
      next[i] = old.gap && !repaired ? { ...bar, gap: true } : bar
    } else {
      i++
      continue
    }
    from = Math.min(from, i)
    gaps += Number(next[i].gap) - Number(old?.gap ?? false)
    missing += Number(next[i].volume === null) - Number(old?.volume === null)
    i++
  }
  if (next.length > 20000) return next.slice(-20000)
  if (from === next.length) return bars
  if (!inserted && before) {
    revisions.set(next, {
      token: {},
      changes: [{ parent: before.token, from }, ...before.changes.slice(0, 31)],
      gaps: before.gaps + gaps,
      missing: before.missing + missing,
    })
  }
  return next
}

/** 汇总被省略的前缀。缺量和缺口上限仍由服务端按完整区间判定。 */
export function layerInput(bars: Bar[], layers: Layer[], previous?: Bar[]) {
  const { start, from } = layerWindow(bars, layers, previous)
  const state = revision(bars)
  let gaps = state.gaps
  let missing = state.missing
  const rows = bars.slice(start).map((b) => {
    gaps -= Number(b.gap)
    missing -= Number(b.volume === null)
    return [b.time, b.close, b.volume, b.gap]
  })
  return {
    from,
    body: {
      layers,
      rows,
      offset: from - start,
      ...(gaps ? { prefix_gaps: gaps } : {}),
      ...(missing ? { prefix_missing_volume: true } : {}),
    },
  }
}
