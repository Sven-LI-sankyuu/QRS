import { msg, useLocale } from '@/lib/i18n'
/** 手册正文渲染：GFM、稳定锚点、代码复制、站内导航及按需图表。 */
import { isValidElement, useState, type ReactNode } from 'react'
import ReactMarkdown, { type Components } from 'react-markdown'
import remarkGfm from 'remark-gfm'
import { Check, Copy, Info, Lightbulb, TriangleAlert } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { DocsLink } from '@/components/docs-link'
import { MermaidDoc } from '@/components/mermaid-doc'
import { remarkCallouts, remarkHeadingIds } from '@/lib/docs-headings'
import { cn } from '@/lib/utils'

const callouts = {
  NOTE: {
    get title() {
      return msg('manual.note')
    },
    icon: Info,
  },
  TIP: {
    get title() {
      return msg('manual.tip')
    },
    icon: Lightbulb,
  },
  IMPORTANT: {
    get title() {
      return msg('manual.important')
    },
    icon: Info,
  },
  WARNING: {
    get title() {
      return msg('common.warning')
    },
    icon: TriangleAlert,
  },
}

/** 代码正文保留原始换行；复制失败显示真实原因。 */
function CodeBlock({ children }: { children: ReactNode }) {
  useLocale()
  const [copyState, setCopyState] = useState<true | Error | null>(null)
  const codeElement = isValidElement<{ className?: string; children?: string }>(children) ? children : null
  const source = String(codeElement?.props.children ?? '')
  const language = /language-([^\s]+)/.exec(codeElement?.props.className ?? '')?.[1] ?? 'text'
  if (language === 'mermaid') return <MermaidDoc source={source} />
  const isPlainText = language === 'text' || language === 'plaintext' || language === 'prompt'
  return (
    <div className="my-6 min-w-0 overflow-hidden rounded-md border bg-muted/40">
      <div className="flex items-center justify-between border-b px-4 py-1.5 text-xs text-muted-foreground">
        <span>{isPlainText ? 'prompt' : language}</span>
        <Button
          size="sm"
          variant="ghost"
          aria-label={msg('manual.copyCode')}
          onClick={async () => {
            try {
              await navigator.clipboard.writeText(source)
              setCopyState(true)
            } catch (error) {
              setCopyState(error instanceof Error ? error : new Error(String(error)))
            }
          }}
        >
          {copyState === true ? <Check /> : <Copy />}
          {copyState === true ? msg('common.copied') : msg('common.copy')}
        </Button>
      </div>
      {copyState instanceof Error && (
        <p role="alert" className="px-4 py-2 text-sm">
          {msg('common.copyFailed', { v0: copyState.message })}
        </p>
      )}
      <pre
        className={cn(
          'p-4 text-sm leading-7',
          isPlainText ? 'whitespace-pre-wrap break-words font-sans' : 'overflow-x-auto font-mono',
        )}
      >
        <code className={isPlainText ? 'font-sans' : 'font-mono'}>{source}</code>
      </pre>
    </div>
  )
}

// 保持组件身份稳定，避免片段导航重建标题节点并使大纲观察器持有失效引用。
const markdownComponents: Components = {
  h1: ({ children, id }) => (
    <h1 id={id} className="mb-8 scroll-mt-20 text-3xl font-semibold tracking-tight">
      {children}
    </h1>
  ),
  h2: ({ children, id }) => (
    <h2 id={id} className="mb-4 mt-10 scroll-mt-20 border-t pt-6 text-xl font-semibold tracking-tight">
      {children}
    </h2>
  ),
  h3: ({ children, id }) => (
    <h3 id={id} className="mb-3 mt-7 scroll-mt-20 text-base font-semibold">
      {children}
    </h3>
  ),
  h4: ({ children, id }) => (
    <h4 id={id} className="mb-3 mt-6 scroll-mt-20 font-semibold">
      {children}
    </h4>
  ),
  h5: ({ children, id }) => (
    <h5 id={id} className="mb-3 mt-6 scroll-mt-20 font-semibold">
      {children}
    </h5>
  ),
  h6: ({ children, id }) => (
    <h6 id={id} className="mb-3 mt-6 scroll-mt-20 font-semibold">
      {children}
    </h6>
  ),
  p: ({ children }) => <p className="my-4">{children}</p>,
  a: ({ children, href }) => (
    <DocsLink href={href} className="underline underline-offset-4 hover:text-muted-foreground">
      {children}
    </DocsLink>
  ),
  ul: ({ children }) => <ul className="my-4 list-disc space-y-2 pl-6">{children}</ul>,
  ol: ({ children, start }) => (
    <ol start={start} className="my-4 list-decimal space-y-2 pl-6">
      {children}
    </ol>
  ),
  table: ({ children }) => (
    <div className="my-6 overflow-x-auto rounded-md border">
      <table className="w-full text-left text-sm [&_td]:border-t [&_td]:px-4 [&_td]:py-2 [&_th]:bg-muted/50 [&_th]:px-4 [&_th]:py-2 [&_th]:font-medium">
        {children}
      </table>
    </div>
  ),
  code: ({ children }) => (
    <code className="rounded bg-muted px-1.5 py-0.5 font-mono text-[0.9em]">{children}</code>
  ),
  pre: ({ children }) => <CodeBlock>{children}</CodeBlock>,
  blockquote: ({ children, node }) => {
    const kind = node?.properties['data-callout'] as keyof typeof callouts | undefined
    const config = kind && callouts[kind]
    if (!config)
      return <blockquote className="my-6 border-l-2 pl-4 text-muted-foreground">{children}</blockquote>
    const Icon = config.icon
    return (
      <blockquote
        data-callout={kind}
        className={cn(
          'my-6 rounded-r-md border-l-2 bg-muted/40 px-4 py-2',
          kind === 'WARNING' && 'border-destructive',
        )}
      >
        <div className="flex items-center gap-2 font-semibold">
          <Icon className="size-4" />
          {config.title}
        </div>
        {children}
      </blockquote>
    )
  },
  img: ({ src, alt }) => <img src={src} alt={alt} loading="lazy" className="my-6 max-w-full rounded-md" />,
  hr: () => <hr className="my-8" />,
}

export function MarkdownDoc({ source }: { source: string }) {
  return (
    <div className="manual-markdown min-w-0 break-words text-sm leading-7 text-foreground">
      <ReactMarkdown
        remarkPlugins={[remarkGfm, remarkHeadingIds, remarkCallouts]}
        components={markdownComponents}
      >
        {source}
      </ReactMarkdown>
    </div>
  )
}
