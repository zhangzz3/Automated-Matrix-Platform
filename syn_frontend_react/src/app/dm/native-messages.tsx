"use client"

import * as React from "react"

import { Button } from "@/components/ui/button"
import { cn } from "@/lib/utils"

type Account = { account_id: string; name: string }
type Bounds = { x: number; y: number; width: number; height: number }
type NativeResult = { success?: boolean; cancelled?: boolean; error?: string }
type DmBridge = {
  open(key: string, account: string, area: Bounds | null, reopen: boolean): Promise<NativeResult>
  setBounds(key: string, area: Bounds | null): void
  close(key: string): void
  closeAll(): void
  onFailed(callback: (event: { key: string }) => void): () => void
}

export function getDmBridge() {
  return (window as Window & { electronAPI?: { dmNative?: DmBridge } }).electronAPI?.dmNative
}

export function NativeMessages({ onShowLegacy }: { onShowLegacy: () => void }) {
  const [accounts, setAccounts] = React.useState<Account[]>([])
  const [selected, setSelected] = React.useState("")
  const [accountError, setAccountError] = React.useState("")
  const [listAttempt, reloadAccounts] = React.useReducer((n) => n + 1, 0)
  const [accountsLoading, setAccountsLoading] = React.useState(true)
  const [pageAttempt, reloadPage] = React.useReducer((n) => n + 1, 0)
  const [pageState, setPageState] = React.useState<{
    account: string; attempt: number; status: "ready" | "error"; error?: string
  }>()
  const viewport = React.useRef<HTMLDivElement>(null)
  const lastSelection = React.useRef({ account: "", attempt: 0 })

  React.useEffect(() => {
    const bridge = getDmBridge()
    return () => bridge?.closeAll?.()
  }, [])

  React.useEffect(() => {
    const abort = new AbortController()
    setAccountsLoading(true)
    setAccountError("")
    void (async () => {
      try {
        const response = await fetch("/api/dm/accounts?platform=douyin", { cache: "no-store", signal: abort.signal })
        const payload = await response.json()
        if (!response.ok || !payload.success || !Array.isArray(payload.data?.items)) {
          throw new Error("无法读取抖音账号，请稍后重试。")
        }
        if (!abort.signal.aborted) setAccounts(payload.data.items)
      } catch {
        if (!abort.signal.aborted) setAccountError("无法读取抖音账号，请稍后重试。")
      } finally {
        if (!abort.signal.aborted) setAccountsLoading(false)
      }
    })()
    return () => abort.abort()
  }, [listAttempt])

  React.useEffect(() => {
    const bridge = getDmBridge()
    const element = viewport.current
    if (!bridge || !selected || !element) return
    const key = crypto.randomUUID()
    const previous = lastSelection.current
    const reopen = previous.account === selected && previous.attempt !== pageAttempt
    lastSelection.current = { account: selected, attempt: pageAttempt }
    let active = true
    let failed = false
    let frame = 0
    const bounds = (): Bounds | null => {
      if (document.visibilityState === "hidden"
        || document.querySelector('[role="dialog"][data-state="open"], [role="dialog"][aria-modal="true"]')) return null
      const area = element.getBoundingClientRect()
      const x = Math.max(0, area.left)
      const y = Math.max(0, area.top)
      const right = Math.min(window.innerWidth, area.right)
      const bottom = Math.min(window.innerHeight, area.bottom)
      return right > x && bottom > y ? { x, y, width: right - x, height: bottom - y } : null
    }
    const sync = () => {
      cancelAnimationFrame(frame)
      frame = requestAnimationFrame(() => bridge.setBounds(key, bounds()))
    }
    const fail = (error: string) => {
      failed = true
      if (active) setPageState({ account: selected, attempt: pageAttempt, status: "error", error })
    }
    const removeFailedListener = bridge.onFailed((event) => {
      if (event.key === key) fail("抖音消息页意外关闭，请重新打开。")
    })
    const observer = new ResizeObserver(sync)
    observer.observe(element)
    observer.observe(document.documentElement)
    const modals = new MutationObserver(sync)
    modals.observe(document.body, {
      childList: true, subtree: true, attributes: true, attributeFilter: ["data-state", "aria-modal"],
    })
    window.addEventListener("resize", sync)
    window.addEventListener("scroll", sync, true)
    document.addEventListener("visibilitychange", sync)
    void bridge.open(key, selected, bounds(), reopen).then((result) => {
      if (!active || failed || result.cancelled) return
      if (result.success) {
        setPageState({ account: selected, attempt: pageAttempt, status: "ready" })
      } else {
        fail(result.error || "无法打开抖音消息页。")
      }
    }).catch(() => fail("桌面端无法打开原生消息页，请检查客户端版本后重试。"))
    return () => {
      active = false
      cancelAnimationFrame(frame)
      observer.disconnect()
      modals.disconnect()
      removeFailedListener()
      window.removeEventListener("resize", sync)
      window.removeEventListener("scroll", sync, true)
      document.removeEventListener("visibilitychange", sync)
      bridge.close(key)
    }
  }, [selected, pageAttempt])

  const current = pageState?.account === selected && pageState.attempt === pageAttempt ? pageState : undefined
  return (
    <div className="flex h-[calc(100dvh-7rem)] min-h-[400px] flex-col gap-4">
      <div className="flex shrink-0 flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-xl font-semibold">消息中心</h1>
          <p className="mt-1 text-sm text-muted-foreground">抖音原生消息页 · 消息和时间由抖音显示</p>
        </div>
        <div className="flex gap-2">
          <Button variant="outline" disabled={!selected} onClick={reloadPage}>重新打开</Button>
          <Button variant="ghost" onClick={onShowLegacy}>旧版聚合</Button>
        </div>
      </div>
      <div className="flex min-h-0 flex-1 overflow-hidden rounded-xl border bg-card">
        <aside className="w-44 shrink-0 overflow-y-auto border-r p-3 lg:w-56" aria-label="抖音账号">
          <h2 className="mb-3 text-sm font-medium">抖音账号</h2>
          {accountsLoading && <p className="text-sm text-muted-foreground">加载账号中…</p>}
          {accountError && (
            <div className="space-y-2 text-sm">
              <p role="alert">{accountError}</p>
              <Button size="sm" variant="outline" onClick={reloadAccounts}>重试</Button>
            </div>
          )}
          {!accountsLoading && !accountError && !accounts.length && (
            <p className="text-sm text-muted-foreground">请先在账号管理添加抖音账号。</p>
          )}
          {accounts.map(({ account_id, name }) => (
            <button
              key={account_id}
              type="button"
              aria-pressed={selected === account_id}
              className={cn("mb-1 w-full truncate rounded-lg px-3 py-2 text-left text-sm hover:bg-accent",
                selected === account_id && "bg-accent font-medium")}
              onClick={() => {
                if (selected === account_id) return
                setSelected(account_id)
                reloadPage()
              }}
            >
              {name || account_id}
            </button>
          ))}
        </aside>
        <div ref={viewport} className="flex min-w-0 flex-1 items-center justify-center p-4 text-center text-sm">
          {!selected && <p className="text-muted-foreground">选择左侧账号，在这里打开抖音消息页。</p>}
          {selected && !current && <p role="status">正在打开抖音消息页…</p>}
          {current?.status === "error" && (
            <div className="space-y-3">
              <p role="alert">{current.error}</p>
              <Button size="sm" variant="outline" onClick={reloadPage}>重试</Button>
            </div>
          )}
        </div>
      </div>
    </div>
  )
}
