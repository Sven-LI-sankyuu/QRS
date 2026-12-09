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
  const {
    resolvedTheme,
    marketColorConvention,
    marketColorSaving,
    setMarketColorConvention,
  } = useAppearance()
  const [tab, setTab] = useState('appearance')
  const [marketColorError, setMarketColorError] = useState<Error | null>(null)
  const [error, setError] = useState<Error | null>(null)
  const [loggingOut, setLoggingOut] = useState(false)
  const logout = async () => {
    setLoggingOut(true)
    setError(null)
    try {
      const response = await fetch('/api/auth/logout', { method: 'POST' })
      if (!response.ok) throw new Error('退出登录失败')
      window.location.replace('/login')
    } catch (failure) {
      setError(failure instanceof Error ? failure : new Error(String(failure)))
      setLoggingOut(false)
    }
  }
  return (
    <>
      <PageHeader title="设置" />
      <ViewTabs
        label="设置视图"
        value={tab}
        onChange={setTab}
        options={[{ value: 'appearance', label: '外观' }, { value: 'about', label: '关于' }]}
      />
      {tab === 'about' ? <DistributionAbout /> : <>
      <Section title="外观">
        <DescriptionTable
          rows={[
            [
              '明暗模式',
              <div className="flex items-center gap-3">
                <ThemeModeToggle />
                <span>{resolvedTheme === 'dark' ? '深色' : '浅色'}</span>
              </div>,
            ],
            ['主题预设', <ThemeSelector />],
            [
              '涨跌配色',
              <Select
                value={marketColorConvention}
                items={{ green_up: '绿涨红跌', red_up: '红涨绿跌' }}
                disabled={marketColorSaving || !runtimeConfig().allow_writes}
                onValueChange={(value) => {
                  if (value !== 'green_up' && value !== 'red_up') return
                  setMarketColorError(null)
                  void setMarketColorConvention(value).catch((failure: unknown) => {
                    setMarketColorError(failure instanceof Error ? failure : new Error(String(failure)))
                  })
                }}
              >
                <SelectTrigger aria-label="涨跌配色" className="w-40">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="green_up">绿涨红跌</SelectItem>
                  <SelectItem value="red_up">红涨绿跌</SelectItem>
                </SelectContent>
              </Select>,
            ],
          ]}
        />
        <QueryError error={marketColorError} />
      </Section>
      {runtimeConfig().access_mode === 'public_readonly' && (
        <Section title="登录会话">
          <Button
            variant="outline"
            onClick={() => {
              void logout()
            }}
            disabled={loggingOut}
          >
            退出登录
          </Button>
          <QueryError error={error} />
        </Section>
      )}
      </>}
    </>
  )
}
