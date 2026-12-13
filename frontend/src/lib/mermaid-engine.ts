import { msg } from '@/lib/i18n'
/** 按需加载官方轻量图表构建，文档使用的流程、时序、状态和关系图均保留。 */
type MermaidEngine = {
  initialize: (config: Record<string, unknown>) => void
  render: (id: string, source: string) => Promise<{ svg: string }>
}

let loading: Promise<MermaidEngine> | undefined

export function loadMermaid(): Promise<MermaidEngine> {
  loading ??= import('@mermaid-js/tiny/dist/mermaid.tiny.js?url').then(
    ({ default: source }) =>
      new Promise<MermaidEngine>((resolve, reject) => {
        const script = document.createElement('script')
        script.src = source
        script.async = true
        script.onload = () => {
          const engine = (globalThis as typeof globalThis & { mermaid?: MermaidEngine }).mermaid
          if (!engine) reject(new Error(msg('manual.mermaidUnavailable')))
          else resolve(engine)
        }
        script.onerror = () => reject(new Error(msg('manual.failedToLoadMermaid')))
        document.head.appendChild(script)
      }),
  )
  return loading
}
