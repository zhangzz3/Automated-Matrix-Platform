"use client"

import type { FormEvent, ReactNode } from "react"
import { useEffect, useState } from "react"
import { Activity, Cpu, Loader2, LockKeyhole, LogIn, ShieldCheck, Sparkles, UserRound } from "lucide-react"

import { Button } from "@/components/ui/button"
import { Checkbox } from "@/components/ui/checkbox"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"

const AUTH_STORAGE_KEY = "shuzhi:user-auth"
const SAVED_LOGIN_STORAGE_KEY = "shuzhi:saved-login"
const LOGIN_LINE_STORAGE_KEY = "shuzhi:login-line"
const AUTH_EXPIRED_EVENT = "shuzhi-auth-expired"
const AUTH_FETCH_INTERCEPTOR_FLAG = "__shuzhiAuthFetchInterceptorInstalled"
const TOKEN_EXPIRED_CODES = new Set([401, 403, 900009, 900010, 900011, 900012, 900013, 900014])
// Fallback for a stored token that predates multi-line login.
const DEFAULT_LOGIN_LINE = "erp"

type AuthUser = {
  token: string
  line?: string
  id?: number
  account?: string
  deptId?: number
  deptName?: string
  userId?: number
  userName?: string
  platType?: number
  platform?: number
}

type AuthResponse = {
  code?: number
  subCode?: number
  msg?: string
  message?: string
  data?: AuthUser | null
}

type SavedLogin = {
  account: string
  password: string
}

type FetchInput = Parameters<typeof fetch>[0]
type FetchInit = Parameters<typeof fetch>[1]

function readStoredAuth(): AuthUser | null {
  try {
    const raw = window.localStorage.getItem(AUTH_STORAGE_KEY) || window.sessionStorage.getItem(AUTH_STORAGE_KEY)
    if (!raw) return null
    const parsed = JSON.parse(raw) as AuthUser
    if (!parsed?.token) return null
    if (!parsed.line) {
      parsed.line = window.localStorage.getItem(LOGIN_LINE_STORAGE_KEY) || DEFAULT_LOGIN_LINE
    }
    window.localStorage.setItem(AUTH_STORAGE_KEY, JSON.stringify(parsed))
    window.sessionStorage.removeItem(AUTH_STORAGE_KEY)
    return parsed
  } catch {
    window.localStorage.removeItem(AUTH_STORAGE_KEY)
    window.sessionStorage.removeItem(AUTH_STORAGE_KEY)
    return null
  }
}

function saveStoredAuth(user: AuthUser) {
  window.localStorage.setItem(AUTH_STORAGE_KEY, JSON.stringify(user))
  window.sessionStorage.removeItem(AUTH_STORAGE_KEY)
}

function notifyDesktopShellAuthState(authenticated: boolean) {
  const electron = (window as Window & {
    electronAPI?: { auth?: { notifyState?: (authenticated: boolean) => void } }
  }).electronAPI
  electron?.auth?.notifyState?.(authenticated)
}

function savedLoginKey(line: string) {
  return `${SAVED_LOGIN_STORAGE_KEY}:${line || "default"}`
}

function readSavedLogin(line: string): SavedLogin | null {
  try {
    const raw =
      window.localStorage.getItem(savedLoginKey(line)) ||
      (line === "erp" ? window.localStorage.getItem(SAVED_LOGIN_STORAGE_KEY) : null)
    if (!raw) return null
    const parsed = JSON.parse(raw) as SavedLogin
    return parsed?.account && parsed?.password ? parsed : null
  } catch {
    window.localStorage.removeItem(savedLoginKey(line))
    return null
  }
}

function getResponseMessage(payload: AuthResponse | null | undefined, fallback: string) {
  return payload?.msg || payload?.message || fallback
}

function dispatchAuthExpired(reason: string) {
  window.localStorage.removeItem(AUTH_STORAGE_KEY)
  window.sessionStorage.removeItem(AUTH_STORAGE_KEY)
  notifyDesktopShellAuthState(false)
  window.dispatchEvent(new CustomEvent(AUTH_EXPIRED_EVENT, { detail: { reason } }))
}

function getFetchUrl(input: FetchInput) {
  if (typeof input === "string") return input
  if (input instanceof URL) return input.href
  return input.url
}

function shouldGuardFetch(input: FetchInput) {
  try {
    const target = new URL(getFetchUrl(input), window.location.origin)
    if (target.pathname.startsWith("/api/user-account/")) return false
    if (target.pathname.startsWith("/_next/")) return false
    if (target.pathname.startsWith("/api/")) return true
    return ["127.0.0.1", "localhost", "::1"].includes(target.hostname) && target.pathname.startsWith("/api/")
  } catch {
    return false
  }
}

async function readJsonSafely(response: Response): Promise<AuthResponse | null> {
  try {
    return (await response.clone().json()) as AuthResponse
  } catch {
    return null
  }
}

function createAuthExpiredResponse(reason: string) {
  return new Response(JSON.stringify({ code: 401, msg: reason, ok: false, data: null }), {
    status: 401,
    headers: { "Content-Type": "application/json" },
  })
}

async function validateStoredToken(
  fetcher: typeof fetch,
  storedAuth: AuthUser,
): Promise<{ valid: boolean; user?: AuthUser; reason?: string; serviceUnavailable?: boolean }> {
  const line = storedAuth.line || DEFAULT_LOGIN_LINE
  try {
    const response = await fetcher("/api/user-account/checkToken", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ token: storedAuth.token, line }),
      cache: "no-store",
    })
    const payload = (await response.json().catch(() => null)) as AuthResponse | null
    const serviceUnavailable =
      response.status === 502 && getResponseMessage(payload, "").startsWith("登录服务连接失败")
    if (serviceUnavailable) {
      return { valid: true, user: storedAuth, serviceUnavailable: true }
    }
    if (!response.ok || payload?.code !== 0 || !payload.data?.token) {
      return { valid: false, reason: getResponseMessage(payload, "登录已失效，请重新登录") }
    }
    return {
      valid: true,
      user: {
        ...storedAuth,
        ...payload.data,
        line,
        account: payload.data.account || storedAuth.account,
      },
    }
  } catch (error) {
    console.warn("[Auth] 登录状态校验请求失败，保留当前本地登录态", error)
    return { valid: true, user: storedAuth, serviceUnavailable: true }
  }
}

function installAuthFetchInterceptor() {
  const authWindow = window as Window & { [AUTH_FETCH_INTERCEPTOR_FLAG]?: boolean }
  if (authWindow[AUTH_FETCH_INTERCEPTOR_FLAG]) return
  authWindow[AUTH_FETCH_INTERCEPTOR_FLAG] = true

  const originalFetch = window.fetch.bind(window)
  let pendingTokenCheck: Promise<{ valid: boolean; reason?: string }> | null = null
  let pendingFailureCheck: Promise<{ valid: boolean; reason?: string }> | null = null
  let validatedToken = ""
  let tokenValidUntil = 0

  const checkCurrentToken = async (force = false) => {
    const storedAuth = readStoredAuth()
    if (!storedAuth?.token) return { valid: false, reason: "登录已失效，请重新登录" }
    if (!force && storedAuth.token === validatedToken && Date.now() < tokenValidUntil) {
      return { valid: true }
    }
    const result = await validateStoredToken(originalFetch, storedAuth)
    if (result.valid) {
      validatedToken = storedAuth.token
      tokenValidUntil = Date.now() + (result.serviceUnavailable ? 30_000 : 5 * 60_000)
    } else {
      validatedToken = ""
      tokenValidUntil = 0
    }
    if (result.user && !result.serviceUnavailable) saveStoredAuth(result.user)
    return { valid: result.valid, reason: result.reason }
  }

  window.fetch = async (input: FetchInput, init?: FetchInit) => {
    if (!shouldGuardFetch(input)) return originalFetch(input, init)
    if (!pendingTokenCheck) {
      pendingTokenCheck = checkCurrentToken().finally(() => {
        pendingTokenCheck = null
      })
    }

    const tokenCheck = await pendingTokenCheck
    if (!tokenCheck.valid) {
      const reason = tokenCheck.reason || "登录已失效，请重新登录"
      dispatchAuthExpired(reason)
      return createAuthExpiredResponse(reason)
    }

    const response = await originalFetch(input, init)
    const contentType = response.headers.get("content-type") || ""
    let authFailure = response.status === 401 || response.status === 403
    if (!authFailure && contentType.includes("application/json")) {
      const payload = await readJsonSafely(response)
      const code = Number(payload?.subCode ?? payload?.code ?? response.status)
      authFailure = TOKEN_EXPIRED_CODES.has(code)
    }
    if (authFailure) {
      // Business APIs can forward third-party 401/403 (e.g. a model API key).
      // Only the system login service can confirm that our session expired.
      // Bypass the preflight cache and share concurrent failure rechecks.
      if (!pendingFailureCheck) {
        pendingFailureCheck = checkCurrentToken(true).finally(() => {
          pendingFailureCheck = null
        })
      }
      const result = await pendingFailureCheck
      if (!result.valid) {
        dispatchAuthExpired(result.reason || "登录已失效，请重新登录")
      }
    }
    return response
  }
}

export function AuthGate({ children }: { children: ReactNode }) {
  const [user, setUser] = useState<AuthUser | null>(null)
  const [authReady, setAuthReady] = useState(false)
  const [lines, setLines] = useState<Array<{ id: string; label: string }>>([])
  const [line, setLine] = useState<string>(() => {
    if (typeof window === "undefined") return DEFAULT_LOGIN_LINE
    return window.localStorage.getItem(LOGIN_LINE_STORAGE_KEY) || DEFAULT_LOGIN_LINE
  })
  const [account, setAccount] = useState("")
  const [password, setPassword] = useState("")
  const [rememberLogin, setRememberLogin] = useState(false)
  const [error, setError] = useState("")
  const [submitting, setSubmitting] = useState(false)

  useEffect(() => {
    installAuthFetchInterceptor()
    const handleAuthExpired = (event: Event) => {
      const reason =
        event instanceof CustomEvent && typeof event.detail?.reason === "string"
          ? event.detail.reason
          : "登录已失效，请重新登录"
      setUser(null)
      setSubmitting(false)
      setError(reason)
      notifyDesktopShellAuthState(false)
    }

    window.addEventListener(AUTH_EXPIRED_EVENT, handleAuthExpired)
    let cancelled = false
    const currentUrl = new URL(window.location.href)
    if (currentUrl.searchParams.has("_logout")) {
      window.localStorage.removeItem(AUTH_STORAGE_KEY)
      window.sessionStorage.removeItem(AUTH_STORAGE_KEY)
      notifyDesktopShellAuthState(false)
      setError("已退出当前账号，请重新登录")
      currentUrl.searchParams.delete("_logout")
      window.history.replaceState(null, "", `${currentUrl.pathname}${currentUrl.search}${currentUrl.hash}`)
      setAuthReady(true)
    } else {
      const storedUser = readStoredAuth()
      if (!storedUser?.token) {
        notifyDesktopShellAuthState(false)
        setAuthReady(true)
      } else {
        void validateStoredToken(window.fetch.bind(window), storedUser).then((result) => {
          if (cancelled) return
          if (!result.valid) {
            window.localStorage.removeItem(AUTH_STORAGE_KEY)
            window.sessionStorage.removeItem(AUTH_STORAGE_KEY)
            setUser(null)
            setError(result.reason || "登录已失效，请重新登录")
            notifyDesktopShellAuthState(false)
          } else {
            const nextUser = result.user || storedUser
            if (!result.serviceUnavailable) saveStoredAuth(nextUser)
            setUser(nextUser)
            notifyDesktopShellAuthState(true)
          }
          setAuthReady(true)
        })
      }
    }

    const savedLogin = readSavedLogin(line)
    if (savedLogin) {
      setAccount(savedLogin.account)
      setPassword(savedLogin.password)
      setRememberLogin(true)
    }
    return () => {
      cancelled = true
      window.removeEventListener(AUTH_EXPIRED_EVENT, handleAuthExpired)
    }
  }, [])

  useEffect(() => {
    let cancelled = false
    void fetch("/api/user-account/lines", { cache: "no-store" })
      .then((response) => response.json())
      .then((payload: { data?: { lines?: Array<{ id: string; label: string }> } } | null) => {
        if (cancelled) return
        const items = payload?.data?.lines ?? []
        if (!items.length) return
        setLines(items)
        setLine((current) => {
          if (items.some((item) => item.id === current)) return current
          const fallback = items.some((item) => item.id === DEFAULT_LOGIN_LINE)
            ? DEFAULT_LOGIN_LINE
            : items[0].id
          window.localStorage.setItem(LOGIN_LINE_STORAGE_KEY, fallback)
          return fallback
        })
      })
      .catch(() => {})
    return () => {
      cancelled = true
    }
  }, [])

  useEffect(() => {
    const saved = readSavedLogin(line)
    if (saved) {
      setAccount(saved.account)
      setPassword(saved.password)
      setRememberLogin(true)
      return
    }
    setAccount("")
    setPassword("")
    setRememberLogin(false)
  }, [line])

  useEffect(() => {
    if (!user?.token) return
    const timer = window.setInterval(() => {
      const current = readStoredAuth()
      if (!current?.token) return
      void validateStoredToken(window.fetch.bind(window), current).then((result) => {
        if (!result.valid) {
          dispatchAuthExpired(result.reason || "登录已失效，请重新登录")
          return
        }
        const nextUser = result.user || current
        if (!result.serviceUnavailable) {
          saveStoredAuth(nextUser)
          setUser(nextUser)
        }
      })
    }, 15 * 60_000)
    return () => window.clearInterval(timer)
  }, [user?.token])

  const handleLineChange = (nextLine: string) => {
    if (nextLine === line) return
    window.localStorage.setItem(LOGIN_LINE_STORAGE_KEY, nextLine)
    window.localStorage.removeItem(AUTH_STORAGE_KEY)
    window.sessionStorage.removeItem(AUTH_STORAGE_KEY)
    notifyDesktopShellAuthState(false)
    setUser(null)
    setError("")
    setAccount("")
    setPassword("")
    setLine(nextLine)
  }

  const handleSubmit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    const nextAccount = account.trim()
    if (!nextAccount || !password) {
      setError("请输入账号和密码")
      return
    }

    setSubmitting(true)
    setError("")
    try {
      const response = await fetch("/api/user-account/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ account: nextAccount, password, line }),
        cache: "no-store",
      })
      const payload = (await response.json().catch(() => null)) as AuthResponse | null
      if (!response.ok || payload?.code !== 0 || !payload.data?.token) {
        setError(getResponseMessage(payload, "登录失败，请检查账号密码"))
        return
      }

      const authenticatedUser = { ...payload.data, line, account: payload.data.account || nextAccount }
      saveStoredAuth(authenticatedUser)
      notifyDesktopShellAuthState(true)
      if (rememberLogin) {
        window.localStorage.setItem(savedLoginKey(line), JSON.stringify({ account: nextAccount, password }))
      } else {
        window.localStorage.removeItem(savedLoginKey(line))
        // The legacy key is only read for the ERP line; clear it as well so an
        // older saved password cannot be auto-filled after "remember" is off.
        if (line === "erp") window.localStorage.removeItem(SAVED_LOGIN_STORAGE_KEY)
      }
      setUser(authenticatedUser)
      if (!rememberLogin) setPassword("")
    } catch (err) {
      setError(err instanceof Error ? err.message : "登录服务连接失败")
    } finally {
      setSubmitting(false)
    }
  }

  if (user?.token) return <>{children}</>
  if (!authReady) return <div className="min-h-screen w-screen bg-black" aria-label="正在恢复登录状态" />

  return (
    <div className="relative flex min-h-screen w-screen overflow-hidden bg-black text-white">
      <div className="absolute inset-0 bg-[radial-gradient(circle_at_25%_15%,rgba(34,211,238,0.16),transparent_34%),radial-gradient(circle_at_80%_80%,rgba(99,102,241,0.14),transparent_38%)]" />
      <div className="absolute inset-0 bg-[linear-gradient(to_right,#ffffff0d_1px,transparent_1px),linear-gradient(to_bottom,#ffffff0a_1px,transparent_1px)] bg-[size:32px_32px]" />
      <div className="relative z-10 grid min-h-screen w-full grid-cols-1 items-center gap-8 px-5 py-8 lg:grid-cols-[1fr_460px] lg:px-16 xl:px-24">
        <section className="hidden max-w-3xl lg:block">
          <div className="mb-8 inline-flex items-center gap-2 rounded-full border border-cyan-300/20 bg-cyan-300/5 px-4 py-2 text-sm text-cyan-100">
            <Sparkles className="h-4 w-4" />多平台矩阵自动化工作台
          </div>
          <h1 className="max-w-2xl text-5xl font-semibold leading-tight">数智自动化平台</h1>
          <p className="mt-5 max-w-xl text-base leading-8 text-white/60">统一管理账号、素材、矩阵发布、数据回收和自动辅助任务。</p>
          <div className="mt-10 grid max-w-2xl grid-cols-3 gap-3">
            <div className="rounded-2xl border border-white/10 bg-white/[0.045] p-4"><Activity className="mb-4 h-5 w-5 text-cyan-200" /><div className="text-sm text-white/45">运行状态</div><div className="mt-2 text-lg font-semibold">实时同步</div></div>
            <div className="rounded-2xl border border-white/10 bg-white/[0.045] p-4"><Cpu className="mb-4 h-5 w-5 text-indigo-200" /><div className="text-sm text-white/45">任务调度</div><div className="mt-2 text-lg font-semibold">自动执行</div></div>
            <div className="rounded-2xl border border-white/10 bg-white/[0.045] p-4"><ShieldCheck className="mb-4 h-5 w-5 text-emerald-200" /><div className="text-sm text-white/45">访问保护</div><div className="mt-2 text-lg font-semibold">登录验证</div></div>
          </div>
        </section>
        <section className="mx-auto w-full max-w-[460px] rounded-3xl border border-white/12 bg-black/55 p-6 shadow-2xl backdrop-blur-2xl sm:p-8">
          <div className="mb-8 flex items-center gap-4">
            <div className="h-14 w-14 rounded-2xl border border-white/12 bg-[url('/app-logo.svg')] bg-contain bg-center bg-no-repeat" />
            <div><div className="text-xl font-semibold">欢迎回来</div><div className="mt-1 text-sm text-white/50">登录数智自动化平台</div></div>
          </div>
          <form className="space-y-5" onSubmit={handleSubmit}>
            {lines.length > 1 ? (
              <div className="space-y-2">
                <Label>登录线路</Label>
                <div
                  className="grid gap-2"
                  style={{ gridTemplateColumns: `repeat(${Math.min(lines.length, 4)}, minmax(0, 1fr))` }}
                >
                  {lines.map((item) => (
                    <button
                      key={item.id}
                      type="button"
                      onClick={() => handleLineChange(item.id)}
                      disabled={submitting}
                      className={`h-10 rounded-xl border text-sm transition ${
                        line === item.id
                          ? "border-cyan-300/60 bg-cyan-300/15 text-cyan-100"
                          : "border-white/12 bg-white/[0.04] text-white/60 hover:border-white/25"
                      }`}
                    >
                      {item.label}
                    </button>
                  ))}
                </div>
              </div>
            ) : null}
            <div className="space-y-2"><Label htmlFor="system-account">账号</Label><div className="relative"><UserRound className="pointer-events-none absolute left-4 top-1/2 h-4 w-4 -translate-y-1/2 text-cyan-100/55" /><Input id="system-account" value={account} onChange={(event) => setAccount(event.target.value)} className="h-12 rounded-2xl border-white/12 bg-white/[0.055] pl-11" placeholder="请输入账号" autoComplete="username" disabled={submitting} /></div></div>
            <div className="space-y-2"><Label htmlFor="system-password">密码</Label><div className="relative"><LockKeyhole className="pointer-events-none absolute left-4 top-1/2 h-4 w-4 -translate-y-1/2 text-cyan-100/55" /><Input id="system-password" type="password" value={password} onChange={(event) => setPassword(event.target.value)} className="h-12 rounded-2xl border-white/12 bg-white/[0.055] pl-11" placeholder="请输入密码" autoComplete="current-password" disabled={submitting} /></div></div>
            <label className="flex cursor-pointer items-center gap-2 text-sm text-white/60"><Checkbox checked={rememberLogin} onCheckedChange={(checked) => setRememberLogin(checked === true)} disabled={submitting} /><span>记住账号密码</span></label>
            {error ? <div className="rounded-2xl border border-red-400/30 bg-red-500/10 px-4 py-3 text-sm text-red-50">{error}</div> : null}
            <Button type="submit" className="h-12 w-full rounded-2xl bg-cyan-300 text-base font-semibold text-black hover:bg-cyan-200" disabled={submitting}>
              {submitting ? <><Loader2 className="mr-2 h-4 w-4 animate-spin" />正在登录...</> : <><LogIn className="mr-2 h-4 w-4" />登录系统</>}
            </Button>
          </form>
          <div className="mt-6 rounded-2xl border border-white/10 bg-white/[0.035] px-4 py-3 text-xs leading-6 text-white/45">当前登录将用于系统访问控制。请使用管理员分配的账号密码进入平台。</div>
        </section>
      </div>
    </div>
  )
}
