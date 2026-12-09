/** 公网交易页的共享账号登录表单，认证结果由本机页面入口判定。 */
import { useState, type FormEvent } from 'react'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { publicReturnPath } from '@/lib/public-return'

/** 用现有组件库展示登录，页面不保存或校验密码。 */
export function PublicLoginPage() {
  const [username, setUsername] = useState('')
  const [password, setPassword] = useState('')
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    setError('')
    setLoading(true)
    try {
      const response = await fetch('/api/auth/login', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ username, password }),
      })
      if (response.ok) {
        window.location.replace(
          publicReturnPath(new URLSearchParams(window.location.search).get('return_to')),
        )
        return
      }
      setError(
        response.status === 401
          ? '账号或密码错误。'
          : response.status === 429
            ? '尝试次数过多，请稍后再试。'
            : `登录服务暂时不可用（${response.status}），请稍后再试。`,
      )
    } catch {
      setError('连接失败，请稍后再试。')
    } finally {
      setLoading(false)
      setPassword('')
    }
  }

  return (
    <main className="flex min-h-svh items-center justify-center bg-background px-4">
      <Card className="w-full max-w-sm">
        <CardHeader>
          <CardTitle>QRS</CardTitle>
          <CardDescription>输入共享账号以访问只读观察工作区</CardDescription>
        </CardHeader>
        <CardContent>
          <form className="space-y-4" onSubmit={submit}>
            <div className="space-y-2">
              <Label htmlFor="public-username">账号</Label>
              <Input
                id="public-username"
                name="username"
                autoComplete="username"
                required
                maxLength={64}
                value={username}
                onChange={(event) => setUsername(event.target.value)}
                disabled={loading}
              />
            </div>
            <div className="space-y-2">
              <Label htmlFor="public-password">密码</Label>
              <Input
                id="public-password"
                name="password"
                type="password"
                autoComplete="current-password"
                required
                maxLength={128}
                value={password}
                onChange={(event) => setPassword(event.target.value)}
                disabled={loading}
              />
            </div>
            {error && (
              <p role="alert" className="text-sm text-destructive">
                {error}
              </p>
            )}
            <Button className="w-full" type="submit" disabled={loading}>
              {loading ? '正在登录…' : '登录'}
            </Button>
          </form>
        </CardContent>
      </Card>
    </main>
  )
}
