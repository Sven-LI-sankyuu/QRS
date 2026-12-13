/** QRS 全屏品牌官网：无侧边栏沉浸式版式、滚动渐显叙事、Coding Agent TUI 流式动画与实时回测推演。 */
import { useEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { Link, useRouter } from '@tanstack/react-router'
import { createStackedAreaSeries } from '@tradingview/lwc-plugin-stacked-area-series'
import {
  AreaSeries,
  ColorType,
  LineSeries,
  LineStyle,
  createChart,
  type ISeriesApi,
  type Time,
} from 'lightweight-charts'
import {
  ArrowRight,
  BookOpen,
  Check,
  Copy,
  ExternalLink,
  Play,
  RotateCcw,
} from 'lucide-react'
import { QrsMark } from '@/components/icons'
import { useTheme } from '@/components/themes/appearance'
import { SiteFooter, StaticSiteHeader } from '@/components/site-chrome'
import { Button } from '@/components/ui/button'
import { cn } from '@/lib/utils'

const ASCII_COLS = 92
const ASCII_ROWS = 13
const ASCII_RAMP = '  .:-=+/\\#'

const TUI_PROMPT =
  '帮我测一下 SPY、TLT、GLD、DBC 的趋势轮动，强的多配、弱的转现金，看看三年表现和主要回撤。'

const TUI_STEPS = [
  {
    tag: 'skill',
    text: 'loaded qrs-workflow · 策略与冻结合同约束已生效',
    elapsed: '0.2s',
  },
  {
    tag: 'data',
    text: 'locked yahoo.us_equity.1d.adj · 4 ETFs (SPY/TLT/GLD/DBC)',
    elapsed: '0.8s',
  },
  {
    tag: 'code',
    text: 'registered strategy multi_asset_trend_vol · 参数模型校验通过',
    elapsed: '1.5s',
  },
  {
    tag: 'run',
    text: 'executed exp_20261205_matv · VN.py 3Y 组合回放 (10bps 成本)',
    elapsed: '3.6s',
  },
  {
    tag: 'audit',
    text: '4-layer ledger reconciled · weights + equity + trades 对平',
    elapsed: '3.9s',
  },
]

const TUI_REPLY =
  '回测已入库。三年年化 +10.7%，夏普 0.99，最大回撤 -7.2%（60/40 基准最大回撤 -12.9%）。弱势期转入现金和黄金有效压低了回撤，但在 2024 末权益单边拉升段略微落后基准；下一轮可测试缩短动量回看周期做对照。'

const DEPLOY_PROMPT =
  '帮我把 https://github.com/Sven-LI-sankyuu/QRS 部署到本地，跑通自带的案例并启动网页，确认我能打开页面查看实验结果。'

const SYSTEM_OBJECTS = [
  {
    index: '01',
    name: 'Strategy',
    label: '策略',
    summary: '完整的交易规则、仓位管理与多因子组合逻辑，处于整个研究和运行链条的中心。',
  },
  {
    index: '02',
    name: 'Factor',
    label: '因子',
    summary: '可重复使用的市场特征，记录最早可用时间，检验预测能力并防止研究用到未来数据。',
  },
  {
    index: '03',
    name: 'Experiment',
    label: '实验',
    summary: '封存当时的代码、数据、区间、参数与成本，让每条曲线都能追溯和重现。',
  },
  {
    index: '04',
    name: 'Deployment',
    label: '部署',
    summary: '在具体模拟或实盘账户上持续运行，按账户独立管理参数、风控和下单权限。',
  },
]

const CORE_CHOICES = [
  {
    index: '01',
    title: '停用语义混杂的 Alpha 架构层',
    body: '行业中的 Alpha 常同时指代特征、打分、超额收益截距与整套策略。系统只保留策略、因子、实验与部署四个正交对象，让代码边界与评价口径清晰明确。',
  },
  {
    index: '02',
    title: '给 Agent 配齐约束，研究员专注研究',
    body: '状态变更收归带严格校验的命令行与仓库内置技能，coding agent 独立完成数据合并、实验登记与异常排查；网页保持轻量只读，研究员专注策略与判断。',
  },
  {
    index: '03',
    title: 'VN.py 主框架双端复用，多引擎统一验账',
    body: '历史回测与持续交易默认复用 VN.py 的完整策略规则。MT5 等外部引擎通过标准回测包核对成交、费用和账户权益，再进入统一复盘界面。',
  },
  {
    index: '04',
    title: '研究留在独立工作区，出错直接暴露',
    body: '策略、因子和账户配置由工作区自己的 Git 管理。实验封存当时的研究条件，缺失数据、口径冲突和运行错误直接呈现，方便核查和修正。',
  },
]

const PORTFOLIO_ASSETS = [
  { symbol: 'SPY', label: '美股', color: '#5475a3' },
  { symbol: 'TLT', label: '长债', color: '#528a80' },
  { symbol: 'GLD', label: '黄金', color: '#9b7a56' },
  { symbol: 'DBC', label: '商品', color: '#8271a4' },
] as const

type YearSummary = {
  year: number
  ret: number | null
  maxDd: number | null
  active: boolean
}

type BacktestPoint = {
  date: string
  year: number
  cumReturn: number
  benchReturn: number
  drawdown: number
  cagr: number
  sharpe: number | null
  maxDd: number
  winRate: number
  trades: number
  turnoverAnnualized: number
  cumCostDrag: number
  weights: [number, number, number, number]
  cashWeight: number
  yearly: YearSummary[]
  regime: string
  insight: string
}

/** 确定性伪随机数生成器，保证每次打开页面复现同一套真实组合回放账本。 */
function mulberry32(seed: number) {
  let state = seed >>> 0
  return () => {
    state |= 0
    state = (state + 0x6d2b79f5) | 0
    let t = Math.imul(state ^ (state >>> 15), 1 | state)
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296
  }
}

/**
 * 实际运行一套 4 资产动量筛选 + 波动率倒数加权组合（SPY/TLT/GLD/DBC + 现金，10bps 交易成本），
 * 逐周实时计算累计收益、年化收益、滚动夏普、最大回撤、换手、费用拖累与分年度拆解。
 */
function buildBacktestSeries(): BacktestPoint[] {
  const rand = mulberry32(20261203)
  const randn = () =>
    Math.sqrt(-2 * Math.log(Math.max(1e-6, rand()))) * Math.cos(2 * Math.PI * rand())

  const totalWeeks = 150
  const assetRets: number[][] = [[], [], [], []]
  const baseVols = [0.023, 0.02, 0.017, 0.024]

  for (let i = 0; i < totalWeeks; i += 1) {
    let drifts: [number, number, number, number]
    if (i < 22) drifts = [0.0024, -0.002, 0.002, -0.0014]
    else if (i < 38) drifts = [-0.0048, -0.0046, -0.0024, 0.0016]
    else if (i < 74) drifts = [0.0038, 0.0004, 0.0034, 0.001]
    else if (i < 86) drifts = [-0.0038, 0.003, 0.0012, -0.0038]
    else if (i < 112) drifts = [0.0024, -0.0012, 0.003, 0.0024]
    else if (i < 128) drifts = [-0.0058, 0.0014, 0.0022, -0.0046]
    else drifts = [0.0028, 0.001, 0.0016, 0.0006]

    for (let a = 0; a < 4; a += 1) {
      assetRets[a].push(drifts[a] + randn() * baseVols[a])
    }
  }

  const rfWeek = 0.035 / 52
  const startMs = Date.UTC(2023, 0, 3)
  let nav = 1.0
  let bench = 1.0
  let peak = 1.0
  let maxDd = 0
  let weights: [number, number, number, number] = [0.25, 0.25, 0.25, 0]
  let cumTurnover = 0
  let cumCostDrag = 0
  let trades = 0
  let wins = 0
  const portRets: number[] = []

  // 分年度动态追踪（只基于截至当前周的真实净值）
  const yearStartNav: Record<number, number> = {}
  const yearPeakNav: Record<number, number> = {}
  const yearMaxDd: Record<number, number> = {}
  const yearLastNav: Record<number, number> = {}

  const points: BacktestPoint[] = []

  for (let i = 0; i < totalWeeks; i += 1) {
    if (i >= 12 && i % 3 === 0) {
      const scores = [0, 0, 0, 0]
      for (let a = 0; a < 4; a += 1) {
        let mom = 1
        let sumSq = 0
        for (let k = i - 12; k < i; k += 1) {
          mom *= 1 + assetRets[a][k]
          sumSq += assetRets[a][k] * assetRets[a][k]
        }
        const vol = Math.sqrt(sumSq / 12) * Math.sqrt(52)
        scores[a] = mom > 1.005 ? (mom - 1) / Math.max(vol, 0.08) : 0
      }

      const totalScore = scores.reduce((sum, v) => sum + v, 0)
      const next: [number, number, number, number] = [0, 0, 0, 0]
      if (totalScore > 0) {
        const activeCount = scores.filter((s) => s > 0).length
        const grossCap = activeCount >= 3 ? 0.92 : activeCount === 2 ? 0.78 : 0.52
        for (let a = 0; a < 4; a += 1) {
          next[a] = Math.min(0.45, (scores[a] / totalScore) * grossCap)
        }
      }

      let oneWayTurnover = 0
      for (let a = 0; a < 4; a += 1) {
        const diff = Math.abs(next[a] - weights[a])
        oneWayTurnover += diff
        if (diff > 0.02) trades += 1
      }
      cumTurnover += oneWayTurnover
      const stepCost = oneWayTurnover * 0.001
      cumCostDrag += stepCost * 100
      nav *= 1 - stepCost
      weights = next
    }

    const cashWeight = Math.max(0, 1 - (weights[0] + weights[1] + weights[2] + weights[3]))
    const weekRet =
      weights[0] * assetRets[0][i] +
      weights[1] * assetRets[1][i] +
      weights[2] * assetRets[2][i] +
      weights[3] * assetRets[3][i] +
      cashWeight * rfWeek
    const benchWeekRet = 0.6 * assetRets[0][i] + 0.4 * assetRets[1][i]

    nav *= 1 + weekRet
    bench *= 1 + benchWeekRet
    portRets.push(weekRet)
    if (weekRet > 0) wins += 1
    if (nav > peak) peak = nav
    const dd = (nav - peak) / peak
    if (dd < maxDd) maxDd = dd

    const dt = new Date(startMs + i * 7 * 86_400_000)
    const year = dt.getUTCFullYear()
    const date = `${year}-${String(dt.getUTCMonth() + 1).padStart(2, '0')}-${String(
      dt.getUTCDate(),
    ).padStart(2, '0')}`

    if (yearStartNav[year] === undefined) {
      yearStartNav[year] = nav / (1 + weekRet)
      yearPeakNav[year] = yearStartNav[year]
      yearMaxDd[year] = 0
    }
    if (nav > yearPeakNav[year]) yearPeakNav[year] = nav
    const yDd = (nav - yearPeakNav[year]) / yearPeakNav[year]
    if (yDd < yearMaxDd[year]) yearMaxDd[year] = yDd
    yearLastNav[year] = nav

    const yearly: YearSummary[] = [2023, 2024, 2025].map((y) => {
      if (yearStartNav[y] === undefined) {
        return { year: y, ret: null, maxDd: null, active: false }
      }
      return {
        year: y,
        ret: ((yearLastNav[y] - yearStartNav[y]) / yearStartNav[y]) * 100,
        maxDd: yearMaxDd[y] * 100,
        active: true,
      }
    })

    const elapsedYears = (i + 1) / 52
    const cagr = i >= 7 ? (Math.pow(nav, 1 / elapsedYears) - 1) * 100 : (nav - 1) * 100
    let sharpe: number | null = null
    if (i >= 7) {
      const mean = portRets.reduce((acc, v) => acc + v, 0) / portRets.length
      const variance =
        portRets.reduce((acc, v) => acc + (v - mean) * (v - mean), 0) / portRets.length
      const std = Math.sqrt(variance)
      sharpe = std > 1e-6 ? ((mean - rfWeek) / std) * Math.sqrt(52) : null
    }
    const turnoverAnnualized = cumTurnover / Math.max(elapsedYears, 0.25)

    const regime =
      cashWeight >= 0.35
        ? '防守降仓期'
        : dd < -0.045
          ? '震荡回撤期'
          : weights[0] >= 0.35 && weights[2] >= 0.2
            ? '股金共振期'
            : '跨资产轮动期'

    const insight =
      cashWeight >= 0.35
        ? `多资产动量转弱，现金权重自动升至 ${(cashWeight * 100).toFixed(0)}%，回撤控制在 ${(dd * 100).toFixed(1)}%。`
        : dd < -0.045
          ? `组合处于回撤段（${(dd * 100).toFixed(1)}%），趋势反转初期存在滞后，可与缩短动量窗口的实验做对照。`
          : weights[2] >= 0.25
            ? `黄金与权益同步走强，波动率倒数加权平衡单资产风险贡献，组合波动率低于 60/40 基准。`
            : `全样本夏普稳定在 ${sharpe === null ? '--' : sharpe.toFixed(2)}，以更低回撤换取稳健复利，但单边牛市尾段略滞后基准。`

    points.push({
      date,
      year,
      cumReturn: (nav - 1) * 100,
      benchReturn: (bench - 1) * 100,
      drawdown: dd * 100,
      cagr,
      sharpe,
      maxDd: maxDd * 100,
      winRate: (wins / (i + 1)) * 100,
      trades,
      turnoverAnnualized,
      cumCostDrag,
      weights: [weights[0], weights[1], weights[2], weights[3]],
      cashWeight,
      yearly,
      regime,
      insight,
    })
  }
  return points
}

/** 监测元素是否进入视口，用于滚动渐显与自动触发动画。 */
function useInView(threshold = 0.22) {
  const ref = useRef<HTMLDivElement | null>(null)
  const [visible, setVisible] = useState(false)

  useEffect(() => {
    const node = ref.current
    if (!node) return
    if (typeof IntersectionObserver === 'undefined') {
      const id = window.setTimeout(() => setVisible(true), 0)
      return () => window.clearTimeout(id)
    }
    const observer = new IntersectionObserver(
      (entries) => {
        if (entries.some((entry) => entry.isIntersecting)) {
          setVisible(true)
          observer.disconnect()
        }
      },
      { threshold },
    )
    observer.observe(node)
    return () => observer.disconnect()
  }, [threshold])

  return { ref, visible }
}

/** 通用滚动渐显容器：下滑进入视口时安静浮现。 */
function ScrollReveal({
  children,
  className,
  id,
}: {
  children: ReactNode
  className?: string
  id?: string
}) {
  const { ref, visible } = useInView(0.14)
  return (
    <div
      id={id}
      ref={ref}
      className={cn(
        'transition-[opacity,transform] duration-700 ease-out will-change-[opacity,transform]',
        visible ? 'translate-y-0 opacity-100' : 'translate-y-7 opacity-0',
        className,
      )}
    >
      {children}
    </div>
  )
}

/** 生成 45°/135° 双轨驻波干涉 ASCII 字符矩阵，全系统等宽字体零缺字。 */
function renderAsciiFrame(phase: number): string {
  const rows: string[] = []
  const maxIndex = ASCII_RAMP.length - 1
  for (let y = 0; y < ASCII_ROWS; y += 1) {
    let line = ''
    const ny = (y - (ASCII_ROWS - 1) / 2) * 0.42
    for (let x = 0; x < ASCII_COLS; x += 1) {
      const nx = (x - (ASCII_COLS - 1) / 2) * 0.14
      const diagA = Math.sin((nx + ny) * 1.15 - phase)
      const diagB = Math.cos((nx - ny) * 0.92 + phase * 0.62)
      const envelope = Math.exp(-(nx * nx) / 36 - (ny * ny) / 7.5)
      const intensity = (diagA * 0.54 + diagB * 0.46 + 1) * 0.5 * (0.22 + 0.78 * envelope)
      const index = Math.max(0, Math.min(maxIndex, Math.floor(intensity * maxIndex)))
      line += ASCII_RAMP[index]
    }
    rows.push(line)
  }
  return rows.join('\n')
}

/** 全幅冷淡 ASCII 字符画驻波背景。 */
function AsciiSignalField() {
  const [frame, setFrame] = useState<string>(() => renderAsciiFrame(0.9))

  useEffect(() => {
    if (window.matchMedia('(prefers-reduced-motion: reduce)').matches) return
    let phase = 0.9
    const timer = window.setInterval(() => {
      phase += 0.075
      setFrame(renderAsciiFrame(phase))
    }, 95)
    return () => window.clearInterval(timer)
  }, [])

  return (
    <pre
      aria-hidden="true"
      className="pointer-events-none select-none overflow-hidden text-center font-mono text-[11px] leading-[1.6] tracking-[0.26em] text-foreground/[0.09] [mask-image:radial-gradient(ellipse_88%_76%_at_50%_50%,#000_32%,transparent_100%)] dark:text-foreground/[0.15] sm:text-xs"
    >
      {frame}
    </pre>
  )
}

/** Coding Agent TUI 流式输出动画：进入视口后自动逐字输出对话、工具调用树与分析结论。 */
function AgentTuiSection() {
  const { ref, visible } = useInView(0.25)
  const [tick, setTick] = useState(0)

  const promptLen = TUI_PROMPT.length
  const stepsStart = promptLen + 8
  const stepStride = 11
  const replyStart = stepsStart + TUI_STEPS.length * stepStride + 6
  const totalTicks = replyStart + TUI_REPLY.length + 52

  useEffect(() => {
    if (!visible) return
    if (window.matchMedia('(prefers-reduced-motion: reduce)').matches) {
      const id = window.setTimeout(() => setTick(replyStart + TUI_REPLY.length), 0)
      return () => window.clearTimeout(id)
    }
    const timer = window.setInterval(() => {
      setTick((prev) => (prev + 1) % totalTicks)
    }, 52)
    return () => window.clearInterval(timer)
  }, [visible, replyStart, totalTicks])

  const promptChars = Math.min(promptLen, tick)
  const shownSteps =
    tick < stepsStart
      ? 0
      : Math.min(TUI_STEPS.length, Math.floor((tick - stepsStart) / stepStride) + 1)
  const replyChars = tick < replyStart ? 0 : Math.min(TUI_REPLY.length, tick - replyStart)
  const isTypingPrompt = tick < promptLen
  const isRunningSteps = tick >= stepsStart && tick < replyStart
  const isTypingReply = tick >= replyStart && replyChars < TUI_REPLY.length
  const statusLabel = isTypingPrompt
    ? 'INPUT'
    : isRunningSteps
      ? 'EXECUTING'
      : isTypingReply
        ? 'STREAMING'
        : 'COMPLETED'

  return (
    <section
      id="tui"
      ref={ref}
      className="mx-auto flex min-h-[82svh] w-full max-w-6xl scroll-mt-14 items-center px-6 py-24 lg:px-10"
    >
      <div className="grid w-full grid-cols-1 items-center gap-12 lg:grid-cols-12 lg:gap-14">
        <div className="space-y-5 lg:col-span-4">
          <div className="font-mono text-xs uppercase tracking-[0.16em] text-muted-foreground">
            01 / CODING AGENT TUI
          </div>
          <h2 className="text-3xl font-semibold leading-[1.18] tracking-tight text-foreground sm:text-4xl">
            说清研究想法，
            <br />
            其余交给 Agent
          </h2>
          <p className="text-sm leading-7 text-muted-foreground">
            仓库已经为 coding agent 配齐研究规范、数据校验和技能约束。研究员只需专注市场假设与交易判断，像跟同事讨论一样描述目标，agent 会自主完成数据锁定、代码实现、冻结实验与账本核对。
          </p>
        </div>

        <div className="lg:col-span-8">
          <div className="overflow-hidden rounded-xl border border-zinc-800 bg-zinc-950 text-zinc-100 shadow-sm">
            {/* TUI 顶栏 */}
            <div className="flex items-center justify-between border-b border-zinc-800 bg-zinc-900/70 px-4 py-2.5 font-mono text-[11px] text-zinc-400">
              <div className="flex items-center gap-2.5">
                <span className="inline-flex items-center gap-1.5 text-zinc-200">
                  <span className="size-1.5 rounded-full bg-zinc-200" />
                  qrs-agent
                </span>
                <span className="text-zinc-600">~/QRS</span>
              </div>
              <span className="tracking-wider text-zinc-400">
                SYNTHETIC DEMO · {statusLabel}
              </span>
            </div>

            {/* TUI 主体流式区域 */}
            <div className="min-h-[360px] space-y-5 p-5 font-mono text-xs leading-6 sm:p-6">
              {/* 人类输入流 */}
              <div className="space-y-1.5">
                <div className="text-[10px] uppercase tracking-wider text-zinc-500">USER</div>
                <div className="rounded-md border border-zinc-800 bg-zinc-900/60 px-3.5 py-2.5 font-sans text-sm leading-6 text-zinc-100">
                  <span className="mr-2 font-mono text-zinc-500">&gt;</span>
                  {TUI_PROMPT.slice(0, promptChars)}
                  {isTypingPrompt && (
                    <span
                      aria-hidden="true"
                      className="qrs-cursor-blink ml-0.5 inline-block h-3.5 w-1.5 translate-y-0.5 bg-zinc-200"
                    />
                  )}
                </div>
              </div>

              {/* Agent 工具调用树 */}
              <div className="space-y-1.5">
                <div className="text-[10px] uppercase tracking-wider text-zinc-500">
                  HARNESS TRACE
                </div>
                <div className="space-y-1 text-[11px] sm:text-xs">
                  {TUI_STEPS.map((step, idx) => {
                    const active = idx < shownSteps
                    const current = idx === shownSteps - 1 && isRunningSteps
                    const prefix = idx === TUI_STEPS.length - 1 ? '└─' : '├─'
                    return (
                      <div
                        key={step.tag}
                        className={cn(
                          'flex items-baseline justify-between gap-3 transition-opacity duration-200',
                          active ? 'opacity-100' : 'opacity-0',
                        )}
                      >
                        <div className="min-w-0 truncate">
                          <span className="mr-2 text-zinc-600">{prefix}</span>
                          <span className="mr-2 inline-block w-12 text-zinc-400">[{step.tag}]</span>
                          <span className="text-zinc-200">{step.text}</span>
                          {current && (
                            <span
                              aria-hidden="true"
                              className="qrs-cursor-blink ml-1 inline-block h-3 w-1.5 translate-y-0.5 bg-zinc-300"
                            />
                          )}
                        </div>
                        <span className="shrink-0 tabular-nums text-zinc-500">{step.elapsed}</span>
                      </div>
                    )
                  })}
                </div>
              </div>

              {/* Agent 流式分析输出 */}
              <div
                className={cn(
                  'space-y-1.5 border-t border-zinc-800/80 pt-4 transition-opacity duration-300',
                  tick >= replyStart ? 'opacity-100' : 'opacity-0',
                )}
              >
                <div className="text-[10px] uppercase tracking-wider text-zinc-500">SUMMARY</div>
                <p className="font-sans text-sm leading-7 text-zinc-300">
                  {TUI_REPLY.slice(0, replyChars)}
                  {isTypingReply && (
                    <span
                      aria-hidden="true"
                      className="qrs-cursor-blink ml-0.5 inline-block h-3.5 w-1.5 translate-y-0.5 bg-zinc-200"
                    />
                  )}
                </p>
              </div>
            </div>

            {/* TUI 底部状态条 */}
            <div className="flex items-center justify-between gap-3 border-t border-zinc-800 bg-zinc-900/50 px-4 py-2 font-mono text-[10px] text-zinc-500">
              <span className="truncate">skills: qrs-workflow · qrs-data · qrs-deployment · research-factor</span>
              <div className="flex shrink-0 items-center gap-2.5">
                <span>{statusLabel === 'COMPLETED' ? 'READY · 3.9s' : 'STREAMING'}</span>
                {statusLabel === 'COMPLETED' && (
                  <button
                    type="button"
                    onClick={() => setTick(0)}
                    aria-label="重播演示"
                    className="inline-flex items-center gap-1 text-zinc-400 transition-colors hover:text-zinc-100"
                  >
                    <RotateCcw className="size-3" />
                  </button>
                )}
              </div>
            </div>
          </div>
        </div>
      </div>
    </section>
  )
}

/** 监听当前明暗主题状态（同时兼容 ThemeProvider 与直接切换 html.dark 类）。 */
function useDarkClass() {
  const { resolvedTheme } = useTheme()
  const [domDark, setDomDark] = useState(() =>
    typeof document !== 'undefined' ? document.documentElement.classList.contains('dark') : false,
  )

  useEffect(() => {
    const root = document.documentElement
    const observer = new MutationObserver(() => {
      setDomDark(root.classList.contains('dark'))
    })
    observer.observe(root, { attributes: true, attributeFilter: ['class'] })
    return () => observer.disconnect()
  }, [])

  return resolvedTheme === 'dark' || domDark
}

/** TradingView Lightweight Charts 实时回测演示区：净值、回撤、多资产堆积权重与全实时指标。 */
function LiveBacktestSection() {
  const { ref, visible } = useInView(0.2)
  const dark = useDarkClass()
  const points = useMemo(() => buildBacktestSeries(), [])
  const [cursor, setCursor] = useState(points.length - 1)

  const equityHostRef = useRef<HTMLDivElement | null>(null)
  const drawdownHostRef = useRef<HTMLDivElement | null>(null)
  const weightHostRef = useRef<HTMLDivElement | null>(null)
  const equityChartRef = useRef<ReturnType<typeof createChart> | null>(null)
  const drawdownChartRef = useRef<ReturnType<typeof createChart> | null>(null)
  const weightChartRef = useRef<ReturnType<typeof createChart> | null>(null)
  const equitySeriesRef = useRef<ISeriesApi<'Area'> | null>(null)
  const benchSeriesRef = useRef<ISeriesApi<'Line'> | null>(null)
  const drawdownSeriesRef = useRef<ISeriesApi<'Area'> | null>(null)
  const weightSeriesRef = useRef<ReturnType<typeof createStackedAreaSeries<Time>> | null>(null)

  const percentFormatter = (value: number) =>
    `${value > 0 ? '+' : ''}${value.toFixed(1)}%`
  const weightFormatter = (value: number) => `${value.toFixed(0)}%`

  // 初始化三联 TradingView Lightweight Charts（净值 + 回撤 + 多资产阶梯堆积权重）
  useEffect(() => {
    const eqHost = equityHostRef.current
    const ddHost = drawdownHostRef.current
    const wtHost = weightHostRef.current
    if (!eqHost || !ddHost || !wtHost) return

    const textColor = dark ? '#a1a1aa' : '#52525b'
    const gridColor = dark ? '#27272a' : '#f1f1f1'
    const borderColor = dark ? '#3f3f46' : '#e4e4e7'
    const lineInk = dark ? '#fafafa' : '#09090b'
    const benchInk = dark ? '#71717a' : '#a1a1aa'
    const labelBg = dark ? '#fafafa' : '#18181b'

    const commonOptions = {
      autoSize: true,
      handleScroll: false,
      handleScale: false,
      layout: {
        background: { type: ColorType.Solid, color: 'transparent' },
        textColor,
        fontFamily: 'ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace',
        fontSize: 11,
        attributionLogo: false,
      },
      grid: {
        vertLines: { color: gridColor },
        horzLines: { color: gridColor },
      },
      rightPriceScale: {
        borderColor,
        scaleMargins: { top: 0.12, bottom: 0.08 },
      },
      crosshair: {
        vertLine: { labelBackgroundColor: labelBg, color: borderColor },
        horzLine: { labelBackgroundColor: labelBg, color: borderColor },
      },
    }

    const eqChart = createChart(eqHost, {
      ...commonOptions,
      height: 196,
      timeScale: { borderColor, visible: false, fixLeftEdge: true, fixRightEdge: true },
    })
    const ddChart = createChart(ddHost, {
      ...commonOptions,
      height: 82,
      rightPriceScale: { borderColor, scaleMargins: { top: 0.14, bottom: 0.12 } },
      timeScale: { borderColor, visible: false, fixLeftEdge: true, fixRightEdge: true },
    })
    const wtChart = createChart(wtHost, {
      ...commonOptions,
      height: 118,
      rightPriceScale: { borderColor, scaleMargins: { top: 0.06, bottom: 0.04 } },
      timeScale: { borderColor, visible: true, fixLeftEdge: true, fixRightEdge: true },
      localization: { priceFormatter: weightFormatter },
    })

    const maxRet = Math.max(...points.map((p) => Math.max(p.cumReturn, p.benchReturn)), 38) + 5
    const minRet = Math.min(...points.map((p) => Math.min(p.cumReturn, p.benchReturn)), -6) - 3
    const minDd = Math.min(...points.map((p) => p.drawdown), -8) - 1.5

    const benchSeries = eqChart.addSeries(LineSeries, {
      color: benchInk,
      lineWidth: 1,
      lineStyle: LineStyle.Dashed,
      priceLineVisible: false,
      lastValueVisible: false,
      priceFormat: { type: 'custom', formatter: percentFormatter, minMove: 0.1 },
      autoscaleInfoProvider: () => ({ priceRange: { minValue: minRet, maxValue: maxRet } }),
    })
    const equitySeries = eqChart.addSeries(AreaSeries, {
      lineColor: lineInk,
      topColor: dark ? 'rgba(250, 250, 250, 0.13)' : 'rgba(9, 9, 11, 0.10)',
      bottomColor: 'rgba(0, 0, 0, 0)',
      lineWidth: 2,
      priceLineVisible: false,
      lastValueVisible: true,
      priceFormat: { type: 'custom', formatter: percentFormatter, minMove: 0.1 },
      autoscaleInfoProvider: () => ({ priceRange: { minValue: minRet, maxValue: maxRet } }),
    })
    const drawdownSeries = ddChart.addSeries(AreaSeries, {
      lineColor: dark ? '#a1a1aa' : '#52525b',
      topColor: dark ? 'rgba(161, 161, 170, 0.24)' : 'rgba(82, 82, 91, 0.20)',
      bottomColor: 'rgba(0, 0, 0, 0)',
      invertFilledArea: true,
      lineWidth: 1,
      priceLineVisible: false,
      lastValueVisible: false,
      priceFormat: { type: 'custom', formatter: percentFormatter, minMove: 0.1 },
      autoscaleInfoProvider: () => ({ priceRange: { minValue: minDd, maxValue: 0 } }),
    })
    const weightSeries = createStackedAreaSeries(wtChart, {
      colors: PORTFOLIO_ASSETS.map((asset) => ({
        line: asset.color,
        area: `${asset.color}b8`,
      })),
      lineWidth: 1,
      lineVisible: false,
      lineType: 'step',
      percent: false,
      priceLineVisible: false,
      lastValueVisible: false,
      autoscaleInfoProvider: () => ({ priceRange: { minValue: 0, maxValue: 100 } }),
    })

    equityChartRef.current = eqChart
    drawdownChartRef.current = ddChart
    weightChartRef.current = wtChart
    equitySeriesRef.current = equitySeries
    benchSeriesRef.current = benchSeries
    drawdownSeriesRef.current = drawdownSeries
    weightSeriesRef.current = weightSeries

    return () => {
      equityChartRef.current = null
      drawdownChartRef.current = null
      weightChartRef.current = null
      equitySeriesRef.current = null
      benchSeriesRef.current = null
      drawdownSeriesRef.current = null
      weightSeriesRef.current = null
      eqChart.remove()
      ddChart.remove()
      wtChart.remove()
    }
  }, [dark, points])

  // 同步刷新三联 TradingView 图表（完整时间轴 + 尾部空白占位，三图横轴严格对齐）
  useEffect(() => {
    const eq = equitySeriesRef.current
    const bench = benchSeriesRef.current
    const dd = drawdownSeriesRef.current
    const wt = weightSeriesRef.current
    const eqChart = equityChartRef.current
    const ddChart = drawdownChartRef.current
    const wtChart = weightChartRef.current
    if (!eq || !bench || !dd || !wt || !eqChart || !ddChart || !wtChart) return

    eq.setData(
      points.map((pt, i) =>
        i <= cursor ? { time: pt.date as Time, value: pt.cumReturn } : { time: pt.date as Time },
      ),
    )
    bench.setData(
      points.map((pt, i) =>
        i <= cursor ? { time: pt.date as Time, value: pt.benchReturn } : { time: pt.date as Time },
      ),
    )
    dd.setData(
      points.map((pt, i) =>
        i <= cursor ? { time: pt.date as Time, value: pt.drawdown } : { time: pt.date as Time },
      ),
    )
    wt.setData(
      points.map((pt, i) =>
        i <= cursor
          ? { time: pt.date as Time, values: pt.weights.map((w) => w * 100) }
          : { time: pt.date as Time, values: [] },
      ),
    )
    const range = { from: 0, to: points.length - 1 }
    eqChart.timeScale().setVisibleLogicalRange(range)
    ddChart.timeScale().setVisibleLogicalRange(range)
    wtChart.timeScale().setVisibleLogicalRange(range)
  }, [cursor, dark, points])

  // 进入视口后自动平滑播放时间轴
  useEffect(() => {
    if (!visible) return
    if (window.matchMedia('(prefers-reduced-motion: reduce)').matches) return
    let rafId = 0
    let startTime = 0
    const sweepMs = 10500
    const holdMs = 3800
    const cycleMs = sweepMs + holdMs

    const frame = (now: number) => {
      if (!startTime) startTime = now
      const elapsed = (now - startTime) % cycleMs
      const progress = Math.min(1, elapsed / sweepMs)
      const nextIndex = Math.max(8, Math.floor(progress * (points.length - 1)))
      setCursor(nextIndex)
      rafId = window.requestAnimationFrame(frame)
    }

    rafId = window.requestAnimationFrame(frame)
    return () => window.cancelAnimationFrame(rafId)
  }, [visible, points.length])

  const current = points[cursor] ?? points[points.length - 1]
  const excess = current.cumReturn - current.benchReturn
  const grossExposure = (1 - current.cashWeight) * 100

  return (
    <section
      id="backtest"
      ref={ref}
      className="mx-auto flex min-h-[88svh] w-full max-w-6xl scroll-mt-14 flex-col justify-center gap-10 px-6 py-24 lg:px-10"
    >
      <div className="flex flex-col justify-between gap-4 md:flex-row md:items-end">
        <div className="space-y-3">
          <div className="font-mono text-xs uppercase tracking-[0.16em] text-muted-foreground">
            02 / VISUALIZATION &amp; CO-ANALYSIS
          </div>
          <h2 className="text-3xl font-semibold tracking-tight text-foreground sm:text-4xl">
            净值、权重与归因，人机共同复盘
          </h2>
          <div className="font-mono text-[10px] tracking-wider text-muted-foreground">
            SYNTHETIC DEMO · 4-ASSET MOMENTUM
          </div>
        </div>
        <p className="max-w-md text-sm leading-7 text-muted-foreground">
          全屏对照市场、账户和实仓，自由调整图表比例。点击成交，查看策略当时记录的指标线和决策依据。把 TradingView Pine 公式交给 Coding Agent 转写为 Python 因子，核对数据可知时间后，可用于叠图、统计、回测与部署。
        </p>
      </div>

      <div className="overflow-hidden rounded-xl border bg-card">
        {/* 顶部全实时滚动绩效条（全部由当前时间步真实账本计算） */}
        <div className="grid grid-cols-2 divide-x divide-y border-b bg-muted/25 font-mono tabular-nums sm:grid-cols-3 lg:grid-cols-6 lg:divide-y-0">
          {[
            { label: '日期', value: current.date },
            {
              label: '累计收益',
              value: `${current.cumReturn >= 0 ? '+' : ''}${current.cumReturn.toFixed(1)}%`,
            },
            {
              label: '年化收益',
              value: `${current.cagr >= 0 ? '+' : ''}${current.cagr.toFixed(1)}%`,
            },
            {
              label: '夏普比率',
              value: current.sharpe === null ? '--' : current.sharpe.toFixed(2),
            },
            { label: '最大回撤', value: `${current.maxDd.toFixed(1)}%` },
            { label: '周胜率', value: `${current.winRate.toFixed(1)}%` },
          ].map((metric) => (
            <div key={metric.label} className="space-y-1 px-4 py-3.5">
              <div className="font-sans text-[11px] text-muted-foreground">{metric.label}</div>
              <div className="text-base font-semibold tracking-tight text-foreground">
                {metric.value}
              </div>
            </div>
          ))}
        </div>

        {/* 左 8 列三联 TradingView（累计收益 + 水下回撤 + 多资产堆积权重）+ 右 4 列实时同源分析 */}
        <div className="grid grid-cols-1 lg:grid-cols-12">
          <div className="p-4 sm:p-6 lg:col-span-8 lg:border-r">
            <div className="mb-2.5 flex flex-wrap items-center justify-between gap-2 text-xs text-muted-foreground">
              <div className="flex flex-wrap items-center gap-4">
                <span className="inline-flex items-center gap-1.5 font-mono text-foreground">
                  <span className="inline-block h-0.5 w-4 bg-foreground" />
                  multi_asset_trend_vol
                </span>
                <span className="inline-flex items-center gap-1.5 font-mono">
                  <span className="inline-block h-0.5 w-4 border-t border-dashed border-muted-foreground" />
                  60/40 基准
                </span>
              </div>
              <span className="rounded border px-2 py-0.5 font-mono text-[10px] text-foreground">
                {current.regime}
              </span>
            </div>

            <div ref={equityHostRef} className="w-full" />

            <div className="mt-3 border-t pt-2.5">
              <div className="mb-1 flex items-center justify-between font-mono text-[10px] text-muted-foreground">
                <span>DRAWDOWN</span>
                <span>CURRENT {current.drawdown.toFixed(1)}%</span>
              </div>
              <div ref={drawdownHostRef} className="w-full" />
            </div>

            <div className="mt-3 border-t pt-2.5">
              <div className="mb-1.5 flex flex-wrap items-center justify-between gap-2 font-mono text-[10px] text-muted-foreground">
                <span>PORTFOLIO WEIGHTS</span>
                <div className="flex flex-wrap items-center gap-3 tabular-nums">
                  {PORTFOLIO_ASSETS.map((asset, idx) => (
                    <span key={asset.symbol} className="inline-flex items-center gap-1 text-foreground">
                      <span
                        className="inline-block size-2 rounded-[2px]"
                        style={{ backgroundColor: asset.color }}
                      />
                      {asset.symbol} {(current.weights[idx] * 100).toFixed(0)}%
                    </span>
                  ))}
                  <span className="text-muted-foreground">
                    CASH {(current.cashWeight * 100).toFixed(0)}%
                  </span>
                </div>
              </div>
              <div ref={weightHostRef} className="w-full" />
            </div>
          </div>

          <div className="flex flex-col divide-y border-t bg-muted/20 lg:col-span-4 lg:border-t-0">
            {/* 模块 A：实时动态计算的年度拆解 */}
            <div className="space-y-3 p-5">
              <div className="flex items-center justify-between font-mono text-[11px] text-muted-foreground">
                <span>ANNUAL BREAKDOWN</span>
                <span>
                  VS 60/40 {excess >= 0 ? '+' : ''}
                  {excess.toFixed(1)}%
                </span>
              </div>
              <div className="divide-y overflow-hidden rounded-md border bg-background/80 font-mono text-xs tabular-nums">
                <div className="grid grid-cols-3 bg-muted/40 px-3 py-1.5 font-sans text-[11px] text-muted-foreground">
                  <span>年度</span>
                  <span className="text-right">区间收益</span>
                  <span className="text-right">年内回撤</span>
                </div>
                {current.yearly.map((row) => (
                  <div
                    key={row.year}
                    className={cn(
                      'grid grid-cols-3 px-3 py-2 transition-opacity duration-300',
                      row.active ? 'opacity-100' : 'opacity-30',
                    )}
                  >
                    <span className="font-semibold">{row.year}</span>
                    <span className="text-right">
                      {row.ret === null ? '--' : `${row.ret >= 0 ? '+' : ''}${row.ret.toFixed(1)}%`}
                    </span>
                    <span className="text-right text-muted-foreground">
                      {row.maxDd === null ? '--' : `${row.maxDd.toFixed(1)}%`}
                    </span>
                  </div>
                ))}
              </div>
            </div>

            {/* 模块 B：全实时计算的组合仓位与成本事实 */}
            <div className="space-y-3 p-5">
              <div className="font-mono text-[11px] text-muted-foreground">EXECUTION METRICS</div>
              <dl className="space-y-2.5 text-xs">
                {[
                  { k: '累计调仓笔数', v: `${current.trades} 笔` },
                  {
                    k: '当前风险敞口 / 现金',
                    v: `${grossExposure.toFixed(0)}% / ${(current.cashWeight * 100).toFixed(0)}%`,
                  },
                  { k: '年化单边换手', v: `${current.turnoverAnnualized.toFixed(1)}×` },
                  { k: '累计费用拖累', v: `-${current.cumCostDrag.toFixed(2)}%` },
                ].map((item) => (
                  <div key={item.k} className="flex items-center justify-between">
                    <dt className="text-muted-foreground">{item.k}</dt>
                    <dd className="font-mono tabular-nums text-foreground">{item.v}</dd>
                  </div>
                ))}
              </dl>
            </div>

            {/* 模块 C：同源 Agent 归因摘要 */}
            <div className="flex-1 space-y-2.5 p-5">
              <div className="flex items-center justify-between font-mono text-[11px] text-muted-foreground">
                <span>AGENT ATTRIBUTION</span>
                <span>SYNCED</span>
              </div>
              <p className="text-xs leading-6 text-foreground/85">{current.insight}</p>
            </div>
          </div>
        </div>
      </div>
    </section>
  )
}

/** Dual-Weight Weave 反色建筑剖面与四大正交对象（自主呼吸节律，无需点击）。 */
function WeaveMonolithSection() {
  const [focus, setFocus] = useState<'all' | 'strategy' | 'factor'>('all')
  const [hovered, setHovered] = useState(false)

  useEffect(() => {
    if (hovered) return
    if (window.matchMedia('(prefers-reduced-motion: reduce)').matches) return
    const order: Array<'all' | 'strategy' | 'factor'> = ['all', 'strategy', 'factor']
    let idx = 0
    const timer = window.setInterval(() => {
      idx = (idx + 1) % order.length
      setFocus(order[idx])
    }, 3600)
    return () => window.clearInterval(timer)
  }, [hovered])

  const strategyOpacity = focus === 'factor' ? 0.2 : 1
  const factorOpacity = focus === 'strategy' ? 0.2 : 1

  return (
    <section
      id="weave"
      className="w-full scroll-mt-14 border-y border-zinc-800 bg-zinc-950 text-zinc-50 dark:bg-zinc-900/60"
    >
      <div className="mx-auto grid w-full max-w-6xl grid-cols-1 lg:grid-cols-12">
        <div
          className="flex flex-col justify-between gap-8 border-b border-zinc-800 px-6 py-16 lg:col-span-5 lg:border-b-0 lg:border-r lg:px-10 lg:py-24"
          onMouseEnter={() => setHovered(true)}
          onMouseLeave={() => setHovered(false)}
        >
          <div className="flex items-center justify-between font-mono text-[11px] uppercase tracking-wider text-zinc-400">
            <span>03 / DUAL-WEIGHT WEAVE</span>
            <span>45° / 135°</span>
          </div>

          <div className="flex items-center justify-center py-4">
            <svg
              xmlns="http://www.w3.org/2000/svg"
              viewBox="0 0 260 220"
              className="h-56 w-full max-w-[270px] text-zinc-50"
              role="img"
              aria-label="QRS Dual-Weight Weave 双轨编织标志结构"
            >
              <g stroke="#27272a" strokeWidth="0.9">
                <line x1="16" y1="110" x2="244" y2="110" strokeDasharray="3 4" />
                <line x1="130" y1="12" x2="130" y2="208" strokeDasharray="3 4" />
                <circle cx="130" cy="110" r="76" fill="none" />
                <circle
                  cx="130"
                  cy="110"
                  r="86"
                  fill="none"
                  stroke="#3f3f46"
                  strokeDasharray="2 8"
                  className="qrs-orbit-drift"
                />
                <rect
                  x="92"
                  y="72"
                  width="76"
                  height="76"
                  fill="none"
                  transform="rotate(45 130 110)"
                />
              </g>
              <g
                transform="translate(52 32) scale(6.5)"
                fill="none"
                stroke="currentColor"
                strokeLinecap="round"
                strokeLinejoin="round"
              >
                <g
                  transform="rotate(45 12 12)"
                  strokeWidth="2.55"
                  style={{ opacity: strategyOpacity, transition: 'opacity 420ms ease' }}
                >
                  <path d="M17.498 8.244A3.85 3.85 0 0 1 16.65 15.85H9.8" />
                  <path d="M6.502 15.756A3.85 3.85 0 0 1 7.35 8.15H14.2" />
                </g>
                <g
                  transform="rotate(135 12 12)"
                  strokeWidth="1.15"
                  style={{ opacity: factorOpacity, transition: 'opacity 420ms ease' }}
                >
                  <path d="M18.226 8.488A3.85 3.85 0 0 1 16.65 15.85H10.55" />
                  <path d="M5.774 15.512A3.85 3.85 0 0 1 7.35 8.15H13.45" />
                </g>
              </g>
              <g className="fill-zinc-400 font-mono text-[9px]">
                <text x="16" y="26">
                  STRATEGY 2.55
                </text>
                <text x="182" y="206">
                  FACTOR 1.15
                </text>
              </g>
            </svg>
          </div>

          <div className="space-y-2 border-t border-zinc-800 pt-5 font-mono text-xs text-zinc-400">
            <div className="flex items-center gap-3 text-[11px]">
              <span className={focus === 'strategy' ? 'text-zinc-50' : 'text-zinc-500'}>
                STRATEGY 2.55
              </span>
              <span className="text-zinc-700">/</span>
              <span className={focus === 'factor' ? 'text-zinc-50' : 'text-zinc-500'}>
                FACTOR 1.15
              </span>
            </div>
            <p className="font-sans text-xs leading-6 text-zinc-400">
              {focus === 'strategy'
                ? '粗实主轨表达策略研究与冻结执行主干。'
                : focus === 'factor'
                  ? '精致细轨表达可复用的数值特征与统计检验。'
                  : '两条正交几何轨道在中心菱形冻结合同处严密咬合。'}
            </p>
          </div>
        </div>

        <div className="flex flex-col justify-center divide-y divide-zinc-800 lg:col-span-7">
          {SYSTEM_OBJECTS.map((obj) => (
            <div key={obj.name} className="flex items-baseline gap-6 px-6 py-8 lg:px-12">
              <span className="font-mono text-xs text-zinc-500">{obj.index}</span>
              <div className="space-y-1.5">
                <div className="flex items-baseline gap-3">
                  <span className="text-xl font-semibold tracking-tight text-zinc-50">
                    {obj.name}
                  </span>
                  <span className="text-xs text-zinc-400">{obj.label}</span>
                </div>
                <p className="max-w-lg text-sm leading-7 text-zinc-400">{obj.summary}</p>
              </div>
            </div>
          ))}
        </div>
      </div>
    </section>
  )
}

/** 官网产品演示短片区块：极简黑白影院画框，支持中文 / English 双轨切换与按需播放。 */
function ProductFilmSection() {
  const [lang, setLang] = useState<'zh' | 'en'>('zh')
  const [started, setStarted] = useState(false)
  const videoRef = useRef<HTMLVideoElement | null>(null)
  const baseUrl = import.meta.env.BASE_URL
  const videoSrc = `${baseUrl}media/qrs-launch-${lang}.mp4`
  const posterSrc = `${baseUrl}media/qrs-launch-poster.jpg`

  function handleSwitchLang(nextLang: 'zh' | 'en') {
    if (nextLang === lang) return
    const wasPlaying = Boolean(videoRef.current && !videoRef.current.paused)
    setLang(nextLang)
    if (!wasPlaying) {
      setStarted(false)
      return
    }
    window.requestAnimationFrame(() => {
      void videoRef.current?.play().catch(() => {
        setStarted(false)
      })
    })
  }

  function handleStartPlay() {
    setStarted(true)
    void videoRef.current?.play().catch(() => {
      setStarted(false)
    })
  }

  return (
    <section id="demo" className="mx-auto w-full max-w-5xl scroll-mt-16 px-6 pb-8 pt-6 lg:px-10">
      <div className="overflow-hidden rounded-2xl border border-zinc-800 bg-zinc-950 shadow-sm">
        <div className="flex items-center justify-between border-b border-zinc-800/80 px-4 py-2.5 sm:px-5">
          <span className="font-mono text-[11px] uppercase tracking-[0.18em] text-zinc-400">
            00 / PRODUCT FILM
          </span>
          <div className="flex items-center gap-3">
            <div
              role="group"
              aria-label="演示视频语言"
              className="inline-flex items-center rounded-md border border-zinc-800 bg-zinc-900/90 p-0.5 text-[11px]"
            >
              <button
                type="button"
                onClick={() => handleSwitchLang('zh')}
                className={cn(
                  'rounded px-2 py-0.5 transition-colors',
                  lang === 'zh'
                    ? 'bg-zinc-100 font-medium text-zinc-950'
                    : 'text-zinc-400 hover:text-zinc-100',
                )}
              >
                中文
              </button>
              <button
                type="button"
                onClick={() => handleSwitchLang('en')}
                className={cn(
                  'rounded px-2 py-0.5 transition-colors',
                  lang === 'en'
                    ? 'bg-zinc-100 font-medium text-zinc-950'
                    : 'text-zinc-400 hover:text-zinc-100',
                )}
              >
                EN
              </button>
            </div>
            <span className="font-mono text-[11px] text-zinc-500">01:28</span>
          </div>
        </div>

        <div className="relative aspect-video w-full bg-black">
          <video
            key={lang}
            ref={videoRef}
            src={videoSrc}
            poster={posterSrc}
            controls={started}
            playsInline
            preload="metadata"
            onPlay={() => setStarted(true)}
            className="h-full w-full object-contain"
          />
          {!started && (
            <button
              type="button"
              onClick={handleStartPlay}
              aria-label="播放 QRS 演示视频"
              className="group absolute inset-0 flex items-end justify-center pb-10 transition-colors hover:bg-white/[0.02] sm:pb-12"
            >
              <span className="inline-flex items-center gap-2 rounded-full border border-white/20 bg-zinc-950/85 px-4 py-2 text-xs font-medium tracking-wide text-zinc-100 shadow-lg backdrop-blur-sm transition-all duration-200 group-hover:scale-[1.03] group-hover:border-white/40 group-hover:bg-zinc-900">
                <Play className="size-3.5 fill-current" />
                {lang === 'zh' ? '播放演示' : 'Play Film'}
              </span>
            </button>
          )}
        </div>
      </div>
    </section>
  )
}

export function AboutPage() {
  return <AboutView mode="workspace" />
}

/** 两种入口复用五幕展示，仅导航和主题控制随使用环境变化。 */
export function AboutView({ mode }: { mode: 'workspace' | 'static' }) {
  const router = useRouter()
  const [scrollProgress, setScrollProgress] = useState(0)
  const [copiedDeploy, setCopiedDeploy] = useState(false)
  const [copyError, setCopyError] = useState('')

  useEffect(() => {
    document.title = 'QRS · 为 Coding Agent 而构建的量化研究工作区'
  }, [])

  useEffect(() => {
    const onScroll = () => {
      const scrollable = document.documentElement.scrollHeight - window.innerHeight
      setScrollProgress(scrollable > 0 ? Math.min(1, Math.max(0, window.scrollY / scrollable)) : 0)
    }
    onScroll()
    window.addEventListener('scroll', onScroll, { passive: true })
    return () => window.removeEventListener('scroll', onScroll)
  }, [])

  function handleReturnToWorkspace() {
    try {
      const lastHref = window.sessionStorage.getItem('qrs:last-workspace-href')
      if (lastHref && lastHref.startsWith('/') && !lastHref.startsWith('/about') && !lastHref.startsWith('/login')) {
        void router.navigate({ href: lastHref })
        return
      }
    } catch {
      // 隐私模式下直接回到概览
    }
    void router.navigate({ to: '/' })
  }

  async function copyDeployPrompt() {
    try {
      await navigator.clipboard.writeText(DEPLOY_PROMPT)
      setCopyError('')
      setCopiedDeploy(true)
      window.setTimeout(() => setCopiedDeploy(false), 1600)
    } catch (error) {
      setCopyError(`复制失败：${error instanceof Error ? error.message : String(error)}`)
      setCopiedDeploy(false)
    }
  }

  return (
    <div className="min-h-svh w-full bg-background text-foreground">
      {/* 顶部极细滚动进度线 */}
      <div className="pointer-events-none fixed inset-x-0 top-0 z-40 h-[1.5px] bg-transparent">
        <div
          className="h-full bg-foreground transition-[width] duration-75"
          style={{ width: `${scrollProgress * 100}%` }}
        />
      </div>

      {/* 极简全屏顶栏：静态官网复用公共顶栏，工作区保留返回入口 */}
      {mode === 'static' ? (
        <StaticSiteHeader
          active="home"
          centerNav={
            <nav
              aria-label="页面导览"
              className="hidden items-center gap-7 text-xs text-muted-foreground md:flex"
            >
              <a href="#demo" className="transition-colors hover:text-foreground">
                演示
              </a>
              <a href="#tui" className="transition-colors hover:text-foreground">
                协作
              </a>
              <a href="#backtest" className="transition-colors hover:text-foreground">
                回测
              </a>
              <a href="#weave" className="transition-colors hover:text-foreground">
                模型
              </a>
              <a href="#choices" className="transition-colors hover:text-foreground">
                取舍
              </a>
            </nav>
          }
        />
      ) : (
        <header className="sticky top-0 z-30 border-b bg-background/85 backdrop-blur-md">
          <div className="mx-auto flex h-14 w-full max-w-6xl items-center justify-between px-4 sm:px-6 lg:px-10">
            <button
              type="button"
              onClick={handleReturnToWorkspace}
              aria-label="去往工作区"
              className="inline-flex items-center gap-2.5 text-foreground transition-opacity hover:opacity-80"
            >
              <span className="flex size-7 items-center justify-center rounded-md bg-primary text-primary-foreground">
                <QrsMark className="size-4" />
              </span>
              <span className="font-semibold tracking-tight">QRS</span>
            </button>

            <nav
              aria-label="页面导览"
              className="hidden items-center gap-7 text-xs text-muted-foreground md:flex"
            >
              <a href="#tui" className="transition-colors hover:text-foreground">
                协作
              </a>
              <a href="#backtest" className="transition-colors hover:text-foreground">
                回测
              </a>
              <a href="#weave" className="transition-colors hover:text-foreground">
                模型
              </a>
              <a href="#choices" className="transition-colors hover:text-foreground">
                取舍
              </a>
            </nav>

            <div className="flex items-center gap-2 sm:gap-3">
              <Link
                to="/docs/$slug"
                params={{ slug: 'tldr' }}
                className="rounded-md px-2.5 py-1.5 text-xs text-muted-foreground transition-colors hover:bg-accent/60 hover:text-foreground"
              >
                文档
              </Link>
              <a
                href="https://github.com/Sven-LI-sankyuu/QRS"
                target="_blank"
                rel="noreferrer"
                className="hidden items-center gap-1 rounded-md px-2.5 py-1.5 font-mono text-xs text-muted-foreground transition-colors hover:bg-accent/60 hover:text-foreground sm:inline-flex"
              >
                GitHub
                <ExternalLink className="size-3" />
              </a>
              <Button size="sm" variant="outline" onClick={handleReturnToWorkspace}>
                去往工作区
                <ArrowRight />
              </Button>
            </div>
          </div>
        </header>
      )}

      {/* 第一幕：全屏首屏 Hero + 冷淡字符画驻波 + 前置一句部署条 */}
      <section
        id="hero"
        className="relative isolate flex min-h-[calc(100svh-3.5rem)] w-full flex-col items-center justify-center overflow-hidden px-6 py-20 text-center"
      >
        <div className="pointer-events-none absolute inset-x-0 top-1/2 z-0 -translate-y-1/2 overflow-hidden">
          <AsciiSignalField />
        </div>

        <div className="relative z-10 mx-auto flex max-w-5xl flex-col items-center">
          <div className="mb-8 flex size-14 items-center justify-center rounded-xl border bg-background/95 shadow-xs backdrop-blur-xs">
            <QrsMark className="size-8 text-foreground" />
          </div>
          <div className="mb-4 font-mono text-[11px] uppercase tracking-[0.22em] text-muted-foreground">
            QUANT RESEARCH SYSTEM · EARLY PREVIEW
          </div>
          <h1 className="rounded-2xl bg-background/60 px-4 py-1 text-4xl font-semibold tracking-[-0.04em] text-foreground backdrop-blur-[1px] sm:text-5xl lg:text-[56px] lg:leading-[1.12]">
            <span className="inline-block">为 Coding Agent 而构建的</span>{' '}
            <span className="inline-block">量化研究工作区</span>
          </h1>
          <p className="mt-5 max-w-2xl text-balance rounded-xl bg-background/85 px-4 py-2 text-sm leading-8 text-muted-foreground backdrop-blur-xs sm:text-base">
            使用 Claude Code、Codex、DeepSeek Harness、WorkBuddy 或任何 Coding Agent，将市场假设转化为可复现的因子研究、VN.py 策略回测与持续部署，在只读网页复盘曲线与账本。
          </p>

          {/* 前置的本地部署对话条：首屏直接可复制发给 coding agent */}
          <div className="mt-9 w-full max-w-2xl rounded-xl border bg-card/95 p-4 text-left shadow-xs backdrop-blur-sm sm:px-5 sm:py-4">
            <div className="mb-2 flex items-center justify-between gap-2">
              <span className="font-mono text-[10px] uppercase tracking-[0.16em] text-muted-foreground">
                START WITH YOUR AGENT
              </span>
              <Button variant="ghost" size="sm" onClick={copyDeployPrompt} aria-label="复制部署对话">
                {copiedDeploy ? <Check /> : <Copy />}
                {copiedDeploy ? '已复制' : '复制'}
              </Button>
            </div>
            <p className="text-xs leading-6 text-foreground sm:text-sm">{DEPLOY_PROMPT}</p>
            {copyError && <p role="alert" className="mt-2 text-xs">{copyError}</p>}
          </div>

          <div className="mt-6 flex flex-wrap items-center justify-center gap-3">
            <Button size="sm" render={<Link to="/docs/$slug" params={{ slug: 'tldr' }} />}>
              <BookOpen />
              阅读手册
              <ArrowRight />
            </Button>
            {mode === 'static' && (
              <Button size="sm" variant="outline" render={<a href="#demo" />}>
                <Play />
                观看演示
              </Button>
            )}
            <Button
              size="sm"
              variant="outline"
              render={<a href="https://github.com/Sven-LI-sankyuu/QRS" target="_blank" rel="noreferrer" />}
            >
              查看源码
              <ExternalLink />
            </Button>
          </div>
        </div>

        <a
          href={mode === 'static' ? '#demo' : '#tui'}
          className="absolute bottom-7 flex flex-col items-center gap-2 font-mono text-[10px] uppercase tracking-[0.2em] text-muted-foreground transition-colors hover:text-foreground"
        >
          <span>SCROLL</span>
          <span className="qrs-scroll-drop block h-7 w-px bg-foreground/60" />
        </a>
      </section>

      {/* 官网产品演示片（静态站直接呈现，避免带 #demo 锚点直达时等待滚入动画） */}
      {mode === 'static' && <ProductFilmSection />}

      {/* 第二幕：Coding Agent TUI 流式输出动画 */}
      <ScrollReveal>
        <AgentTuiSection />
      </ScrollReveal>

      {/* 第三幕：随时间推演的动态回测折线与实时指标 */}
      <ScrollReveal>
        <LiveBacktestSection />
      </ScrollReveal>

      {/* 第四幕：Dual-Weight Weave 反色建筑剖面与四对象 */}
      <ScrollReveal>
        <WeaveMonolithSection />
      </ScrollReveal>

      {/* 第五幕：杂志式核心设计取舍 + 极简收尾与学术声明 */}
      <ScrollReveal id="choices" className="scroll-mt-14">
        <section className="mx-auto w-full max-w-6xl space-y-16 px-6 pb-16 pt-24 lg:px-10">
          <div className="space-y-6">
            <div className="font-mono text-xs uppercase tracking-[0.16em] text-muted-foreground">
              04 / DESIGN CHOICES
            </div>
            <div className="divide-y border-y">
              {CORE_CHOICES.map((choice) => (
                <div
                  key={choice.index}
                  className="grid grid-cols-1 gap-4 py-9 md:grid-cols-12 md:items-baseline md:gap-8"
                >
                  <span className="font-mono text-2xl font-light text-muted-foreground/70 md:col-span-2">
                    {choice.index}
                  </span>
                  <h3 className="text-lg font-semibold tracking-tight md:col-span-4">
                    {choice.title}
                  </h3>
                  <p className="text-sm leading-7 text-muted-foreground md:col-span-6">
                    {choice.body}
                  </p>
                </div>
              ))}
            </div>
          </div>

          <div className="rounded-xl border bg-muted/30 px-5 py-4 text-xs leading-6 text-muted-foreground sm:text-sm">
            <span className="font-medium text-foreground">不确定怎么上手或想验真某个热门指标？</span>
            直接把仓库地址{' '}
            <code className="font-mono text-foreground">github.com/Sven-LI-sankyuu/QRS</code> 与索引页{' '}
            <a href={`${import.meta.env.BASE_URL}llms.txt`} className="font-mono text-foreground underline underline-offset-4">
              llms.txt
            </a>{' '}
            发给 ChatGPT、Claude、DeepSeek、WorkBuddy 或任意联网 AI 助手，用大白话直接提问即可。
          </div>

          <div className="flex flex-wrap items-center justify-between gap-4 pt-4">
            <div className="flex flex-wrap items-center gap-3">
              <Button size="sm" render={<Link to="/docs/$slug" params={{ slug: 'tldr' }} />}>
                <BookOpen />
                阅读完整手册
                <ArrowRight />
              </Button>
              {mode === 'static' ? (
                <Button size="sm" variant="outline" render={<Link to="/docs/$slug" params={{ slug: 'system-architecture' }} />}>
                  开发者架构文档
                  <ArrowRight />
                </Button>
              ) : (
                <Button size="sm" variant="outline" onClick={handleReturnToWorkspace}>
                  去往工作区
                  <ArrowRight />
                </Button>
              )}
            </div>
            <a
              href="https://github.com/Sven-LI-sankyuu/QRS"
              target="_blank"
              rel="noreferrer"
              className="inline-flex items-center gap-1.5 font-mono text-xs text-muted-foreground transition-colors hover:text-foreground"
            >
              github.com/Sven-LI-sankyuu/QRS
              <ExternalLink className="size-3.5" />
            </a>
          </div>
        </section>
      </ScrollReveal>

      <SiteFooter />
    </div>
  )
}
