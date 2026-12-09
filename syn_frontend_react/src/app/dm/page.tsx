"use client"

import * as React from "react"

import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { formatBeijingDateTime } from "@/lib/time"
import { cn } from "@/lib/utils"

import { getDmBridge, NativeMessages } from "./native-messages"

type Account = { account_id: string; platform: string; name: string; user_id?: string }
type Conversation = {
  id: number
  account_id: string
  peer_key: string
  peer_nickname?: string
  last_preview?: string
  unread_count?: number
  unread_is_inferred?: boolean | number
  updated_at?: string
}
type Message = { id: number; direction: string; content: string; sent_at?: string | null }
type Toast = { id: string; title: string; body: string; at: number }
type SyncResult = {
  success?: boolean
  skipped?: boolean
  read: number
  written: number
  read_confirmed?: boolean
  unread_precise?: number | null
  unread_source?: string
  message?: string
}

/** 短提示音（不需要音频文件；浏览器要求先有用户交互才能播）。 */
function playBeep() {
  try {
    const Ctx = window.AudioContext || (window as any).webkitAudioContext
    if (!Ctx) return
    const ctx = new Ctx()
    const osc = ctx.createOscillator()
    const gain = ctx.createGain()
    osc.type = "sine"
    osc.frequency.value = 880
    gain.gain.setValueAtTime(0.06, ctx.currentTime)
    gain.gain.exponentialRampToValueAtTime(0.0001, ctx.currentTime + 0.25)
    osc.connect(gain)
    gain.connect(ctx.destination)
    osc.start()
    osc.stop(ctx.currentTime + 0.26)
    setTimeout(() => void ctx.close(), 500)
  } catch {
    // 静默失败：没有音频设备或被策略拦截都不影响消息展示
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(`/api/dm/${path}`, { cache: "no-store", ...init })
  const payload = await response.json().catch(() => ({}))
  if (!response.ok) {
    throw new Error(payload?.detail?.message || payload?.message || `请求失败 (${response.status})`)
  }
  return payload as T
}

export default function DmPage() {
  const [desktop, setDesktop] = React.useState<boolean | null>(null)
  const [legacy, setLegacy] = React.useState(false)
  React.useEffect(() => setDesktop(Boolean(getDmBridge())), [])
  if (desktop === null) return null
  if (desktop && !legacy) return <NativeMessages onShowLegacy={() => setLegacy(true)} />
  return (
    <>
      {desktop && (
        <Button className="mb-3" variant="outline" onClick={() => setLegacy(false)}>返回抖音原生消息</Button>
      )}
      <LegacyDmPage />
    </>
  )
}

function LegacyDmPage() {
  const [accounts, setAccounts] = React.useState<Account[]>([])
  const [accountId, setAccountId] = React.useState("")
  const [conversations, setConversations] = React.useState<Conversation[]>([])
  const [activeId, setActiveId] = React.useState<number | null>(null)
  const [messages, setMessages] = React.useState<Message[]>([])
  const [unreadTotal, setUnreadTotal] = React.useState(0)
  const [reply, setReply] = React.useState("")
  const [busy, setBusy] = React.useState<"scan" | "send" | "">("")
  const [status, setStatus] = React.useState("")
  const [preciseUnread, setPreciseUnread] = React.useState<{ count: number | null; source: string } | null>(null)
  const [toasts, setToasts] = React.useState<Toast[]>([])
  const [notifyEnabled, setNotifyEnabled] = React.useState(false)
  const seenUnread = React.useRef<Map<number, { count: number; preview: string }>>(new Map())
  const accountIdRef = React.useRef("")
  const listRequest = React.useRef(0)
  const activeIdRef = React.useRef<number | null>(null)
  const threadRequest = React.useRef(0)
  const messageViewportRef = React.useRef<HTMLDivElement>(null)

  const active = React.useMemo(
    () => conversations.find((item) => item.id === activeId) || null,
    [conversations, activeId],
  )

  const selectConversation = React.useCallback((id: number | null) => {
    activeIdRef.current = id
    threadRequest.current++
    setActiveId(id)
    setMessages([])
    setPreciseUnread(null)
    setReply("")
  }, [])

  const selectAccount = React.useCallback((id: string) => {
    if (accountIdRef.current === id) return
    accountIdRef.current = id
    listRequest.current++
    seenUnread.current.clear()
    selectConversation(null)
    setConversations([])
    setUnreadTotal(0)
    setAccountId(id)
  }, [selectConversation])

  const loadAccounts = React.useCallback(async () => {
    try {
      const data = await request<{ data: { items: Account[] } }>("accounts")
      const items = (data.data?.items || []).filter((item) => item.platform === "douyin")
      setAccounts(items)
      if (!accountIdRef.current && items.length) selectAccount(items[0].account_id)
    } catch (error) {
      setStatus(error instanceof Error ? error.message : String(error))
    }
  }, [selectAccount])

  const loadConversations = React.useCallback(async () => {
    if (accountIdRef.current !== accountId) return
    const version = ++listRequest.current
    try {
      const query = accountId ? `?account_id=${encodeURIComponent(accountId)}&limit=200` : "?limit=200"
      const data = await request<{ data: { items: Conversation[] } }>(`conversations${query}`)
      if (version !== listRequest.current || accountIdRef.current !== accountId) return
      const items = data.data?.items || []

      // Notify only when the latest scan observed a platform unread badge.
      const seen = seenUnread.current
      const fresh: Conversation[] = []
      for (const item of items) {
        const preview = String(item.last_preview || "")
        const previous = seen.get(item.id)
        const count = item.unread_is_inferred ? 0 : Number(item.unread_count || 0)
        const isFresh = previous !== undefined && count > 0
          && (count > previous.count || preview !== previous.preview) && item.id !== activeIdRef.current
        seen.set(item.id, { count, preview })
        if (isFresh) fresh.push(item)
      }

      setConversations(items)
      setUnreadTotal(items.reduce((sum, item) => sum + Number(item.unread_count || 0), 0))

      if (fresh.length && notifyEnabled) {
        const newest = fresh[0]
        const title = newest.peer_nickname || newest.peer_key || "新消息"
        const body = (newest.last_preview || "").slice(0, 80)
        const id = `${Date.now()}-${newest.id}`
        setToasts((current) => [...current, { id, title, body, at: Date.now() }].slice(-3))
        window.setTimeout(() => {
          setToasts((current) => current.filter((item) => item.id !== id))
        }, 6000)
        playBeep()
        try {
          if (typeof Notification !== "undefined" && Notification.permission === "granted") {
            new Notification(title, { body, silent: true })
          }
        } catch {
          // 桌面通知不可用时保留页内提示
        }
      }
    } catch (error) {
      if (version !== listRequest.current || accountIdRef.current !== accountId) return
      setStatus(error instanceof Error ? error.message : String(error))
    }
  }, [accountId, notifyEnabled])

  const loadMessages = React.useCallback(async (conversationId: number) => {
    if (activeIdRef.current !== conversationId) return
    const version = ++threadRequest.current
    const isCurrent = () => activeIdRef.current === conversationId && threadRequest.current === version
    try {
      setStatus("同步历史消息…")
      const { data: syncResult } = await request<{ data: SyncResult }>(
        `conversations/${conversationId}/sync-messages?limit=60`,
        { method: "POST" },
      )
      if (!isCurrent()) return
      setPreciseUnread(syncResult?.success ? {
        count: syncResult.unread_precise ?? null,
        source: syncResult.unread_source || "dom",
      } : null)
      setStatus(
        syncResult?.read_confirmed
          ? `已同步 ${syncResult.read} 条（新增 ${syncResult.written} 条）`
          : syncResult?.message || "未读取到消息，未清除未读状态",
      )
      const data = await request<{ data: { items: Message[] } }>(
        `conversations/${conversationId}/messages?limit=200`,
      )
      if (!isCurrent()) return
      setMessages(data.data?.items || [])
      if (syncResult?.read_confirmed) {
        setConversations((current) =>
          current.map((item) => (item.id === conversationId ? { ...item, unread_count: 0 } : item)),
        )
      }
    } catch (error) {
      if (!isCurrent()) return
      setStatus(error instanceof Error ? error.message : String(error))
    }
  }, [])

  React.useEffect(() => {
    void loadAccounts()
  }, [loadAccounts])

  React.useEffect(() => {
    void loadConversations()
  }, [loadConversations])

  // Refresh persisted results while the page is visible.
  React.useEffect(() => {
    const timer = window.setInterval(() => {
      if (typeof document !== "undefined" && document.visibilityState !== "visible") return
      void loadConversations()
    }, 3000)
    return () => window.clearInterval(timer)
  }, [loadConversations])

  const scan = async () => {
    if (!accountId) {
      setStatus("请先选择账号")
      return
    }
    setBusy("scan")
    setStatus("正在打开消息中心扫描…")
    try {
      const data = await request<{ data: { conversations?: number; saved?: number; message?: string } }>("scan", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ account_id: accountId, limit: 30 }),
      })
      if (accountIdRef.current !== accountId) return
      if (data.data?.message) setStatus(data.data.message)
      else setStatus(`扫描完成：发现 ${data.data?.conversations ?? 0} 个会话，入库 ${data.data?.saved ?? 0}`)
      await loadConversations()
    } catch (error) {
      if (accountIdRef.current === accountId) setStatus(error instanceof Error ? error.message : String(error))
    } finally {
      setBusy("")
    }
  }

  const send = async () => {
    if (!active || !reply.trim()) return
    setBusy("send")
    setStatus("发送中…")
    try {
      const data = await request<{ data: { status: string; reason?: string } }>("reply", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ conversation_id: active.id, content: reply.trim() }),
      })
      const result = data.data
      const label =
        result.status === "sent"
          ? "发送界面已确认"
          : result.status === "uncertain"
            ? "发送结果未确认，请先核对会话记录"
            : result.status === "blocked"
              ? `被限制：${result.reason || "未知"}`
              : `失败：${result.reason || "未知"}`
      if (activeIdRef.current !== active.id) return
      setStatus(label)
      if (result.status === "sent") {
        setReply("")
        await loadMessages(active.id)
        await loadConversations()
      } else if (result.status === "uncertain") {
        setReply("")
      }
    } catch (error) {
      if (activeIdRef.current === active.id) setStatus(error instanceof Error ? error.message : String(error))
    } finally {
      setBusy("")
    }
  }

  React.useEffect(() => {
    const viewport = messageViewportRef.current
    if (viewport) viewport.scrollTop = viewport.scrollHeight
  }, [messages, activeId])

  return (
    <div className="flex h-full min-h-0 flex-col gap-4 overflow-hidden p-6">
      <div className="flex flex-wrap items-center gap-3">
        <h1 className="text-xl font-semibold text-white">消息中心</h1>
        <select
          className="h-9 rounded-md border border-white/10 bg-black/40 px-3 text-sm text-white/80"
          value={accountId}
          onChange={(event) => selectAccount(event.target.value)}
        >
          <option value="">全部账号</option>
          {accounts.map((item) => (
            <option key={item.account_id} value={item.account_id}>
              {item.name || item.account_id}
            </option>
          ))}
        </select>
        <Button onClick={() => void scan()} disabled={!!busy}>
          {busy === "scan" ? "扫描中…" : "扫描消息"}
        </Button>
        <button
          type="button"
          className={cn(
            "rounded-md border px-3 py-1.5 text-sm",
            notifyEnabled
              ? "border-emerald-400/40 bg-emerald-400/10 text-emerald-300"
              : "border-white/15 text-white/60 hover:text-white",
          )}
          onClick={async () => {
            if (notifyEnabled) {
              setNotifyEnabled(false)
              return
            }
            try {
              if (typeof Notification !== "undefined" && Notification.permission === "default") {
                await Notification.requestPermission()
              }
            } catch {
              // 权限请求失败也允许用页内提示
            }
            setNotifyEnabled(true)
          }}
          title="新消息到达时播放提示音并在桌面通知"
        >
          {notifyEnabled ? "通知已开" : "开启通知"}
        </button>
        <span className="text-sm text-white/50">
          未读会话 {conversations.filter((item) => Number(item.unread_count || 0) > 0).length} · 会话{" "}
          {conversations.length}
        </span>
        {status ? <span className="text-sm text-amber-300">{status}</span> : null}
      </div>

      <div className="flex min-h-0 flex-1 gap-4">
        <div className="min-h-0 w-[340px] shrink-0 overflow-y-auto overscroll-contain rounded-lg border border-white/10 bg-black/30">
          {conversations.length === 0 ? (
            <p className="p-4 text-sm text-white/40">
              还没有会话。选择账号后点「扫描消息」，系统会打开消息中心读取会话列表。
            </p>
          ) : (
            <ul>
              {conversations.map((item) => (
                <li key={item.id}>
                  <button
                    type="button"
                    onClick={() => {
                      selectConversation(item.id)
                      void loadMessages(item.id)
                    }}
                    className={cn(
                      "w-full border-b border-white/5 px-4 py-3 text-left transition-colors hover:bg-white/5",
                      activeId === item.id && "bg-white/10",
                    )}
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span className="truncate text-sm font-medium text-white/90">
                        {item.peer_nickname || item.peer_key}
                      </span>
                      {item.unread_count ? (
                        <span className="rounded-full bg-rose-500/80 px-2 py-0.5 text-[11px] text-white">
                          {item.unread_is_inferred ? "新消息" : item.unread_count >= 99 ? "99+" : item.unread_count}
                        </span>
                      ) : null}
                    </div>
                    <p className="mt-1 truncate text-xs text-white/40">{item.last_preview || "—"}</p>
                  </button>
                </li>
              ))}
            </ul>
          )}
        </div>

        <div className="flex min-h-0 flex-1 flex-col overflow-hidden rounded-lg border border-white/10 bg-[#15151b]">
          {active ? (
            <>
              <div className="flex shrink-0 items-center gap-3 border-b border-white/10 bg-[#1d1d25] px-5 py-3">
                <button
                  type="button"
                  className="text-xl text-white/60 hover:text-white"
                  onClick={() => selectConversation(null)}
                  aria-label="返回会话列表"
                >
                  ‹
                </button>
                <div className="min-w-0">
                  <div className="truncate text-sm font-semibold text-white">
                    {active.peer_nickname || active.peer_key}
                  </div>
                  <div className="flex items-center gap-2 text-xs text-white/40">
                    <span>抖音私信</span>
                    {preciseUnread && preciseUnread.count !== null && preciseUnread.count > 0 ? (
                      <span className="rounded bg-rose-500/20 px-1.5 py-0.5 text-rose-300">
                        本次 {preciseUnread.count} 条未读
                        {preciseUnread.source === "readindex" ? "（接口）" : "（推算）"}
                      </span>
                    ) : null}
                    {preciseUnread && preciseUnread.count === 0 ? (
                      <span className="rounded bg-white/10 px-1.5 py-0.5 text-white/50">已读</span>
                    ) : null}
                  </div>
                </div>
              </div>
              <div
                ref={messageViewportRef}
                className="min-h-0 flex-1 overflow-y-auto overscroll-contain px-5 py-4"
                data-testid="dm-message-viewport"
              >
                {messages.length === 0 ? (
                  <p className="py-12 text-center text-sm text-white/35">暂无消息记录</p>
                ) : (
                  <div className="mx-auto flex w-full max-w-3xl flex-col gap-3">
                    {messages.map((message) => {
                      const outgoing = message.direction === "out"
                      const unknown = message.direction !== "in" && !outgoing
                      return (
                        <div key={message.id} className={cn("flex w-full", outgoing ? "justify-end" : unknown ? "justify-center" : "justify-start")}>
                          <div className={cn(
                            "max-w-[72%] whitespace-pre-wrap break-words rounded-2xl px-4 py-2.5 text-sm leading-6 shadow-sm",
                            outgoing
                              ? "rounded-br-md bg-[#385cff] text-white"
                              : unknown
                                ? "max-w-[90%] rounded-lg bg-white/[0.06] text-xs text-white/45"
                                : "rounded-bl-md bg-[#292a33] text-white/90",
                          )}>
                            {message.content}
                            <div className={cn("mt-1 text-[10px]", outgoing ? "text-white/60" : "text-white/35")}>
                              {message.sent_at ? formatBeijingDateTime(message.sent_at) : "发送时间未知"}
                            </div>
                          </div>
                        </div>
                      )
                    })}
                  </div>
                )}
              </div>
              <div className="flex shrink-0 items-center gap-2 border-t border-white/10 bg-[#1d1d25] p-3">
                <Input
                  value={reply}
                  onChange={(event) => setReply(event.target.value)}
                  placeholder="发消息"
                  className="h-10 rounded-full border-white/10 bg-black/25 px-4"
                  onKeyDown={(event) => {
                    if (event.key === "Enter" && !event.shiftKey) {
                      event.preventDefault()
                      void send()
                    }
                  }}
                />
                <Button className="h-10 rounded-full px-5" onClick={() => void send()} disabled={!!busy || !reply.trim()}>
                  {busy === "send" ? "发送中…" : "发送"}
                </Button>
              </div>
            </>
          ) : (
            <div className="flex h-full items-center justify-center text-sm text-white/35">
              选择左侧会话查看消息
            </div>
          )}
        </div>
      </div>

      {toasts.length ? (
        <div className="pointer-events-none fixed bottom-6 right-6 z-50 flex w-80 flex-col gap-2">
          {toasts.map((toast) => (
            <div
              key={toast.id}
              className="rounded-lg border border-emerald-400/30 bg-[#0d1117]/95 px-4 py-3 shadow-lg"
            >
              <div className="text-sm font-semibold text-white">{toast.title}</div>
              <div className="mt-1 line-clamp-2 text-xs text-white/60">{toast.body}</div>
            </div>
          ))}
        </div>
      ) : null}
    </div>
  )
}
