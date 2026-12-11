/** 静态官网的主题入口，不加载工作区配置与账户 API。 */
import type { ReactNode } from 'react'
import { ThemeContext, useThemeState } from './appearance'

export function StaticThemeProvider({ children }: { children: ReactNode }) {
  const value = useThemeState()
  return <ThemeContext.Provider value={value}>{children}</ThemeContext.Provider>
}
