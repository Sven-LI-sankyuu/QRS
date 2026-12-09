/** 账户共享停单、受保护恢复与已有证据的偏差归因使用单独读取通路。 */
import { useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { DataTable } from '@/components/data-table'
import { CollapsibleSection, DescriptionTable, QueryError, Section } from '@/components/domain'
import { Button } from '@/components/ui/button'
import { Checkbox } from '@/components/ui/checkbox'
import { Dialog, DialogContent, DialogHeader, DialogTitle } from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { api } from '@/lib/api'
import { runtimeConfig } from '@/lib/runtime-config'

const labels: Record<string, string> = {
  signal_drift: '信号差异', constraint_and_rounding_drift: '约束与取整',
  timing_and_slippage_drift: '时点与滑点', fee_and_financing_drift: '费用与融资',
  unexplained_residual: '未解释残差',
}

export function DeploymentControl({ id }: { id: string }) {
  const client = useQueryClient()
  const [action, setAction] = useState<'halt' | 'resume' | null>(null)
  const [reason, setReason] = useState('')
  const [confirmed, setConfirmed] = useState(false)
  const control = useQuery({
    queryKey: ['account-control', id], queryFn: ({ signal }) => api.accountControl(id, signal),
    refetchInterval: 5000,
  })
  const shadow = useQuery({
    queryKey: ['shadow-diff', id], queryFn: ({ signal }) => api.shadowDiff(id, signal),
    staleTime: 60_000,
  })
  const mutation = useMutation({
    mutationFn: async () => {
      if (!control.data || !action) throw new Error('账户状态尚未读取')
      return action === 'halt'
        ? api.haltDeployment(id, reason)
        : api.resumeDeployment(id, control.data.account_digest)
    },
    onSuccess: async () => {
      setAction(null)
      setConfirmed(false)
      await Promise.all([
        client.invalidateQueries({ queryKey: ['account-control'] }),
        client.invalidateQueries({ queryKey: ['deployment-status'] }),
      ])
    },
  })
  const value = control.data
  return (
    <>
      <Section title="账户停单">
        <QueryError error={control.error} />
        {value && <DescriptionTable columns={2} rows={[
          ['账户', <code>{value.account_digest}</code>],
          ['状态', value.kill_switch.state === 'halted' ? '已停单' : '停单锁已解除'],
          ['作用', '阻止新增订单'],
          ['同账户部署', value.affected_deployments.map((row) => row.name).join('、')],
        ]} />}
        {value && runtimeConfig().allow_controls && <div className="mt-4 flex gap-3">
          <Button variant={value.kill_switch.state === 'halted' ? 'outline' : 'destructive'}
            onClick={() => { mutation.reset(); setConfirmed(false); setAction(
              value.kill_switch.state === 'halted' ? 'resume' : 'halt',
            ) }}>
            {value.kill_switch.state === 'halted' ? '恢复停单锁' : '账户急停'}
          </Button>
        </div>}
        {value?.kill_switch.reason && <CollapsibleSection title="停单记录">
          <DescriptionTable columns={2} rows={[
            ['停单原因', value.kill_switch.reason],
            ['操作者', value.kill_switch.operator ?? '—'],
            ['触发时间', value.kill_switch.triggered_at ?? '—'],
            ['恢复时间', value.kill_switch.resumed_at ?? '—'],
          ]} />
        </CollapsibleSection>}
      </Section>
      <CollapsibleSection title="影子执行偏差归因">
        <QueryError error={shadow.error} />
        {shadow.data && <>
          <DescriptionTable rows={[
            ['状态', shadow.data.status === 'determined' ? '已判定' : '不可判定'],
            ['总差异', shadow.data.total_difference ?? '—'],
            ...(shadow.data.reason ? [['缺少证据', shadow.data.reason === 'missing_replayed_counterfactual_evidence'
              ? '缺少反事实回放证据' : shadow.data.reason] as [string, string]] : []),
          ]} />
          {<DataTable columns={[
            { accessorKey: 'name', header: '归因项' },
            { accessorKey: 'value', header: '账户币种金额', meta: { numeric: true } },
          ]} data={Object.entries(labels).map(([key, label]) => ({
            name: label, value: shadow.data?.components?.[key] ?? '不可判定',
          }))} />}
        </>}
      </CollapsibleSection>
      <Dialog open={action !== null} onOpenChange={(open) => { if (!open) setAction(null) }}>
        <DialogContent>
          <DialogHeader><DialogTitle>{action === 'halt' ? '账户急停' : '恢复停单锁'}</DialogTitle></DialogHeader>
          <DescriptionTable rows={[
            ['受影响账户', value?.account_digest ?? '—'],
            ['受影响部署', value?.affected_deployments.map((row) => row.name).join('、') ?? '—'],
            ['操作范围', action === 'halt' ? '停止新增订单；撤单和平仓需单独执行' : '解除停单锁；下单仍需原有运行器授权'],
          ]} />
          {action === 'halt' ? <div className="space-y-2">
            <Label htmlFor="halt-reason">停单原因</Label>
            <Input id="halt-reason" value={reason} onChange={(event) => setReason(event.target.value)} />
          </div> : <Label className="flex gap-2">
            <Checkbox checked={confirmed} onCheckedChange={(checked) => setConfirmed(checked === true)} />
            确认恢复上述账户的停单锁
          </Label>}
          <QueryError error={mutation.error} />
          <Button onClick={() => mutation.mutate()}
            disabled={mutation.isPending || (action === 'halt' ? !reason.trim() : !confirmed)}>
            确认{action === 'halt' ? '急停' : '恢复'}
          </Button>
        </DialogContent>
      </Dialog>
    </>
  )
}
