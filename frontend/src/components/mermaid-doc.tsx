/** 只有 Mermaid 围栏挂载时才加载图表引擎，串行渲染避免全局主题配置互相覆盖。 */
import { useQuery } from '@tanstack/react-query'
import { useAppearance } from '@/components/themes/theme-provider'
import { loadMermaid } from '@/lib/mermaid-engine'

let renderQueue: Promise<unknown> = Promise.resolve()

async function renderDiagram(source: string, dark: boolean): Promise<string> {
  const task = renderQueue.then(async () => {
    const mermaid = await loadMermaid()
    mermaid.initialize({
      startOnLoad: false,
      securityLevel: 'strict',
      suppressErrorRendering: true,
      theme: dark ? 'dark' : 'default',
    })
    const { svg } = await mermaid.render(`manual-${crypto.randomUUID()}`, source)
    return svg
  })
  renderQueue = task.catch(() => undefined)
  return task
}

export function MermaidDoc({ source }: { source: string }) {
  const { resolvedTheme } = useAppearance()
  const diagram = useQuery({
    queryKey: ['manual-mermaid', source, resolvedTheme],
    queryFn: () => renderDiagram(source, resolvedTheme === 'dark'),
    staleTime: Infinity,
    retry: false,
  })
  if (diagram.error) return <p role="alert">图表渲染失败：{diagram.error.message}</p>
  if (!diagram.data) return <p role="status">正在加载图表…</p>
  return (
    <div
      role="img"
      aria-label="Mermaid 图表"
      data-theme={resolvedTheme}
      className="my-6 overflow-x-auto rounded-md border p-4 [&_svg]:mx-auto [&_svg]:max-w-full"
      dangerouslySetInnerHTML={{ __html: diagram.data }}
    />
  )
}
