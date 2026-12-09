/** 三栏手册阅读器：目录检索、逐章正文、连续阅读及滚动跟随大纲。 */
import { useEffect, useMemo, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Link, useParams, useRouterState } from '@tanstack/react-router'
import { ArrowLeft, ArrowRight, List } from 'lucide-react'
import { PageHeader } from '@/components/domain'
import { Button } from '@/components/ui/button'
import { Sheet, SheetContent, SheetHeader, SheetTitle, SheetTrigger } from '@/components/ui/sheet'
import { DocsIndex } from '@/components/docs-index'
import { MarkdownDoc } from '@/components/markdown-doc'
import { chapters, chapterQuery, type ManualChapter } from '@/lib/docs-loader'
import { parseHeadings, type DocHeading } from '@/lib/docs-headings'
import { cn } from '@/lib/utils'

/** 内容异步挂载后恢复片段位置；无片段的章节从正文顶部开始。 */
function useDocAnchor(source: string | undefined, slug: string) {
  const hash = useRouterState({ select: (state) => state.location.hash })
  useEffect(() => {
    if (source === undefined) return
    const frame = requestAnimationFrame(() => {
      if (hash) document.getElementById(decodeURIComponent(hash))?.scrollIntoView({ behavior: 'smooth' })
      else window.scrollTo({ top: 0, behavior: 'instant' })
    })
    return () => cancelAnimationFrame(frame)
  }, [source, slug, hash])
}

/** 观察标题穿过顶栏下方的位置，选取当前阅读段落并随正文更换清理观察器。 */
function PageOutline({ headings, slug }: { headings: DocHeading[]; slug: string }) {
  const [active, setActive] = useState('')
  useEffect(() => {
    const elements = headings
      .map((heading) => document.getElementById(heading.id))
      .filter((node) => node !== null)
    const update = () => {
      const passed = elements.filter((element) => element.getBoundingClientRect().top <= 100)
      setActive((passed.at(-1) ?? elements[0])?.id ?? '')
    }
    let frame = 0
    const scheduleUpdate = () => {
      cancelAnimationFrame(frame)
      frame = requestAnimationFrame(update)
    }
    const observer = new IntersectionObserver(scheduleUpdate, { rootMargin: '-80px 0px -50% 0px' })
    elements.forEach((element) => observer.observe(element))
    // 平滑滚动可停在观察区边界内，逐帧合并滚动回调保证最后一帧也更新高亮。
    window.addEventListener('scroll', scheduleUpdate, { passive: true })
    scheduleUpdate()
    return () => {
      cancelAnimationFrame(frame)
      window.removeEventListener('scroll', scheduleUpdate)
      observer.disconnect()
    }
  }, [headings])
  return (
    <nav aria-label="本页大纲" className="space-y-3 text-sm">
      <h2 className="font-medium">本页大纲</h2>
      <div className="space-y-1 border-l">
        {headings.map((heading) => (
          <Link
            key={heading.id}
            to="/docs/$slug"
            params={{ slug }}
            hash={heading.id}
            hashScrollIntoView={false}
            activeOptions={{ includeHash: true }}
            data-heading-active={active === heading.id}
            onClick={() => document.getElementById(heading.id)?.scrollIntoView({ behavior: 'smooth' })}
            className={cn(
              '-ml-px block border-l px-3 py-1 leading-6',
              heading.depth === 3 && 'pl-6',
              active === heading.id
                ? 'border-foreground font-medium'
                : 'border-transparent text-muted-foreground hover:text-foreground',
            )}
          >
            {heading.title}
          </Link>
        ))}
      </div>
    </nav>
  )
}

function ChapterLink({ chapter, previous }: { chapter: ManualChapter; previous?: boolean }) {
  const Icon = previous ? ArrowLeft : ArrowRight
  return (
    <Link
      to="/docs/$slug"
      params={{ slug: chapter.slug }}
      className={cn(
        'flex min-w-0 flex-col gap-2 rounded-md border p-4 hover:bg-accent',
        !previous && 'text-right',
      )}
    >
      <span
        className={cn(
          'flex items-center gap-2 text-xs text-muted-foreground',
          !previous && 'flex-row-reverse',
        )}
      >
        <Icon className="size-3.5" />
        {previous ? '上一章' : '下一章'}
      </span>
      <span className="text-sm font-medium leading-6">{chapter.title}</span>
    </Link>
  )
}

export function DocsPage() {
  const { slug } = useParams({ from: '/docs/$slug' })
  const chapterIndex = chapters.findIndex((chapter) => chapter.slug === slug)
  const chapter = chapters[chapterIndex]
  const document = useQuery(chapterQuery(slug))
  const headings = useMemo(
    () => parseHeadings(document.data ?? '').filter((heading) => [2, 3].includes(heading.depth)),
    [document.data],
  )
  const [open, setOpen] = useState(false)
  useDocAnchor(document.data, slug)
  return (
    <>
      <PageHeader
        title="文档"
        breadcrumbs={[
          { label: '文档', href: '/docs' },
          ...(chapter?.volume ? [{ label: chapter.volume }] : []),
          { label: chapter?.title ?? '章节不存在' },
        ]}
        actions={
          <Sheet open={open} onOpenChange={setOpen}>
            <SheetTrigger render={<Button variant="outline" size="sm" className="md:hidden" />}>
              <List />
              目录
            </SheetTrigger>
            <SheetContent side="left" aria-describedby={undefined} className="w-[min(320px,90vw)]">
              <SheetHeader>
                <SheetTitle>文档目录</SheetTitle>
              </SheetHeader>
              <div className="overflow-y-auto px-4 pb-6">
                <DocsIndex slug={slug} onSelect={() => setOpen(false)} />
              </div>
            </SheetContent>
          </Sheet>
        }
      />
      <div className="grid min-w-0 items-start gap-8 md:grid-cols-[220px_minmax(0,1fr)] xl:grid-cols-[220px_minmax(0,1fr)_200px]">
        <aside className="sticky top-20 hidden max-h-[calc(100svh-7rem)] overflow-y-auto pr-2 md:block">
          <DocsIndex slug={slug} />
        </aside>
        <div className="mx-auto w-full min-w-0 max-w-3xl">
          {document.error && <p role="alert">手册加载失败：{document.error.message}</p>}
          {document.isPending && <p role="status">正在加载章节…</p>}
          {document.data !== undefined && (
            <>
              <article key={slug} aria-label={chapter?.title}>
                <MarkdownDoc source={document.data} />
              </article>
              <nav aria-label="连续阅读" className="mt-12 grid grid-cols-2 gap-4 border-t pt-6">
                {chapterIndex > 0 ? <ChapterLink chapter={chapters[chapterIndex - 1]} previous /> : <div />}
                {chapterIndex < chapters.length - 1 && <ChapterLink chapter={chapters[chapterIndex + 1]} />}
              </nav>
            </>
          )}
        </div>
        <aside className="sticky top-20 hidden max-h-[calc(100svh-7rem)] overflow-y-auto xl:block">
          <PageOutline headings={headings} slug={slug} />
        </aside>
      </div>
    </>
  )
}
