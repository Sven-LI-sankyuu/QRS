/** 环境无关的明暗主题状态；仅访问浏览器存储和系统配色偏好。 */
import { createContext, useCallback, useContext, useState } from 'react'

type Appearance = 'light' | 'dark'
type ThemeState = { resolvedTheme: Appearance; setTheme: (theme: Appearance) => void }

export const ThemeContext = createContext<ThemeState | undefined>(undefined)

/** 先更新根节点，使图表渲染时读取到本次主题的实际颜色；缺少主题名时默认启用 vercel 令牌。 */
function applyAppearance(theme: Appearance) {
  if (!document.documentElement.dataset.theme) {
    document.documentElement.dataset.theme = 'vercel'
  }
  document.documentElement.classList.toggle('dark', theme === 'dark')
  document.documentElement.style.colorScheme = theme
}

/** 工作区与静态站共用本地偏好，不涉及账户配色或网络请求。 */
export function useThemeState(): ThemeState {
  const [resolvedTheme, updateTheme] = useState<Appearance>(() => {
    const stored = window.localStorage.getItem('theme')
    const theme = stored === 'light' || stored === 'dark'
      ? stored
      : window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light'
    applyAppearance(theme)
    return theme
  })
  const setTheme = useCallback((theme: Appearance) => {
    window.localStorage.setItem('theme', theme)
    applyAppearance(theme)
    updateTheme(theme)
  }, [])
  return { resolvedTheme, setTheme }
}

/** 读取所在入口提供的明暗主题。 */
export function useTheme(): ThemeState {
  const context = useContext(ThemeContext)
  if (!context) throw new Error('useTheme 必须在主题 Provider 内使用')
  return context
}
