import { Switch } from '@base-ui/react/switch'
import { useTheme } from '@/components/themes/appearance'
import { languageLabel, msg, useLocale } from '@/lib/i18n'
import { LanguageSelect } from '@/components/language-select'
import { DistributionAbout } from '@/components/distribution-about'
import { ViewTabs } from '@/components/view-tabs'
import { runtimeConfig } from '@/lib/runtime-config'
/** 集中维护外观与会话动作，复用已有主题状态和本地持久化。 */
import { useState } from 'react'
import { DescriptionTable, PageHeader, QueryError, Section } from '@/components/domain'
import { ThemeModeToggle } from '@/components/themes/theme-mode-toggle'
import { ThemeSelector } from '@/components/themes/theme-selector'
import { useAppearance } from '@/components/themes/theme-provider'
import { Button } from '@/components/ui/button'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select'

export function SettingsPage() {
  useLocale()
  const { marketColorConvention, marketColorSaving, setMarketColorConvention } = useAppearance()
  const { chartCredit, setChartCredit } = useTheme()
  const [tab, setTab] = useState('appearance')
  const [marketColorError, setMarketColorError] = useState<Error | null>(null)
  const [error, setError] = useState<Error | null>(null)
  const [loggingOut, setLoggingOut] = useState(false)
  const logout = async () => {
    setLoggingOut(true)
    setError(null)
    try {
      const response = await fetch('/api/auth/logout', { method: 'POST' })
      if (!response.ok) throw new Error(msg('common.signOutFailed'))
      window.location.replace('/login')
    } catch (failure) {
      setError(failure instanceof Error ? failure : new Error(String(failure)))
      setLoggingOut(false)
    }
  }
  return (
    <>
      <PageHeader title={msg('terms.settings')} />
      <ViewTabs
        label={msg('common.settingsView')}
        value={tab}
        onChange={setTab}
        options={[
          { value: 'appearance', label: msg('common.appearance') },
          { value: 'about', label: msg('common.about') },
        ]}
      />
      {tab === 'about' ? (
        <DistributionAbout />
      ) : (
        <>
          <DescriptionTable
            rows={[
              [msg('common.colorMode'), <ThemeModeToggle />],
              [msg('common.themePreset'), <ThemeSelector />],
              [languageLabel(), <LanguageSelect />],
              [
                msg('common.marketColors'),
                <Select
                  value={marketColorConvention}
                  items={{ green_up: msg('common.greenUpRedDown'), red_up: msg('common.redUpGreenDown') }}
                  disabled={marketColorSaving || !runtimeConfig().allow_writes}
                  onValueChange={(value) => {
                    if (value !== 'green_up' && value !== 'red_up') return
                    setMarketColorError(null)
                    void setMarketColorConvention(value).catch((failure: unknown) => {
                      setMarketColorError(failure instanceof Error ? failure : new Error(String(failure)))
                    })
                  }}
                >
                  <SelectTrigger aria-label={msg('common.marketColors')} className="min-w-44">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="green_up">{msg('common.greenUpRedDown')}</SelectItem>
                    <SelectItem value="red_up">{msg('common.redUpGreenDown')}</SelectItem>
                  </SelectContent>
                </Select>,
              ],
              [
                msg('common.chartCredit'),
                <Switch.Root
                  aria-label={msg('common.chartCredit')}
                  checked={chartCredit}
                  onCheckedChange={setChartCredit}
                  className="inline-flex h-5 w-9 items-center rounded-full border border-transparent bg-input outline-none focus-visible:ring-2 focus-visible:ring-ring data-checked:bg-primary"
                >
                  <Switch.Thumb className="size-4 translate-x-px rounded-full bg-background shadow-sm transition-transform data-checked:translate-x-[17px]" />
                </Switch.Root>,
              ],
            ]}
          />
          <QueryError error={marketColorError} />

          {runtimeConfig().access_mode === 'public_readonly' && (
            <Section title={msg('common.session')}>
              <Button
                variant="outline"
                onClick={() => {
                  void logout()
                }}
                disabled={loggingOut}
              >
                {msg('common.signOut')}
              </Button>
              <QueryError error={error} />
            </Section>
          )}
        </>
      )}
    </>
  )
}
