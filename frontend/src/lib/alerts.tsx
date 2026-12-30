/** 用服务端批次与证据生成跨页告警项，页面只处理翻译和展开。 */
import { useQuery } from '@tanstack/react-query'
import { api } from '@/lib/api'
import { runtimeConfig } from '@/lib/runtime-config'
import { msg } from '@/lib/i18n'
import { issueText } from '@/lib/deployment-labels'
import { formatBeijingTime } from '@/lib/format'
import type { components } from '@/lib/api-types.generated'
import type { AlertEntry } from '@/components/alert-sheet'

export function useDataAlerts(market?: string) {
  const access = runtimeConfig()
  return useQuery({
    queryKey: ['data-alerts', access.access_mode, access.allow_review, market],
    enabled: access.access_mode === 'workspace',
    queryFn: ({ signal }) => api.dataAlerts(market, signal),
    refetchInterval: 30_000,
  })
}

export function alertEntries(rows: components['schemas']['OverviewAlert'][]): AlertEntry[] {
  const states: Record<string, string> = {
    unverified: msg('common.alertUnverified'),
    recovering: msg('common.alertRecovering'),
    recovered: msg('common.alertRecovered'),
    flapping: msg('common.alertFlapping'),
    superseded: msg('common.alertSuperseded'),
    reviewed: msg('common.alertReviewed'),
    missed: msg('common.alertImpact'),
  }
  const entries = rows.map((row) => {
    const missed = row.code === 'missed_delivery'
    const observer = row.source.endsWith(':observation')
    const action = states[row.condition] ?? (
      row.phase === 'history' ? msg('common.alertRetired')
        : observer ? msg('common.alertCheckObserver')
          : row.pending_count ? msg('common.alertCheckOrder') : row.action
    )
    return {
      id: row.occurrence,
      members: row.members,
      phase: row.phase,
      severity: row.severity,
      title: missed ? msg('common.alertMissed') : row.title,
      detail: missed ? msg('common.alertMissedCount', { v0: row.pending_count ?? 0 })
        : observer ? msg('common.alertObserver') : issueText(row),
      children: (
        <>
          {action && <p className="text-sm">{action}</p>}
          <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 text-xs text-muted-foreground">
            {row.started_at && <><dt>{msg('common.alertStarted')}</dt><dd>{formatBeijingTime(row.started_at)}</dd></>}
            {row.last_probe_at && <><dt>{msg('common.lastProbe')}</dt><dd>{formatBeijingTime(row.last_probe_at)}</dd></>}
            {row.checked_at && <><dt>{msg('common.alertChecked')}</dt><dd>{formatBeijingTime(row.checked_at)}</dd></>}
            {row.ended_at && <><dt>{msg('common.alertEnded')}</dt><dd>{formatBeijingTime(row.ended_at)}</dd></>}
          </dl>
          <details className="text-xs">
            <summary className="cursor-pointer">{msg('common.viewDetails')}</summary>
            <code className="block py-1">{row.issue_id} / {row.occurrence}</code>
            {row.evidence.map((text) => (
              <p key={text}>{text === 'broker_receipt_missing' ? msg('common.alertCheckOrder') : text}</p>
            ))}
          </details>
          <div className="flex flex-wrap gap-4 text-xs underline">
            <a href={row.target_path}>{row.related_path ? msg('common.viewJob') : msg('common.viewDetails')}</a>
            {row.related_path && <a href={row.related_path}>{msg('common.viewQuotes')}</a>}
          </div>
        </>
      ),
    }
  })
  const groups = new Map<string, AlertEntry[]>()
  rows.forEach(({ cause_id, phase }, index) => {
    if (!cause_id || phase !== 'current') return
    const group = groups.get(cause_id) ?? []
    group.push(entries[index])
    groups.set(cause_id, group)
  })
  return entries.flatMap<AlertEntry>((entry, index) => {
    const cause = rows[index].cause_id
    const group = cause && rows[index].phase === 'current' ? groups.get(cause) : undefined
    if (!group || group.length < 2) return [entry]
    if (entry !== group[0]) return []
    return [{
      ...entry,
      id: JSON.stringify(group.map((item) => item.id)),
      title: msg('common.supervisorUnverified'),
      detail: msg('common.affectedServices', { v0: group.length }),
      children: (
        <details>
          <summary className="cursor-pointer text-sm">{msg('common.viewDetails')}</summary>
          {group.map((item) => (
            <section className="space-y-1 border-t py-2 text-sm" key={item.id}>
              <strong>{item.title}</strong>
              <p>{item.detail}</p>
              {item.children}
            </section>
          ))}
        </details>
      ),
    }]
  })
}
