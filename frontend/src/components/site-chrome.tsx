import { msg, useLocale } from '@/lib/i18n'
import { LanguageSelect } from '@/components/language-select'
/** 静态官网与手册的公共导航及许可归属；仅使用本地路由和主题。 */
import { useState, type ReactNode } from 'react'
import { Link } from '@tanstack/react-router'
import { BookOpen, ExternalLink } from 'lucide-react'
import { QrsMark } from '@/components/icons'
import { ThemeModeToggle } from '@/components/themes/theme-mode-toggle'
import { cn } from '@/lib/utils'

const repository = 'https://github.com/Sven-LI-sankyuu/QRS'
const siteVisitCounterHref = 'https://count.getloli.com/'
const siteVisitCounterSrc =
  'https://count.getloli.com/@Sven-LI-sankyuu-qrs-site?name=Sven-LI-sankyuu-qrs-site&theme=moebooru&padding=7&offset=0&align=top&scale=1&pixelated=1&darkmode=auto'

export function StaticSiteHeader({
  active = 'home',
  centerNav,
  wide = false,
}: {
  active?: 'home' | 'docs'
  centerNav?: ReactNode
  wide?: boolean
}) {
  useLocale()
  const brand = (
    <>
      <span className="flex size-6 items-center justify-center rounded-md bg-primary text-primary-foreground">
        <QrsMark className="size-4" />
      </span>
      <span className="font-semibold tracking-tight">QRS</span>
    </>
  )

  return (
    <header className="sticky top-0 z-30 h-topbar border-b bg-background/85 backdrop-blur-md">
      <div
        className={cn(
          'mx-auto flex h-full w-full items-center justify-between px-4 sm:px-6 lg:px-10',
          wide ? 'max-w-7xl' : 'max-w-6xl',
        )}
      >
        {active === 'home' ? (
          <button
            type="button"
            onClick={() => window.scrollTo({ top: 0, behavior: 'smooth' })}
            aria-label={msg('brand.backToTop')}
            className="inline-flex items-center gap-2.5 text-foreground transition-opacity hover:opacity-80"
          >
            {brand}
          </button>
        ) : (
          <Link
            to="/"
            aria-label={msg('common.backToHome')}
            className="inline-flex items-center gap-2.5 text-foreground transition-opacity hover:opacity-80"
          >
            {brand}
          </Link>
        )}

        {centerNav}

        <nav aria-label={msg('brand.siteNavigation')} className="flex items-center gap-1.5 sm:gap-2.5">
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
            <BookOpen aria-hidden className="size-4 min-[410px]:hidden" />
            <span className="max-[410px]:sr-only">{msg('terms.documentation')}</span>
          </Link>
          <a
            href={repository}
            target="_blank"
            rel="noreferrer"
            aria-label={msg('brand.githubRepository')}
            className="inline-flex items-center gap-1 rounded-md px-2.5 py-1.5 font-mono text-xs text-muted-foreground transition-colors hover:bg-accent/60 hover:text-foreground"
          >
            <span className="hidden sm:inline">GitHub</span>
            <ExternalLink className="size-3.5 sm:size-3" />
          </a>
          <LanguageSelect compact brand />
          <ThemeModeToggle compact />
        </nav>
      </div>
    </header>
  )
}

export function SiteFooter({ showCounter = false }: { showCounter?: boolean }) {
  const locale = useLocale()
  const [counterFailed, setCounterFailed] = useState(false)
  const linkClass = 'transition-colors hover:text-foreground hover:underline underline-offset-4'
  const readmeLink =
    locale === 'ja-JP'
      ? { file: 'docs/readme/README.ja.md', label: '日本語 README' }
      : locale === 'ko-KR'
        ? { file: 'docs/readme/README.ko.md', label: '한국어 README' }
        : locale === 'en-US'
          ? { file: 'README.md', label: '中文 README' }
          : { file: 'docs/readme/README.en.md', label: 'English README' }
  return (
    <footer className="border-t bg-background">
      <div className="mx-auto max-w-6xl space-y-2.5 px-6 py-8 text-center text-xs leading-6 text-muted-foreground lg:px-10">
        <p>{msg('brand.forAcademicDiscussionOnlyViewsDoNot')}</p>
        <p className="flex flex-wrap items-center justify-center gap-x-2.5 gap-y-1 text-[11px]">
          <a href={`${repository}/blob/main/LICENSE`} target="_blank" rel="noreferrer" className={linkClass}>
            AGPL-3.0-only
          </a>
          <span aria-hidden="true" className="text-border">
            ·
          </span>
          <a
            href={`${repository}/blob/main/COMMERCIAL.md`}
            target="_blank"
            rel="noreferrer"
            className={linkClass}
          >
            {msg('brand.commercialLicense')}
          </a>
          <span aria-hidden="true" className="text-border">
            ·
          </span>
          <a
            href={`${repository}/blob/main/THIRD_PARTY_NOTICES.md`}
            target="_blank"
            rel="noreferrer"
            className={linkClass}
          >
            {msg('brand.credits')}
          </a>
          <span aria-hidden="true" className="text-border">
            ·
          </span>
          <a href="https://www.tradingview.com/" target="_blank" rel="noreferrer" className={linkClass}>
            TradingView Lightweight Charts
          </a>
          <span aria-hidden="true" className="text-border">
            ·
          </span>
          <a
            href={`${repository}/blob/main/${readmeLink.file}`}
            target="_blank"
            rel="noreferrer"
            className={linkClass}
          >
            {readmeLink.label}
          </a>
          <span aria-hidden="true" className="text-border">
            ·
          </span>
          <a href={`${import.meta.env.BASE_URL}llms.txt`} className={linkClass}>
            llms.txt
          </a>
          <span aria-hidden="true" className="text-border">
            ·
          </span>
          <span>{msg('brand.earlyPreviewContributionsWelcome')}</span>
        </p>
        {showCounter && !counterFailed && (
          <div className="flex justify-center pt-1">
            <a href={siteVisitCounterHref} target="_blank" rel="noreferrer" className="inline-flex">
              <img
                src={siteVisitCounterSrc}
                alt="QRS site visits"
                className="h-auto max-h-9 max-w-full object-contain"
                loading="lazy"
                onError={() => {
                  setCounterFailed(true)
                }}
              />
            </a>
          </div>
        )}
      </div>
    </footer>
  )
}
