/** 仅为已绑定的本机会话提供当前公开安装的研究指引。宿主负责调用权限和命令执行。 */
import { homedir } from 'node:os'
import { dirname, join } from 'node:path'
import { FileSystemSkillProvider } from '@deepseek-ai/dsh-skill-filesystem'
import { catalog, digest, exists, identity, regular, selection, workspace } from './catalog.mjs'

export const name = 'qrs-research'
export const inject = ['skills']

function quote(value) {
  return "'" + value.replaceAll("'", "'\\''") + "'"
}

function context({ source, root, storage, runtime }) {
  const command = [
    'env -i HOME=' + quote(homedir()) + ' PATH="$PATH"',
    'QRS_PROJECT_ROOT=' + quote(source),
    'QRS_WORKSPACE=' + quote(root),
    'QRS_STORAGE_ROOT=' + quote(storage),
    'QRS_RUNTIME_ROOT=' + quote(runtime),
    quote(join(source, '.venv/bin/python')) + ' -I -m qrs.cli.app',
  ].join(' ')
  return `本机 QRS 研究会话。每次调用 qrs 都使用以下完整前缀，保留宿主授权。
\n    ${command}
\n先用 workspace resolve 核对绑定。研究文件和本地 Git 提交只写入当前工作区，保留既有登记。
安装目录提供程序、指引与案例原件。禁止重新初始化已绑定目录或向平台仓库提交研究内容。
仅做离线研究，不操作账户、部署和通知。
保持前缀中的 HOME。VN.py 日志写在 ~/.vntrader/log，网页启动记录写在 ~/.local/state/qrs/web。
遇到沙箱拒绝写入，保留已有实验和运行编号，按宿主提示为被拒命令申请单次授权。
拒绝授权就停止。禁止改 HOME、搬移日志或新建另一套服务来避开权限限制。
网页打开失败只重试 web open，已有失败执行先核对原因和登记，再决定是否续办。
续问按明确的实验和运行编号复查，歧义时列出候选供选择，禁止按修改时间猜测。
对照须另存方案、登记新实验。断开后查已有登记和每项执行，不自动重跑。
用 web open --run RUN_ID --json 获取链接，区分实验和运行记录，仅可在执行主机本机访问。\n\n`
}

export function provider(ctx, control) {
  const native = new FileSystemSkillProvider(ctx, control, {
    providerName: name, includeDefaultRoots: false, watch: false,
  })
  const sessions = new WeakMap()

  async function lookup(options) {
    options.signal?.throwIfAborted()
    const root = await workspace(options)
    if (!root || !(await exists(selection(root)))) return
    const current = JSON.parse(await regular(selection(root)))
    const pinned = options.scope && sessions.get(options.scope)
    if (pinned && pinned.root !== root) throw Error('切换工作区后请新建对话')
    const binding = pinned || current
    if (binding.root !== root || binding.identity !== await identity(root)) {
      throw Error('工作区已移动或映射已更改，请重新核对并绑定')
    }
    return binding
  }

  async function load(key, entry, options) {
    const { path, sha256 } = entry
    const result = await native.get({
      source: 'bundled', locator: { path, directory: dirname(path) },
    }, options)
    if (!result || result.path !== path || result.name !== key ||
        result.resourceBase?.path !== dirname(path) || digest(await regular(path)) !== sha256) {
      throw Error('DSH 无法确认指引名称与来源 ' + path)
    }
    return result
  }

  return {
    name,
    async list(options) {
      const binding = await lookup(options)
      if (!binding) return []
      const skills = await catalog(binding.source, binding.receipt)
      const candidates = []
      for (const [key, entry] of skills) {
        const result = await load(key, entry, options)
        const { content, ...summary } = result
        candidates.push({ ...summary, rank: 600, locator: { binding } })
      }
      if (options.scope) sessions.set(options.scope, binding)
      return candidates
    },
    async get(candidate, options) {
      const binding = await lookup(options)
      if (!binding || JSON.stringify(binding) !== JSON.stringify(candidate.locator.binding)) {
        control.invalidate()
        return
      }
      const skills = await catalog(binding.source, binding.receipt, candidate.name)
      const entry = skills.get(candidate.name)
      if (!entry || entry.path !== candidate.path) throw Error('已选发行物中缺少指引')
      const result = await load(candidate.name, entry, options)
      return { ...result, content: context(binding) + result.content }
    },
  }
}

export function apply(ctx) {
  ctx.skills.registerProvider(control => provider(ctx, control))
}
