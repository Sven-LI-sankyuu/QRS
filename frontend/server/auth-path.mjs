/** 让认证配置的生成和读取使用同一个工作区地址。 */
import { resolve, isAbsolute } from 'node:path'
import { homedir } from 'node:os'
import { existsSync, readFileSync, realpathSync } from 'node:fs'
import { fileURLToPath } from 'node:url'

export function publicAuthPath(env = process.env) {
  if (env.QRS_PUBLIC_AUTH_FILE) return resolve(env.QRS_PUBLIC_AUTH_FILE)
  const workspace = selectedWorkspace(env)
  const mapping = workspace && resolve(workspace, '.qrs/paths.json')
  const paths = mapping && existsSync(mapping) ? JSON.parse(readFileSync(mapping, 'utf8')) : {}
  if (paths.runtime && !isAbsolute(paths.runtime)) throw new Error('工作区运行路径必须为绝对路径')
  const root = env.QRS_RUNTIME_ROOT || paths.runtime || resolve(workspace || env.QRS_STORAGE_ROOT, '.runtime')
  return resolve(root, 'public-trading/auth.json')
}

function workspacePath(path) {
  return existsSync(path) ? realpathSync(path) : resolve(path)
}

export function selectedWorkspace(env = process.env) {
  const repo = fileURLToPath(new URL('../../', import.meta.url))
  for (const key of ['QRS_WORKSPACE', 'QRS_PROJECT_ROOT', 'QRS_STORAGE_ROOT', 'QRS_RUNTIME_ROOT']) {
    if (env[key] && !isAbsolute(env[key])) throw new Error(`${key} 必须使用绝对路径`)
  }
  if (env.QRS_WORKSPACE) return workspacePath(env.QRS_WORKSPACE)
  if (env.QRS_PROJECT_ROOT) return workspacePath(resolve(env.QRS_PROJECT_ROOT, 'workspaces/local'))
  if (env.QRS_STORAGE_ROOT) return null
  if (existsSync(resolve(repo, 'backend/src/qrs'))) return workspacePath(resolve(repo, 'workspaces/local'))
  return resolve(env.XDG_DATA_HOME || resolve(homedir(), '.local/share'), 'qrs/workspace')
}
