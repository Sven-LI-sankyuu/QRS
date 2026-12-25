/**
 * 提供本机生产构建浏览入口；静态文件、压缩和代理复用 Node 中间件。
 * 配置与依赖归前端管理，仓库启动脚本只负责依赖准备和进程监督。
 */
import { createHash, randomBytes, scryptSync, timingSafeEqual } from 'node:crypto'
import { accessSync, constants, existsSync, readFileSync, statSync } from 'node:fs'
import { Agent, createServer } from 'node:http'
import { isAbsolute } from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'
import compression from 'compression'
import { createProxyMiddleware } from 'http-proxy-middleware'
import sirv from 'sirv'
import { publicAuthPath } from './auth-path.mjs'

/** 验证监听与上游端口，配置错误直接中止启动。 */
function port(name, defaultValue) {
  const value = process.env[name] ?? defaultValue
  if (!/^\d+$/.test(value) || Number(value) < 1024 || Number(value) > 65535) {
    throw new Error(`${name} 必须是 1024 到 65535 之间的整数`)
  }
  return Number(value)
}

const host = process.env.QRS_FRONTEND_HOST ?? '127.0.0.1'
const apiHost = process.env.QRS_BACKEND_HOST ?? '127.0.0.1'
const apiPort = port('QRS_BACKEND_PORT', '18999')
const authPath = publicAuthPath()
/** 同一构建分别绑定本地工作区和公网只读入口，权限由监听器固定。 */
function startServer(publicTradingOnly, webPort) {
if (publicTradingOnly && (host !== '127.0.0.1' || apiHost !== '127.0.0.1') &&
    process.env.QRS_TRUST_PRIVATE_NETWORK !== 'true') {
  throw new Error('公网只读入口和后端只能监听本机 127.0.0.1')
}
const preparedDist = process.env.QRS_FRONTEND_DIST
if (preparedDist && !isAbsolute(preparedDist)) throw new Error('前端发布目录必须是绝对路径')
const distUrl = preparedDist
  ? pathToFileURL(`${preparedDist}/`)
  : new URL('../dist/', import.meta.url)
const dist = fileURLToPath(distUrl)
const indexUrl = new URL('index.html', distUrl)
accessSync(indexUrl, constants.R_OK)
const version = createHash('sha256').update(readFileSync(indexUrl)).update(readFileSync(fileURLToPath(import.meta.url))).digest('hex').slice(0, 12)
const timeout = Number(process.env.QRS_PROXY_TIMEOUT_MS ?? 120000)
if (!Number.isSafeInteger(timeout) || timeout < 1) throw new Error('代理超时必须为正整数')

/** 公网模式缺少私有认证摘要时直接拒绝启动。 */
function loadPublicAuth() {
  const path = authPath
  if (statSync(path).mode & 0o077) throw new Error('公网认证文件权限必须仅允许所有者访问')
  const data = JSON.parse(readFileSync(path, 'utf8'))
  if (data.schema_version !== 2 ||
      !/^[0-9a-f]{64}$/.test(data.username_salt) || !/^[0-9a-f]{128}$/.test(data.username_hash) ||
      !/^[0-9a-f]{64}$/.test(data.password_salt) || !/^[0-9a-f]{128}$/.test(data.password_hash)) {
    throw new Error('公网认证摘要无效')
  }
  return {
    usernameSalt: Buffer.from(data.username_salt, 'hex'),
    usernameHash: Buffer.from(data.username_hash, 'hex'),
    passwordSalt: Buffer.from(data.password_salt, 'hex'),
    passwordHash: Buffer.from(data.password_hash, 'hex'),
  }
}

const publicAuth = publicTradingOnly ? loadPublicAuth() : null
const publicSessions = new Map()
const publicLoginAttempts = new Map()
let publicLoginGlobal = { startedAt: Date.now(), count: 0 }
const sessionCookie = 'quant_public_session'
const sessionAgeSeconds = 12 * 60 * 60

/** 从 Cloudflare 访客 IP 或本机连接读取限流身份。 */
function clientAddress(request) {
  const forwarded = request.headers['cf-connecting-ip']
  return typeof forwarded === 'string' && /^[0-9a-f:.]+$/i.test(forwarded)
    ? forwarded : request.socket.remoteAddress ?? 'unknown'
}

/** 设置不会被浏览器脚本读取的同站会话 Cookie。 */
function setSessionCookie(response, token, maxAge = sessionAgeSeconds) {
  response.setHeader('Set-Cookie', `${sessionCookie}=${token}; Path=/; Max-Age=${maxAge}; HttpOnly; Secure; SameSite=Lax`)
}

/** 退出和过期都要断开已建立的行情推送，触发后端解除订阅。 */
function endSession(token) {
  const session = publicSessions.get(token)
  if (!session) return
  publicSessions.delete(token)
  clearTimeout(session.timer)
  for (const stream of session.streams) stream.destroy()
}

/** 从现有 Cookie 查找未过期会话，不信任浏览器提供的用户名。 */
function currentSession(request) {
  const value = request.headers.cookie?.split(';').map((part) => part.trim())
    .find((part) => part.startsWith(`${sessionCookie}=`))?.slice(sessionCookie.length + 1)
  if (!value) return null
  const session = publicSessions.get(value)
  if (!session) return null
  if (session.expiresAt <= Date.now()) {
    endSession(value)
    return null
  }
  return value
}

/** 登录口令尝试单独限流，阻断持续猜测。 */
function admitPublicLogin(request, response) {
  const now = Date.now()
  if (now - publicLoginGlobal.startedAt >= 60_000) publicLoginGlobal = { startedAt: now, count: 0 }
  for (const [address, entry] of publicLoginAttempts) {
    if (now - entry.startedAt >= 60_000) publicLoginAttempts.delete(address)
  }
  const address = clientAddress(request)
  const entry = publicLoginAttempts.get(address) ?? { startedAt: now, count: 0 }
  if (entry.count >= 8 || publicLoginGlobal.count >= 24) {
    response.writeHead(429, { 'Retry-After': '60', 'Cache-Control': 'no-store' })
    response.end()
    return false
  }
  entry.count += 1
  publicLoginAttempts.set(address, entry)
  publicLoginGlobal.count += 1
  return true
}

/** 严格读取小体积 JSON，凭据不写入日志。 */
async function readLogin(request) {
  if (request.headers['content-type']?.split(';')[0] !== 'application/json') throw new Error('请求格式无效')
  let input = ''
  for await (const chunk of request) {
    input += chunk.toString('utf8')
    if (input.length > 1024) throw new Error('请求内容过长')
  }
  const parsed = JSON.parse(input)
  if (!parsed || typeof parsed.username !== 'string' || typeof parsed.password !== 'string' ||
      parsed.username.length > 64 || parsed.password.length > 128) throw new Error('登录字段无效')
  return parsed
}

/** 服务端校验用户名与加盐密码摘要，成功后建立随机会话。 */
async function handlePublicLogin(request, response) {
  if (!admitPublicLogin(request, response)) return
  const origin = request.headers.origin
  let originAllowed = true
  if (origin) {
    try {
      originAllowed = new URL(origin).host === request.headers.host
    } catch {
      originAllowed = false
    }
  }
  if (!originAllowed) {
    response.writeHead(403, { 'Cache-Control': 'no-store' })
    response.end()
    return
  }
  let credentials
  try {
    credentials = await readLogin(request)
  } catch {
    response.writeHead(400, { 'Cache-Control': 'no-store' })
    response.end()
    return
  }
  const usernameCandidate = scryptSync(credentials.username, publicAuth.usernameSalt, publicAuth.usernameHash.length)
  const passwordCandidate = scryptSync(credentials.password, publicAuth.passwordSalt, publicAuth.passwordHash.length)
  const correct = timingSafeEqual(usernameCandidate, publicAuth.usernameHash) &&
    timingSafeEqual(passwordCandidate, publicAuth.passwordHash)
  if (!correct) {
    response.writeHead(401, { 'Cache-Control': 'no-store' })
    response.end()
    return
  }
  if (publicSessions.size >= 1000) {
    response.writeHead(503, { 'Cache-Control': 'no-store' })
    response.end()
    return
  }
  const token = randomBytes(32).toString('base64url')
  publicSessions.set(token, {
    expiresAt: Date.now() + sessionAgeSeconds * 1000,
    timer: setTimeout(() => endSession(token), sessionAgeSeconds * 1000).unref(),
    streams: new Set(),
  })
  setSessionCookie(response, token)
  response.writeHead(204, { 'Cache-Control': 'no-store' })
  response.end()
}

/** 公网入口只允许现有页面使用的只读查询；新 API 默认不进入公网。 */
const publicApiPaths = [
  /^\/api\/lineage\/(?:strategy|deployment|run)\/[A-Za-z0-9_.-]+$/,
  /^\/api\/(?:experiments|deployments)\/[A-Za-z0-9_.-]+\/(?:activity|market-review|candles|review-equity|review-positions|review-indicators|review-prices)$/,
  /^\/api\/(?:data-access|data-status|distribution|ops\/status|runs)$/,
  /^\/api\/(?:overview|trading|strategies|factors|experiments|notifications)$/,
  /^\/api\/terminal\/(?:symbols|quotes|history|research|stream)$/,
  /^\/api\/market-watch\/(?:sessions|cn|us|commodities)$/,
  /^\/api\/(?:strategies|factors|experiments)\/[A-Za-z0-9_.-]+$/,
  /^\/api\/results\/compare$/,
  /^\/api\/runs\/[A-Za-z0-9_.-]+(?:\/(?:equity|diagnostics|benchmarks|factors|weights|optimizer-diagnostics))?$/,
  /^\/api\/experiments\/[A-Za-z0-9_.-]+\/(?:diagnostics|weights|benchmarks|factors|rehydrate)$/,
  /^\/api\/trading-archive\/runs\/[A-Za-z0-9_.-]+(?:\/owner)?$/,
  /^\/api\/(?:tradings|deployments)(?:\/[A-Za-z0-9_.-]+(?:\/(?:releases|status|performance))?)?$/,
  /^\/api\/deployments\/[A-Za-z0-9_.-]+\/(?:allocations|benchmarks|diagnostics|history|snapshot)$/,
  /^\/api\/deployments\/[A-Za-z0-9_.-]+\/(?:candidates|control|reports|report-preview|shadow-diff)$/,
]

const publicApiWindowMs = 60_000
const publicApiClientLimit = 480
const publicApiGlobalLimit = 1_200
const publicApiConcurrentLimit = 16
const publicApiClients = new Map()
let publicApiGlobal = { startedAt: Date.now(), count: 0 }
let publicApiActive = 0

/** 限制公网查询的每分钟请求数及同时占用的后端连接。 */
function admitPublicApi(request, response) {
  const now = Date.now()
  if (now - publicApiGlobal.startedAt >= publicApiWindowMs) {
    publicApiGlobal = { startedAt: now, count: 0 }
  }
  if (publicApiClients.size >= 10_000) {
    for (const [address, entry] of publicApiClients) {
      if (now - entry.startedAt >= publicApiWindowMs) publicApiClients.delete(address)
    }
  }
  const address = clientAddress(request)
  const previous = publicApiClients.get(address)
  const client = previous && now - previous.startedAt < publicApiWindowMs
    ? previous : { startedAt: now, count: 0 }
  if (client.count >= publicApiClientLimit || publicApiGlobal.count >= publicApiGlobalLimit ||
      (!previous && publicApiClients.size >= 10_000)) {
    response.writeHead(429, { 'Retry-After': '60', 'Cache-Control': 'no-store' })
    response.end()
    return false
  }
  if (publicApiActive >= publicApiConcurrentLimit) {
    response.writeHead(503, { 'Retry-After': '1', 'Cache-Control': 'no-store' })
    response.end()
    return false
  }
  client.count += 1
  publicApiClients.set(address, client)
  publicApiGlobal.count += 1
  publicApiActive += 1
  let released = false
  const release = () => {
    if (!released) publicApiActive -= 1
    released = true
  }
  response.once('finish', release)
  response.once('close', release)
  return true
}

/** 分钟明细限定单日；全部决策允许固定事件水位、有界分页。 */
function publicHistoryQueryAllowed(request, pathname) {
  // 看盘按标的和周期分页，参数由后端按来源校验。
  if (pathname === '/api/terminal/history') return true
  if (!pathname.endsWith('/history') && !pathname.endsWith('/events')) return true
  const query = new URL(request.url, 'http://localhost').searchParams
  if (pathname.startsWith('/api/tradings/') || pathname.startsWith('/api/deployments/')) {
    const oneNumber = (key, maximum) => {
      const values = query.getAll(key)
      return values.length === 1 && /^\d{1,15}$/.test(values[0]) && Number(values[0]) <= maximum
    }
    if (!oneNumber('revision', Number.MAX_SAFE_INTEGER) || !oneNumber('cursor', Number.MAX_SAFE_INTEGER) || !oneNumber('limit', 50000)) return false
    const kinds = query.getAll('kind')
    if (kinds.length !== 1 || !['events', 'prices', 'snapshots'].includes(kinds[0])) return false
    const starts = query.getAll('start'), ends = query.getAll('end')
    if (kinds[0] === 'events' && starts.length === 0 && ends.length === 0) return Number(query.get('limit')) >= 1 && Number(query.get('limit')) <= 1000
    return starts.length === 1 && ends.length === 1 && /^\d{4}-\d{2}-\d{2}$/.test(starts[0]) && starts[0] === ends[0] && Number(query.get('limit')) >= 1
  }
  const start = query.getAll('start')
  const end = query.getAll('end')
  if (pathname.endsWith('/events') && start.length === 0 && end.length === 0) {
    return query.getAll('kind').length === 0 && ['source_sequence', 'cursor', 'limit'].every((key) => {
      const values = query.getAll(key)
      return values.length === 1 && /^\d{1,15}$/.test(values[0]) && (key !== 'limit' || Number(values[0]) >= 1 && Number(values[0]) <= 1000)
    })
  }
  if (start.length !== 1 || end.length !== 1 || !/^\d{4}-\d{2}-\d{2}$/.test(start[0]) || end[0] !== start[0]) return false
  const kind = query.getAll('kind')
  return pathname.endsWith('/events') ? kind.length === 0 : kind.length === 1 && ['equity', 'prices'].includes(kind[0])
}

const proxy = createProxyMiddleware({
  // 避免复用后端已超时关闭的连接，尤其是打开下一页时的首个请求。
  agent: new Agent({ keepAlive: false }),
  target: `http://${apiHost}:${apiPort}`,
  changeOrigin: true,
  proxyTimeout: timeout,
  on: {
    /** 入口固定访问身份；浏览器自报的控制秘密永不转发。 */
    proxyReq(proxyRequest, _request, response) {
      response.once('close', () => {
        if (!response.writableFinished) proxyRequest.destroy()
      })
      proxyRequest.removeHeader('x-quant-reader')
      if (publicTradingOnly) proxyRequest.setHeader('x-quant-reader', 'public')
    },
    proxyRes(proxyResponse) {
      if (publicTradingOnly) proxyResponse.headers['cache-control'] = 'private, no-store'
    },
    /** 上游不可达时返回真实网关错误，保留诊断日志。 */
    error(error, _request, response) {
      if (response.destroyed || response.writableEnded) return
      if (response.headersSent) return response.destroy(error)
      if (!response.headersSent) response.writeHead(502, { 'Content-Type': 'text/plain; charset=utf-8' })
      response.end('Backend proxy failed')
    },
  },
})
const compress = compression()
const staticFiles = sirv(dist, {
  single: true,
  // 生产构建可能在服务运行期间更新；每次查询磁盘以保持 HTML 与哈希资源一致。
  dev: true,
  etag: true,
  ignores: [/^\/assets(?:\/|$)/, /(?:^|\/)\./],
  /** 构建哈希资源长期缓存，页面入口及公共文件每次重新校验。 */
  setHeaders(response, pathname) {
    const immutable = pathname.startsWith('/assets/')
    response.setHeader('Cache-Control', immutable ? 'public, max-age=31536000, immutable' : publicTradingOnly ? 'private, no-store' : 'no-cache')
  },
})

/** 拒绝无效或跨站的请求目标，再向各路由交付已解析地址。 */
function originTarget(target) {
  if (!target?.startsWith('/') || target.startsWith('//') ||
      [...target].some((character) => character === '\\' || character.charCodeAt(0) <= 31)) {
    throw new Error('请求目标必须使用站内路径')
  }
  const url = new URL(target, 'http://localhost')
  if (url.pathname.startsWith('//')) throw new Error('请求目标不能切换站点')
  decodeURI(url.pathname)
  return url
}

/** 读取回跳地址，拒绝登录循环和业务接口作为目标。 */
function loginDestination(value) {
  try {
    const url = originTarget(value)
    if (url.pathname === '/login' || url.pathname.startsWith('/api')) return '/'
    return url.pathname + url.search + url.hash
  } catch {
    return '/'
  }
}

const server = createServer((request, response) => {
  response.setHeader('X-QRS-Web-Build', version)
  if (!publicTradingOnly && process.env.QRS_WEB_INSTANCE) {
    response.setHeader('X-QRS-Web-Instance', process.env.QRS_WEB_INSTANCE)
  }
  const start = performance.now()
  let route = 'other'
  response.once('close', () => {
    console.log(JSON.stringify({
      at: new Date().toISOString(), version, route, mode: publicTradingOnly ? 'public' : 'local',
      status: response.writableFinished ? response.statusCode : 499,
      elapsed_ms: Math.round(performance.now() - start),
    }))
  })
  let url
  try {
    url = originTarget(request.url)
    // 仅记录固定路由名，资源标识、查询参数和身份信息不进入日志。
    const match = /^\/api\/(overview|runtime-config|deployments|experiments|strategies|factors|data-jobs|data-runs|data-pipelines|market-watch|auth)(?:\/|$)/.exec(url.pathname)
    if (/^\/api\/terminal\/(symbols?|quotes|history|research|stream|indicators)$/.test(url.pathname)) {
      route = url.pathname
    } else if (match) {
      const suffix = /\/(status|history|market-review|candles|account-snapshot|performance|events)$/.exec(url.pathname)
      route = '/api/' + match[1] + (suffix ? '/:id/' + suffix[1] : '')
    } else if (url.pathname === '/' || url.pathname === '/health') route = url.pathname
    else if (url.pathname.startsWith('/assets/')) route = '/assets/:file'
  } catch {
    response.writeHead(400, { 'Cache-Control': 'no-store' })
    response.end('Invalid request target')
    return
  }
  const { pathname } = url
  if (pathname.startsWith('/api') && !['GET', 'HEAD', 'OPTIONS'].includes(request.method)) {
    const origin = request.headers.origin
    let sameOrigin = true
    if (origin) {
      try {
        sameOrigin = new URL(origin).host === request.headers.host
      } catch {
        sameOrigin = false
      }
    }
    if (request.headers['sec-fetch-site'] === 'cross-site' || !sameOrigin) {
      response.writeHead(403)
      response.end('Cross-origin writes forbidden')
      return
    }
  }
  if (pathname === '/api/runtime-config') {
    if (request.method !== 'GET') {
      response.writeHead(405, { Allow: 'GET' })
      response.end()
      return
    }
    if (publicTradingOnly) request.headers['x-quant-reader'] = 'public'
    else delete request.headers['x-quant-reader']
    void proxy(request, response)
    return
  }
  if (publicTradingOnly) {
    response.setHeader('Strict-Transport-Security', 'max-age=31536000')
    response.setHeader('X-Frame-Options', 'DENY')
    response.setHeader('Content-Security-Policy', "frame-ancestors 'none'")
    if (request.headers['x-forwarded-proto'] === 'http' && process.env.QRS_PUBLIC_ORIGIN) {
      if (request.method === 'GET' || request.method === 'HEAD') {
        response.writeHead(308, { Location: `${process.env.QRS_PUBLIC_ORIGIN}${request.url}`, 'Cache-Control': 'no-store' })
      } else {
        response.writeHead(403, { 'Cache-Control': 'no-store' })
      }
      response.end()
      return
    }
    response.setHeader('X-Content-Type-Options', 'nosniff')
    response.setHeader('Referrer-Policy', 'no-referrer')
    if (pathname === '/health') {
      response.setHeader('X-QRS-Health', 'public-frontend')
      response.writeHead(200, { 'Content-Type': 'text/plain; charset=utf-8', 'Cache-Control': 'no-store' })
      response.end('ok')
      return
    }
    if (pathname === '/api/auth/login') {
      if (request.method !== 'POST') {
        response.writeHead(405, { Allow: 'POST', 'Cache-Control': 'no-store' })
        response.end()
      } else {
        void handlePublicLogin(request, response)
      }
      return
    }
    if (pathname === '/api/auth/session') {
      if (request.method !== 'GET') {
        response.writeHead(405, { Allow: 'GET', 'Cache-Control': 'no-store' })
        response.end()
      } else {
        response.writeHead(200, { 'Content-Type': 'application/json', 'Cache-Control': 'no-store' })
        response.end(JSON.stringify({ authenticated: currentSession(request) !== null }))
      }
      return
    }
    if (pathname === '/api/auth/logout') {
      if (request.method !== 'POST') {
        response.writeHead(405, { Allow: 'POST', 'Cache-Control': 'no-store' })
        response.end()
      } else {
        const token = currentSession(request)
        if (token) endSession(token)
        setSessionCookie(response, '', 0)
        response.writeHead(204, { 'Cache-Control': 'no-store' })
        response.end()
      }
      return
    }
    // 指标仅计算已加载的价格序列。写接口继续在转发前拒绝。
    if (/^\/api\/market-watch\/(?:layouts|activate|delete|watchlist|previews)(?:\/|$)/.test(pathname)) {
      response.writeHead(currentSession(request) ? 403 : 401, { 'Cache-Control': 'private, no-store' })
      response.end()
      return
    }
    const indicators = pathname === '/api/terminal/indicators' && request.method === 'POST'
    if (pathname.startsWith('/api') && !indicators && !['GET', 'HEAD', 'OPTIONS'].includes(request.method)) {
      response.writeHead(403, { 'Cache-Control': 'no-store' })
      response.end('Public read-only endpoint')
      return
    }
    const token = currentSession(request)
    const authenticated = token !== null
    if (pathname === '/login' && authenticated || pathname === '/' && !authenticated) {
      const location = authenticated ? loginDestination(url.searchParams.get('return_to')) : '/login'
      response.writeHead(302, { Location: location, 'Cache-Control': 'no-store' })
      response.end()
      return
    }
    if (pathname.startsWith('/api')) {
      if (!authenticated) {
        response.writeHead(401, { 'Content-Type': 'application/json', 'Cache-Control': 'no-store' })
        response.end('{"detail":"请先登录"}')
        return
      }
      if (!admitPublicApi(request, response)) return
      if (request.url.length > 2048) {
        response.writeHead(414)
        response.end()
        return
      }
      if (indicators) {
        if (!request.headers.origin || request.headers['content-type']?.split(';')[0] !== 'application/json') {
          response.writeHead(403)
          response.end()
          return
        }
        // 仅接受浏览器提交的有界批次，覆盖最多 20,000 根 K 线。
        const size = Number(request.headers['content-length'])
        if (!Number.isSafeInteger(size) || size <= 0 || size > 2 * 1024 * 1024) {
          response.writeHead(413)
          response.end()
          return
        }
      } else if (request.method !== 'GET') {
        response.writeHead(403, { Allow: 'GET' })
        response.end()
        return
      } else if (!publicApiPaths.some((pattern) => pattern.test(pathname))) {
        response.writeHead(404)
        response.end()
        return
      }
      if (!publicHistoryQueryAllowed(request, pathname)) {
        response.writeHead(400)
        response.end()
        return
      }
      if (pathname === '/api/terminal/stream') {
        const { streams } = publicSessions.get(token)
        streams.add(response)
        response.once('close', () => streams.delete(response))
      }
      request.headers['x-quant-reader'] = 'public'
      void proxy(request, response)
      return
    }
    if (pathname !== '/login' && pathname !== '/favicon.svg' && !pathname.startsWith('/assets/') && !authenticated) {
      const target = new URLSearchParams({ return_to: pathname + url.search })
      response.writeHead(302, { Location: `/login?${target}`, 'Cache-Control': 'no-store' })
      response.end()
      return
    }
    if (!pathname.startsWith('/assets/')) response.setHeader('Cache-Control', 'private, no-store')
  }
  if (pathname === '/health' || pathname === '/api' || pathname.startsWith('/api/')) {
    delete request.headers['x-quant-reader']
    void proxy(request, response)
    return
  }
  if (request.method !== 'GET' && request.method !== 'HEAD') {
    response.writeHead(405, { Allow: 'GET, HEAD' })
    response.end()
    return
  }
  compress(request, response, () => staticFiles(request, response, () => {
    response.writeHead(404)
    response.end('Static resource not found')
  }))
})
server.setTimeout(timeout)
server.listen(webPort, host, () => {
  console.log(`[frontend] 构建浏览服务：http://${host}:${webPort}`)
})
return server
}

const mode = process.env.QRS_SERVE_MODE ?? (existsSync(authPath) ? 'both' : 'workspace')
if (!['workspace', 'public_readonly', 'both'].includes(mode)) throw new Error('前端服务模式无效')
export const servers = []
if (mode !== 'public_readonly') servers.push(startServer(false, port('QRS_FRONTEND_PORT', '16888')))
if (mode !== 'workspace') servers.push(startServer(true, port('QRS_PUBLIC_FRONTEND_PORT', '16889')))
/** 停止时关闭两个监听器，由 ops 统一管理实际进程。 */
function stopServers() {
  for (const server of servers) server.close()
}
process.on('SIGTERM', stopServers)
process.on('SIGINT', stopServers)
