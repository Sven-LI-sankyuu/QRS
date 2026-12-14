/** 接入目录只消费服务端的用途和字段检查，复制内容始终由公开键名生成。 */
import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Link } from '@tanstack/react-router'
import { ExternalLink } from 'lucide-react'
import { LoadingState, QueryError, Section } from '@/components/domain'
import { Button } from '@/components/ui/button'
import { api } from '@/lib/api'
import type { components } from '@/lib/api-types.generated'
import { useMessages } from '@/lib/i18n'
import { runtimeConfig } from '@/lib/runtime-config'

type Item = components['schemas']['AccessItem']
type Check = components['schemas']['AccessCheck']

function BlankTemplate({ keys }: { keys: string[] }) {
  const msg = useMessages()
  const [result, setResult] = useState<'copied' | 'manual'>()
  const template = keys.map((key) => key + '=').join('\n')
  return (
    <div>
      <Button
        size="sm"
        variant="outline"
        onClick={async () => {
          try {
            await navigator.clipboard.writeText(template)
            setResult('copied')
          } catch {
            setResult('manual')
          }
        }}
      >
        {msg('data.accessCopy')}
      </Button>
      <span aria-live="polite" className="ml-2 text-xs">
        {result === 'copied' && msg('data.accessCopied')}
        {result === 'manual' && msg('data.accessManual')}
      </span>
      {result === 'manual' && <pre className="select-all whitespace-pre-wrap">{template}</pre>}
    </div>
  )
}

function Configuration({ check }: { check: Check }) {
  const msg = useMessages()
  const labels = {
    configured: msg('data.accessConfigured'),
    missing: msg('data.accessMissing'),
    partial: msg('data.accessPartial'),
    invalid: msg('data.accessInvalid'),
    unchecked: msg('data.accessUnchecked'),
    disabled: msg('data.accessDisabled'),
    not_required: msg('data.accessNone'),
  }
  return (
    <div className="space-y-1 text-sm">
      <div className="font-medium">{labels[check.configuration]}</div>
      {!!check.missing.length && (
        <div className="text-muted-foreground">{msg('data.accessFields')} <code>{check.missing.join(', ')}</code></div>
      )}
      {!!check.missing_packages.length && (
        <div>{msg('data.accessPackages')} <code>{check.missing_packages.join(', ')}</code></div>
      )}
    </div>
  )
}

export function DataAccess() {
  const msg = useMessages()
  const mode = runtimeConfig().access_mode
  const query = useQuery({
    queryKey: ['data-access', mode],
    queryFn: ({ signal }) => api.dataAccess(signal),
    staleTime: 60_000,
  })
  const guide = query.data
  if (!guide) return query.isPending
    ? <LoadingState>{msg('data.loadingProviderCatalog')}</LoadingState>
    : <QueryError error={query.error} />
  const tiers = {
    open: msg('data.accessOpen'),
    identity: msg('data.accessIdentity'),
    signup: msg('data.accessSignup'),
    client: msg('data.accessClient'),
  }
  const costs = {
    local: msg('data.accessLocal'),
    public: msg('data.accessPublic'),
    registration: msg('data.accessRegistration'),
    plan: msg('data.accessPlan'),
    broker: msg('data.accessBroker'),
  }
  const scope: Record<Item['purpose'], string> = {
    demo: msg('data.accessDemo'),
    files: msg('data.accessFiles'),
    yahoo_finance: msg('data.accessYahoo'),
    eastmoney: msg('data.accessEastmoney'),
    stooq: msg('data.accessStooq'),
    openbb_yfinance: msg('data.accessOpenbb'),
    binance: msg('data.accessBinance'),
    deribit: msg('data.accessDeribit'),
    sec: msg('data.accessSec'),
    fred: msg('data.accessFred'),
    alpaca: msg('data.accessAlpaca'),
    alpaca_assets: msg('data.accessAssets'),
    alpaca_stream: msg('data.accessStream'),
    massive: msg('data.accessMassive'),
    ibkr: msg('data.accessIbkr'),
    ibkr_flex: msg('data.accessFlex'),
    mt5_import: msg('data.accessImport'),
    mt5_bridge: msg('data.accessBridge'),
  }
  return (
    <Section title={msg('data.accessTitle')}>
      <QueryError error={query.error} />
      <div className="space-y-2 text-sm text-muted-foreground">
        <Link to="/docs/$slug" params={{ slug: 'data-sources' }} className="text-foreground underline underline-offset-4">
          {msg('data.accessGuide')}
        </Link>
        <p>{msg('data.accessTerms', { v0: guide.reviewed })}</p>
        {guide.checks && (
          <>
            <p>{msg('data.accessOffline')} <code>qrs data doctor --json</code></p>
            <details>
              <summary className="w-fit cursor-pointer">{msg('data.accessNetwork')}</summary>
              <p className="mt-2">{msg('data.accessProbe')} <code>qrs data doctor --online --json</code></p>
            </details>
          </>
        )}
      </div>
      <nav className="mt-4 flex flex-wrap gap-2" aria-label={msg('data.accessTitle')}>
        {Object.entries(tiers).map(([tier, title]) => (
          <Button key={tier} size="sm" variant="outline"
            onClick={() => document.getElementById('access-' + tier)?.scrollIntoView({ block: 'start' })}>
            {title}
          </Button>
        ))}
      </nav>
      {Object.entries(tiers).map(([tier, title]) => (
        <div key={tier} id={'access-' + tier} className="mt-7 scroll-mt-20">
          <h3 className="border-b pb-2 font-semibold">{title}</h3>
          <ul className="divide-y">
            {guide.catalog.filter((item) => item.tier === tier).map((item) => {
              const check = guide.checks?.[item.purpose]
              const frequencies = item.frequencies.map((value) =>
                value === 'event' ? msg('data.accessEvent') : value === 'snapshot' ? msg('data.accessSnapshot') : value,
              )
              return (
                <li key={item.purpose} data-purpose={item.purpose}
                  className="grid gap-3 py-4 text-sm [overflow-wrap:anywhere] lg:grid-cols-12 lg:gap-6">
                  <div className="space-y-1 lg:col-span-3">
                    {item.official_url ? (
                      <a className="inline-flex items-center gap-1 font-medium hover:underline" href={item.official_url}
                        target="_blank" rel="noreferrer">
                        {item.provider} <ExternalLink className="size-3.5" />
                      </a>
                    ) : <strong>{item.provider}</strong>}
                    <div className="text-xs text-muted-foreground">{frequencies.join(' · ')}</div>
                    <div className="text-xs text-muted-foreground">{costs[item.cost]}</div>
                  </div>
                  <div className={check ? 'space-y-2 lg:col-span-6' : 'space-y-2 lg:col-span-9'}>
                    <p>{scope[item.purpose]}</p>
                    {item.client && <p>{item.client}</p>}
                    {!!item.packages.length && <code className="block text-xs">{item.packages.join(', ')}</code>}
                    {!!item.keys.length && (
                      <p className="text-xs text-muted-foreground">
                        {item.channel === 'process' ? msg('data.accessProcess') : '.env'} · {item.keys.join(', ')}
                      </p>
                    )}
                    {item.channel === 'dotenv' && <BlankTemplate keys={item.keys} />}
                  </div>
                  {check && <div className="lg:col-span-3"><Configuration check={check} /></div>}
                </li>
              )
            })}
          </ul>
        </div>
      ))}
      <div className="mt-6 flex flex-wrap justify-between gap-3 border-t pt-5 text-sm">
        <a href={guide.notification_url} className="underline underline-offset-4" target="_blank" rel="noreferrer">
          {msg('data.accessFeishu')}
        </a>
        {guide.checks?.feishu && <Configuration check={guide.checks.feishu} />}
      </div>
    </Section>
  )
}
