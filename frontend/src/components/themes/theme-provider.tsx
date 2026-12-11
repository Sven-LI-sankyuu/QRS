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
  const theme = useThemeState()
  const { resolvedTheme, setTheme } = theme
  const [marketColorConvention, updateMarketColor] = useState<MarketColorConvention>(() => {
    const config = runtimeConfig()
    const stored = config.access_mode === 'public_readonly'
      ? window.localStorage.getItem(MARKET_COLOR_KEY)
      : null
    const convention = stored === 'green_up' || stored === 'red_up'
      ? stored
      : config.market_color_convention
    document.documentElement.dataset.marketColor = convention
    return convention
  })
  const [marketColorSaving, setMarketColorSaving] = useState(false)
  const saving = useRef(false)
  const setMarketColorConvention = useCallback(async (convention: MarketColorConvention) => {
    if (saving.current) throw new Error('涨跌配色正在保存')
    if (convention === marketColorConvention) return
    if (runtimeConfig().access_mode === 'public_readonly') {
      window.localStorage.setItem(MARKET_COLOR_KEY, convention)
      document.documentElement.dataset.marketColor = convention
      updateMarketColor(convention)
      return
    }
    if (!runtimeConfig().allow_writes) throw new Error('当前入口禁止修改工作区偏好')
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
  }, [marketColorConvention])
  const value = useMemo(() => ({
    resolvedTheme,
    setTheme,
    marketColorConvention,
    marketColorSaving,
    setMarketColorConvention,
  }), [resolvedTheme, setTheme, marketColorConvention, marketColorSaving, setMarketColorConvention])
  return (
    <ThemeContext.Provider value={theme}>
      <AppearanceContext.Provider value={value}>{children}</AppearanceContext.Provider>
    </ThemeContext.Provider>
  )
}

export function useAppearance(): AppearanceContextValue {
  const context = useContext(AppearanceContext)
  if (!context) throw new Error('useAppearance 必须在 ThemeProvider 内使用')
  return context
}
