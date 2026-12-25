import { msg } from '@/lib/i18n'
/** 统一状态只做标签转换，状态判断由后端投影负责。 */
export const lifecycleLabels = {
  get active() {
    return msg('terms.active')
  },
  get paused() {
    return msg('terms.paused')
  },
  get ended() {
    return msg('terms.ended')
  },
}
export const gateLabels = {
  get armed() {
    return msg('deployment.readiness.authorized')
  },
  get disarmed() {
    return msg('terms.orderSubmissionDisabled')
  },
  get blocked() {
    return msg('terms.orderSubmissionBlocked')
  },
}
export const healthLabels = {
  get ok() {
    return msg('deploymentHealth.monitoringHealthy')
  },
  get degraded() {
    return msg('deploymentHealth.degraded')
  },
  get stale() {
    return msg('deploymentHealth.monitoringDataStale')
  },
  get offline() {
    return msg('deploymentHealth.monitoringOffline')
  },
}

export function statementStatus(code: string) {
  const states: Record<string, string> = {
    running: msg('deployment.fetching'),
    up_to_date: msg('deployment.synced'),
    succeeded: msg('deployment.synced'),
    waiting_observer: msg('deployment.awaitingPublication'),
    retry_wait: msg('common.awaitingRetry'),
    blocked: msg('common.updateFailed'),
    disabled: msg('common.disabled'),
    ready: msg('deployment.awaitingUpdate'),
    not_running: msg('deployment.automaticUpdatesStopped'),
  }
  return Object.hasOwn(states, code) ? states[code] : msg('deployment.unrecognizedStatus', { v0: code })
}

/** 只处理合同中有明确含义的问题。其他详情沿用服务端已经脱敏的原文。 */
export function issueText(issue: {
  code?: string | null
  pending_count?: number | null
  message?: string
  detail?: string
}) {
  const count = issue.pending_count
  switch (issue.code) {
    case 'FEED_LAGGING':
      return msg('data.dataDelayed')
    case 'SCHEDULER_HEARTBEAT_STALE':
      return msg('data.schedulerStopped')
    case 'market_quotes':
      return msg('deployment.market.market_quotes')
    case 'market_funding':
      return msg('deployment.market.market_funding')
    case 'market_minutes':
      return msg('deployment.market.market_minutes')
    case 'market_stale':
      return msg('deployment.market.market_stale')
    case 'submission_unknown':
      return count == null
        ? msg('terms.orderSubmissionOutcomeUnknown')
        : msg('deployment.submissionUnknown', { count })
    case 'cancellation_unknown':
      return count == null
        ? msg('terms.cancellationOutcomeUnknown')
        : msg('deployment.cancellationUnknown', { count })
    case 'shutdown_pending':
      return msg('terms.shutdownReconciliationPending')
    case 'sender_unhealthy':
      return msg('terms.senderHeartbeatMissingOrUnhealthy')
    default:
      return issue.message ?? issue.detail ?? msg('deployment.unrecognizedStatus', { v0: issue.code ?? '—' })
  }
}

export const diagnosticLabels = {
  get account() {
    return msg('review.returnPathDetails')
  },
  get performance() {
    return msg('review.tradePerformanceAndAttribution')
  },
  get risk() {
    return msg('review.riskAndExecution')
  },
  get trades() {
    return msg('review.tradeReview')
  },
}

export type DiagnosticId = 'account' | 'performance' | 'risk' | 'trades'

export function orderStatus(status: string, scope?: string | null) {
  const states: Record<string, string> = {
    pending_effective: msg('deployment.pendingEffective'),
    open: msg('terms.open'),
    partially_filled: msg('terms.partiallyFilled'),
    filled: msg('terms.filled'),
    canceled: msg('terms.canceled'),
    rejected: msg('terms.rejected'),
    blocked: msg('deployment.beforeSend'),
    unconfirmed: msg('deployment.unconfirmed'),
  }
  const text = Object.hasOwn(states, status)
    ? states[status]
    : msg('deployment.unrecognizedStatus', { v0: status })
  return scope === 'run_end' ? msg('deployment.atRunEnd', { v0: text }) : text
}

export function orderAction(action?: string | null) {
  if (action === 'submit') return msg('deployment.submit')
  if (action === 'replace') return msg('deployment.replace')
  if (action === 'cancel') return msg('deployment.cancel')
  return action
}
