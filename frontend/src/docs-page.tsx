import { msg, useLocale } from '@/lib/i18n'
/** 三栏手册阅读器：目录检索、逐章正文、连续阅读及滚动跟随大纲。 */
import { useEffect, useMemo, useRef, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Link, useNavigate, useParams, useRouterState } from '@tanstack/react-router'
import { ArrowLeft, ArrowRight, ArrowUp, List } from 'lucide-react'
import { PageHeader } from '@/components/domain'
import { Button } from '@/components/ui/button'
import { Sheet, SheetContent, SheetHeader, SheetTitle } from '@/components/ui/sheet'
import { DocsIndex } from '@/components/docs-index'
import { MarkdownDoc } from '@/components/markdown-doc'
import { chaptersFor, chapterLanguage, chapterQuery, type ManualChapter } from '@/lib/docs-loader'
import { parseHeadings, type DocHeading } from '@/lib/docs-headings'
import { cn } from '@/lib/utils'
import { DocsModeContext, type DocsMode } from '@/lib/docs-mode'
import { SiteFooter, StaticSiteHeader } from '@/components/site-chrome'

/** 内容异步挂载后恢复片段位置；无片段的章节从正文顶部开始。 */
function useDocAnchor(source: string | undefined, slug: string, language: string) {
  const navigate = useNavigate()
  const last = useRef<{ slug: string; language: string; hash: string; source: string } | null>(null)
  const hash = useRouterState({ select: (state) => state.location.hash })
  useEffect(() => {
    if (source === undefined) return
    const previous = last.current
    last.current = { slug, language, hash, source }
    // 译本用本地标题生成锚点。只有同章切换且原定位有效时才重写地址。
    if (hash && previous?.slug === slug && previous.hash === hash && previous.language !== language) {
      const index = parseHeadings(previous.source).findIndex((h) => h.id === decodeURIComponent(hash))
      const next = parseHeadings(source)[index]
      if (next && next.id !== decodeURIComponent(hash)) {
        void navigate({ to: '/docs/$slug', params: { slug }, search: true, hash: next.id,
          replace: true, resetScroll: false, hashScrollIntoView: false })
        return
      }
    }
    const frame = requestAnimationFrame(() => {
      if (hash) document.getElementById(decodeURIComponent(hash))?.scrollIntoView({ behavior: 'smooth' })
      else window.scrollTo({ top: 0, behavior: 'instant' })
    })
    return () => cancelAnimationFrame(frame)
  }, [source, slug, hash, language, navigate])
}

/** 观察标题穿过顶栏下方的位置，选取当前阅读段落并随正文更换清理观察器。 */
function PageOutline({
  headings,
  slug,
  onSelect,
}: {
  headings: DocHeading[]
  slug: string
  onSelect?: () => void
}) {
  useLocale()
  const [active, setActive] = useState('')
  useEffect(() => {
    const elements = headings
      .map((heading) => document.getElementById(heading.id))
      .filter((node) => node !== null)
    if (!elements.length) return
    const offset = parseFloat(getComputedStyle(elements[0]).scrollMarginTop)
    const update = () => {
      const passed = elements.filter((element) => element.getBoundingClientRect().top <= offset + 20)
      setActive((passed.at(-1) ?? elements[0])?.id ?? '')
    }
    let frame = 0
    const scheduleUpdate = () => {
      cancelAnimationFrame(frame)
      frame = requestAnimationFrame(update)
    }
    const observer = new IntersectionObserver(scheduleUpdate, { rootMargin: `-${offset}px 0px -50% 0px` })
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
    <nav aria-label={msg('manual.onThisPage')} className="space-y-3 text-sm">
      <h2 className="font-medium">{msg('manual.onThisPage')}</h2>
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
            onClick={() => {
              onSelect?.()
              document.getElementById(heading.id)?.scrollIntoView({ behavior: 'smooth' })
            }}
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
  useLocale()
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
        {previous ? msg('manual.previousChapter') : msg('manual.nextChapter')}
      </span>
      <span className="text-sm font-medium leading-6">{chapter.title}</span>
    </Link>
  )
}

export function DocsPage() {
  const { slug } = useParams({ from: '/docs/$slug' })
  return <DocsView slug={slug} mode="workspace" />
}

export function StaticDocsPage() {
  const { slug } = useParams({ from: '/docs/$slug' })
  return <DocsView slug={slug} mode="static" />
}

/** 工作区与静态站共用正文、检索和大纲，外层导航按入口装配。 */
export function DocsView({ slug, mode }: { slug: string; mode: DocsMode }) {
  const localeChoice = useLocale()
  const chapters = chaptersFor(localeChoice)
  const chapterIndex = chapters.findIndex((chapter) => chapter.slug === slug)
  const chapter = chapters[chapterIndex]
  const language = chapterLanguage(slug, localeChoice)
  const document = useQuery(chapterQuery(slug, localeChoice))
  const headings = useMemo(
    () => parseHeadings(document.data ?? '').filter((heading) => [2, 3].includes(heading.depth)),
    [document.data],
  )
  const [drawer, setDrawer] = useState<'index' | 'outline' | null>(null)
  useDocAnchor(document.data, slug, language)
  useEffect(() => {
    globalThis.document.title = msg('manual.qrsDocumentation', {
      v0: chapter?.title ?? msg('manual.chapterNotFound'),
    })
  }, [localeChoice, chapter?.title])
  const mobileNavigation = (
    <Sheet
      open={drawer !== null}
      onOpenChange={(open) => {
        if (!open) setDrawer(null)
      }}
    >
      <div className="flex gap-2">
        <Button variant="outline" size="sm" className="md:hidden" onClick={() => setDrawer('index')}>
          <List />
          {msg('manual.contents')}
        </Button>
        <Button variant="outline" size="sm" className="xl:hidden" onClick={() => setDrawer('outline')}>
          <List />
          {msg('manual.onThisPage')}
        </Button>
      </div>
      <SheetContent
        side={drawer === 'outline' ? 'right' : 'left'}
        aria-describedby={undefined}
        className="w-[min(320px,90vw)]"
      >
        <SheetHeader>
          <SheetTitle>
            {drawer === 'outline' ? msg('manual.onThisPage') : msg('manual.manualContents')}
          </SheetTitle>
        </SheetHeader>
        <div className="overflow-y-auto px-4 pb-6">
          {drawer === 'outline' ? (
            <PageOutline headings={headings} slug={slug} onSelect={() => setDrawer(null)} />
          ) : (
            <DocsIndex slug={slug} onSelect={() => setDrawer(null)} />
          )}
        </div>
      </SheetContent>
    </Sheet>
  )
  return (
    <DocsModeContext.Provider value={mode}>
      {mode === 'static' && <StaticSiteHeader active="docs" wide />}
      <main
        className={
          mode === 'static'
            ? 'mx-auto flex w-full max-w-7xl flex-col gap-6 px-4 py-6 sm:px-6 md:py-8 lg:px-10'
            : 'flex min-w-0 flex-col gap-6'
        }
      >
        {mode === 'workspace' ? (
          <PageHeader
            title={msg('terms.documentation')}
            breadcrumbs={[
              { label: msg('terms.documentation'), href: '/docs' },
              { label: chapter?.title ?? msg('manual.chapterNotFound') },
            ]}
            actions={mobileNavigation}
          />
        ) : (
          <div className="flex flex-wrap items-center justify-between gap-3 border-b pb-3 text-sm xl:hidden">
            <span className="text-xs text-muted-foreground">
              {chapter?.volume ?? msg('manual.introduction')} ·{' '}
              {chapter?.title ?? msg('manual.chapterNotFound')}
            </span>
            {mobileNavigation}
          </div>
        )}
        <div className="grid min-w-0 items-start gap-8 md:grid-cols-[220px_minmax(0,1fr)] xl:grid-cols-[220px_minmax(0,1fr)_200px]">
          <aside className="sticky top-16 hidden max-h-[calc(100svh-6rem)] overflow-y-auto pr-2 md:block">
            <DocsIndex slug={slug} />
          </aside>
          <div className="mx-auto w-full min-w-0 max-w-3xl">
            {document.error && (
              <p role="alert">{msg('manual.manualFailedToLoad', { v0: document.error.message })}</p>
            )}
            {document.isPending && <p role="status">{msg('manual.loadingChapter')}</p>}
            {document.data !== undefined && (
              <>
                {mode === 'static' && (
                  <div className="mb-3 hidden font-mono text-xs tracking-wide text-muted-foreground xl:block">
                    {chapter?.volume ?? msg('manual.introduction')}
                  </div>
                )}
                <article key={slug} aria-label={chapter?.title}>
                  <div lang={language}>
                    {language !== localeChoice && localeChoice !== 'zh-Hans' && (
                      <span className="text-xs text-muted-foreground">
                        {language === 'en-US' ? 'English' : msg('common.originalInChinese')}
                      </span>
                    )}
                    <MarkdownDoc source={document.data} />
                  </div>
                </article>
                <nav
                  aria-label={msg('manual.continueReading')}
                  className="mt-12 grid grid-cols-2 gap-4 border-t pt-6"
                >
                  {chapterIndex > 0 ? <ChapterLink chapter={chapters[chapterIndex - 1]} previous /> : <div />}
                  {chapterIndex < chapters.length - 1 && <ChapterLink chapter={chapters[chapterIndex + 1]} />}
                </nav>
                <div className="mt-6 flex justify-end">
                  <Button
                    variant="ghost"
                    size="sm"
                    onClick={() => window.scrollTo({ top: 0, behavior: 'smooth' })}
                  >
                    <ArrowUp />
                    {msg('manual.backToTop')}
                  </Button>
                </div>
              </>
            )}
          </div>
          <aside className="sticky top-16 hidden max-h-[calc(100svh-6rem)] overflow-y-auto xl:block">
            <PageOutline headings={headings} slug={slug} />
          </aside>
        </div>
      </main>
      {mode === 'static' && <SiteFooter showCounter />}
    </DocsModeContext.Provider>
  )
}
