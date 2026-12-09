import { Outlet, useRouterState } from '@tanstack/react-router'
import { Layout } from '@/components/layout'
import { runtimeConfig } from '@/lib/runtime-config'

/** 公网登录页与全屏品牌官网独立展示，其余业务页面使用统一工作区。 */
export function DeploymentRoot() {
  const pathname = useRouterState({ select: (state) => state.location.pathname })
  const standalone = pathname === '/about' || (runtimeConfig().access_mode === 'public_readonly' && pathname === '/login')
  return standalone ? <Outlet /> : <Layout />
}

