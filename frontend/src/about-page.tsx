import { createChart } from '@/lib/lightweight-chart'
import { msg, useLocale } from '@/lib/i18n'
import { LanguageSelect } from '@/components/language-select'
/** QRS 全屏品牌官网：无侧边栏沉浸式版式、滚动渐显叙事、Coding Agent TUI 流式动画与实时回测推演。 */
import { useEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { Link, useRouter } from '@tanstack/react-router'
import { createStackedAreaSeries } from '@tradingview/lwc-plugin-stacked-area-series'
import { AreaSeries, ColorType, LineSeries, LineStyle, type ISeriesApi, type Time } from 'lightweight-charts'
import { ArrowRight, BookOpen, Check, Copy, ExternalLink, RotateCcw } from 'lucide-react'
import { QrsMark } from '@/components/icons'
import { useTheme } from '@/components/themes/appearance'
import { SiteFooter, StaticSiteHeader } from '@/components/site-chrome'
import { Button } from '@/components/ui/button'
import { cn } from '@/lib/utils'

const TUI_PROMPT = () => msg('brand.backtestTrendRotationAcrossSpyTltGld')

const TUI_STEPS = [
  {
    tag: 'skill',
    get text() {
      return msg('brand.loadedQrsWorkflowStrategyAndExperimentConstraints')
    },
    elapsed: '0.2s',
  },
  {
    tag: 'data',
    text: 'locked yahoo.us_equity.1d.adj · 4 ETFs (SPY/TLT/GLD/DBC)',
    elapsed: '0.8s',
  },
  {
    tag: 'code',
    get text() {
      return msg('brand.registeredStrategyMultiAssetTrendVolParameters')
    },
    elapsed: '1.5s',
  },
  {
    tag: 'run',
    get text() {
      return msg('brand.executedExp20261205MatvVnPy3Y')
    },
    elapsed: '3.6s',
  },
  {
    tag: 'audit',
    get text() {
      return msg('brand.4LayerLedgerReconciledWeightsEquityAnd')
    },
    elapsed: '3.9s',
  },
]

const TUI_REPLY = () => msg('brand.backtestSavedThreeYearAnnualizedReturn10')

// 公开安装源和端到端验收就绪前，只在候选构建启用第二个入口。
const pluginAvailable = import.meta.env.VITE_QRS_DSH === '1'

function CopyPrompt({ prompt, label }: { prompt: string; label: string }) {
  const [copied, setCopied] = useState(false)
  const [error, setError] = useState('')
  const request = useRef(0)
  const timer = useRef<number | undefined>(undefined)

  useEffect(() => () => {
    request.current++
    window.clearTimeout(timer.current)
  }, [])

  async function copy() {
    const id = ++request.current
    window.clearTimeout(timer.current)
    setCopied(false)
    setError('')
    try {
      await navigator.clipboard.writeText(prompt)
      if (id !== request.current) return
      setCopied(true)
      timer.current = window.setTimeout(() => setCopied(false), 1600)
    } catch (cause) {
      if (id !== request.current) return
      setError(msg('common.copyFailed', { v0: cause instanceof Error ? cause.message : String(cause) }))
    }
  }

  return (
    <>
      <p className="select-text break-words text-xs leading-6 text-foreground sm:text-sm">{prompt}</p>
      <div className="mt-2 flex justify-end" aria-live="polite">
        <Button variant="ghost" size="sm" onClick={copy}>
          {copied ? <Check /> : <Copy />}
          {copied ? msg('common.copied') : label}
        </Button>
      </div>
      {error && <p role="alert" className="mt-2 break-words text-xs">{error}</p>}
    </>
  )
}

function InstallPrompt() {
  const locale = useLocale()
  const [plugin, setPlugin] = useState(false)
  const prompt = plugin ? msg('brand.dshPrompt') : msg('brand.installHttpsGithubComSvenLiSankyuu')

  return (
    <div className="mt-9 w-full max-w-2xl rounded-xl border bg-card/95 p-4 text-left shadow-xs backdrop-blur-sm sm:px-5">
      <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
        <span className="font-mono text-[10px] uppercase tracking-[0.16em] text-muted-foreground">
          START WITH YOUR AGENT
        </span>
        {pluginAvailable && (
          <div role="group" aria-label={msg('brand.setupMethod')} className="flex flex-wrap rounded-lg bg-muted p-1">
            {[false, true].map((value) => (
              <Button
                key={String(value)}
                aria-pressed={plugin === value}
                variant={plugin === value ? 'outline' : 'ghost'}
                size="sm"
                onClick={() => setPlugin(value)}
              >
                {value ? msg('brand.dshPlugin') : msg('brand.directInstall')}
              </Button>
            ))}
          </div>
        )}
      </div>
      <CopyPrompt
        key={locale + String(plugin)}
        prompt={prompt}
        label={plugin ? msg('brand.copyDshPrompt') : msg('brand.copySetupPrompt')}
      />
    </div>
  )
}

const SYSTEM_OBJECTS = [
  {
    index: '01',
    name: 'Strategy',
    get label() {
      return msg('terms.strategy')
    },
    get summary() {
      return msg('brand.tradingRulesPositionManagementAndFactorCombinations')
    },
  },
  {
    index: '02',
    name: 'Factor',
    get label() {
      return msg('terms.factor')
    },
    get summary() {
      return msg('brand.reusableMarketFeaturesRecordWhenEachValue')
    },
  },
  {
    index: '03',
    name: 'Experiment',
    get label() {
      return msg('terms.experiment')
    },
    get summary() {
      return msg('brand.freezeCodeDataDatesParametersAndCosts')
    },
  },
  {
    index: '04',
    name: 'Deployment',
    get label() {
      return msg('terms.deployment')
    },
    get summary() {
      return msg('brand.runContinuouslyOnAPaperOrLive')
    },
  },
]

const CORE_CHOICES = [
  {
    index: '01',
    get title() {
      return msg('brand.fourDistinctResearchObjects')
    },
    get body() {
      return msg('brand.alphaCanMeanAFeatureAScore')
    },
  },
  {
    index: '02',
    get title() {
      return msg('brand.giveAgentsConstraintsSoResearchersCanFocus')
    },
    get body() {
      return msg('brand.validatedCommandsAndRepositorySkillsLetA')
    },
  },
  {
    index: '03',
    get title() {
      return msg('brand.sharedVnPyRulesAndConsistentReconciliation')
    },
    get body() {
      return msg('brand.backtestsAndContinuousTradingShareVnPy')
    },
  },
  {
    index: '04',
    slug: 'data-sources',
    get title() {
      return msg('brand.independentWorkspacesAndVisibleFailures')
    },
    get body() {
      return msg('brand.eachWorkspaceTracksStrategiesFactorsAndAccount')
    },
  },
  {
    index: '05',
    get title() {
      return msg('brand.localExecutionTitle')
    },
    get body() {
      return msg('brand.localExecutionBody')
    },
  },
]

const PORTFOLIO_ASSETS = [
  {
    symbol: 'SPY',
    get label() {
      return msg('common.usEquities')
    },
    color: '#5475a3',
  },
  {
    symbol: 'TLT',
    get label() {
      return msg('brand.longTermBonds')
    },
    color: '#528a80',
  },
  {
    symbol: 'GLD',
    get label() {
      return msg('brand.gold')
    },
    color: '#9b7a56',
  },
  {
    symbol: 'DBC',
    get label() {
      return msg('brand.commodities')
    },
    color: '#8271a4',
  },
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
  const randn = () => Math.sqrt(-2 * Math.log(Math.max(1e-6, rand()))) * Math.cos(2 * Math.PI * rand())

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
    const date = `${year}-${String(dt.getUTCMonth() + 1).padStart(2, '0')}-${String(dt.getUTCDate()).padStart(
      2,
      '0',
    )}`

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
      const variance = portRets.reduce((acc, v) => acc + (v - mean) * (v - mean), 0) / portRets.length
      const std = Math.sqrt(variance)
      sharpe = std > 1e-6 ? ((mean - rfWeek) / std) * Math.sqrt(52) : null
    }
    const turnoverAnnualized = cumTurnover / Math.max(elapsedYears, 0.25)

    const regime =
      cashWeight >= 0.35
        ? msg('brand.defensiveReduction')
        : dd < -0.045
          ? msg('brand.rangeBoundDrawdown')
          : weights[0] >= 0.35 && weights[2] >= 0.2
            ? msg('brand.goldAndEquityRally')
            : msg('brand.crossAssetRotation')

    const insight =
      cashWeight >= 0.35
        ? msg('brand.momentumWeakenedAcrossAssetsCashRoseAutomatically', {
            v0: (cashWeight * 100).toFixed(0),
            v1: (dd * 100).toFixed(1),
          })
        : dd < -0.045
          ? msg('brand.thePortfolioIsInDrawdownCompareThe', { v0: (dd * 100).toFixed(1) })
          : weights[2] >= 0.25
            ? msg('brand.goldAndEquitiesRoseTogetherInverseVolatility')
            : msg('brand.fullSampleSharpeRatioHeldAtLower', {
                v0: sharpe === null ? '--' : sharpe.toFixed(2),
              })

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
function ScrollReveal({ children, className, id }: { children: ReactNode; className?: string; id?: string }) {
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

/** 两束银线绕首屏上下展开。每根线沿着同一条空间曲线运动，转到侧面时自然收束成亮边。 */
function drawHeroWeave(
  ctx: CanvasRenderingContext2D,
  width: number,
  height: number,
  time: number,
  dark: boolean,
) {
  const { sin, cos, PI } = Math
  const compact = width < 700
  const count = compact ? 12 : 22
  const ink = dark ? '213, 224, 246' : '45, 62, 92'
  ctx.clearRect(0, 0, width, height)
  for (const lower of [false, true]) {
    ctx.save()
    if (lower) {
      ctx.translate(width, height)
      ctx.rotate(PI)
    }
    const t = time * 0.24 + (lower ? 2.1 : 0)
    const depth = 0.36 + 0.64 * Math.min(1, Math.max(0, (width - 540) / 480))
    const light = ctx.createLinearGradient(0, 0, width, 0)
    const glint = 0.18 + 0.12 * sin(t * 0.82)
    light.addColorStop(0, `rgba(${ink}, .58)`)
    light.addColorStop(glint, `rgba(${ink}, 1)`)
    light.addColorStop(0.49, `rgba(${ink}, .33)`)
    light.addColorStop(0.82 - glint * 0.4, `rgba(${ink}, .92)`)
    light.addColorStop(1, `rgba(${ink}, .58)`)
    ctx.strokeStyle = light
    ctx.lineWidth = compact ? 1.1 : 1.25

    for (let i = 0; i < count; i++) {
      const v = (i / (count - 1) - 0.5) * 2
      const twist = v * 1.25
      const shimmer = cos(3.2 * v - t) ** 4
      const edge = 0.6 + 0.4 * cos(v * PI)
      ctx.globalAlpha = (dark ? 1 : 0.8) * (0.33 + 0.39 * shimmer) * edge
      // 两侧的波峰有相位差，交点沿画面横向滑动。小屏把波峰压到标志上方。
      const y = (value: number) => height * (0.046 + value * depth)
      const neck = 0.42 + 0.09 * sin(t * 0.87) + 0.035 * v
      const crest = y(0.077 + 0.046 * cos(t + twist) + 0.036 * v)
      const slope = y(0.22 + 0.15 * sin(t + twist) - 0.09 * v)
      ctx.beginPath()
      ctx.moveTo(-0.08 * width, y(0.21 + 0.14 * sin(t * 0.7) + 0.18 * v))
      ctx.bezierCurveTo(
        width * 0.15, slope,
        width * (neck - 0.21), crest - height * depth * (0.13 + 0.11 * v),
        width * neck, crest,
      )
      ctx.bezierCurveTo(
        width * (neck + 0.21), crest + height * depth * (0.13 + 0.11 * v),
        width * (0.83 + 0.11 * sin(t)), y(0.38 + 0.22 * sin(t * 0.9 + twist) - 0.32 * v),
        width * 1.09, y(0.13 + 0.19 * cos(t * 0.73) + 0.18 * v),
      )
      ctx.stroke()
    }
    ctx.restore()
  }
}

/** 动画独立于 React 更新，离开首屏暂停。减少动态效果时只绘制静帧。 */
function HeroWeave() {
  const ref = useRef<HTMLCanvasElement>(null)
  const dark = useDarkClass()
  useEffect(() => {
    const canvas = ref.current
    const ctx = canvas?.getContext('2d')
    if (!canvas || !ctx) return
    const motion = window.matchMedia('(prefers-reduced-motion: reduce)')
    let visible = false
    let frame = 0
    let last = 0
    let time = 0
    let width = 0
    let height = 0
    const paint = () => drawHeroWeave(ctx, width, height, time, dark)
    const animate = (now: number) => {
      if (now - last >= 1000 / 60 - 1) {
        if (last) time += Math.min(now - last, 40) / 1000
        last = now
        paint()
      }
      frame = requestAnimationFrame(animate)
    }
    const sync = () => {
      cancelAnimationFrame(frame)
      last = 0
      if (visible && !motion.matches && !document.hidden) frame = requestAnimationFrame(animate)
    }
    const resize = new ResizeObserver(([entry]) => {
      width = entry.contentRect.width
      height = entry.contentRect.height
      const ratio = Math.min(window.devicePixelRatio, 2)
      canvas.width = Math.round(width * ratio)
      canvas.height = Math.round(height * ratio)
      ctx.setTransform(ratio, 0, 0, ratio, 0, 0)
      paint()
    })
    const view = new IntersectionObserver(([entry]) => {
      visible = entry.isIntersecting
      sync()
    })
    resize.observe(canvas)
    view.observe(canvas)
    motion.addEventListener('change', sync)
    document.addEventListener('visibilitychange', sync)
    return () => {
      resize.disconnect()
      view.disconnect()
      motion.removeEventListener('change', sync)
      document.removeEventListener('visibilitychange', sync)
      cancelAnimationFrame(frame)
    }
  }, [dark])

  return (
    <canvas
      ref={ref}
      aria-hidden="true"
      className="pointer-events-none absolute inset-0 size-full [mask-image:radial-gradient(ellipse_58%_46%_at_center,transparent_55%,#000_93%)]"
    />
  )
}

/** Coding Agent TUI 流式输出动画：进入视口后自动逐字输出对话、工具调用树与分析结论。 */
function AgentTuiSection() {
  useLocale()
  const { ref, visible } = useInView(0.25)
  const [tick, setTick] = useState(0)

  const promptLen = TUI_PROMPT().length
  const stepsStart = promptLen + 8
  const stepStride = 11
  const replyStart = stepsStart + TUI_STEPS.length * stepStride + 6
  const totalTicks = replyStart + TUI_REPLY().length + 52

  useEffect(() => {
    if (!visible) return
    if (window.matchMedia('(prefers-reduced-motion: reduce)').matches) {
      const id = window.setTimeout(() => setTick(replyStart + TUI_REPLY().length), 0)
      return () => window.clearTimeout(id)
    }
    const timer = window.setInterval(() => {
      setTick((prev) => (prev + 1) % totalTicks)
    }, 52)
    return () => window.clearInterval(timer)
  }, [visible, replyStart, totalTicks])

  const promptChars = Math.min(promptLen, tick)
  const shownSteps =
    tick < stepsStart ? 0 : Math.min(TUI_STEPS.length, Math.floor((tick - stepsStart) / stepStride) + 1)
  const replyChars = tick < replyStart ? 0 : Math.min(TUI_REPLY().length, tick - replyStart)
  const isTypingPrompt = tick < promptLen
  const isRunningSteps = tick >= stepsStart && tick < replyStart
  const isTypingReply = tick >= replyStart && replyChars < TUI_REPLY().length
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
      className="mx-auto flex min-h-[82svh] w-full max-w-6xl scroll-mt-topbar items-center px-6 py-24 lg:px-10"
    >
      <div className="grid w-full grid-cols-1 items-center gap-12 lg:grid-cols-12 lg:gap-14">
        <div className="space-y-5 lg:col-span-4">
          <div className="font-mono text-xs uppercase tracking-[0.16em] text-muted-foreground">
            01 / CODING AGENT TUI
          </div>
          <h2 className="text-3xl font-semibold leading-[1.18] tracking-tight text-foreground sm:text-4xl">
            {msg('brand.describeYourResearchIdea')}
            <br />
            {msg('brand.letYourAgentHandleTheRest')}
          </h2>
          <p className="text-sm leading-7 text-muted-foreground">
            {msg('brand.theRepositoryGivesCodingAgentsResearchGuidelines')}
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
              <span className="tracking-wider text-zinc-400">SYNTHETIC DEMO · {statusLabel}</span>
            </div>

            {/* TUI 主体流式区域 */}
            <div className="min-h-[360px] space-y-5 p-5 font-mono text-xs leading-6 sm:p-6">
              {/* 人类输入流 */}
              <div className="space-y-1.5">
                <div className="text-[10px] uppercase tracking-wider text-zinc-500">USER</div>
                <div className="rounded-md border border-zinc-800 bg-zinc-900/60 px-3.5 py-2.5 font-sans text-sm leading-6 text-zinc-100">
                  <span className="mr-2 font-mono text-zinc-500">&gt;</span>
                  {TUI_PROMPT().slice(0, promptChars)}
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
                <div className="text-[10px] uppercase tracking-wider text-zinc-500">HARNESS TRACE</div>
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
                  {TUI_REPLY().slice(0, replyChars)}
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
              <span className="truncate">
                skills: qrs-workflow · qrs-data · qrs-deployment · research-factor
              </span>
              <div className="flex shrink-0 items-center gap-2.5">
                <span>{statusLabel === 'COMPLETED' ? 'READY · 3.9s' : 'STREAMING'}</span>
                {statusLabel === 'COMPLETED' && (
                  <button
                    type="button"
                    onClick={() => setTick(0)}
                    aria-label={msg('brand.replayDemo')}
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
  useLocale()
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

  const percentFormatter = (value: number) => `${value > 0 ? '+' : ''}${value.toFixed(1)}%`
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
      className="mx-auto flex min-h-[88svh] w-full max-w-6xl scroll-mt-topbar flex-col justify-center gap-10 px-6 py-24 lg:px-10"
    >
      <div className="flex flex-col justify-between gap-4 md:flex-row md:items-end">
        <div className="space-y-3">
          <div className="font-mono text-xs uppercase tracking-[0.16em] text-muted-foreground">
            02 / VISUALIZATION &amp; CO-ANALYSIS
          </div>
          <h2 className="text-3xl font-semibold tracking-tight text-foreground sm:text-4xl">
            {msg('brand.reviewPerformanceWeightsAndAttributionTogether')}
          </h2>
          <div className="font-mono text-[10px] tracking-wider text-muted-foreground">
            SYNTHETIC DEMO · 4-ASSET MOMENTUM
          </div>
        </div>
        <p className="max-w-md text-sm leading-7 text-muted-foreground">
          {msg('brand.compareMarketsEquityAndPositionsInFull')}
        </p>
      </div>

      <div className="overflow-hidden rounded-xl border bg-card">
        {/* 顶部全实时滚动绩效条（全部由当前时间步真实账本计算） */}
        <div className="grid grid-cols-2 divide-x divide-y border-b bg-muted/25 font-mono tabular-nums sm:grid-cols-3 lg:grid-cols-6 lg:divide-y-0">
          {[
            { label: msg('common.date'), value: current.date },
            {
              label: msg('common.cumulativeReturn'),
              value: `${current.cumReturn >= 0 ? '+' : ''}${current.cumReturn.toFixed(1)}%`,
            },
            {
              label: msg('brand.annualizedReturn'),
              value: `${current.cagr >= 0 ? '+' : ''}${current.cagr.toFixed(1)}%`,
            },
            {
              label: msg('terms.sharpeRatio'),
              value: current.sharpe === null ? '--' : current.sharpe.toFixed(2),
            },
            { label: msg('terms.maximumDrawdown'), value: `${current.maxDd.toFixed(1)}%` },
            { label: msg('brand.weeklyWinRate'), value: `${current.winRate.toFixed(1)}%` },
          ].map((metric) => (
            <div key={metric.label} className="space-y-1 px-4 py-3.5">
              <div className="font-sans text-[11px] text-muted-foreground">{metric.label}</div>
              <div className="text-base font-semibold tracking-tight text-foreground">{metric.value}</div>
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
                  {msg('brand.6040Benchmark')}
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
                  <span className="text-muted-foreground">CASH {(current.cashWeight * 100).toFixed(0)}%</span>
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
                  <span>{msg('brand.year')}</span>
                  <span className="text-right">{msg('brand.periodReturn')}</span>
                  <span className="text-right">{msg('brand.drawdownDuringYear')}</span>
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
                  { k: msg('brand.rebalancesToDate'), v: msg('brand.trades', { count: current.trades }) },
                  {
                    k: msg('brand.currentExposureCash'),
                    v: `${grossExposure.toFixed(0)}% / ${(current.cashWeight * 100).toFixed(0)}%`,
                  },
                  {
                    k: msg('brand.annualizedOneWayTurnover'),
                    v: `${current.turnoverAnnualized.toFixed(1)}×`,
                  },
                  { k: msg('brand.cumulativeFeeDrag'), v: `-${current.cumCostDrag.toFixed(2)}%` },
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
  useLocale()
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
      className="w-full scroll-mt-topbar border-y border-zinc-800 bg-zinc-950 text-zinc-50 dark:bg-zinc-900/60"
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
              aria-label={msg('brand.qrsDualWeightWeaveMark')}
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
                <rect x="92" y="72" width="76" height="76" fill="none" transform="rotate(45 130 110)" />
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
              <span className={focus === 'strategy' ? 'text-zinc-50' : 'text-zinc-500'}>STRATEGY 2.55</span>
              <span className="text-zinc-700">/</span>
              <span className={focus === 'factor' ? 'text-zinc-50' : 'text-zinc-500'}>FACTOR 1.15</span>
            </div>
            <p className="font-sans text-xs leading-6 text-zinc-400">
              {focus === 'strategy'
                ? msg('brand.theBoldTrackRepresentsStrategyResearchAnd')
                : focus === 'factor'
                  ? msg('brand.theFineTrackRepresentsReusableFeaturesAnd')
                  : msg('brand.theTwoTracksMeetAtTheCentral')}
            </p>
          </div>
        </div>

        <div className="flex flex-col justify-center divide-y divide-zinc-800 lg:col-span-7">
          {SYSTEM_OBJECTS.map((obj) => (
            <div key={obj.name} className="flex items-baseline gap-6 px-6 py-8 lg:px-12">
              <span className="font-mono text-xs text-zinc-500">{obj.index}</span>
              <div className="space-y-1.5">
                <div className="flex items-baseline gap-3">
                  <span className="text-xl font-semibold tracking-tight text-zinc-50">{obj.name}</span>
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

export function AboutPage() {
  return <AboutView mode="workspace" />
}

/** 两种入口复用五幕展示，仅导航和主题控制随使用环境变化。 */
export function AboutView({ mode }: { mode: 'workspace' | 'static' }) {
  const localeChoice = useLocale()
  const router = useRouter()
  const [scrollProgress, setScrollProgress] = useState(0)

  useEffect(() => {
    document.title = msg('brand.qrsQuantitativeResearchWorkspaceBuiltForCoding')
  }, [localeChoice])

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
      if (
        lastHref &&
        lastHref.startsWith('/') &&
        !lastHref.startsWith('/about') &&
        !lastHref.startsWith('/login')
      ) {
        void router.navigate({ href: lastHref })
        return
      }
    } catch {
      // 隐私模式下直接回到概览
    }
    void router.navigate({ to: '/' })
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
              aria-label={msg('brand.pageNavigation')}
              className="hidden items-center gap-7 text-xs text-muted-foreground md:flex"
            >
              <a href="#tui" className="transition-colors hover:text-foreground">
                {msg('brand.collaboration')}
              </a>
              <a href="#backtest" className="transition-colors hover:text-foreground">
                {msg('terms.backtest')}
              </a>
              <a href="#weave" className="transition-colors hover:text-foreground">
                {msg('brand.model')}
              </a>
              <a href="#choices" className="transition-colors hover:text-foreground">
                {msg('brand.designChoices')}
              </a>
            </nav>
          }
        />
      ) : (
        <header className="sticky top-0 z-30 h-topbar border-b bg-background/85 backdrop-blur-md">
          <div className="mx-auto flex h-full w-full max-w-6xl items-center justify-between px-4 sm:px-6 lg:px-10">
            <button
              type="button"
              onClick={handleReturnToWorkspace}
              aria-label={msg('brand.openWorkspace')}
              className="inline-flex items-center gap-2.5 text-foreground transition-opacity hover:opacity-80"
            >
              <span className="flex size-6 items-center justify-center rounded-md bg-primary text-primary-foreground">
                <QrsMark className="size-4" />
              </span>
              <span className="font-semibold tracking-tight">QRS</span>
            </button>

            <nav
              aria-label={msg('brand.pageNavigation')}
              className="hidden items-center gap-7 text-xs text-muted-foreground md:flex"
            >
              <a href="#tui" className="transition-colors hover:text-foreground">
                {msg('brand.collaboration')}
              </a>
              <a href="#backtest" className="transition-colors hover:text-foreground">
                {msg('terms.backtest')}
              </a>
              <a href="#weave" className="transition-colors hover:text-foreground">
                {msg('brand.model')}
              </a>
              <a href="#choices" className="transition-colors hover:text-foreground">
                {msg('brand.designChoices')}
              </a>
            </nav>

            <div className="flex items-center gap-2 sm:gap-3">
              <LanguageSelect compact brand />
              <Link
                to="/docs/$slug"
                params={{ slug: 'tldr' }}
                className="rounded-md px-2.5 py-1.5 text-xs text-muted-foreground transition-colors hover:bg-accent/60 hover:text-foreground"
              >
                <BookOpen aria-hidden className="size-4 sm:hidden" />
                <span className="max-sm:sr-only">{msg('terms.documentation')}</span>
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
              <Button
                size="sm"
                variant="outline"
                aria-label={msg('brand.openWorkspace')}
                onClick={handleReturnToWorkspace}
              >
                <span className="hidden sm:inline">{msg('brand.openWorkspace')}</span>
                <ArrowRight />
              </Button>
            </div>
          </div>
        </header>
      )}

      {/* 第一幕：银线环绕的研究提问与部署入口 */}
      <section
        id="hero"
        className="relative isolate flex min-h-[calc(100svh-var(--spacing-topbar))] w-full flex-col items-center justify-center overflow-hidden px-6 py-20 text-center"
      >
        <HeroWeave />

        <div className="relative z-10 mx-auto flex max-w-5xl flex-col items-center">
          <div className="mb-6 flex items-center gap-3 text-foreground">
            <QrsMark className="size-7 sm:size-8" />
            <span className="text-[11px] font-medium uppercase tracking-[0.19em] sm:text-xs">
              Quant Research System
            </span>
          </div>
          <h1 className="px-1 py-1 text-[clamp(1.5rem,7.55vw,2.25rem)] font-semibold tracking-[-0.04em] text-foreground sm:text-5xl lg:text-[56px] lg:leading-[1.12]">
            <span className="inline-block">{msg('brand.aQuantitativeResearchWorkspace')}</span>{' '}
            <span className="inline-block">{msg('brand.builtForCodingAgents')}</span>
          </h1>
          <p className="mt-5 max-w-2xl text-balance text-sm leading-7 text-muted-foreground sm:text-base sm:leading-8">
            <span className="mb-1 block font-medium text-foreground">{msg('brand.researchQuestion')}</span>
            {msg('brand.researchApproach')}
          </p>

          <InstallPrompt />

          <div className="mt-6 flex flex-wrap items-center justify-center gap-3">
            <Button size="sm" render={<Link to="/docs/$slug" params={{ slug: 'tldr' }} />}>
              <BookOpen />
              {msg('brand.readTheManual')}
              <ArrowRight />
            </Button>
            <Button
              size="sm"
              variant="outline"
              render={<a href="https://github.com/Sven-LI-sankyuu/QRS" target="_blank" rel="noreferrer" />}
            >
              {msg('brand.viewSource')}
              <ExternalLink />
            </Button>
          </div>
        </div>

        <a
          href="#tui"
          className="absolute bottom-7 flex flex-col items-center gap-2 font-mono text-[10px] uppercase tracking-[0.2em] text-muted-foreground transition-colors hover:text-foreground"
        >
          <span>SCROLL</span>
          <span className="qrs-scroll-drop block h-7 w-px bg-foreground/60" />
        </a>
      </section>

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
      <ScrollReveal id="choices" className="scroll-mt-topbar">
        <section className="mx-auto w-full max-w-6xl space-y-16 px-6 pb-16 pt-24 lg:px-10">
          <div className="space-y-6">
            <div className="font-mono text-xs uppercase tracking-[0.16em] text-muted-foreground">
              04 / WHAT YOU CAN DO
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
                  <h3 className="text-lg font-semibold tracking-tight md:col-span-4">{choice.title}</h3>
                  <p className="text-sm leading-7 text-muted-foreground md:col-span-6">
                    {choice.body}
                    {choice.slug && (
                      <Link
                        className="block w-fit text-foreground underline underline-offset-4"
                        to="/docs/$slug"
                        params={{ slug: choice.slug }}
                      >
                        {msg('data.accessGuide')}
                      </Link>
                    )}
                  </p>
                </div>
              ))}
            </div>
          </div>

          <div className="rounded-xl border bg-muted/30 px-5 py-4 text-xs leading-6 text-muted-foreground sm:text-sm">
            <span className="font-medium text-foreground">
              {msg('brand.gettingStartedOrCheckingAPopularIndicator')}
            </span>
            {msg('brand.sendTheRepositoryUrl', { v0: ' ' })}
            <a
              href="https://qrs.sven-li.com/"
              target="_blank"
              rel="noreferrer"
              className="font-mono text-foreground underline underline-offset-4"
            >
              qrs.sven-li.com
            </a>{' '}
            {msg('brand.andIndex', { v0: ' ' })}
            <code className="font-mono text-foreground">github.com/Sven-LI-sankyuu/QRS</code>
            {msg('brand.toChatgptClaudeDeepseekWorkbuddyOrAny', { v0: ' ' })}
          </div>

          <div className="flex flex-wrap items-center justify-between gap-4 pt-4">
            <div className="flex flex-wrap items-center gap-3">
              <Button size="sm" render={<Link to="/docs/$slug" params={{ slug: 'tldr' }} />}>
                <BookOpen />
                {msg('brand.readTheFullManual')}
                <ArrowRight />
              </Button>
              {mode === 'static' ? (
                <Button
                  size="sm"
                  variant="outline"
                  render={<Link to="/docs/$slug" params={{ slug: 'system-architecture' }} />}
                >
                  {msg('brand.developerArchitectureGuide')}
                  <ArrowRight />
                </Button>
              ) : (
                <Button size="sm" variant="outline" onClick={handleReturnToWorkspace}>
                  {msg('brand.openWorkspace')}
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

      <SiteFooter showCounter={mode === 'static'} />
    </div>
  )
}
