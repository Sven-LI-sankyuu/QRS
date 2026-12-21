/** 用纯行情样本验证指标请求范围，浏览器不重复实现服务端公式。 */
import assert from 'node:assert/strict'
import test from 'node:test'
import { layerInput, mergeBars } from '../src/lib/terminal-bars.ts'

const layers = [{ kind: 'MA', period: 20 }]
function sample(n) {
  return Array.from({ length: n }, (_, time) => ({
    time,
    end: time + 1,
    received: time,
    event: time,
    close: time + 10,
    volume: 1,
    gap: false,
    closed: true,
  }))
}
function revise(bars, at, change) {
  const old = bars.at(at)
  return mergeBars(bars, [{ ...old, event: old.event + 1, ...change }])
}

test('两万根历史只传预热与修订后缀，跳过多次更新仍从最早受影响位置开始', () => {
  const bars = sample(20000)
  const snapshot = structuredClone(bars)
  assert.equal(layerInput(bars, layers).body.rows.length, 20000)
  let current = bars
  for (let i = 0; i < 20; i++) {
    const next = revise(current, -1, { close: i })
    const { from, body } = layerInput(next, layers, current)
    assert.deepEqual([from, body.offset, body.rows.length], [19999, 19, 20])
    current = next
  }
  const next = revise(revise(current, -51, { close: 2 }), -1, { close: 3 })
  assert.equal(layerInput(next, layers, bars).from, 19949)
  assert.deepEqual(bars, snapshot)
  assert.equal(layerInput([...next], layers, bars).from, 0)
  assert.equal(layerInput(next, [...layers, { kind: 'EMA', period: 3 }], bars).from, 0)
  const truncated = mergeBars(next, [{ ...next.at(-1), time: 20000 }])
  assert.equal(layerInput(truncated, layers, next).from, 0)
  for (let i = 0; i < 40; i++) current = revise(current, -1, { close: i })
  assert.equal(layerInput(current, layers, bars).from, 0)
})

test('缺口、缺量、补数与已收盘保护', () => {
  const bars = sample(1000)
  bars[10].volume = null
  for (let i = 0; i < 256; i++) bars[i].gap = true
  const all = [...layers, { kind: 'VOL', period: 15 }]
  layerInput(bars, all)
  const next = revise(bars, -1, { close: 34 })
  const { body } = layerInput(next, all, bars)
  assert.deepEqual([body.prefix_gaps, body.prefix_missing_volume, body.rows.length], [256, true, 20])
  assert.equal(layerInput(revise(next, 10, { volume: 123 }), all, next).from, 0)
  assert.equal(revise(next, 255, { gap: false })[255].gap, true)
  const fixed = mergeBars(next, [next[254], { ...next[255], event: 260, gap: false }], true)
  assert.equal(fixed[255].gap, false)
  assert.equal(layerInput(fixed, all, next).from, 0)
  assert.equal(revise(fixed, -1, { closed: false }), fixed)
  const missing = bars.slice(1)
  layerInput(missing, all)
  assert.equal(layerInput(mergeBars(missing, [bars[0]]), all, missing).from, 0)
})
