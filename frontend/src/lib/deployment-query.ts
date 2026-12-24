/** 复盘固定观察版本，当前状态和告警由独立查询更新。 */
import { useQuery } from '@tanstack/react-query'
import { createContext, useContext } from 'react'

/** 本地查询缓存按观察起点隔离，向服务器提交的版本号保持不变。 */
export const DeploymentQueryScope = createContext('')

/** 进入页面取一次，只有用户刷新或部署重置才切换。离开后不保留旧入口。 */
export function deploymentReviewOptions(id: string, reset: number) {
  return {
    queryKey: ['deployment-view', id, 'review', reset],
    staleTime: Infinity,
    gcTime: 0,
  }
}

export function useDeploymentQuery<T>(
  scope: Array<string | number>,
  revision: string | number,
  queryFn: (signal: AbortSignal) => Promise<T>,
  enabled = true,
) {
  const generation = useContext(DeploymentQueryScope)
  // 使用全局的有限网络重试。旧版本已过期时，定时重读同一个版本无法恢复。
  return useQuery({
    queryKey: [...scope, revision, generation],
    queryFn: ({ signal }) => queryFn(signal),
    enabled,
    // 同一代切换筛选时可暂留结果，切换观察时不能混用上一代的账户数据。
    placeholderData: (previous, prior) =>
      prior?.queryKey.at(-2) === revision && prior.queryKey.at(-1) === generation ? previous : undefined,
    staleTime: Number.POSITIVE_INFINITY,
    gcTime: 60_000,
  })
}
