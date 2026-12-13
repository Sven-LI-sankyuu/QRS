/** 用实际代理和本机上游验证长连接、取消、断连和超时，不访问外部网络。 */
import assert from 'node:assert/strict'
import { once } from 'node:events'
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import { Agent, createServer, get } from 'node:http'
import { join } from 'node:path'
import { tmpdir } from 'node:os'
import { test } from 'node:test'
import { setTimeout as delay } from 'node:timers/promises'

async function listen(server) {
  server.listen(0, '127.0.0.1')
  await once(server, 'listening')
  return server.address().port
}

test('单连接连续请求与上游资源释放', {timeout: 15000}, async (t) => {
  const directory = mkdtempSync(join(tmpdir(), 'qrs-serve-'))
  writeFileSync(join(directory, 'index.html'), 'test')
  const closed = new Set()
  const upstream = createServer((req, res) => {
    res.once('close', () => closed.add(req.url))
    if (req.url === '/api/slow') setTimeout(() => res.end('slow'), 50)
    else if (req.url === '/api/drop') req.socket.destroy()
    else if (req.url === '/api/overview') res.end('ok')
  })
  const backend = await listen(upstream)
  const reservation = createServer()
  const port = await listen(reservation)
  reservation.close()
  Object.assign(process.env, {
    QRS_SERVE_MODE: 'workspace', QRS_PROXY_TIMEOUT_MS: '350',
    QRS_BACKEND_HOST: '127.0.0.1', QRS_FRONTEND_HOST: '127.0.0.1',
    QRS_BACKEND_PORT: String(backend), QRS_FRONTEND_PORT: String(port),
    QRS_FRONTEND_DIST: directory,
  })
  const {servers:[server]} = await import('./serve.mjs')
  const agent = new Agent({keepAlive:true,maxSockets:1})
  t.after(() => {
    agent.destroy()
    server.close()
    upstream.close()
    rmSync(directory, {recursive:true})
  })
  const sockets = new Set(), counts = []
  server.prependListener('request', req => {
    counts.push(req.socket.listenerCount('timeout'))
    sockets.add(req.socket)
  })
  function request(name) {
    return get('http://127.0.0.1:' + port + '/api/' + name, {agent})
  }
  async function read(name) {
    const [res] = await once(request(name),'response')
    let body = ''
    for await (const chunk of res) body += chunk
    return [res.statusCode, body]
  }
  for (let n=0;n<40;n++) assert.deepEqual(await read('overview'),[200,'ok'])
  assert.equal(sockets.size,1)
  assert.deepEqual([...new Set(counts)],[1])
  console.log({requests:counts.length,sockets:sockets.size,listeners:counts[39]})
  assert.deepEqual(await read('slow'),[200,'slow'])
  const seen = once(upstream,'request')
  const cancel = request('cancel')
  cancel.on('error',()=>{})
  await seen
  cancel.destroy()
  await delay(100)
  assert(closed.has('/api/cancel'))
  const timeout = await read('timeout').catch(e=>e.code)
  assert(timeout==='ECONNRESET'||timeout[0]===502)
  await delay(100)
  assert(closed.has('/api/timeout'))
  assert.equal((await read('drop'))[0],502)
  upstream.close()
  assert.equal((await read('unreachable'))[0],502)
})
