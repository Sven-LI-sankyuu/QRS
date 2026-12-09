/** 在缺失明细的分区提交已有运行的复原请求，并等待真实完成后刷新查询。 */
import { useEffect, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Button } from '@/components/ui/button'
import { api } from '@/lib/api'

export function ArtifactRecovery({ runId }: { runId: string }) {
  const queryClient = useQueryClient()
  const [requested, setRequested] = useState(false)
  const [now, setNow] = useState(Date.now)
  const mutation = useMutation({
    mutationFn: () => api.rehydrateRun(runId),
    onSuccess: () => {
      setRequested(true)
      void queryClient.invalidateQueries({ queryKey: ['artifact-recovery', runId] })
    },
  })
  const status = useQuery({
    queryKey: ['artifact-recovery', runId],
    queryFn: ({ signal }) => api.run(runId, signal),
    refetchInterval: (query) =>
      query.state.data && query.state.data.artifact_state?.state !== 'rehydrating' ? false : 1000,
  })
  const artifact = status.data?.artifact_state
  const completed = status.isSuccess && artifact === null
  const failed = status.data?.artifact_state?.state === 'rehydrate_failed'

  useEffect(() => {
    if (completed) {
      void queryClient.invalidateQueries()
    }
  }, [completed, queryClient])

  const running =
    !completed &&
    (mutation.isPending || artifact?.state === 'rehydrating' ||
      (requested && !failed && !status.isError))
  const startedAt = artifact?.rehydrate_started_at ?? mutation.data?.rehydrate_started_at
  const started = startedAt ? Date.parse(startedAt) : Number.NaN
  const elapsed = Number.isFinite(started) ? Math.max(0, Math.floor((now - started) / 1000)) : null

  useEffect(() => {
    if (!running) return
    const timer = window.setInterval(() => setNow(Date.now()), 1000)
    return () => window.clearInterval(timer)
  }, [running])

  return (
    <div className="space-y-2 text-sm">
      <p className="text-muted-foreground">
        {running
          ? elapsed === null
            ? '正在排队恢复明细，完成后自动刷新'
            : `正在后台复算重明细，已运行 ${Math.floor(elapsed / 60)} 分 ${elapsed % 60} 秒，完成后自动刷新`
          : '重明细已归档为温态'}
      </p>
      <Button
        type="button"
        size="sm"
        variant="outline"
        disabled={running}
        onClick={() => mutation.mutate()}
      >
        {running ? '正在恢复明细…' : '重新计算恢复明细'}
      </Button>
      {(mutation.error || status.error || failed) && (
        <p className="text-destructive">
          {mutation.error?.message ?? status.error?.message ??
            status.data?.artifact_state?.rehydrate_error}
        </p>
      )}
    </div>
  )
}
