"use client"

import { useCallback, useEffect, useMemo, useState } from "react"
import { Play, Plus, RefreshCw, Save, Send, Square, Trash2 } from "lucide-react"

import { PageHeader, PageSection } from "@/components/layout/page-scaffold"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Textarea } from "@/components/ui/textarea"
import { useToast } from "@/components/ui/use-toast"
import { cn } from "@/lib/utils"

type Account = {
  account_id?: string
  id?: string
  name?: string
  platform?: string
  user_id?: string
}

type CommentItem = {
  id: number
  account_id: string
  account_name?: string
  video_id: string
  video_title?: string
  commenter_name?: string
  comment_text: string
  comment_time?: string
  status: string
  suggested_reply?: string | null
  reply_text?: string | null
  reply_error?: string | null
  delete_error?: string | null
  deleted_at?: string | null
}

type RuleItem = {
  id: number
  name: string
  keywords: string[]
  match_mode: string
  reply_template: string
  enabled: boolean
  auto_reply: boolean
  priority: number
  reply_strategy?: string
}

type DeleteRuleItem = {
  id: number
  name: string
  keywords: string[]
  match_mode: string
  enabled: boolean
  auto_delete: boolean
  priority: number
}

type AutoReplyStatus = {
  running: boolean
  config?: {
    account_id?: string
    account_ids?: string[]
    all_accounts?: boolean
    video_id?: string | null
    limit?: number
    interval_seconds?: number
    started_at?: string
  }
  last_result?: {
    synced_count?: number
    auto_reply_count?: number
    auto_delete_count?: number
    last_sync_at?: string
  } | null
  last_error?: string | null
}

type ApiEnvelope<T> = {
  success?: boolean
  message?: string | null
  detail?: string | unknown
  data?: T
}

const statusText: Record<string, string> = {
  new: "新评论",
  suggested: "已建议",
  pending_review: "待确认",
  replied: "已回复",
  reply_failed: "失败",
  delete_pending: "待删除",
  deleted: "已删除",
  delete_failed: "删除失败",
  ignored: "已忽略",
}

const AUTO_REPLY_ON_SYNC_STORAGE_KEY = "commentReplies:autoReplyOnSync"

async function apiFetch<T>(url: string, options?: Parameters<typeof fetch>[1]): Promise<T> {
  const response = await fetch(url, {
    ...options,
    headers: {
      "Content-Type": "application/json",
      ...options?.headers,
    },
  })
  const payload = (await response.json().catch(() => ({}))) as ApiEnvelope<T>
  if (!response.ok || payload.success === false) {
    const detail = typeof payload.detail === "string" ? payload.detail : payload.message
    throw new Error(detail || `HTTP ${response.status}`)
  }
  return payload.data as T
}

function accountIdOf(account: Account) {
  return String(account.account_id || account.id || "").trim()
}

export default function CommentRepliesPage() {
  const { toast } = useToast()
  const [accounts, setAccounts] = useState<Account[]>([])
  const [comments, setComments] = useState<CommentItem[]>([])
  const [rules, setRules] = useState<RuleItem[]>([])
  const [deleteRules, setDeleteRules] = useState<DeleteRuleItem[]>([])
  const [selectedAccountId, setSelectedAccountId] = useState("all")
  const [videoId, setVideoId] = useState("")
  const [limit, setLimit] = useState(20)
  const [loading, setLoading] = useState(false)
  const [syncing, setSyncing] = useState(false)
  const [ruleName, setRuleName] = useState("")
  const [ruleKeywords, setRuleKeywords] = useState("")
  const [ruleReply, setRuleReply] = useState("")
  const [ruleAutoReply, setRuleAutoReply] = useState(false)
  const [ruleReplyStrategy, setRuleReplyStrategy] = useState<"random" | "sequence">("random")
  const [deleteRuleName, setDeleteRuleName] = useState("")
  const [deleteRuleKeywords, setDeleteRuleKeywords] = useState("")
  const [deleteRuleAutoDelete, setDeleteRuleAutoDelete] = useState(true)
  const [autoReplyOnSync, setAutoReplyOnSync] = useState(() => {
    if (typeof window === "undefined") return false
    try {
      return window.localStorage.getItem(AUTO_REPLY_ON_SYNC_STORAGE_KEY) === "1"
    } catch {
      return false
    }
  })
  const [autoStatus, setAutoStatus] = useState<AutoReplyStatus | null>(null)
  const [autoBusy, setAutoBusy] = useState(false)
  const [replyDrafts, setReplyDrafts] = useState<Record<number, string>>({})

  const douyinAccounts = useMemo(
    () => accounts.filter((account) => account.platform === "douyin"),
    [accounts],
  )

  useEffect(() => {
    try {
      window.localStorage.setItem(AUTO_REPLY_ON_SYNC_STORAGE_KEY, autoReplyOnSync ? "1" : "0")
    } catch {
      // Ignore storage access failures in embedded/browser privacy modes.
    }
  }, [autoReplyOnSync])

  const loadData = useCallback(async () => {
    setLoading(true)
    try {
      const [accountsPayload, commentsPayload, rulesPayload, deleteRulesPayload, autoPayload] = await Promise.all([
        fetch("/api/accounts?limit=1000").then((response) => response.json()),
        apiFetch<{ items: CommentItem[] }>("/api/comment-replies/comments?platform=douyin&limit=100"),
        apiFetch<{ items: RuleItem[] }>("/api/comment-replies/rules?platform=douyin"),
        apiFetch<{ items: DeleteRuleItem[] }>("/api/comment-replies/delete-rules?platform=douyin"),
        apiFetch<AutoReplyStatus>("/api/comment-replies/auto/status"),
      ])
      const accountItems = Array.isArray(accountsPayload)
        ? accountsPayload
        : Array.isArray(accountsPayload?.data)
          ? accountsPayload.data
          : []
      setAccounts(accountItems)
      setComments(commentsPayload.items || [])
      setRules(rulesPayload.items || [])
      setDeleteRules(deleteRulesPayload.items || [])
      setAutoStatus(autoPayload)
      setSelectedAccountId((current) => {
        if (current) return current
        const runningAccountId = autoPayload?.running ? autoPayload.config?.account_id || "" : ""
        if (runningAccountId) return runningAccountId
        return "all"
      })
    } catch (error) {
      toast({
        title: "加载失败",
        description: error instanceof Error ? error.message : String(error),
        variant: "destructive",
      })
    } finally {
      setLoading(false)
    }
  }, [toast])

  const refreshRuntimeData = useCallback(async () => {
    try {
      const [commentsPayload, autoPayload] = await Promise.all([
        apiFetch<{ items: CommentItem[] }>("/api/comment-replies/comments?platform=douyin&limit=100"),
        apiFetch<AutoReplyStatus>("/api/comment-replies/auto/status"),
      ])
      setComments(commentsPayload.items || [])
      setAutoStatus(autoPayload)
    } catch {
      // Keep background refresh quiet; manual refresh still reports errors to the user.
    }
  }, [])

  useEffect(() => {
    loadData()
  }, [loadData])

  useEffect(() => {
    if (!autoStatus?.running) return
    const timer = window.setInterval(() => {
      void refreshRuntimeData()
    }, 30000)
    return () => window.clearInterval(timer)
  }, [autoStatus?.running, refreshRuntimeData])

  const syncComments = async () => {
    if (!selectedAccountId) {
      toast({ title: "请选择账号", variant: "destructive" })
      return
    }
    setSyncing(true)
    try {
      const result = await apiFetch<{ synced_count: number; auto_reply_count?: number; auto_delete_count?: number }>(
        "/api/comment-replies/douyin/sync",
        {
        method: "POST",
        body: JSON.stringify({
          account_id: selectedAccountId,
          video_id: videoId.trim() || null,
          limit,
          auto_reply: autoReplyOnSync,
        }),
      },
      )
      toast({
        title: "同步完成",
        description: `已同步 ${result.synced_count || 0} 条评论，自动回复 ${result.auto_reply_count || 0} 条，自动删除 ${result.auto_delete_count || 0} 条`,
      })
      await loadData()
    } catch (error) {
      toast({
        title: "同步失败",
        description: error instanceof Error ? error.message : String(error),
        variant: "destructive",
      })
    } finally {
      setSyncing(false)
    }
  }

  const createRule = async () => {
    const keywords = ruleKeywords
      .split(/[,，\n]/)
      .map((item) => item.trim())
      .filter(Boolean)
    if (!ruleName.trim() || keywords.length === 0 || !ruleReply.trim()) {
      toast({ title: "规则不完整", variant: "destructive" })
      return
    }
    try {
      await apiFetch("/api/comment-replies/rules", {
        method: "POST",
        body: JSON.stringify({
          platform: "douyin",
          name: ruleName.trim(),
          keywords,
          match_mode: "any",
          reply_template: ruleReply.trim(),
          enabled: true,
          auto_reply: ruleAutoReply,
          priority: 100,
          reply_strategy: ruleReplyStrategy,
        }),
      })
      setRuleName("")
      setRuleKeywords("")
      setRuleReply("")
      setRuleAutoReply(false)
      setRuleReplyStrategy("random")
      toast({ title: "规则已创建" })
      await loadData()
    } catch (error) {
      toast({
        title: "创建失败",
        description: error instanceof Error ? error.message : String(error),
        variant: "destructive",
      })
    }
  }

  const deleteRule = async (ruleId: number) => {
    try {
      await apiFetch(`/api/comment-replies/rules/${ruleId}`, { method: "DELETE" })
      toast({ title: "规则已删除" })
      await loadData()
    } catch (error) {
      toast({
        title: "删除失败",
        description: error instanceof Error ? error.message : String(error),
        variant: "destructive",
      })
    }
  }

  const createDeleteRule = async () => {
    const keywords = deleteRuleKeywords
      .split(/[,，\n]/)
      .map((item) => item.trim())
      .filter(Boolean)
    if (!deleteRuleName.trim() || keywords.length === 0) {
      toast({ title: "删除规则不完整", variant: "destructive" })
      return
    }
    try {
      await apiFetch("/api/comment-replies/delete-rules", {
        method: "POST",
        body: JSON.stringify({
          platform: "douyin",
          name: deleteRuleName.trim(),
          keywords,
          match_mode: "any",
          enabled: true,
          auto_delete: deleteRuleAutoDelete,
          priority: 100,
        }),
      })
      setDeleteRuleName("")
      setDeleteRuleKeywords("")
      setDeleteRuleAutoDelete(true)
      toast({ title: "删除规则已创建" })
      await loadData()
    } catch (error) {
      toast({
        title: "创建失败",
        description: error instanceof Error ? error.message : String(error),
        variant: "destructive",
      })
    }
  }

  const deleteDeleteRule = async (ruleId: number) => {
    try {
      await apiFetch(`/api/comment-replies/delete-rules/${ruleId}`, { method: "DELETE" })
      toast({ title: "删除规则已删除" })
      await loadData()
    } catch (error) {
      toast({
        title: "删除失败",
        description: error instanceof Error ? error.message : String(error),
        variant: "destructive",
      })
    }
  }

  const replyComment = async (comment: CommentItem, send: boolean) => {
    const text = (replyDrafts[comment.id] || comment.suggested_reply || comment.reply_text || "").trim()
    if (!text) {
      toast({ title: "请输入回复内容", variant: "destructive" })
      return
    }
    try {
      await apiFetch(`/api/comment-replies/comments/${comment.id}/reply`, {
        method: "POST",
        body: JSON.stringify({ reply_text: text, send }),
      })
      toast({ title: send ? "回复已提交" : "回复已保存" })
      await loadData()
    } catch (error) {
      toast({
        title: send ? "发送失败" : "保存失败",
        description: error instanceof Error ? error.message : String(error),
        variant: "destructive",
      })
    }
  }

  const deleteComment = async (comment: CommentItem) => {
    try {
      await apiFetch(`/api/comment-replies/comments/${comment.id}/delete`, { method: "POST" })
      toast({ title: "删除已提交" })
      await loadData()
    } catch (error) {
      toast({
        title: "删除失败",
        description: error instanceof Error ? error.message : String(error),
        variant: "destructive",
      })
    }
  }

  const startAutoReply = async () => {
    if (!selectedAccountId) {
      toast({ title: "请选择账号", variant: "destructive" })
      return
    }
    setAutoBusy(true)
    try {
      const result = await apiFetch<AutoReplyStatus>("/api/comment-replies/auto/start", {
        method: "POST",
        body: JSON.stringify({
          account_id: selectedAccountId,
          video_id: videoId.trim() || null,
          limit,
          interval_seconds: 300,
        }),
      })
      setAutoStatus(result)
      toast({ title: "自动回复已启动", description: "系统会每 5 分钟同步并回复命中规则的新评论" })
    } catch (error) {
      toast({
        title: "启动失败",
        description: error instanceof Error ? error.message : String(error),
        variant: "destructive",
      })
    } finally {
      setAutoBusy(false)
    }
  }

  const stopAutoReply = async () => {
    setAutoBusy(true)
    try {
      const result = await apiFetch<AutoReplyStatus>("/api/comment-replies/auto/stop", { method: "POST" })
      setAutoStatus(result)
      toast({ title: "自动回复已停止" })
    } catch (error) {
      toast({
        title: "停止失败",
        description: error instanceof Error ? error.message : String(error),
        variant: "destructive",
      })
    } finally {
      setAutoBusy(false)
    }
  }

  const visibleComments = selectedAccountId && selectedAccountId !== "all"
    ? comments.filter((comment) => comment.account_id === selectedAccountId)
    : comments

  return (
    <div className="mx-auto flex w-full max-w-7xl flex-col gap-6 px-6 py-8 text-white">
      <PageHeader
        title="评论自动回复"
        description="抖音"
        actions={
          <Button variant="outline" onClick={loadData} disabled={loading}>
            <RefreshCw className={cn("h-4 w-4", loading && "animate-spin")} />
            刷新
          </Button>
        }
      />

      <PageSection title="同步评论">
        <div className="grid gap-4 md:grid-cols-[minmax(220px,1fr)_minmax(220px,1fr)_120px_auto_auto]">
          <div className="space-y-2">
            <Label>账号</Label>
            <select
              className="h-10 w-full rounded-md border border-white/10 bg-black px-3 text-sm text-white outline-none focus:border-white/40"
              value={selectedAccountId}
              onChange={(event) => setSelectedAccountId(event.target.value)}
            >
              <option value="all">全部抖音账号</option>
              {douyinAccounts.map((account) => {
                const id = accountIdOf(account)
                return (
                  <option key={id} value={id}>
                    {account.name || id}
                  </option>
                )
              })}
            </select>
          </div>
          <div className="space-y-2">
            <Label>作品 ID</Label>
            <Input value={videoId} onChange={(event) => setVideoId(event.target.value)} placeholder="aweme_id" />
          </div>
          <div className="space-y-2">
            <Label>数量</Label>
            <Input
              type="number"
              min={1}
              max={100}
              value={limit}
              onChange={(event) => setLimit(Number(event.target.value || 20))}
            />
          </div>
          <div className="flex items-end">
            <Button onClick={syncComments} disabled={syncing || !selectedAccountId} className="w-full">
              <RefreshCw className={cn("h-4 w-4", syncing && "animate-spin")} />
              同步
            </Button>
          </div>
          <div className="flex items-end">
            {autoStatus?.running ? (
              <Button variant="outline" onClick={stopAutoReply} disabled={autoBusy} className="w-full">
                <Square className="h-4 w-4" />
                停止自动
              </Button>
            ) : (
              <Button variant="outline" onClick={startAutoReply} disabled={autoBusy || !selectedAccountId} className="w-full">
                <Play className="h-4 w-4" />
                启动自动
              </Button>
            )}
          </div>
        </div>
        <div className="mt-4 flex flex-wrap items-center gap-4 text-sm text-white/65">
          <label className="flex items-center gap-2">
            <input
              type="checkbox"
              checked={autoReplyOnSync}
              onChange={(event) => setAutoReplyOnSync(event.target.checked)}
            />
            同步后立即按规则自动回复选中范围
          </label>
          <span>
            后台自动：{autoStatus?.running ? "运行中" : "已停止"}
            {autoStatus?.last_result
              ? `，上次同步 ${autoStatus.last_result.synced_count || 0} 条，回复 ${autoStatus.last_result.auto_reply_count || 0} 条，删除 ${autoStatus.last_result.auto_delete_count || 0} 条${autoStatus.last_result.last_sync_at ? `，时间 ${autoStatus.last_result.last_sync_at}` : ""}`
              : ""}
          </span>
          {autoStatus?.last_error && <span className="text-red-300">错误：{autoStatus.last_error}</span>}
        </div>
      </PageSection>

      <div className="grid gap-6 xl:grid-cols-[1fr_380px]">
        <PageSection
          title="评论列表"
          description={`${visibleComments.length} 条`}
          contentClassName="space-y-3"
        >
          {visibleComments.length === 0 ? (
            <div className="flex h-48 items-center justify-center rounded-md border border-dashed border-white/10 text-sm text-white/50">
              暂无评论
            </div>
          ) : (
            visibleComments.map((comment) => (
              <div key={comment.id} className="rounded-md border border-white/10 bg-white/[0.03] p-4">
                <div className="flex flex-wrap items-start justify-between gap-3">
                  <div className="min-w-0 space-y-1">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="font-medium text-white">{comment.commenter_name || "未知用户"}</span>
                      <Badge variant="outline">{statusText[comment.status] || comment.status}</Badge>
                    </div>
                    <p className="break-words text-sm text-white/80">{comment.comment_text}</p>
                    <p className="truncate text-xs text-white/45">
                      {(comment.account_name || comment.account_id) && `${comment.account_name || comment.account_id} · `}
                      {comment.video_title || comment.video_id}
                    </p>
                  </div>
                </div>
                {comment.reply_error && (
                  <div className="mt-3 rounded-md border border-red-500/30 bg-red-500/10 px-3 py-2 text-xs text-red-200">
                    {comment.reply_error}
                  </div>
                )}
                {comment.delete_error && (
                  <div className="mt-3 rounded-md border border-red-500/30 bg-red-500/10 px-3 py-2 text-xs text-red-200">
                    {comment.delete_error}
                  </div>
                )}
                <div className="mt-4 grid gap-3 md:grid-cols-[1fr_auto_auto_auto]">
                  <Textarea
                    value={replyDrafts[comment.id] ?? comment.suggested_reply ?? comment.reply_text ?? ""}
                    onChange={(event) =>
                      setReplyDrafts((drafts) => ({ ...drafts, [comment.id]: event.target.value }))
                    }
                    placeholder="回复内容"
                    className="min-h-11"
                  />
                  <Button variant="outline" onClick={() => replyComment(comment, false)}>
                    <Save className="h-4 w-4" />
                    保存
                  </Button>
                  <Button onClick={() => replyComment(comment, true)}>
                    <Send className="h-4 w-4" />
                    发送
                  </Button>
                  <Button
                    variant="outline"
                    onClick={() => deleteComment(comment)}
                    disabled={comment.status === "deleted"}
                    title="删除评论"
                  >
                    <Trash2 className="h-4 w-4" />
                    删除
                  </Button>
                </div>
              </div>
            ))
          )}
        </PageSection>

        <div className="space-y-6">
          <PageSection title="回复规则" contentClassName="space-y-4">
            <div className="space-y-3">
              <div className="space-y-2">
                <Label>名称</Label>
                <Input value={ruleName} onChange={(event) => setRuleName(event.target.value)} />
              </div>
              <div className="space-y-2">
                <Label>关键词</Label>
                <Textarea value={ruleKeywords} onChange={(event) => setRuleKeywords(event.target.value)} />
              </div>
              <div className="space-y-2">
                <Label>话术库</Label>
                <Textarea
                  value={ruleReply}
                  onChange={(event) => setRuleReply(event.target.value)}
                  placeholder={"一行一句，例如：\n好的\n收到啦\n谢谢支持"}
                />
              </div>
              <div className="space-y-2">
                <Label>发送规则</Label>
                <select
                  className="h-10 w-full rounded-md border border-white/10 bg-black px-3 text-sm text-white outline-none focus:border-white/40"
                  value={ruleReplyStrategy}
                  onChange={(event) => setRuleReplyStrategy(event.target.value as "random" | "sequence")}
                >
                  <option value="random">随机发送</option>
                  <option value="sequence">顺序发送</option>
                </select>
              </div>
              <label className="flex items-center gap-2 text-sm text-white/70">
                <input
                  type="checkbox"
                  checked={ruleAutoReply}
                  onChange={(event) => setRuleAutoReply(event.target.checked)}
                />
                命中后允许自动发送
              </label>
              <Button className="w-full" onClick={createRule}>
                <Plus className="h-4 w-4" />
                添加规则
              </Button>
            </div>

            <div className="space-y-2">
              {rules.length === 0 ? (
                <div className="rounded-md border border-dashed border-white/10 px-4 py-8 text-center text-sm text-white/50">
                  暂无规则
                </div>
              ) : (
                rules.map((rule) => (
                  <div key={rule.id} className="rounded-md border border-white/10 bg-white/[0.03] p-3">
                    <div className="flex items-start justify-between gap-2">
                      <div className="min-w-0">
                        <div className="flex flex-wrap items-center gap-2">
                          <span className="font-medium">{rule.name}</span>
                          {rule.auto_reply && <Badge>自动</Badge>}
                          {rule.reply_strategy === "sequence" ? (
                            <Badge variant="outline">顺序</Badge>
                          ) : (
                            <Badge variant="outline">随机</Badge>
                          )}
                          {!rule.enabled && <Badge variant="outline">停用</Badge>}
                        </div>
                        <p className="mt-1 text-xs text-white/50">{rule.keywords.join(" / ")}</p>
                        <p className="mt-2 whitespace-pre-line text-sm text-white/70">{rule.reply_template}</p>
                      </div>
                      <Button variant="ghost" size="icon" onClick={() => deleteRule(rule.id)} title="删除">
                        <Trash2 className="h-4 w-4 text-red-300" />
                      </Button>
                    </div>
                  </div>
                ))
              )}
            </div>
          </PageSection>

          <PageSection title="删除规则" contentClassName="space-y-4">
            <div className="space-y-3">
              <div className="space-y-2">
                <Label>名称</Label>
                <Input value={deleteRuleName} onChange={(event) => setDeleteRuleName(event.target.value)} />
              </div>
              <div className="space-y-2">
                <Label>关键词</Label>
                <Textarea
                  value={deleteRuleKeywords}
                  onChange={(event) => setDeleteRuleKeywords(event.target.value)}
                  placeholder={"一行一个或逗号分隔，例如：\n广告\n私信我\n加微信"}
                />
              </div>
              <label className="flex items-center gap-2 text-sm text-white/70">
                <input
                  type="checkbox"
                  checked={deleteRuleAutoDelete}
                  onChange={(event) => setDeleteRuleAutoDelete(event.target.checked)}
                />
                命中后自动删除
              </label>
              <Button className="w-full" onClick={createDeleteRule}>
                <Plus className="h-4 w-4" />
                添加删除规则
              </Button>
            </div>

            <div className="space-y-2">
              {deleteRules.length === 0 ? (
                <div className="rounded-md border border-dashed border-white/10 px-4 py-8 text-center text-sm text-white/50">
                  暂无删除规则
                </div>
              ) : (
                deleteRules.map((rule) => (
                  <div key={rule.id} className="rounded-md border border-white/10 bg-white/[0.03] p-3">
                    <div className="flex items-start justify-between gap-2">
                      <div className="min-w-0">
                        <div className="flex flex-wrap items-center gap-2">
                          <span className="font-medium">{rule.name}</span>
                          {rule.auto_delete && <Badge>自动删除</Badge>}
                          {!rule.enabled && <Badge variant="outline">停用</Badge>}
                        </div>
                        <p className="mt-1 text-xs text-white/50">{rule.keywords.join(" / ")}</p>
                      </div>
                      <Button variant="ghost" size="icon" onClick={() => deleteDeleteRule(rule.id)} title="删除规则">
                        <Trash2 className="h-4 w-4 text-red-300" />
                      </Button>
                    </div>
                  </div>
                ))
              )}
            </div>
          </PageSection>
        </div>
      </div>
    </div>
  )
}
