/** 让认证配置的生成和读取使用同一个工作区地址。 */
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

export function publicAuthPath(env = process.env) {
  if (env.QRS_PUBLIC_AUTH_FILE) return resolve(env.QRS_PUBLIC_AUTH_FILE)
  const repo = fileURLToPath(new URL('../../', import.meta.url))
  const workspace = env.QRS_WORKSPACE && resolve(env.QRS_WORKSPACE)
  let root = env.QRS_RUNTIME_ROOT
  if (!root && workspace) {
    root = resolve(workspace === resolve(repo, 'backend') ? dirname(workspace) : workspace, '.runtime')
  }
  if (!root) root = resolve(env.QRS_PROJECT_ROOT || env.QRS_STORAGE_ROOT || repo, '.runtime')
  return resolve(root, 'public-trading/auth.json')
}
