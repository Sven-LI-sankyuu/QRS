/** 交易历史按发布版本读取，切换版本时暂留同一查询范围的成功结果。 */
import { keepPreviousData, useQuery } from '@tanstack/react-query'

export function useDeploymentQuery<T>(
  scope: Array<string | number>,
  revision: string | number,
  queryFn: (signal: AbortSignal) => Promise<T>,
  enabled = true,
  live = true,
) {
  const query = useQuery({
    queryKey: [...scope, revision],
    queryFn: ({ signal }) => queryFn(signal),
    enabled,
    placeholderData: keepPreviousData,
    staleTime: Number.POSITIVE_INFINITY,
    gcTime: 60_000,
    refetchInterval: (current) => (live && current.state.status === 'error' ? 5_000 : false),
  })
  return query
}
