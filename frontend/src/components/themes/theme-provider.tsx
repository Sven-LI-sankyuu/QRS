import { msg, useMessages } from '@/lib/i18n'
/** 外观共用一个状态源；工作区保存共享配色，公网读者只保存个人浏览偏好。 */
import { createContext, useCallback, useContext, useMemo, useRef, useState, type ReactNode } from 'react'
import { api } from '@/lib/api'
import type { MarketColorConvention } from '@/lib/market-colors'
import { runtimeConfig } from '@/lib/runtime-config'
import { ThemeContext, useThemeState } from './appearance'

type Appearance = 'light' | 'dark'
type AppearanceContextValue = {
  resolvedTheme: Appearance
  setTheme: (theme: Appearance) => void
  marketColorConvention: MarketColorConvention
  marketColorSaving: boolean
  setMarketColorConvention: (convention: MarketColorConvention) => Promise<void>
}

const AppearanceContext = createContext<AppearanceContextValue | undefined>(undefined)
const MARKET_COLOR_KEY = 'market-color-convention'

export default function ThemeProvider({ children }: { children: ReactNode }) {
  const msg = useMessages()
  const theme = useThemeState()
  const { resolvedTheme, setTheme } = theme
  const [marketColorConvention, updateMarketColor] = useState<MarketColorConvention>(() => {
    const config = runtimeConfig()
    let stored: string | null = null
    try {
      if (config.access_mode === 'public_readonly') stored = window.localStorage.getItem(MARKET_COLOR_KEY)
    } catch {
      // 本地偏好不可读时使用工作区下发的涨跌配色。
    }
    const convention = stored === 'green_up' || stored === 'red_up' ? stored : config.market_color_convention
    document.documentElement.dataset.marketColor = convention
    return convention
  })
  const [marketColorSaving, setMarketColorSaving] = useState(false)
  const saving = useRef(false)
  const setMarketColorConvention = useCallback(
    async (convention: MarketColorConvention) => {
      if (saving.current) throw new Error(msg('common.savingMarketColors'))
      if (convention === marketColorConvention) return
      if (runtimeConfig().access_mode === 'public_readonly') {
        window.localStorage.setItem(MARKET_COLOR_KEY, convention)
        document.documentElement.dataset.marketColor = convention
        updateMarketColor(convention)
        return
      }
      if (!runtimeConfig().allow_writes)
        throw new Error(msg('common.thisSiteCannotModifyWorkspacePreferences'))
      const previous = marketColorConvention
      saving.current = true
      setMarketColorSaving(true)
      document.documentElement.dataset.marketColor = convention
      updateMarketColor(convention)
      try {
        await api.savePreferences(convention)
      } catch (error) {
        document.documentElement.dataset.marketColor = previous
        updateMarketColor(previous)
        throw error
      } finally {
        saving.current = false
        setMarketColorSaving(false)
      }
    },
    [msg, marketColorConvention],
  )
  const value = useMemo(
    () => ({
      resolvedTheme,
      setTheme,
      marketColorConvention,
      marketColorSaving,
      setMarketColorConvention,
    }),
    [resolvedTheme, setTheme, marketColorConvention, marketColorSaving, setMarketColorConvention],
  )
  return (
    <ThemeContext.Provider value={theme}>
      <AppearanceContext.Provider value={value}>{children}</AppearanceContext.Provider>
    </ThemeContext.Provider>
  )
}

export function useAppearance(): AppearanceContextValue {
  const context = useContext(AppearanceContext)
  if (!context) throw new Error(msg('common.useappearanceRequiresThemeprovider'))
  return context
}
