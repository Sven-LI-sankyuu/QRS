/** 静态官网与手册的公共导航及许可归属；仅使用本地路由和主题。 */
import type { ReactNode } from 'react'
import { Link } from '@tanstack/react-router'
import { ExternalLink } from 'lucide-react'
import { QrsMark } from '@/components/icons'
import { ThemeModeToggle } from '@/components/themes/theme-mode-toggle'
import { cn } from '@/lib/utils'

const repository = 'https://github.com/Sven-LI-sankyuu/QRS'

export function StaticSiteHeader({
  active = 'home',
  centerNav,
  wide = false,
}: {
  active?: 'home' | 'docs'
  centerNav?: ReactNode
  wide?: boolean
}) {
  const brand = (
    <>
      <span className="flex size-7 items-center justify-center rounded-md bg-primary text-primary-foreground">
        <QrsMark className="size-4" />
      </span>
      <span className="font-semibold tracking-tight">QRS</span>
    </>
  )

  return (
    <header className="sticky top-0 z-30 border-b bg-background/85 backdrop-blur-md">
      <div
        className={cn(
          'mx-auto flex h-14 w-full items-center justify-between px-4 sm:px-6 lg:px-10',
          wide ? 'max-w-7xl' : 'max-w-6xl',
        )}
      >
        {active === 'home' ? (
          <button
            type="button"
            onClick={() => window.scrollTo({ top: 0, behavior: 'smooth' })}
            aria-label="返回官网顶部"
            className="inline-flex items-center gap-2.5 text-foreground transition-opacity hover:opacity-80"
          >
            {brand}
          </button>
        ) : (
          <Link
            to="/"
            aria-label="返回官网首页"
            className="inline-flex items-center gap-2.5 text-foreground transition-opacity hover:opacity-80"
          >
            {brand}
          </Link>
        )}

        {centerNav}

        <nav aria-label="官网导航" className="flex items-center gap-1.5 sm:gap-2.5">
          <Link
            to="/docs/$slug"
            params={{ slug: 'tldr' }}
            className={cn(
              'rounded-md px-2.5 py-1.5 text-xs transition-colors',
              active === 'docs'
                ? 'bg-accent font-medium text-foreground'
                : 'text-muted-foreground hover:bg-accent/60 hover:text-foreground',
            )}
          >
            文档
          </Link>
          <a
            href={repository}
            target="_blank"
            rel="noreferrer"
            aria-label="GitHub 仓库"
            className="inline-flex items-center gap-1 rounded-md px-2.5 py-1.5 font-mono text-xs text-muted-foreground transition-colors hover:bg-accent/60 hover:text-foreground"
          >
            <span className="hidden sm:inline">GitHub</span>
            <ExternalLink className="size-3.5 sm:size-3" />
          </a>
          <ThemeModeToggle />
        </nav>
      </div>
    </header>
  )
}

export function SiteFooter() {
  const linkClass =
    'transition-colors hover:text-foreground hover:underline underline-offset-4'
  return (
    <footer className="border-t bg-background">
      <div className="mx-auto max-w-6xl space-y-2.5 px-6 py-8 text-center text-xs leading-6 text-muted-foreground lg:px-10">
        <p>仅供学术交流使用，不代表任何组织、机构或个人的观点和看法，不构成投资或法律建议。</p>
        <p className="flex flex-wrap items-center justify-center gap-x-2.5 gap-y-1 text-[11px]">
          <a href={`${repository}/blob/main/LICENSE`} target="_blank" rel="noreferrer" className={linkClass}>
            AGPL-3.0-only
          </a>
          <span aria-hidden="true" className="text-border">·</span>
          <a href={`${repository}/blob/main/COMMERCIAL.md`} target="_blank" rel="noreferrer" className={linkClass}>
            商业授权
          </a>
          <span aria-hidden="true" className="text-border">·</span>
          <a href={`${repository}/blob/main/THIRD_PARTY_NOTICES.md`} target="_blank" rel="noreferrer" className={linkClass}>
            第三方致谢
          </a>
          <span aria-hidden="true" className="text-border">·</span>
          <a href="https://www.tradingview.com/" target="_blank" rel="noreferrer" className={linkClass}>
            TradingView Lightweight Charts
          </a>
          <span aria-hidden="true" className="text-border">·</span>
          <a href={`${repository}/blob/main/README.en.md`} target="_blank" rel="noreferrer" className={linkClass}>
            English README
          </a>
          <span aria-hidden="true" className="text-border">·</span>
          <a href={`${import.meta.env.BASE_URL}llms.txt`} className={linkClass}>
            llms.txt
          </a>
          <span aria-hidden="true" className="text-border">·</span>
          <span>早期预览版 · 欢迎共创</span>
        </p>
      </div>
    </footer>
  )
}
