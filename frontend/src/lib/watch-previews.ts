/** 按时间和输入逐点匹配预览。缺口开始新区间，修订使依赖它的后续点失效。 */
import { useQueries } from '@tanstack/react-query'
import { msg } from './i18n'
import { request, type Preview, type Slot } from './watch-layouts'
import type { Bar, Result } from './terminal'

function equal(a: Bar, b: Bar) {
  return (
    a.time === b.time &&
    a.end === b.end &&
    a.open === b.open &&
    a.high === b.high &&
    a.low === b.low &&
    a.close === b.close &&
    a.volume === b.volume &&
    a.closed === b.closed &&
    a.gap === b.gap
  )
}
export function align(bars: Bar[], input: Bar[]) {
  const byTime = new Map(bars.map((b, i) => [b.time, i]))
  const indices = Array<number>(bars.length).fill(-1)
  let revised = false,
    invalid = false,
    matched = 0,
    previous = -1
  for (const [i, b] of input.entries()) {
    if (b.gap) invalid = false
    const j = byTime.get(b.time)
    if (j == null) {
      if (bars.length && b.time > bars[0].time && b.time < bars[bars.length - 1].time)
        invalid = revised = true
      continue
    }
    if (!equal(bars[j], b) || (!b.gap && previous >= 0 && j !== previous + 1)) invalid = revised = true
    previous = j
    if (!invalid) {
      indices[j] = i
      matched++
    }
  }
  return { indices, revised, matched }
}
export function usePreviews(
  layout: string,
  pane: Slot,
  original: Slot | undefined,
  stamps: Record<string, string>,
  bars: Bar[],
) {
  const custom = pane.layers?.filter((l) => l.type === 'workspace_indicator') ?? []
  const queries = useQueries({
    queries: custom.map((l) => {
      const saved = original?.layers?.find((row) => row.layer_id === l.layer_id)
      const stamp = stamps[pane.pane_id + ':' + l.layer_id]
      const enabled =
        !!stamp &&
        original?.key === pane.key &&
        original.interval === pane.interval &&
        original.range === pane.range &&
        saved?.type === 'workspace_indicator' &&
        saved.indicator_id === l.indicator_id &&
        JSON.stringify(saved.parameters) === JSON.stringify(l.parameters)
      const query = new URLSearchParams({ layout, pane: pane.pane_id, layer: l.layer_id }).toString()
      return {
        queryKey: ['watch-preview', query, enabled ? stamp : null],
        enabled,
        queryFn: ({ signal }: { signal: AbortSignal }) =>
          request<Preview>('previews?' + query, undefined, signal),
        retry: false,
        staleTime: Infinity,
        gcTime: 0,
      }
    }),
  })
  return custom.map((layer, i): Result => {
    const { data, isError, isFetching } = queries[i]
    const result = data?.preview
    const plot = layer.plot_spec
    const base = {
      kind: 'preview' as const,
      name: layer.indicator_id,
      id: layer.layer_id,
      period: 0,
      overlay: plot?.pane !== 'separate',
      state: 'ready' as const,
    }
    const status =
      isError || data?.state === 'failed'
        ? msg('terminal.previewFailed')
        : isFetching || data?.state === 'running'
          ? msg('terminal.calculating')
          : data?.state === 'stale'
            ? msg('terminal.expired')
            : data?.state === 'ready'
              ? ''
              : msg('terminal.pending')
    if (!result || result.inputs.item.key !== pane.key || result.inputs.interval !== pane.interval)
      return { ...base, lines: [], status }
    const input = result.inputs.bars
    const { indices, revised, matched } = align(bars, input)
    const keys = Object.keys(plot?.lines ?? {})
    const date = (time: number) => new Date(time * 1000).toISOString().slice(0, 16).replace('T', ' ')
    const detail = [
      date(input[0].time) + ' – ' + date(input.at(-1)!.end) + ' UTC',
      msg('terminal.previewDepth', { v0: result.output.warmup, v1: input.filter((b) => b.gap).length }),
      result.created_at,
      result.source_version,
      result.input_version,
    ].join('\n')
    const coverage = revised
      ? msg('terminal.revised')
      : matched === 0
        ? msg('terminal.uncovered')
        : matched < bars.length || matched < input.length
          ? msg('terminal.partial')
          : ''
    return {
      ...base,
      detail,
      status: [
        status,
        coverage,
        matched &&
        !Object.values(result.output.lines).some((line) => indices.some((n) => n >= 0 && line[n] != null))
          ? msg('terminal.warming')
          : '',
        !input.at(-1)!.closed ? msg('terminal.forming') : '',
      ]
        .filter(Boolean)
        .join(' · '),
      lines: (keys.length ? keys : Object.keys(result.output.lines)).map((key, j) => ({
        key,
        style: plot?.lines?.[key] ?? 'line',
        color: plot?.palette?.[j],
        values: indices.map((n) => (n < 0 ? null : (result.output.lines[key]?.[n] ?? null))),
      })),
    }
  })
}
