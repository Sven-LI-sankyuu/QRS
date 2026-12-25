import { msg, useLocale } from '@/lib/i18n'
/** 全书索引按目录分卷；输入关键词后按需解析正文，并共享逐章缓存。 */
import { useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { Link } from '@tanstack/react-router'
import { Search } from 'lucide-react'
import { Input } from '@/components/ui/input'
import { chaptersFor, chapterQuery } from '@/lib/docs-loader'
import { parseSections } from '@/lib/docs-headings'
import { cn } from '@/lib/utils'

export function DocsIndex({ slug, onSelect }: { slug: string; onSelect?: () => void }) {
  const locale = useLocale()
  const chapters = chaptersFor(locale)
  const volumes = [...new Set(chapters.map((chapter) => chapter.volume))]
  const [search, setSearch] = useState('')
  const client = useQueryClient()
  const keyword = search.trim().toLocaleLowerCase()
  const index = useQuery({
    queryKey: ['manual-fulltext-index', locale],
    queryFn: () =>
      Promise.all(
        chapters.map(async (chapter) => ({
          ...chapter,
          sections: parseSections(await client.fetchQuery(chapterQuery(chapter.slug, locale))),
        })),
      ),
    enabled: Boolean(keyword),
    staleTime: Infinity,
    retry: false,
  })
  const results = chapters.flatMap((chapter) => {
    const matchTitle = chapter.title.toLocaleLowerCase().includes(keyword)
    const sections =
      index.data
        ?.find((item) => item.slug === chapter.slug)
        ?.sections.filter((section) =>
          `${section.title}\n${section.text}`.toLocaleLowerCase().includes(keyword),
        ) ?? []
    return matchTitle || sections.length ? [{ chapter, matchTitle, sections }] : []
  })
  return (
    <nav aria-label={msg('manual.manualIndex')} className="space-y-6 text-sm">
      <div className="relative">
        <Search className="pointer-events-none absolute left-2.5 top-2.5 size-4 text-muted-foreground" />
        <Input
          aria-label={msg('manual.searchManual')}
          placeholder={msg('manual.searchManual')}
          value={search}
          onChange={(event) => setSearch(event.target.value)}
          className="pl-9"
          type="search"
        />
      </div>
      {keyword ? (
        <div aria-live="polite" className="space-y-4">
          {index.isPending && <p role="status">{msg('manual.searching')}</p>}
          {index.error && <p role="alert">{msg('manual.searchFailed', { v0: index.error.message })}</p>}
          {index.isSuccess && !results.length && (
            <p className="text-muted-foreground">{msg('manual.noResults')}</p>
          )}
          {results.map(({ chapter, matchTitle, sections }) => (
            <div key={chapter.slug} className="space-y-1">
              <Link
                to="/docs/$slug"
                params={{ slug: chapter.slug }}
                onClick={onSelect}
                className={cn(
                  'block rounded-md px-2 py-1.5 leading-6',
                  matchTitle ? 'font-medium' : 'text-muted-foreground',
                )}
              >
                {chapter.title}
              </Link>
              {sections.map((section) => (
                <Link
                  key={section.id}
                  to="/docs/$slug"
                  params={{ slug: chapter.slug }}
                  hash={section.id}
                  hashScrollIntoView={false}
                  onClick={onSelect}
                  className="block rounded-md px-2 py-1.5 pl-4 leading-6 hover:bg-accent"
                >
                  <span className="block">{section.title}</span>
                  {section.text.toLocaleLowerCase().includes(keyword) && (
                    <span className="mt-1 block break-words text-xs leading-5 text-muted-foreground">
                      {excerpt(section.text, keyword)}
                    </span>
                  )}
                </Link>
              ))}
            </div>
          ))}
        </div>
      ) : (
        volumes.map((volume) => (
          <section
            key={volume ?? 'prologue'}
            aria-label={volume ?? msg('manual.introduction')}
            className="space-y-3"
          >
            {volume && (
              <h2 className="cursor-default select-none border-b pb-2 text-[11px] font-semibold tracking-wide text-muted-foreground">
                {volume}
              </h2>
            )}
            <div className={cn('space-y-1', volume && 'border-l pl-3')}>
              {chapters
                .filter((chapter) => chapter.volume === volume)
                .map((chapter) => (
                  <Link
                    key={chapter.slug}
                    to="/docs/$slug"
                    params={{ slug: chapter.slug }}
                    aria-current={slug === chapter.slug ? 'page' : undefined}
                    onClick={onSelect}
                    className={cn(
                      'relative block rounded-md px-3 py-2 leading-6 transition-colors outline-none focus-visible:ring-2 focus-visible:ring-ring',
                      slug === chapter.slug
                        ? 'bg-accent font-medium text-accent-foreground'
                        : 'text-foreground/75 hover:bg-accent hover:text-accent-foreground',
                      volume &&
                        slug === chapter.slug &&
                        'before:absolute before:-left-[13px] before:inset-y-2 before:w-0.5 before:bg-foreground',
                    )}
                  >
                    {chapter.title}
                  </Link>
                ))}
            </div>
          </section>
        ))
      )}
    </nav>
  )
}

/** 在正文命中位置两侧保留短上下文，帮助读者判断结果。 */
function excerpt(text: string, keyword: string): string {
  const normalized = text.replace(/\s+/g, ' ')
  const position = normalized.toLocaleLowerCase().indexOf(keyword)
  const start = Math.max(0, position - 24)
  const end = Math.min(normalized.length, position + keyword.length + 56)
  return `${start > 0 ? '…' : ''}${normalized.slice(start, end)}${end < normalized.length ? '…' : ''}`
}
