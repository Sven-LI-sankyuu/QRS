/** 接入目录只消费服务端的用途和字段检查，复制内容始终由公开键名生成。 */
import { useState } from 'react'
import { Link } from '@tanstack/react-router'
import { ExternalLink } from 'lucide-react'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import type { components } from '@/lib/api-types.generated'
import { useMessages } from '@/lib/i18n'

type Item = components['schemas']['AccessItem']
type Check = components['schemas']['AccessCheck']

export function CopyText({ template, label }: { template: string; label: string }) {
  const msg = useMessages()
  const [result, setResult] = useState<'copied' | 'manual'>()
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
        {label}
      </Button>
      <span aria-live="polite" className="ml-1 text-xs">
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
  const missingPackages = check.missing_packages ?? []
  return (
    <Badge variant="secondary" className="max-w-full whitespace-normal text-xs font-normal">
      {missingPackages.length
        ? msg('data.accessPackages') + ' ' + missingPackages.join(', ')
        : labels[check.configuration]}
    </Badge>
  )
}

export function DataAccess({ guide }: { guide: components['schemas']['AccessGuide'] }) {
  const msg = useMessages()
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
    csi: msg('data.accessCsi'),
    tencent: msg('data.accessTencent'),
    sse: msg('data.accessSse'),
    szse: msg('data.accessSzse'),
    tdx: msg('data.accessTdx'),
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
    <div className="space-y-6">
      <div className="flex justify-end">
        <Link
          to="/docs/$slug"
          params={{ slug: 'data-sources' }}
          className="text-sm underline underline-offset-4"
        >
          {msg('data.accessGuide')}
        </Link>
      </div>
      {(Object.keys(tiers) as Item['tier'][]).map((tier) => (
        <section key={tier} data-tier={tier} className="space-y-3">
          <h2 className="font-semibold">{tiers[tier]}</h2>
          <ul className="grid gap-3 sm:grid-cols-2 xl:grid-cols-3 2xl:grid-cols-4">
            {guide.catalog
              .filter((item) => item.tier === tier)
              .map((item) => {
                const check = guide.checks?.[item.purpose]
                return (
                  <li
                    key={item.purpose}
                    data-purpose={item.purpose}
                    className="flex min-w-0 flex-col gap-2 rounded-lg border bg-card p-4 text-sm [overflow-wrap:anywhere]"
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      {item.official_url ? (
                        <a
                          className="inline-flex items-center gap-1 font-semibold hover:underline"
                          href={item.official_url}
                          target="_blank"
                          rel="noreferrer"
                        >
                          {item.provider}
                          <ExternalLink className="size-3.5" />
                        </a>
                      ) : (
                        <strong>{item.provider}</strong>
                      )}
                      {check && <Configuration check={check} />}
                    </div>
                    <p className="flex-1 text-muted-foreground">{scope[item.purpose]}</p>
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <span className="text-xs text-muted-foreground">{costs[item.cost]}</span>
                      {item.channel === 'dotenv' && !!item.keys?.length && (
                        <CopyText
                          template={item.keys.map((key) => key + '=').join('\n')}
                          label={msg('data.accessCopy')}
                        />
                      )}
                    </div>
                  </li>
                )
              })}
          </ul>
        </section>
      ))}
      <div className="flex flex-wrap items-center justify-between gap-3 border-t pt-4 text-sm">
        <a
          href={guide.notification_url}
          className="underline underline-offset-4"
          target="_blank"
          rel="noreferrer"
        >
          {msg('data.accessFeishu')}
        </a>
        {guide.checks?.feishu && <Configuration check={guide.checks.feishu} />}
      </div>
    </div>
  )
}
