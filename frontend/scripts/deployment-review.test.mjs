/** 部署观察与实时状态分别刷新，切换标签页和恢复网络不能重拉整份复盘。 */
import assert from 'node:assert/strict'
import test from 'node:test'
import { environmentManager, QueryClient, QueryObserver } from '@tanstack/react-query'
import { deploymentReviewOptions } from '../src/lib/deployment-query.ts'

test('复盘只在主动刷新、部署重置或重新进入时取新观察', async (t) => {
  t.mock.timers.enable({ apis: ['Date', 'setInterval', 'setTimeout'], now: 1000 })
  // Node 默认关闭轮询，测试要走浏览器的计时器分支。
  const server = environmentManager.isServer()
  environmentManager.setIsServer(() => false)
  t.after(() => environmentManager.setIsServer(() => server))
  const client = new QueryClient()
  let reads = 0
  const options = (reset) => ({
    ...deploymentReviewOptions('demo', reset),
    queryFn: async () => ++reads,
  })
  const observer = new QueryObserver(client, options(0))
  const stop = observer.subscribe(() => {})
  try {
    await observer.refetch({ cancelRefetch: false })
    for (let revision = 2; revision <= 15; revision++) {
      client.setQueryData(['deployment-status', 'demo'], { revision })
      t.mock.timers.tick(5000)
      observer.setOptions(options(0))
    }
    client.getQueryCache().onFocus()
    client.getQueryCache().onOnline()
    assert.equal(observer.getCurrentResult().isStale, false)
    assert.equal(reads, 1)
    assert.equal((await observer.refetch()).data, 2)
    observer.setOptions(options(1))
    assert.equal(observer.getCurrentResult().data, undefined)
    assert.equal((await observer.refetch({ cancelRefetch: false })).data, 3)
    stop()
    t.mock.timers.tick(1)
    assert.equal(client.getQueryData(options(1).queryKey), undefined)
  } finally {
    stop()
    client.clear()
  }
})

test('复位恢复全部图层的纵轴，联动组接管时服从公共时间范围', async () => {
  const { resetChartView, resetPriceScales } = await import('../src/lib/chart-view.ts')
  const host = new EventTarget()
  const events = []
  const pane = {
    getSeries: () => ['left', 'right', 'right'].map(priceScaleId => ({ options: () => ({ priceScaleId }) })),
    priceScale: id => ({ applyOptions: options => events.push([id, options.autoScale]) }),
  }
  const chart = {
    chartElement: () => host,
    panes: () => [pane],
    timeScale: () => ({ fitContent: () => events.push('fit') }),
  }
  resetChartView(chart)
  assert.deepEqual(events, [['left', true], ['right', true], 'fit'])
  events.length = 0
  host.addEventListener('qrs-chart-reset', event => {
    event.preventDefault()
    resetPriceScales(chart)
    events.push('group')
  })
  resetChartView(chart)
  assert.deepEqual(events, [['left', true], ['right', true], 'group'])
})
