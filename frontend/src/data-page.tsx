import { DataOperations } from '@/components/data-operations'
import { DataFeedCatalog } from '@/components/data-feed-catalog'
import { ViewTabs } from '@/components/view-tabs'
/** 数据页先读取轻量目录，完整主体和审计资料在打开版本抽屉时读取。 */
import { useMemo, useState } from 'react'
import { keepPreviousData, useQuery, useQueryClient } from '@tanstack/react-query'
import type { ColumnDef } from '@tanstack/react-table'
import { DataTable, DataTableColumnHeader } from '@/components/data-table'
import {
  LoadingState,
  DescriptionTable,
  EmptyState,
  PageHeader,
  QueryError,
  RecordTable,
  Section,
  TagList,
} from '@/components/domain'
import { Button } from '@/components/ui/button'
import { Badge } from '@/components/ui/badge'
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
} from '@/components/ui/sheet'
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table'
import { api } from '@/lib/api'
import { formatDate, humanLabel } from '@/lib/format'
import { auditStatusSchema, type DatasetSummary, type DataSource } from '@/lib/schemas'

const kinds: Record<string, string> = {
  equity_bars: '股票行情',
  commodity_bars: '大宗商品行情',
  macro_series: '宏观序列',
  company_filings: '公司披露',
  financial_facts: '财务事实与文档',
  factor_values: '因子值',
  security_master: '证券身份',
  historical_ticker_details: '历史证券资料',
  industry_classification: '行业分类',
  equity_news_events: '新闻事件',
  option_chain_snapshot: '期权链快照',
  cross_frequency_bars: '跨频行情',
  equity_daily_discovery: '日线候选',
}
const identity = (row: DatasetSummary) => [row.source_id, row.dataset_id, row.revision].join('/')
const auditLabels = { pending: '未审计', passed: '审计通过', failed: '审计不通过' }
const eligibilityLabels = {
  none: '未开放研究用途',
  exploration: '可按合同探索',
  research: '可按合同研究',
}

/** 按完整版本身份读取主体、条件和有界样本。 */
function DatasetDrawer({ item, source }: { item: DatasetSummary; source?: DataSource }) {
  const detail = useQuery({
    queryKey: ['dataset-detail', identity(item)],
    queryFn: ({ signal }) =>
      api.datasetDetail(item.source_id, item.dataset_id, item.revision, signal),
  })
  const value = detail.data
  const sample = useQuery({
    queryKey: ['dataset-sample', identity(item)],
    queryFn: ({ signal }) =>
      api.datasetSample(item.source_id, item.dataset_id, item.revision, signal),
    enabled: value?.audit_state === 'passed',
  })
  const rows = sample.data?.rows ?? []
  const fields = rows.length ? Object.keys(rows[0]) : []
  return (
    <div className="space-y-6 px-5 pb-6">
      {value && (
        <>
          <DescriptionTable
            rows={[
              ['数据源', source?.name ?? value.source_id],
              ['版本', value.revision],
              ['审计结论', auditLabels[value.audit_state]],
              ['研究用途', eligibilityLabels[value.eligibility]],
              ['内容', kinds[value.data_kind] ?? value.data_kind],
              ['审计范围', value.quality_scope],
              ['可用时间', value.availability_policy],
              ['历史发布时间', value.availability_verified ? '已验证' : '未验证'],
              ['价格口径', value.price_adjustment ?? '来源字段'],
              ['披露精度', value.time_precision ?? '按来源合同'],
              [
                '请求区间',
                (value.start ?? '未记录') +
                  ' 至 ' +
                  (value.end_exclusive ?? '未记录') +
                  '（不含终点）',
              ],
              ['已保存记录', value.row_count.toLocaleString()],
              ['主体数量', value.subject_count],
              ['发布时间', formatDate(value.completed_at)],
              ['父版本', value.parent_revision ?? '完整独立快照'],
            ]}
          />
          <Section title="适用条件">
            {value.limitations.map((text) => (
              <p key={text} className="text-sm text-muted-foreground">
                {text}
              </p>
            ))}
            {value.errors.map((text) => (
              <p key={text} className="text-sm text-destructive">
                {text}
              </p>
            ))}
          </Section>
          <Section title="后续更新">
            <p className="text-sm">
              {value.supports_incremental_update
                ? (source?.update_description ?? '支持按父版本增量发布。')
                : source?.supports_ingestion
                  ? '可重新获取完整快照并审计。'
                  : '通过专用发布流程创建新版本。'}
            </p>
          </Section>
          {value.financial_coverage.length > 0 && (
            <Section title="财务覆盖">
              <p className="text-sm">
                {value.financial_coverage.length} 个发行人 ·{' '}
                {value.financial_coverage.reduce((sum, row) => sum + row.filings, 0)} 份申报
              </p>
            </Section>
          )}
          <Section title="已保存主体">
            <div className="max-h-40 overflow-auto text-sm leading-6">
              {value.subjects.join('、') || '未登记主体清单'}
            </div>
          </Section>
          <Section title="数据样本">
            {value.audit_state !== 'passed' ? (
              <EmptyState>审计通过后开放预览。</EmptyState>
            ) : sample.isPending ? (
              <LoadingState>正在核验样本…</LoadingState>
            ) : rows.length ? (
              <div className="overflow-auto">
                <Table>
                  <TableHeader>
                    <TableRow>
                      {fields.map((field) => (
                        <TableHead key={field}>{field}</TableHead>
                      ))}
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {rows.map((row, index) => (
                      <TableRow key={index}>
                        {fields.map((field) => (
                          <TableCell key={field} className="font-mono text-xs">
                            {row[field] == null ? '—' : String(row[field])}
                          </TableCell>
                        ))}
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              </div>
            ) : (
              !sample.error && <EmptyState>暂无样本。</EmptyState>
            )}
            <QueryError error={sample.error} />
          </Section>
        </>
      )}
      {detail.isPending && <LoadingState>正在读取版本详情…</LoadingState>}
      <QueryError error={detail.error} />
    </div>
  )
}

export function DataPage() {
  const queryClient = useQueryClient()
  const [selected, setSelected] = useState<DatasetSummary | null>(null)
  const [allVersions, setAllVersions] = useState(false)
  const [secondary, setSecondary] = useState('operations')
  const datasets = useQuery({
    queryKey: ['datasets', allVersions],
    placeholderData: keepPreviousData,
    queryFn: ({ signal }) => api.datasets(signal, allVersions),
    staleTime: 60_000,
    enabled: secondary === 'legacy' || secondary === 'derived',
  })
  const metadata = useQuery({
    queryKey: ['data-catalog'],
    queryFn: ({ signal }) => api.dataCatalog(signal),
    staleTime: 60_000,
    enabled: secondary !== 'operations',
  })
  const rows = (datasets.data ?? []).filter(
    (row) => row.asset_layer === (secondary === 'derived' ? 'derived' : 'legacy_slices'),
  )
  const sources = useMemo(() => metadata.data?.sources ?? [], [metadata.data?.sources])
  const columns = useMemo<ColumnDef<DatasetSummary>[]>(() => [
    {
      accessorKey: 'dataset_id',
      header: '数据集 / 版本',
      cell: ({ row }) => (
        <div>
          <Button
            variant="link"
            className="h-auto max-w-md whitespace-normal p-0 text-left"
            onClick={() => setSelected(row.original)}
          >
            {row.original.dataset_id}
          </Button>
          <code className="mt-1 block text-xs text-muted-foreground">{row.original.revision}</code>
        </div>
      ),
    },
    {
      accessorKey: 'source_id',
      header: '数据源',
      filterFn: (row, id, values: string[]) => values.includes(row.getValue(id)),
    },
    {
      accessorKey: 'data_kind',
      header: '内容',
      cell: ({ row }) => kinds[row.original.data_kind] ?? row.original.data_kind,
    },
    {
      id: 'period',
      header: '请求区间',
      cell: ({ row }) => (
        <span className="text-xs">
          {row.original.start ?? '未记录'} 至 {row.original.end_exclusive ?? '未记录'}（不含终点）
        </span>
      ),
    },
    { accessorKey: 'subject_count', header: '主体数' },
    {
      accessorKey: 'row_count',
      header: '记录数',
      cell: ({ getValue }) => getValue<number>().toLocaleString(),
    },
    {
      accessorKey: 'audit_state',
      header: '质量',
      cell: ({ row }) => (
        <Badge variant={row.original.audit_state === 'failed' ? 'destructive' : 'secondary'}>
          {auditLabels[row.original.audit_state]}
        </Badge>
      ),
      filterFn: (row, id, values: string[]) => values.includes(row.getValue(id)),
    },
    {
      accessorKey: 'eligibility',
      header: '研究用途',
      cell: ({ row }) => eligibilityLabels[row.original.eligibility],
      filterFn: (row, id, values: string[]) => values.includes(row.getValue(id)),
    },
    {
      accessorKey: 'completed_at',
      header: ({ column }) => <DataTableColumnHeader column={column} title="发布时间" />,
      cell: ({ row }) => formatDate(row.original.completed_at),
    },
  ], [])
  const datasetFilters = useMemo(() => [
                {
                  columnId: 'source_id',
                  title: '数据源',
                  options: sources.map((source) => ({
                    value: source.source_id,
                    label: source.name,
                  })),
                },
                {
                  columnId: 'audit_state',
                  title: '质量',
                  options: auditStatusSchema.options.map((value) => ({
                    value,
                    label: auditLabels[value],
                  })),
                },
                {
                  columnId: 'eligibility',
                  title: '研究用途',
                  options: Object.entries(eligibilityLabels).map(([value, label]) => ({
                    value,
                    label,
                  })),
                },
              ], [sources])
  return (
    <>
      <PageHeader
        title="数据"
        actions={
          <Button
            size="sm"
            variant="outline"
            onClick={() => {
              void datasets.refetch()
              void metadata.refetch()
              void queryClient.invalidateQueries({ queryKey: ['data-pipelines'] })
              void queryClient.invalidateQueries({ queryKey: ['data-runs'] })
              void queryClient.invalidateQueries({ queryKey: ['data-feeds'] })
            }}
          >
            刷新目录
          </Button>
        }
      />
      <DataFeedCatalog />
      <div className="overflow-x-auto">
        <ViewTabs
          value={secondary}
          onChange={(value) => {
            setSecondary(value)
            setSelected(null)
          }}
          label="数据管理视图"
          options={[
            { value: 'operations', label: '定时与近期运行' },
            { value: 'derived', label: '派生输入与标的池' },
            { value: 'legacy', label: '历史兼容快照（只读）' },
            { value: 'capabilities', label: '供应商接入能力' },
          ]}
        />
      </div>
      {secondary === 'operations' && <DataOperations />}
      {(secondary === 'legacy' || secondary === 'derived') && (
        <Section title={secondary === 'derived' ? '派生输入' : '历史兼容快照'}>
          {datasets.isPending ? (
            <LoadingState>正在读取目录…</LoadingState>
          ) : datasets.isError && !datasets.data ? null : (
            <DataTable
              toolbarFilters={
                <div className="mb-4 flex items-center justify-between gap-3 text-sm">
                  <span>
                    {rows.length} 个{allVersions ? '版本' : '数据集'}
                  </span>
                  <Button
                    size="sm"
                    variant="outline"
                    aria-pressed={allVersions}
                    onClick={() => setAllVersions(!allVersions)}
                  >
                    {allVersions ? '只看最新版本' : '查看所有版本'}
                  </Button>
                </div>
              }
              columns={columns}
              data={rows}
              getRowId={identity}
              searchPlaceholder="搜索数据集与版本…"
              filters={datasetFilters}
              initialSorting={[{ id: 'completed_at', desc: true }]}
            />
          )}
          <QueryError error={datasets.error} />
        </Section>
      )}
      {(secondary === 'capabilities' || secondary === 'derived') && (
        <div className="space-y-6">
          <QueryError error={metadata.error} />
          {metadata.isPending && <LoadingState>正在读取接入目录…</LoadingState>}
          {secondary === 'capabilities' && metadata.data && (
            <Section title="供应商接入能力">
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead>来源</TableHead>
                    <TableHead>内容</TableHead>
                    <TableHead>研究读取</TableHead>
                    <TableHead>更新方式</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {sources.map((source) => (
                    <TableRow key={source.source_id}>
                      <TableCell>{source.name}</TableCell>
                      <TableCell>
                        <TagList values={source.data_kinds.map((kind) => kinds[kind] ?? kind)} />
                      </TableCell>
                      <TableCell>{source.research_ready ? '需逐版审计' : '待接入'}</TableCell>
                      <TableCell>
                        {source.supports_incremental_update
                          ? '支持增量更新'
                          : source.supports_ingestion
                            ? '完整快照 / 断点恢复'
                            : '专用发布流程'}
                      </TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            </Section>
          )}
          {secondary === 'derived' && metadata.data && (
            <Section title="标的池版本">
              <RecordTable
                value={Object.fromEntries(
                  (metadata.data?.universes ?? []).map((item) => [
                    item.universe_id + '@' + item.revision,
                    item.symbol_count + ' 个标的，' + humanLabel(item.membership_mode),
                  ]),
                )}
              />
            </Section>
          )}
        </div>
      )}
      <Sheet
        open={selected !== null}
        onOpenChange={(open) => {
          if (!open) setSelected(null)
        }}
      >
        <SheetContent className="overflow-y-auto data-[side=right]:w-full data-[side=right]:sm:max-w-3xl">
          <SheetHeader>
            <SheetTitle>{selected?.dataset_id}</SheetTitle>
            <SheetDescription>版本条件与已保存主体</SheetDescription>
          </SheetHeader>
          {selected && (
            <DatasetDrawer
              key={identity(selected)}
              item={selected}
              source={sources.find((source) => source.source_id === selected.source_id)}
            />
          )}
        </SheetContent>
      </Sheet>
    </>
  )
}
