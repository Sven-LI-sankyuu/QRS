import { applyLinkedLanguage, bindLanguageAddress, msg } from '@/lib/i18n'
/** 静态站只注册官网和手册，不读取主应用的运行时权限配置。 */
import {
  Link,
  Outlet,
  createRootRoute,
  createRoute,
  createRouter,
  lazyRouteComponent,
  redirect,
  retainSearchParams,
} from '@tanstack/react-router'
import { RouteError, RoutePending } from '@/components/route-feedback'

const rootRoute = createRootRoute({
  component: Outlet,
  validateSearch: (search): { lang?: string } =>
    typeof search.lang === 'string' ? { lang: search.lang } : {},
  search: { middlewares: [retainSearchParams(['lang'])] },
  beforeLoad: ({ search }) => applyLinkedLanguage(search.lang),
  notFoundComponent: () => (
    <main className="mx-auto max-w-3xl space-y-6 p-8">
      <h1 className="text-2xl font-semibold">{msg('common.pageNotFound')}</h1>
      <Link to="/">{msg('common.backToHome')}</Link>
    </main>
  ),
})
const home = createRoute({
  getParentRoute: () => rootRoute,
  path: '/',
  component: lazyRouteComponent(() => import('@/pages-home'), 'PagesHome'),
})
const english = createRoute({
  getParentRoute: () => rootRoute,
  path: '/en',
  beforeLoad: () => {
    throw redirect({ to: '/', search: { lang: 'en-US' }, replace: true })
  },
})
const docsIndex = createRoute({
  getParentRoute: () => rootRoute,
  path: '/docs',
  beforeLoad: () => {
    throw redirect({ to: '/docs/$slug', params: { slug: 'tldr' }, replace: true })
  },
})
const docsChapter = createRoute({
  getParentRoute: () => rootRoute,
  path: '/docs/$slug',
  component: lazyRouteComponent(() => import('@/docs-page'), 'StaticDocsPage'),
})

export const pagesRouter = createRouter({
  routeTree: rootRoute.addChildren([home, english, docsIndex, docsChapter]),
  basepath: import.meta.env.BASE_URL,
  defaultPendingComponent: RoutePending,
  defaultErrorComponent: RouteError,
})

bindLanguageAddress((lang) => {
  const url = new URL(window.location.href)
  url.searchParams.set("lang", lang)
  void pagesRouter.navigate({ href: url.pathname + url.search + url.hash, resetScroll: false })
})
