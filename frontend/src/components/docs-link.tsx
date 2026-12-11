/** Markdown 链接沿用站内路由，文件名引用映射到手册 slug。 */
import { useContext, type AnchorHTMLAttributes } from 'react'
import { Link, useRouter } from '@tanstack/react-router'
import { chapters } from '@/lib/docs-loader'
import { DocsModeContext } from '@/lib/docs-mode'

export function DocsLink({ href, children, onClick, ...props }: AnchorHTMLAttributes<HTMLAnchorElement>) {
  const mode = useContext(DocsModeContext)
  const router = useRouter()
  if (!href) return <a {...props}>{children}</a>
  const url = new URL(href, window.location.href)
  if (url.origin !== window.location.origin || !/^https?:$/.test(url.protocol)) {
    return (
      <a {...props} href={href} target="_blank" rel="noreferrer">
        {children}
      </a>
    )
  }
  const filename = decodeURIComponent(url.pathname.split('/').at(-1) ?? '')
  const chapter = filename.endsWith('.md') && chapters.find((item) => `${item.slug}.md` === filename)
  if (filename.endsWith('.md') && !chapter) {
    const path = new URL(href, 'https://repository.invalid/docs/manual/').pathname.replace(/^\//, '')
    return (
      <a {...props} href={`https://github.com/Sven-LI-sankyuu/QRS/blob/main/${path}${url.hash}`} target="_blank" rel="noreferrer">
        {children}
      </a>
    )
  }
  const basepath = router.options.basepath?.replace(/\/$/, '') ?? ''
  const pathname = basepath && (url.pathname === basepath || url.pathname.startsWith(`${basepath}/`))
    ? url.pathname.slice(basepath.length) || '/'
    : url.pathname
  if (mode === 'static' && !chapter && !/^\/docs(?:\/|$)/.test(pathname) && !href.startsWith('#')) {
    return <span className="inline rounded border px-1.5 py-0.5 text-[0.95em]">{children}</span>
  }
  return (
    <Link
      {...props}
      to={chapter ? '/docs/$slug' : pathname}
      params={chapter ? { slug: chapter.slug } : undefined}
      search={Object.fromEntries(url.searchParams)}
      hash={decodeURIComponent(url.hash.slice(1))}
      hashScrollIntoView={url.pathname.startsWith('/docs') || chapter ? false : { behavior: 'smooth' }}
      onClick={(event) => {
        onClick?.(event)
        if (
          !event.defaultPrevented &&
          !event.metaKey &&
          !event.ctrlKey &&
          !event.shiftKey &&
          !event.altKey &&
          url.pathname === window.location.pathname &&
          url.hash
        ) {
          document
            .getElementById(decodeURIComponent(url.hash.slice(1)))
            ?.scrollIntoView({ behavior: 'smooth' })
        }
      }}
    >
      {children}
    </Link>
  )
}
