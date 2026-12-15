import { msg } from '@/lib/i18n'
/** 环境无关的明暗主题状态；仅访问浏览器存储和系统配色偏好。 */
import { createContext, useCallback, useContext, useEffect, useState } from 'react'

type Appearance = 'light' | 'dark'
type Mode = Appearance | 'system'
type ThemeState = {
  chartCredit: boolean
  setChartCredit: (value: boolean) => void
  mode: Mode
  resolvedTheme: Appearance
  setTheme: (mode: Mode) => void
}

export const ThemeContext = createContext<ThemeState | undefined>(undefined)

/** 先更新根节点，使图表渲染时读取到本次主题的实际颜色；缺少主题名时默认启用 vercel 令牌。 */
function applyAppearance(mode: Mode, system: MediaQueryList): Appearance {
  const theme = mode === 'system' ? (system.matches ? 'dark' : 'light') : mode
  if (!document.documentElement.dataset.theme) {
    document.documentElement.dataset.theme = 'vercel'
  }
  document.documentElement.classList.toggle('dark', theme === 'dark')
  document.documentElement.style.colorScheme = theme
  return theme
}

function storedMode(): Mode {
  try {
    const value = window.localStorage.getItem('theme')
    if (value === 'dark' || value === 'light') return value
  } catch {
    // 隐私模式仍可使用系统配色。
  }
  return 'system'
}

const creditKey = 'qrs.chart-credit'
function readCredit() {
  try {
    return window.localStorage.getItem(creditKey) !== 'off'
  } catch {
    return true
  }
}

/** 工作区与静态站共用本地偏好，图表只接收实际生效的颜色模式。 */
export function useThemeState(): ThemeState {
  const [chartCredit, updateCredit] = useState(readCredit)
  useEffect(() => {
    document.documentElement.dataset.chartCredit = chartCredit ? 'on' : 'off'
  }, [chartCredit])
  const setChartCredit = useCallback((value: boolean) => {
    updateCredit(value)
    try {
      window.localStorage.setItem(creditKey, value ? 'on' : 'off')
    } catch {
      /* 仅保留本页选择。 */
    }
  }, [])
  const [system] = useState(() => window.matchMedia('(prefers-color-scheme: dark)'))
  const [mode, updateMode] = useState(storedMode)
  const [resolvedTheme, updateTheme] = useState(() => applyAppearance(mode, system))
  const applyMode = useCallback(
    (next: Mode) => {
      updateTheme(applyAppearance(next, system))
      updateMode(next)
    },
    [system],
  )
  useEffect(() => {
    if (mode !== 'system') return
    const sync = () => applyMode('system')
    system.addEventListener('change', sync)
    sync()
    return () => system.removeEventListener('change', sync)
  }, [mode, system, applyMode])
  useEffect(() => {
    const sync = (event: StorageEvent) => {
      if (event.key === creditKey || event.key === null) updateCredit(readCredit())
      if (event.key !== 'theme' && event.key !== null) return
      if (event.storageArea === window.localStorage) applyMode(storedMode())
    }
    window.addEventListener('storage', sync)
    return () => window.removeEventListener('storage', sync)
  }, [applyMode])
  const setTheme = useCallback(
    (next: Mode) => {
      try {
        window.localStorage.setItem('theme', next)
      } catch {
        // 存储受限时只改变当前页面。
      }
      applyMode(next)
    },
    [applyMode],
  )
  return { mode, resolvedTheme, setTheme, chartCredit, setChartCredit }
}

/** 读取所在入口提供的明暗主题。 */
export function useTheme(): ThemeState {
  const context = useContext(ThemeContext)
  if (!context) throw new Error(msg('common.usethemeRequiresAThemeProvider'))
  return context
}
