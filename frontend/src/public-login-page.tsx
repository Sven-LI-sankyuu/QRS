import { msg, useLocale } from '@/lib/i18n'
import { LanguageSelect } from '@/components/language-select'
/** 公网交易页的共享账号登录表单，认证结果由本机页面入口判定。 */
import { useEffect, useState, type FormEvent } from 'react'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { publicReturnPath } from '@/lib/public-return'

/** 用现有组件库展示登录，页面不保存或校验密码。 */
export function PublicLoginPage() {
  useLocale()
  const signIn = msg('common.signIn')
  useEffect(() => {
    document.title = signIn + ' · QRS'
  }, [signIn])
  const [username, setUsername] = useState('')
  const [password, setPassword] = useState('')
  const [loading, setLoading] = useState(false)
  const [status, setStatus] = useState<number | null>(null)
  const error =
    status == null
      ? ''
      : status === 401
        ? msg('common.incorrectUsernameOrPassword')
        : status === 429
          ? msg('common.tooManyAttemptsTryAgainLater')
          : status === 0
            ? msg('common.connectionFailedTryAgainLater')
            : msg('common.signInServiceUnavailableTryAgainLater', { v0: status })

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    setStatus(null)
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
      setStatus(response.status)
    } catch {
      setStatus(0)
    } finally {
      setLoading(false)
      setPassword('')
    }
  }

  return (
    <main className="flex min-h-svh items-center justify-center bg-background px-4">
      <Card className="w-full max-w-sm">
        <CardHeader>
          <div className="flex items-center justify-between">
            <CardTitle>QRS</CardTitle>
            <LanguageSelect compact />
          </div>
          <CardDescription>{msg('common.signInWithTheSharedAccountTo')}</CardDescription>
        </CardHeader>
        <CardContent>
          <form className="space-y-4" onSubmit={submit}>
            <div className="space-y-2">
              <Label htmlFor="public-username">{msg('common.username')}</Label>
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
              <Label htmlFor="public-password">{msg('common.password')}</Label>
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
              {loading ? msg('common.signingIn') : msg('common.signIn')}
            </Button>
          </form>
        </CardContent>
      </Card>
    </main>
  )
}
