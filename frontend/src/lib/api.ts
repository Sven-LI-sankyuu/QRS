import { QueryClient } from '@tanstack/react-query'
import { msg } from '@/lib/i18n'
import { runtimeConfig } from '@/lib/runtime-config'
import type { MarketColorConvention } from '@/lib/market-colors'
import { dataPipelinesSchema, dataRunsSchema } from '@/lib/data-operations-schemas'
import { dataFeedSchema, dataFeedDetailSchema } from '@/lib/data-feed-schemas'
import { deploymentSummarySchema, executionDirectory } from '@/lib/deployment-schemas'
import {
  type WatchMarket,
  dataMaintenanceSchema,
  marketSessionsSchema,
  marketWatchSchema,
} from '@/lib/market-watch-schemas'
import { z } from 'zod'
import type { components } from '@/lib/api-types.generated'

import type { ActivityRequest, ActivityResponse } from '@/lib/activity'
import type {
  CandleRequest,
  PositionRequest,
  PositionResult,
  EquityRequest,
  ReviewCapabilities,
  ReviewCandles,
  ReviewEquity,
} from '@/lib/market-review'
import {
  deploymentStatusSchema,
  deploymentReleaseSchema,
  deploymentAllocationsSchema,
  deploymentRiskDiagnosticsSchema,
  deploymentSnapshotSchema,
  deploymentPerformanceSchema,
  brokerEventsSchema,
  brokerHistorySchema,
  brokerViewSchema,
  brokerCandidateSchema,
  brokerMarketSchema,
  deliverySchema,
  deploymentReportSchema,
} from '@/lib/deployment-schemas'
import { businessFetch, sessionEnd } from '@/lib/public-return'
import {
  benchmarkOverlaySchema,
  accountDiagnosticsSchema,
  comparisonSchema,
  datasetSchema,
  datasetDetailSchema,
  dataJobSchema,
  datasetSampleSchema,
  ingestionSchema,
  diagnosticsSchema,
  equityPointSchema,
  experimentDetailSchema,
  experimentPageSchema,
  factorRunSchema,
  factorRunViewSchema,
  factorDetailSchema,
  factorSchema,
  overviewSchema,
  alertsSchema,
  runDetailSchema,
  riskDiagnosticsSchema,
  sourceSchema,
  strategyDetailSchema,
  strategySummarySchema,
  tradePerformanceDiagnosticsSchema,
  tradeReviewDiagnosticsSchema,
  universeSchema,
  weightSchema,
} from '@/lib/schemas'

/** 保存服务状态与错误说明，供展示和重试规则共同使用。 */
export class ApiError extends Error {
  readonly status: number
  readonly warmArtifact?: { run_id: string; missing_artifacts: string[] }

  /** 保留后端返回的真实原因。 */
  constructor(
    status: number,
    message: string,
    warmArtifact?: { run_id: string; missing_artifacts: string[] },
  ) {
    super(message)
    this.name = 'ApiError'
    this.status = status
    this.warmArtifact = warmArtifact
  }
}

/** 仅对网关、超时、限流及网络错误重试两次，业务故障立即呈现。 */
export function shouldRetryQuery(failureCount: number, error: Error): boolean {
  if (sessionEnd.aborted || failureCount >= 2) return false
  if (error instanceof ApiError) return [502, 503, 504, 408, 429].includes(error.status)
  return error instanceof TypeError
}

/** 统一读取普通查询、可选工件和写入响应的错误正文。 */
async function responseError(response: Response, path: string): Promise<ApiError> {
  const payload: unknown = await response.json().catch(() => null)
  const detail = payload && typeof payload === 'object' && 'detail' in payload ? payload.detail : null
  const warm = z
    .object({
      status: z.literal('warm_rehydratable'),
      run_id: z.string(),
      missing_artifacts: z.array(z.string()),
    })
    .safeParse(payload)
  return new ApiError(
    response.status,
    runtimeConfig().access_mode === 'public_readonly'
      ? `HTTP ${response.status}`
      : typeof detail === 'string' && detail.trim()
        ? detail
        : msg('common.requestFailed', { v0: response.status, v1: path }),
    response.status === 409 && warm.success ? warm.data : undefined,
  )
}

async function request<T>(path: string, schema: z.ZodType<T>, signal?: AbortSignal): Promise<T> {
  const response = await businessFetch(path, { signal })
  if (!response.ok) throw await responseError(response, path)
  const payload: unknown = await response.json()
  const warm = z
    .object({
      status: z.literal('warm_rehydratable'),
      run_id: z.string(),
      missing_artifacts: z.array(z.string()),
    })
    .safeParse(payload)
  if (warm.success)
    throw new ApiError(response.status, msg('common.detailedRecordsArchivedInWarmStorage'), warm.data)
  return parseResponse(path, schema, payload)
}

/** 在接口合同错误中保留字段位置与未识别的枚举原值。 */
function parseResponse<T>(path: string, schema: z.ZodType<T>, payload: unknown): T {
  const parsed = schema.safeParse(payload)
  if (parsed.success) return parsed.data
  if (runtimeConfig().access_mode === 'public_readonly') throw new Error(msg('common.invalidServerResponse'))
  const issue = parsed.error.issues[0]
  const value = issue.path.reduce<unknown>(
    (current, key) =>
      current != null && typeof current === 'object'
        ? (current as Record<PropertyKey, unknown>)[key]
        : undefined,
    payload,
  )
  const raw =
    issue.code === 'invalid_value' && typeof value === 'string'
      ? msg('common.originalValue', { v0: JSON.stringify(value.slice(0, 100)) })
      : ''
  throw new Error(
    msg('common.apiContractError', {
      v0: path.split('?')[0],
      v1: issue.path.join('.') || msg('common.responseBody'),
      v2: issue.message,
      v3: raw,
    }),
  )
}

async function optionalRequest<T>(
  path: string,
  schema: z.ZodType<T>,
  signal?: AbortSignal,
): Promise<T | null> {
  const response = await businessFetch(path, { signal })
  if (response.status === 404) return null
  if (!response.ok) throw await responseError(response, path)
  return parseResponse(path, schema, await response.json())
}

async function post<T>(path: string, schema: z.ZodType<T>, body?: unknown): Promise<T> {
  const response = await businessFetch(path, {
    method: 'POST',
    ...(body === undefined
      ? {}
      : {
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(body),
        }),
  })
  if (!response.ok) throw await responseError(response, path)
  return schema.parse(await response.json())
}

const accountControlBoundary = z.custom<components['schemas']['AccountControl']>(
  (value) =>
    z
      .object({
        account_digest: z.string().regex(/^[0-9a-f]{20}$/),
        environment: z.string(),
        affected_deployments: z.array(z.object({ deployment_id: z.string(), name: z.string() })),
        history: z.array(z.object({ state: z.enum(['armed', 'halted']), operator: z.string().nullable() })),
        kill_switch: z.object({
          state: z.enum(['armed', 'halted']),
          reason: z.string().nullable(),
          operator: z.string().nullable(),
          triggered_at: z.string().nullable(),
          resumed_at: z.string().nullable(),
        }),
        scope: z.literal('account'),
        action: z.literal('stop_new_orders'),
      })
      .safeParse(value).success,
)

const accessCheck = z.strictObject({
  configuration: z.enum([
    'not_required',
    'missing',
    'partial',
    'invalid',
    'configured',
    'unchecked',
    'disabled',
  ]),
  missing: z.array(z.string()),
  missing_packages: z.array(z.string()),
  connectivity: z.literal('unchecked'),
})
const accessItem = z.strictObject({
  purpose: z.enum([
    'demo',
    'files',
    'yahoo_finance',
    'eastmoney',
    'csi',
    'tencent',
    'sse',
    'szse',
    'tdx',
    'stooq',
    'openbb_yfinance',
    'binance',
    'deribit',
    'sec',
    'fred',
    'alpaca',
    'alpaca_assets',
    'alpaca_stream',
    'massive',
    'ibkr',
    'ibkr_flex',
    'mt5_import',
    'mt5_bridge',
  ]),
  provider: z.string(),
  tier: z.enum(['open', 'identity', 'signup', 'client']),
  cost: z.enum(['local', 'public', 'registration', 'plan', 'broker']),
  official_url: z.url({ protocol: /^https$/ }).optional(),
  channel: z.enum(['none', 'dotenv', 'process', 'private']),
  keys: z.array(z.string().regex(/^[A-Z][A-Z_0-9]*$/)),
  frequencies: z.array(z.string()),
  packages: z.array(z.string()),
  client: z.string().optional(),
  proxy_policy: z.boolean(),
})
const publicGuide = z.strictObject({
  catalog: z.array(accessItem),
  reviewed: z.iso.date(),
  notification_url: z.url({ protocol: /^https$/ }),
})
const localGuide = publicGuide.extend({ checks: z.record(z.string(), accessCheck) })

const statusSource = z.strictObject({
  update_failed: z.boolean(),
  feed_id: z.string(),
  name: z.string(),
  market: z.string(),
  provider: z.string(),
  data_kind: z.string(),
  frequency: z.string(),
  price_adjustment: z.string(),
})
const available = statusSource.extend({
  revision: z.string(),
  reference: z.string(),
  updated_at: z.string(),
  start: z.iso.date(),
  end_exclusive: z.iso.date(),
  subject_count: z.number(),
  status: z.enum(['research_ready', 'display_only', 'restricted', 'conflict', 'needs_audit']),
})
const localStatus = z.strictObject({
  available: z.array(available),
  unpublished: z.array(statusSource),
  access: localGuide,
  issues: z.array(z.strictObject({ feed_id: z.string(), code: z.string(), action: z.string() })),
  universes: z.array(
    z.strictObject({ universe_id: z.string(), revision: z.string(), symbol_count: z.number() }),
  ),
})
const publicStatus = z.strictObject({ access: publicGuide })

/** 显式看盘目录随查询传递，默认页面继续使用已有工作区配置。 */
type MarketSelection = { dataset?: string; source?: string }

function marketSelection(selection?: MarketSelection) {
  const params = new URLSearchParams()
  if (selection?.dataset) params.set('dataset', selection.dataset)
  if (selection?.source) params.set('source', selection.source)
  return params.size ? `&${params}` : ''
}
export const api = {
  execution: (signal?: AbortSignal) => request('/api/execution', executionDirectory, signal),
  distribution: (signal?: AbortSignal) =>
    request(
      '/api/distribution',
      z.custom<components['schemas']['DistributionInfo']>(
        (value) =>
          z
            .object({
              name: z.string(),
              version: z.string(),
              repository: z.string().url(),
              code_license: z.string(),
              documentation_license: z.string(),
              contact: z.string().url(),
            })
            .safeParse(value).success,
      ),
      signal,
    ),
  accountControl: (id: string, signal?: AbortSignal) =>
    request(`/api/deployments/${encodeURIComponent(id)}/control`, accountControlBoundary, signal),
  shadowDiff: (id: string, signal?: AbortSignal) =>
    request(
      `/api/deployments/${encodeURIComponent(id)}/shadow-diff`,
      z.object({
        status: z.enum(['determined', 'undeterminable', 'missing_report', 'not_applicable']),
        reason: z.string().optional(),
        scope_start: z.string().nullish(),
        scope_end: z.string().nullish(),
        currency: z.string().nullish(),
        reports: z.array(z.record(z.string(), z.unknown())).optional(),
        total_difference: z.string().optional(),
        components: z.record(z.string(), z.string()).optional(),
      }),
      signal,
    ),
  dataAlerts: (market?: string, signal?: AbortSignal) =>
    request('/api/data-alerts' + (market ? '?market=' + encodeURIComponent(market) : ''), alertsSchema, signal),
  dataStatus: (signal?: AbortSignal) =>
    request<components['schemas']['DataStatus'] | components['schemas']['PublicDataStatus']>(
      '/api/data-status',
      runtimeConfig().access_mode === 'public_readonly' ? publicStatus : localStatus,
      signal,
    ),
  savePreferences: (convention: MarketColorConvention) =>
    post(
      '/api/preferences',
      z.object({
        market_color_convention: z.enum(['green_up', 'red_up']),
        updated_at: z.string().nullable(),
      }),
      { market_color_convention: convention },
    ),
  deploymentInstances: (signal?: AbortSignal, env?: 'paper' | 'live', strategyId?: string) => {
    const query = new URLSearchParams({
      ...(env ? { env } : {}),
      ...(strategyId ? { strategy_id: strategyId } : {}),
    })
    return request('/api/deployments?' + query, z.array(deploymentSummarySchema), signal)
  },
  deploymentReleases: (id: string, signal?: AbortSignal) =>
    request(
      '/api/deployments/' + encodeURIComponent(id) + '/releases',
      z.array(deploymentReleaseSchema),
      signal,
    ),
  publishedObservation: (id: string, signal?: AbortSignal) =>
    request(
      `/api/deployments/${encodeURIComponent(id)}`,
      brokerViewSchema.pick({
        deployment_id: true,
        view_id: true,
        generated_at: true,
        as_of: true,
        session_date: true,
      }),
      signal,
    ),
  publishedPerformance: (id: string, revision: string, signal?: AbortSignal) =>
    request(
      `/api/deployments/${encodeURIComponent(id)}/performance?revision=${encodeURIComponent(revision)}`,
      z.object({
        currency: z.string(),
        initial_equity: z.number().nullable(),
        equity: z.number().nullable(),
        change_percent: z.number().nullable(),
        return_verified: z.boolean(),
        return_status: z.enum(['verified', 'partial', 'unavailable']),
        return_session_date: z.string().nullable(),
        as_of: z.string().nullable(),
      }),
      signal,
    ),
  publishedReleases: (id: string, signal?: AbortSignal) =>
    request(
      `/api/deployments/${encodeURIComponent(id)}/releases`,
      z.array(
        z.object({
          release_id: z.string(),
          created_at: z.string(),
          sha256: z.string(),
          source_experiment_id: z.string().nullable(),
        }),
      ),
      signal,
    ),
  deploymentView: (id: string, signal?: AbortSignal) =>
    request(`/api/deployments/${encodeURIComponent(id)}`, brokerViewSchema, signal),
  deploymentStatus: (id: string, signal?: AbortSignal) =>
    request('/api/deployments/' + encodeURIComponent(id) + '/status', deploymentStatusSchema, signal),
  deploymentPerformance: (
    id: string,
    signal?: AbortSignal,
    revision?: string | number,
    basis = 'auto',
    benchmarkIds: string[] = [],
  ) => {
    const query = new URLSearchParams({
      daily_only: 'true',
      basis,
      ...(revision == null ? {} : { revision: String(revision) }),
      ...(benchmarkIds.length ? { benchmark_ids: benchmarkIds.join(',') } : {}),
    })
    return request(
      '/api/deployments/' + encodeURIComponent(id) + '/performance?' + query,
      deploymentPerformanceSchema,
      signal,
    )
  },
  deploymentAllocations: (id: string, revision: number, signal?: AbortSignal) =>
    request(
      `/api/deployments/${encodeURIComponent(id)}/allocations?revision=${revision}`,
      deploymentAllocationsSchema,
      signal,
    ),
  deploymentAccountDiagnostics: (id: string, revision: number, signal?: AbortSignal) =>
    request(
      `/api/deployments/${encodeURIComponent(id)}/diagnostics?view=account&revision=${revision}`,
      accountDiagnosticsSchema,
      signal,
    ),
  deploymentTradePerformance: (id: string, revision: number, signal?: AbortSignal) =>
    request(
      `/api/deployments/${encodeURIComponent(id)}/diagnostics?view=trade-performance&revision=${revision}`,
      tradePerformanceDiagnosticsSchema,
      signal,
    ),
  deploymentRisk: (id: string, revision: number, signal?: AbortSignal) =>
    request(
      `/api/deployments/${encodeURIComponent(id)}/diagnostics?view=risk&revision=${revision}`,
      deploymentRiskDiagnosticsSchema,
      signal,
    ),
  tradingTrades: (id: string, revision: number, signal?: AbortSignal) =>
    request(
      `/api/deployments/${encodeURIComponent(id)}/diagnostics?view=trades&revision=${revision}`,
      tradeReviewDiagnosticsSchema,
      signal,
    ),
  deploymentCandidates: (id: string, revision: string | number, signal?: AbortSignal) =>
    request(
      `/api/deployments/${encodeURIComponent(id)}/candidates?revision=${revision}`,
      z.object({
        revision: z.number(),
        market: brokerMarketSchema.nullable(),
        rows: z.array(brokerCandidateSchema),
      }),
      signal,
    ),
  deploymentBenchmarks: (id: string, signal?: AbortSignal) =>
    request(`/api/deployments/${encodeURIComponent(id)}/benchmarks`, z.array(benchmarkOverlaySchema), signal),
  deploymentSnapshot: (id: string, day: string, at: string, revision: number, signal?: AbortSignal) =>
    request(
      `/api/deployments/${encodeURIComponent(id)}/snapshot?${new URLSearchParams({ day, at, revision: String(revision) })}`,
      deploymentSnapshotSchema,
      signal,
    ),
  tradingEvents: (
    id: string,
    day: string | undefined,
    cursor: number,
    revision: number,
    signal?: AbortSignal,
  ) =>
    request(
      `/api/deployments/${encodeURIComponent(id)}/history?${new URLSearchParams({ kind: 'events', ...(day ? { start: day, end: day } : {}), cursor: String(cursor), revision: String(revision), limit: '100', include_execution: 'true' })}`,
      brokerEventsSchema,
      signal,
    ),
  tradingPrices: (id: string, day: string, instrumentId: string, revision: number, signal?: AbortSignal) =>
    request(
      `/api/deployments/${encodeURIComponent(id)}/history?${new URLSearchParams({ kind: 'prices', start: day, end: day, instrument_id: instrumentId, revision: String(revision), cursor: '0', limit: '50000' })}`,
      brokerHistorySchema,
      signal,
    ),
  deploymentReportPreview: (id: string, revision: number, signal?: AbortSignal) =>
    request(
      `/api/deployments/${encodeURIComponent(id)}/report-preview?revision=${revision}`,
      deploymentReportSchema,
      signal,
    ),
  deploymentReports: (id: string, signal?: AbortSignal) =>
    request(`/api/deployments/${encodeURIComponent(id)}/reports`, z.array(deploymentReportSchema), signal),
  marketSessions: (market: WatchMarket, signal?: AbortSignal, selection?: MarketSelection) =>
    request(`/api/market-watch/sessions?market=${market}${marketSelection(selection)}`, marketSessionsSchema, signal),
  marketWatch: (market: WatchMarket, day: string, signal?: AbortSignal, selection?: MarketSelection) =>
    request(`/api/market-watch/${market}?session=${encodeURIComponent(day)}${marketSelection(selection)}`, marketWatchSchema, signal),
  notifications: (
    signal?: AbortSignal,
    cursor = 0,
    deploymentId?: string | null,
    runId?: string,
    healthOnly = false,
  ) =>
    request(
      `/api/notifications?${new URLSearchParams({ cursor: String(cursor), ...(deploymentId ? { deployment_id: deploymentId } : runId ? { run_id: runId } : {}), ...(healthOnly ? { health_only: 'true' } : {}) })}`,
      z.object({
        total: z.number(),
        counts: z.record(z.string(), z.number()),
        rows: z.array(deliverySchema),
        next_cursor: z.number().nullable(),
        service: z.record(z.string(), z.unknown()).nullable(),
        health_probe: z.object({ state: z.string(), updated_at: z.string() }).nullable(),
        pipeline: z.custom<components['schemas']['NotificationStatus']>(),
      }),
      signal,
    ),
  overview: (signal?: AbortSignal, summaryOnly = false) =>
    request(summaryOnly ? '/api/overview?summary_only=true' : '/api/overview', overviewSchema, signal),
  sources: (signal?: AbortSignal) => request('/api/sources', z.array(sourceSchema), signal),
  universes: (signal?: AbortSignal) => request('/api/universes', z.array(universeSchema), signal),
  datasets: (signal?: AbortSignal, allVersions = false) =>
    request('/api/datasets?all_versions=' + allVersions, z.array(datasetSchema), signal),
  datasetDetail: (source: string, dataset: string, revision: string, signal?: AbortSignal) =>
    request(
      '/api/datasets/' + [source, dataset, revision].map(encodeURIComponent).join('/'),
      datasetDetailSchema,
      signal,
    ),
  dataCatalog: (signal?: AbortSignal) =>
    request(
      '/api/data-catalog',
      z.object({ sources: z.array(sourceSchema), universes: z.array(universeSchema) }),
      signal,
    ),
  dataPipelines: (signal?: AbortSignal) => request('/api/data-pipelines', dataPipelinesSchema, signal),
  dataFeeds: (signal?: AbortSignal) => request('/api/data-feeds', z.array(dataFeedSchema), signal),
  dataFeedDetail: (feedId: string, filters: Record<string, string | number>, signal?: AbortSignal) => {
    const search = new URLSearchParams(Object.entries(filters).map(([key, value]) => [key, String(value)]))
    return request(`/api/data-feeds/${encodeURIComponent(feedId)}?${search}`, dataFeedDetailSchema, signal)
  },
  dataRuns: (filters: Record<string, string | number | boolean>, signal?: AbortSignal) => {
    const search = new URLSearchParams(Object.entries(filters).map(([key, value]) => [key, String(value)]))
    return request(`/api/data-runs?${search}`, dataRunsSchema, signal)
  },
  dataJobs: (signal?: AbortSignal) => request('/api/data-jobs', z.array(dataJobSchema), signal),
  dataIngestions: (signal?: AbortSignal) => request('/api/data-ingestions', z.array(ingestionSchema), signal),
  dataMaintenance: (signal?: AbortSignal) => request('/api/data-maintenance', dataMaintenanceSchema, signal),
  datasetSample: (source: string, dataset: string, revision: string, signal?: AbortSignal) =>
    request(
      `/api/datasets/${[source, dataset, revision].map(encodeURIComponent).join('/')}/sample`,
      datasetSampleSchema,
      signal,
    ),
  strategies: (signal?: AbortSignal) => request('/api/strategies', z.array(strategySummarySchema), signal),
  strategy: (strategyId: string, signal?: AbortSignal) =>
    request(`/api/strategies/${encodeURIComponent(strategyId)}`, strategyDetailSchema, signal),
  factors: (signal?: AbortSignal) => request('/api/factors', z.array(factorSchema), signal),
  factor: (factorId: string, signal?: AbortSignal) =>
    request(`/api/factors/${encodeURIComponent(factorId)}`, factorDetailSchema, signal),
  experiments: (
    signal?: AbortSignal,
    mode?: 'research' | 'backtest',
    filters: Record<string, string | number> = {},
  ) => {
    const query = new URLSearchParams(mode ? { mode } : {})
    Object.entries(filters).forEach(([key, value]) => {
      if (value !== '') query.set(key, String(value))
    })
    return request(`/api/experiments?${query}`, experimentPageSchema, signal)
  },
  lineage: (kind: string, identity: string, signal?: AbortSignal) =>
    request(
      `/api/lineage/${kind}/${encodeURIComponent(identity)}`,
      z.array(
        z.object({
          releases: z
            .array(
              z.object({
                release: z.string(),
                deployment: z.string(),
                fixed: z.boolean(),
                comparison: z
                  .object({
                    difference_keys: z.array(z.string()),
                    declared_differences: z.record(z.string(), z.string()),
                  })
                  .nullish(),
              }),
            )
            .optional(),
          frequency: z.string().nullable().optional(),
          source_name: z.string().nullish(),
          experiment_name: z.string().nullish(),
          source_selection: z.object({
            output: z.string(),
            label: z.string(),
            stage: z.enum(['raw', 'processed', 'combined']),
            horizon: z.number(),
          }).nullish(),
          source_run: z.string().nullable(),
          source_experiment: z.string().nullable(),
          version: z.string().nullable(),
          strategy: z.string().nullable(),
          experiment: z.string().nullable(),
          run: z.string().nullable(),
          deployments: z.array(z.string()),
        }),
      ),
      signal,
    ),
  experiment: (experimentId: string, signal?: AbortSignal) =>
    request(`/api/experiments/${encodeURIComponent(experimentId)}`, experimentDetailSchema, signal),
  comparison: (experimentIds: string[], signal?: AbortSignal, variants?: string[]) => {
    const query = new URLSearchParams()
    experimentIds.forEach((id) => query.append('experiment_id', id))
    variants?.forEach((key) => query.append('variant', key))
    return request(`/api/results/compare?${query.toString()}`, comparisonSchema, signal)
  },
  run: (runId: string, signal?: AbortSignal) =>
    request(`/api/runs/${encodeURIComponent(runId)}`, runDetailSchema, signal),
  logs: (runId: string, signal?: AbortSignal) =>
    request(
      `/api/runs/${encodeURIComponent(runId)}/logs`,
      z.object({ run_id: z.string(), text: z.string(), truncated: z.boolean() }),
      signal,
    ),
  rehydrateRun: (runId: string) =>
    post(
      `/api/runs/${encodeURIComponent(runId)}/rehydrate`,
      z.object({
        run_id: z.string(),
        state: z.string(),
        rehydrate_requested_at: z.string().nullable().optional(),
        rehydrate_started_at: z.string().nullable().optional(),
      }),
    ),
  equity: (runId: string, signal?: AbortSignal) =>
    request(`/api/runs/${encodeURIComponent(runId)}/equity?limit=50000`, z.array(equityPointSchema), signal),
  accountDiagnostics: (runId: string, signal?: AbortSignal) =>
    request(
      `/api/runs/${encodeURIComponent(runId)}/diagnostics?view=account`,
      accountDiagnosticsSchema,
      signal,
    ),
  tradePerformanceDiagnostics: (runId: string, signal?: AbortSignal) =>
    request(
      `/api/runs/${encodeURIComponent(runId)}/diagnostics?view=trade-performance`,
      tradePerformanceDiagnosticsSchema,
      signal,
    ),
  riskDiagnostics: (runId: string, signal?: AbortSignal) =>
    request(`/api/runs/${encodeURIComponent(runId)}/diagnostics?view=risk`, riskDiagnosticsSchema, signal),
  tradeReviewDiagnostics: (runId: string, signal?: AbortSignal, offset = 0) =>
    request(
      `/api/runs/${encodeURIComponent(runId)}/diagnostics?view=trades&offset=${offset}&limit=100`,
      tradeReviewDiagnosticsSchema,
      signal,
    ),
  benchmarks: (runId: string, signal?: AbortSignal, benchmarkId?: string) =>
    request(
      `/api/runs/${encodeURIComponent(runId)}/benchmarks` +
        (benchmarkId ? '?' + new URLSearchParams({ benchmark_id: benchmarkId }) : ''),
      z.array(benchmarkOverlaySchema),
      signal,
    ),
  factorsForRun: (runId: string, signal?: AbortSignal) =>
    optionalRequest(`/api/runs/${encodeURIComponent(runId)}/factors`, factorRunSchema, signal),
  factorView: (
    runId: string,
    view: string,
    options: {
      outputKey?: string
      stage?: string
      label?: string
      segment?: string
      method?: string
      start?: string
      end?: string
      instrumentId?: string
      leftOutputKey?: string
      rightOutputKey?: string
      offset?: number
      limit?: number
    } = {},
    signal?: AbortSignal,
    scope?: { experimentId: string; variant?: string },
  ) => {
    const query = new URLSearchParams({
      view,
      ...(scope?.variant ? { variant: scope.variant } : {}),
    })
    if (options.outputKey) query.set('output_key', options.outputKey)
    if (options.stage) query.set('stage', options.stage)
    if (options.label) query.set('label_key', options.label)
    if (options.segment) query.set('segment', options.segment)
    if (options.method) query.set('method', options.method)
    if (options.start) query.set('start', options.start)
    if (options.end) query.set('end', options.end)
    if (options.instrumentId) query.set('instrument_id', options.instrumentId)
    if (options.leftOutputKey) query.set('left_output_key', options.leftOutputKey)
    if (options.rightOutputKey) query.set('right_output_key', options.rightOutputKey)
    if (options.offset !== undefined) query.set('offset', String(options.offset))
    if (options.limit !== undefined) query.set('limit', String(options.limit))
    return request(
      `${scope ? '/api/experiments/' + encodeURIComponent(scope.experimentId) : '/api/runs/' + encodeURIComponent(runId)}/factors?${query.toString()}`,
      factorRunViewSchema,
      signal,
    ).then((result) => {
      const plots = result.plots
      const wrongSlice =
        view === 'plots' &&
        (!plots ||
          plots.kind !== (options.method ?? 'quality') ||
          plots.context.output_key !== options.outputKey ||
          plots.context.stage !== options.stage ||
          plots.context.segment !== options.segment ||
          plots.context.label_key !== (options.label ?? null))
      if (result.run_id !== runId || result.view !== view || wrongSlice)
        throw new Error(msg('factor.invalidFrozenFactorReportCheckVersionAnd'))
      return result
    })
  },
  weights: async (runId: string, signal?: AbortSignal) => {
    const rows: z.infer<typeof weightSchema>[] = []
    const limit = 50_000
    for (let offset = 0; ; offset += limit) {
      const page = await request(
        `/api/runs/${encodeURIComponent(runId)}/weights?limit=${limit}&offset=${offset}`,
        z.array(weightSchema),
        signal,
      )
      rows.push(...page)
      if (page.length < limit) return rows
    }
  },
  optimizerDiagnostics: (runId: string, signal?: AbortSignal) =>
    optionalRequest(
      `/api/runs/${encodeURIComponent(runId)}/optimizer-diagnostics`,
      diagnosticsSchema,
      signal,
    ),
}

/** 实验方案只决定所属成功结果，所有计算仍使用统一诊断服务。 */
export function experimentResults(experimentId: string, variant?: string) {
  const base = '/api/experiments/' + encodeURIComponent(experimentId)
  const path = (kind: string, extra: Record<string, string> = {}) =>
    base + '/' + kind + '?' + new URLSearchParams({ ...extra, ...(variant ? { variant } : {}) })
  return {
    marketReview: marketReviewResults(base, variant ? { variant } : {}),
    activity: (filters: ActivityRequest, signal?: AbortSignal) =>
      request(
        path(
          'activity',
          Object.fromEntries(
            Object.entries(filters)
              .filter(([, value]) => value !== undefined)
              .map(([key, value]) => [key, String(value)]),
          ),
        ),
        z.custom<ActivityResponse>(),
        signal,
      ),
    account: (signal?: AbortSignal) =>
      request(path('diagnostics', { view: 'account' }), accountDiagnosticsSchema, signal),
    tradePerformance: (signal?: AbortSignal) =>
      request(path('diagnostics', { view: 'trade-performance' }), tradePerformanceDiagnosticsSchema, signal),
    risk: (signal?: AbortSignal) =>
      request(path('diagnostics', { view: 'risk' }), riskDiagnosticsSchema, signal),
    trades: (signal?: AbortSignal, offset = 0) =>
      request(
        path('diagnostics', { view: 'trades', offset: String(offset), limit: '100' }),
        tradeReviewDiagnosticsSchema,
        signal,
      ),
    benchmarks: (signal?: AbortSignal, benchmarkId?: string) =>
      request(
        path('benchmarks', benchmarkId ? { benchmark_id: benchmarkId } : {}),
        z.array(benchmarkOverlaySchema),
        signal,
      ),
    logs: (signal?: AbortSignal) =>
      request(
        path('logs'),
        z.object({ run_id: z.string(), text: z.string(), truncated: z.boolean() }),
        signal,
      ),
    rehydrate: () => post(path('rehydrate'), z.object({ run_id: z.string(), state: z.string() })),
    weights: async (signal?: AbortSignal) => {
      const rows: z.infer<typeof weightSchema>[] = []
      const limit = 50000
      for (let offset = 0; ; offset += limit) {
        const page = await request(
          path('weights', { offset: String(offset), limit: String(limit) }),
          z.array(weightSchema),
          signal,
        )
        rows.push(...page)
        if (page.length < limit) return rows
      }
    },
  }
}

/** 行情与权益只读请求共享固定来源身份，运行模式继续由服务端约束。 */
export function marketReviewResults(base: string, identity: Record<string, string> = {}) {
  const path = (view: string, filters: object = {}) =>
    base +
    '/' +
    view +
    '?' +
    new URLSearchParams({
      ...identity,
      ...Object.fromEntries(
        Object.entries(filters)
          .filter(([, value]) => value !== undefined)
          .map(([key, value]) => [key, String(value)]),
      ),
    })
  return {
    capabilities: (signal: AbortSignal, selection?: object) =>
      request(path('market-review', selection), z.custom<ReviewCapabilities>(), signal),
    indicators: (filters: import('./market-review').IndicatorRequest, signal: AbortSignal) =>
      request(
        path('review-indicators', filters),
        z.custom<import('./market-review').IndicatorResult>(),
        signal,
      ),
    priceBatch: base.startsWith('/api/experiments/')
      ? (filters: CandleRequest, signal: AbortSignal) =>
          request(
            path('review-price-batch', filters),
            z.custom<import('./market-review').PriceBatch>(),
            signal,
          )
      : undefined,
    prices: (filters: CandleRequest, signal: AbortSignal) =>
      request(path('review-prices', filters), z.custom<import('./review-comparison').PricePath>(), signal),
    positions: (filters: PositionRequest, signal: AbortSignal) =>
      request(path('review-positions', filters), z.custom<PositionResult>(), signal),
    candles: (filters: CandleRequest, signal: AbortSignal) =>
      request(path('candles', filters), z.custom<ReviewCandles>(), signal),
    equity: (filters: EquityRequest, signal: AbortSignal) =>
      request(path('review-equity', filters), z.custom<ReviewEquity>(), signal),
  }
}

/** 部署复盘固定观察代，取消请求和缓存身份沿用普通查询。 */
export function deploymentActivity(
  id: string,
  revision: number,
  filters: ActivityRequest,
  signal?: AbortSignal,
) {
  const query = new URLSearchParams({ revision: String(revision) })
  Object.entries(filters).forEach(([key, value]) => {
    if (value !== undefined) query.set(key, String(value))
  })
  return request(
    `/api/deployments/${encodeURIComponent(id)}/activity?${query}`,
    z.custom<ActivityResponse>(),
    signal,
  )
}

export const queryClient = new QueryClient()
sessionEnd.addEventListener('abort', () => queryClient.clear(), { once: true })
export const experimentQuery = (id: string) => ({
  queryKey: ['experiment', id],
  queryFn: ({ signal }: { signal: AbortSignal }) => api.experiment(id, signal),
  staleTime: 30000,
})

type Variant = import('./schemas').ParameterVariant
export function selectedVariant(
  experiment: import('./schemas').ExperimentDetail,
  search: { run?: string; variant?: string },
) {
  return search.run
    ? experiment.variants.find((v) => v.result_run_id === search.run)
    : search.variant
      ? experiment.variants.find((v) => v.variant_key === search.variant)
      : (experiment.representative_variant ?? experiment.browser_variant ?? experiment.variants[0])
}
export function factorScope(experimentId: string, selected: Variant) {
  const execution = selected.executions.find((row) => row.run_id === selected.result_run_id)
  return {
    experimentId,
    variant: selected.variant_key,
    access: runtimeConfig().access_mode,
    artifact: execution?.artifact_state,
    finished: execution?.finished_at,
  }
}
export function factorSummaryQuery(runId: string, scope: ReturnType<typeof factorScope>) {
  return {
    queryKey: ['factor-view', runId, scope, 'summary'],
    queryFn: ({ signal }: { signal: AbortSignal }) => api.factorView(runId, 'summary', {}, signal, scope),
    staleTime: Infinity,
    retry: false as const,
  }
}
