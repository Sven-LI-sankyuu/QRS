/** 手册链接按所在入口选择路由，默认沿用工作区行为。 */
import { createContext } from 'react'

export type DocsMode = 'workspace' | 'static'
export const DocsModeContext = createContext<DocsMode>('workspace')
