"use client"

import { useCallback, useEffect, useMemo, useState } from "react"
import { ChevronDown, ChevronUp, Play, Plus, RefreshCw, Save, Send, Square, Trash2 } from "lucide-react"

import { PageHeader, PageSection } from "@/components/layout/page-scaffold"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs"
import { Textarea } from "@/components/ui/textarea"
import { useToast } from "@/components/ui/use-toast"
import { cn } from "@/lib/utils"

type Account = {
  account_id?: string
  id?: string
  name?: string
  original_name?: string
  platform?: string
  user_id?: string
}

type CommentItem = {
  id: number
  account_id: string
  account_unique_id?: string | null
  account_uid?: string | null
  account_name?: string
  video_id: string
  comment_id: string
  video_title?: string
  video_cover_url?: string | null
  parent_comment_id?: string | null
  reply_to_reply_id?: string | null
  comment_level?: number
  is_author_comment?: boolean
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

type OutboundCommentItem = {
  id: number
  account_id: string
  account_unique_id?: string | null
  account_uid?: string | null
  cid: string
  aweme_id: string
  video_url: string
  text: string
  status: "active" | "deleting" | "deleted" | "delete_failed"
  created_at: string
  deleted_at?: string | null
  last_error?: string | null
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
  account_id?: string | null
  scope?: "global" | "account"
}

type DeleteRuleItem = {
  id: number
  name: string
  keywords: string[]
  match_mode: string
  enabled: boolean
  auto_delete: boolean
  priority: number
  account_id?: string | null
  scope?: "global" | "account"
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
    level1_count?: number
    level2_count?: number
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

const outboundStatusText: Record<string, string> = {
  active: "有效",
  deleting: "删除中",
  deleted: "已删除",
  delete_failed: "删除失败",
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

function accountNameOf(account: Account) {
  return String(account.name || account.original_name || account.user_id || accountIdOf(account)).trim()
}

function ruleScopeLabel(accountId: string | null | undefined, accounts: Account[]) {
  const normalizedAccountId = String(accountId || "").trim()
  if (!normalizedAccountId) return "全局"
  const account = accounts.find((item) => accountIdOf(item) === normalizedAccountId)
  return `账号：${account ? accountNameOf(account) : normalizedAccountId}`
}

function outboundCommentBelongsToAccount(comment: OutboundCommentItem, account: Account) {
  const accountId = accountIdOf(account)
  const accountUserId = String(account.user_id || "").trim()
  return (
    (!!accountId && comment.account_id === accountId) ||
    (!!accountUserId && comment.account_unique_id === accountUserId) ||
    (!!accountUserId && comment.account_uid === accountUserId)
  )
}

function inboundCommentBelongsToAccount(comment: CommentItem, account: Account) {
  const accountId = accountIdOf(account)
  const accountUserId = String(account.user_id || "").trim()
  return (
    (!!accountId && comment.account_id === accountId) ||
    (!!accountUserId && comment.account_unique_id === accountUserId) ||
    (!!accountUserId && comment.account_uid === accountUserId)
  )
}

function inboundCommentAccountKey(comment: CommentItem, accounts: Account[]) {
  const matchedAccount = accounts.find((account) => inboundCommentBelongsToAccount(comment, account))
  return String(
    matchedAccount?.user_id ||
      (matchedAccount ? accountIdOf(matchedAccount) : "") ||
      comment.account_unique_id ||
      comment.account_uid ||
      comment.account_id,
  ).trim()
}

export default function CommentRepliesPage() {
  const { toast } = useToast()
  const [accounts, setAccounts] = useState<Account[]>([])
  const [comments, setComments] = useState<CommentItem[]>([])
  const [outboundComments, setOutboundComments] = useState<OutboundCommentItem[]>([])
  const [commentsTotal, setCommentsTotal] = useState(0)
  const [outboundTotal, setOutboundTotal] = useState(0)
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
  const [ruleScopeAccountId, setRuleScopeAccountId] = useState("all")
  const [deleteRuleName, setDeleteRuleName] = useState("")
  const [deleteRuleKeywords, setDeleteRuleKeywords] = useState("")
  const [deleteRuleAutoDelete, setDeleteRuleAutoDelete] = useState(true)
  const [deleteRuleScopeAccountId, setDeleteRuleScopeAccountId] = useState("all")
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
  const [expandedReplyThreads, setExpandedReplyThreads] = useState<Set<string>>(() => new Set())
  const [activeTab, setActiveTab] = useState("comments")
  const [selectedVideoKey, setSelectedVideoKey] = useState("")
  const [pendingOutboundDelete, setPendingOutboundDelete] = useState<OutboundCommentItem | null>(null)
  const [deletingOutboundId, setDeletingOutboundId] = useState<number | null>(null)
  const [outboundSearchText, setOutboundSearchText] = useState("")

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
      const [accountsPayload, commentsPayload, outboundPayload, rulesPayload, deleteRulesPayload, autoPayload] = await Promise.all([
        fetch("/api/accounts?limit=1000").then((response) => response.json()),
        apiFetch<{ items: CommentItem[]; total?: number }>("/api/comment-replies/comments?platform=douyin&limit=500"),
        apiFetch<{ items: OutboundCommentItem[]; total?: number }>("/api/douyin-outbound-comments/comments?limit=500"),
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
      setOutboundComments(outboundPayload.items || [])
      setCommentsTotal(Number(commentsPayload.total || commentsPayload.items?.length || 0))
      setOutboundTotal(Number(outboundPayload.total || outboundPayload.items?.length || 0))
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
      const [commentsPayload, outboundPayload, autoPayload] = await Promise.all([
        apiFetch<{ items: CommentItem[]; total?: number }>("/api/comment-replies/comments?platform=douyin&limit=500"),
        apiFetch<{ items: OutboundCommentItem[]; total?: number }>("/api/douyin-outbound-comments/comments?limit=500"),
        apiFetch<AutoReplyStatus>("/api/comment-replies/auto/status"),
      ])
      setComments(commentsPayload.items || [])
      setOutboundComments(outboundPayload.items || [])
      setCommentsTotal(Number(commentsPayload.total || commentsPayload.items?.length || 0))
      setOutboundTotal(Number(outboundPayload.total || outboundPayload.items?.length || 0))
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
      const result = await apiFetch<{
        synced_count: number
        level1_count?: number
        level2_count?: number
        auto_reply_count?: number
        auto_delete_count?: number
      }>(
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
        description: `一级 ${result.level1_count || 0} 条，回复 ${result.level2_count || 0} 条，自动回复 ${result.auto_reply_count || 0} 条，自动删除 ${result.auto_delete_count || 0} 条`,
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
          account_id: ruleScopeAccountId === "all" ? null : ruleScopeAccountId,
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
      setRuleScopeAccountId("all")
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
          account_id: deleteRuleScopeAccountId === "all" ? null : deleteRuleScopeAccountId,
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
      setDeleteRuleScopeAccountId("all")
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

  const deleteOutboundComment = async () => {
    const comment = pendingOutboundDelete
    if (!comment) return
    setDeletingOutboundId(comment.id)
    try {
      await apiFetch(`/api/douyin-outbound-comments/${comment.id}/delete`, {
        method: "POST",
        body: JSON.stringify({ confirm: true }),
      })
      toast({ title: "评论已删除" })
      setPendingOutboundDelete(null)
      await loadData()
    } catch (error) {
      toast({
        title: "删除失败",
        description: error instanceof Error ? error.message : String(error),
        variant: "destructive",
      })
      await loadData()
    } finally {
      setDeletingOutboundId(null)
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

  const accountScopedComments = comments.filter((comment) => {
    const scopedAccounts = selectedAccountId === "all"
      ? douyinAccounts
      : douyinAccounts.filter((account) => accountIdOf(account) === selectedAccountId)
    return scopedAccounts.some((account) => inboundCommentBelongsToAccount(comment, account))
  })
  const visibleComments = Array.from(
    new Map(
      accountScopedComments.map((comment) => [
        `${inboundCommentAccountKey(comment, douyinAccounts)}|${comment.video_id}|${comment.comment_id}`,
        comment,
      ]),
    ).values(),
  )
  const videoGroups = Array.from(
    visibleComments.reduce((groups, comment) => {
      const key = `${inboundCommentAccountKey(comment, douyinAccounts)}|${comment.video_id}`
      const current = groups.get(key)
      if (current) {
        current.comments.push(comment)
        if (!current.coverUrl && comment.video_cover_url) current.coverUrl = comment.video_cover_url
      } else {
        groups.set(key, {
          key,
          accountId: comment.account_id,
          accountName: comment.account_name || comment.account_id,
          videoId: comment.video_id,
          title: comment.video_title || `作品 ${comment.video_id}`,
          coverUrl: comment.video_cover_url || "",
          comments: [comment],
        })
      }
      return groups
    }, new Map<string, {
      key: string
      accountId: string
      accountName: string
      videoId: string
      title: string
      coverUrl: string
      comments: CommentItem[]
    }>()).values(),
  )
  const selectedVideoGroup = videoGroups.find((group) => group.key === selectedVideoKey) || videoGroups[0] || null
  const selectedVideoComments = selectedVideoGroup?.comments || []
  const commentsById = new Map(selectedVideoComments.map((comment) => [comment.comment_id, comment]))
  const repliesByParent = new Map<string, CommentItem[]>()
  selectedVideoComments.forEach((comment) => {
    const parentId = comment.reply_to_reply_id && commentsById.has(comment.reply_to_reply_id)
      ? comment.reply_to_reply_id
      : comment.parent_comment_id || ""
    if (!parentId || !commentsById.has(parentId)) return
    const siblings = repliesByParent.get(parentId) || []
    siblings.push(comment)
    repliesByParent.set(parentId, siblings)
  })
  const rootComments = selectedVideoComments.filter((comment) => {
    if (!comment.parent_comment_id) return true
    return !commentsById.has(comment.parent_comment_id)
  })
  const activeComments = rootComments.filter((comment) => comment.status !== "deleted")
  const deletedComments = rootComments.filter((comment) => comment.status === "deleted")
  const level1Count = selectedVideoComments.filter((comment) => (comment.comment_level || 1) <= 1).length
  const level2Count = selectedVideoComments.filter((comment) => (comment.comment_level || 1) > 1).length

  const toggleReplyThread = (commentId: string) => {
    setExpandedReplyThreads((current) => {
      const next = new Set(current)
      if (next.has(commentId)) next.delete(commentId)
      else next.add(commentId)
      return next
    })
  }

  const renderCommentCard = (comment: CommentItem, depth = 0) => {
    const childReplies = repliesByParent.get(comment.comment_id) || []
    const repliesExpanded = expandedReplyThreads.has(comment.comment_id)
    return (
      <div
        key={comment.id}
        className={cn(
          depth > 0
            ? "border-0 bg-transparent p-0"
            : "rounded-md border border-white/10 bg-white/[0.03] p-4",
        )}
      >
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0 space-y-1">
          <div className="flex flex-wrap items-center gap-2">
            <span className="font-medium text-white">{comment.commenter_name || "未知用户"}</span>
            {comment.comment_level && comment.comment_level > 1 && <Badge variant="secondary">回复</Badge>}
            {comment.is_author_comment && <Badge variant="outline">作者</Badge>}
            <Badge variant="outline">{statusText[comment.status] || comment.status}</Badge>
          </div>
          <p className="break-words text-sm text-white/80">{comment.comment_text}</p>
          <p className="truncate text-xs text-white/45">
            {comment.account_name || comment.account_id} · {comment.video_title || comment.video_id}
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
          disabled={comment.status === "deleted" || comment.is_author_comment}
        />
        <Button
          variant="outline"
          onClick={() => replyComment(comment, false)}
          disabled={comment.status === "deleted" || comment.is_author_comment}
        >
          <Save className="h-4 w-4" />
          保存
        </Button>
        <Button
          onClick={() => replyComment(comment, true)}
          disabled={comment.status === "deleted" || comment.is_author_comment}
        >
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
        {childReplies.length > 0 ? (
          <div className="mt-3">
            <button
              type="button"
              aria-expanded={repliesExpanded}
              onClick={() => toggleReplyThread(comment.comment_id)}
              className="inline-flex h-8 items-center gap-1.5 text-sm text-white/60 transition-colors hover:text-white"
            >
              {repliesExpanded ? <ChevronUp className="h-4 w-4" /> : <ChevronDown className="h-4 w-4" />}
              {repliesExpanded ? "收起回复" : `展开 ${childReplies.length} 条回复`}
            </button>
            {repliesExpanded ? (
              <div className="mt-2 space-y-4 border-l border-white/15 pl-4">
                {childReplies.map((reply) => renderCommentCard(reply, depth + 1))}
              </div>
            ) : null}
          </div>
        ) : null}
      </div>
    )
  }
  const normalizedOutboundSearchText = outboundSearchText.trim().toLowerCase()
  const visibleOutboundComments = outboundComments.filter((comment) => {
    const scopedAccounts = selectedAccountId === "all"
      ? douyinAccounts
      : douyinAccounts.filter((account) => accountIdOf(account) === selectedAccountId)
    if (!scopedAccounts.some((account) => outboundCommentBelongsToAccount(comment, account))) return false
    if (!normalizedOutboundSearchText) return true
    return comment.text.toLowerCase().includes(normalizedOutboundSearchText)
  })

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

      <PageSection title="同步与状态" description="先选择账号和作品，再执行同步或启动后台自动化。">
        <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
          <div className="rounded-lg border border-white/10 bg-white/[0.03] p-3">
            <div className="text-xs text-white/50">当前评论</div>
            <div className="mt-1 text-2xl font-semibold">{visibleComments.length}</div>
            <div className="mt-1 text-xs text-white/40">
              {commentsTotal > comments.length ? `已加载 ${comments.length} / 共 ${commentsTotal}` : "按当前账号筛选"}
            </div>
          </div>
          <div className="rounded-lg border border-white/10 bg-white/[0.03] p-3">
            <div className="text-xs text-white/50">我发出的评论</div>
            <div className="mt-1 text-2xl font-semibold">{visibleOutboundComments.length}</div>
            <div className="mt-1 text-xs text-white/40">
              {outboundTotal > outboundComments.length
                ? `已加载 ${outboundComments.length} / 共 ${outboundTotal}`
                : "可按内容搜索和删除"}
            </div>
          </div>
          <div className="rounded-lg border border-white/10 bg-white/[0.03] p-3">
            <div className="text-xs text-white/50">回复规则</div>
            <div className="mt-1 text-2xl font-semibold">{rules.length}</div>
            <div className="mt-1 text-xs text-white/40">自动回复匹配条件</div>
          </div>
          <div className="rounded-lg border border-white/10 bg-white/[0.03] p-3">
            <div className="text-xs text-white/50">删除规则</div>
            <div className="mt-1 text-2xl font-semibold">{deleteRules.length}</div>
            <div className="mt-1 text-xs text-white/40">自动删除匹配条件</div>
          </div>
        </div>

        <div className="mt-5 grid gap-4 md:grid-cols-[minmax(220px,1fr)_minmax(220px,1fr)_120px_minmax(220px,auto)]">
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
          <div className="flex items-end gap-2">
            <Button onClick={syncComments} disabled={syncing || !selectedAccountId} className="flex-1">
              <RefreshCw className={cn("h-4 w-4", syncing && "animate-spin")} />
              同步评论
            </Button>
            {autoStatus?.running ? (
              <Button variant="outline" onClick={stopAutoReply} disabled={autoBusy} title="停止后台自动化">
                <Square className="h-4 w-4" />
                停止
              </Button>
            ) : (
              <Button variant="outline" onClick={startAutoReply} disabled={autoBusy || !selectedAccountId} title="启动后台自动化">
                <Play className="h-4 w-4" />
                启动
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
              ? `，上次同步 一级 ${autoStatus.last_result.level1_count || 0} 条、回复 ${autoStatus.last_result.level2_count || 0} 条，自动回复 ${autoStatus.last_result.auto_reply_count || 0} 条，删除 ${autoStatus.last_result.auto_delete_count || 0} 条${autoStatus.last_result.last_sync_at ? `，时间 ${autoStatus.last_result.last_sync_at}` : ""}`
              : ""}
          </span>
          {autoStatus?.last_error && <span className="text-red-300">错误：{autoStatus.last_error}</span>}
        </div>
      </PageSection>

      <Tabs value={activeTab} onValueChange={setActiveTab} className="space-y-4">
        <TabsList className="grid h-auto w-full grid-cols-3 rounded-2xl border border-white/10 bg-black p-1">
          <TabsTrigger value="comments" className="rounded-xl">
            <span>评论列表</span>
            <Badge variant="secondary" className="ml-2 h-5 min-w-5 px-1.5 text-[11px]">{visibleComments.length}</Badge>
          </TabsTrigger>
          <TabsTrigger value="outbound" className="rounded-xl">
            <span>我发出的评论</span>
            <Badge variant="secondary" className="ml-2 h-5 min-w-5 px-1.5 text-[11px]">{visibleOutboundComments.length}</Badge>
          </TabsTrigger>
          <TabsTrigger value="rules" className="rounded-xl">
            <span>规则配置</span>
            <Badge variant="secondary" className="ml-2 h-5 min-w-5 px-1.5 text-[11px]">{rules.length + deleteRules.length}</Badge>
          </TabsTrigger>
        </TabsList>

        <TabsContent value="comments" className="space-y-4">
          <PageSection title="视频合集" description={`${videoGroups.length} 个视频`} contentClassName="space-y-4">
            {videoGroups.length === 0 ? (
              <div className="flex h-40 items-center justify-center rounded-md border border-dashed border-white/10 text-sm text-white/50">
                当前绑定账号暂无已采集评论的视频
              </div>
            ) : (
              <div className="grid grid-cols-2 gap-3 sm:grid-cols-3 lg:grid-cols-5">
                {videoGroups.map((group) => {
                  const isSelected = selectedVideoGroup?.key === group.key
                  const groupComments = Array.isArray(group.comments) ? group.comments : []
                  const activeCount = groupComments.filter((comment) => comment.status !== "deleted").length
                  const deletedCount = groupComments.length - activeCount
                  return (
                    <button
                      key={group.key}
                      type="button"
                      aria-pressed={isSelected}
                      onClick={() => setSelectedVideoKey(group.key)}
                      className={cn(
                        "overflow-hidden rounded-md border bg-white/[0.02] text-left transition-colors hover:border-white/40",
                        isSelected ? "border-white/70 bg-white/[0.08]" : "border-white/10",
                      )}
                    >
                      <div className="relative aspect-[3/4] overflow-hidden bg-white/[0.04]">
                        {group.coverUrl ? (
                          <div
                            role="img"
                            aria-label={group.title}
                            className="h-full w-full bg-cover bg-center"
                            style={{ backgroundImage: `url(${JSON.stringify(group.coverUrl)})` }}
                          />
                        ) : (
                          <div className="flex h-full items-center justify-center text-white/30">
                            <Play className="h-8 w-8" />
                          </div>
                        )}
                      </div>
                      <div className="space-y-2 p-3">
                        <p className="line-clamp-2 min-h-10 text-sm font-medium text-white">{group.title}</p>
                        <p className="truncate text-xs text-white/45">{group.accountName}</p>
                        <p className="break-all text-[11px] leading-4 text-white/40">作品 ID：{group.videoId}</p>
                        <div className="flex flex-wrap gap-1.5 text-xs text-white/55">
                          <span>{groupComments.length} 条</span>
                          <span>一级 {groupComments.filter((comment) => (comment.comment_level || 1) <= 1).length}</span>
                          <span>回复 {groupComments.filter((comment) => (comment.comment_level || 1) > 1).length}</span>
                          <span>未删 {activeCount}</span>
                          <span>已删 {deletedCount}</span>
                        </div>
                      </div>
                    </button>
                  )
                })}
              </div>
            )}
          </PageSection>

          <PageSection
            title="未删除评论"
            description={selectedVideoGroup ? `${selectedVideoGroup.title} · 一级 ${level1Count} · 回复 ${level2Count}` : "请选择视频"}
            contentClassName="space-y-3"
          >
            {activeComments.length === 0 ? (
              <div className="flex h-36 items-center justify-center rounded-md border border-dashed border-white/10 text-sm text-white/50">
                暂无未删除评论
              </div>
            ) : (
              activeComments.map(renderCommentCard)
            )}
          </PageSection>
          <PageSection
            title="已删除评论"
            description={selectedVideoGroup ? `${selectedVideoGroup.title} · ${deletedComments.length} 条` : "请选择视频"}
            contentClassName="space-y-3"
          >
            {deletedComments.length === 0 ? (
              <div className="flex h-28 items-center justify-center rounded-md border border-dashed border-white/10 text-sm text-white/50">
                暂无已删除评论
              </div>
            ) : (
              deletedComments.map(renderCommentCard)
            )}
          </PageSection>
        </TabsContent>

        <TabsContent value="outbound" className="space-y-4">
          <PageSection
            title="我发出的评论"
            description={`${visibleOutboundComments.length} 条`}
            contentClassName="space-y-3"
          >
            <div className="flex flex-wrap items-end gap-3">
              <div className="space-y-2">
                <Label>评论内容搜索</Label>
                <Input
                  value={outboundSearchText}
                  onChange={(event) => setOutboundSearchText(event.target.value)}
                  placeholder="输入评论内容关键词"
                  className="w-full md:w-96"
                />
              </div>
              <Button variant="outline" onClick={() => setOutboundSearchText("")} disabled={!outboundSearchText.trim()}>
                清空
              </Button>
            </div>
            {visibleOutboundComments.length === 0 ? (
              <div className="flex h-36 items-center justify-center rounded-md border border-dashed border-white/10 text-sm text-white/50">
                {normalizedOutboundSearchText ? "未找到匹配的出站评论" : "暂无已捕获的出站评论"}
              </div>
            ) : (
              visibleOutboundComments.map((comment) => (
                <div key={comment.id} className="rounded-md border border-white/10 bg-white/[0.03] p-4">
                  <div className="flex flex-wrap items-start justify-between gap-3">
                    <div className="min-w-0 space-y-2">
                      <div className="flex flex-wrap items-center gap-2">
                        <span className="font-medium text-white">{comment.account_unique_id || comment.account_id}</span>
                        <Badge variant="outline">{outboundStatusText[comment.status] || comment.status}</Badge>
                      </div>
                      <p className="break-words text-sm text-white/80">{comment.text}</p>
                      <p className="break-all text-xs text-white/45">
                        作品 {comment.aweme_id} · CID {comment.cid}
                      </p>
                    </div>
                    <Button
                      variant="outline"
                      size="icon"
                      title="删除这条评论"
                      disabled={comment.status === "deleted" || comment.status === "deleting" || deletingOutboundId === comment.id}
                      onClick={() => setPendingOutboundDelete(comment)}
                    >
                      <Trash2 className="h-4 w-4" />
                    </Button>
                  </div>
                  {comment.last_error && (
                    <div className="mt-3 rounded-md border border-red-500/30 bg-red-500/10 px-3 py-2 text-xs text-red-200">
                      {comment.last_error}
                    </div>
                  )}
                  <div className="mt-3 text-xs text-white/45">
                    记录时间 {comment.created_at}
                    {comment.deleted_at ? ` · 删除时间 ${comment.deleted_at}` : ""}
                  </div>
                </div>
              ))
            )}
          </PageSection>
        </TabsContent>

        <TabsContent value="rules" className="space-y-4">
          <PageSection title="规则配置" description="自动回复 / 自动删除" contentClassName="space-y-6">
            <div className="grid gap-8 xl:grid-cols-2">
              <div className="space-y-4 xl:border-r xl:border-white/5 xl:pr-8">
                <div className="space-y-3">
                  <div className="space-y-2">
                    <Label>名称</Label>
                    <Input value={ruleName} onChange={(event) => setRuleName(event.target.value)} />
                  </div>
                  <div className="space-y-2">
                    <Label>应用范围</Label>
                    <select
                      className="h-10 w-full rounded-md border border-white/10 bg-black px-3 text-sm text-white outline-none focus:border-white/40"
                      value={ruleScopeAccountId}
                      onChange={(event) => setRuleScopeAccountId(event.target.value)}
                    >
                      <option value="all">全局（所有抖音账号）</option>
                      {douyinAccounts.map((account) => {
                        const id = accountIdOf(account)
                        return (
                          <option key={id} value={id}>
                            {accountNameOf(account)}
                          </option>
                        )
                      })}
                    </select>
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
                              <Badge variant="outline">{ruleScopeLabel(rule.account_id, douyinAccounts)}</Badge>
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
              </div>

              <div className="space-y-4 xl:pl-8">
                <div className="space-y-3">
                  <div className="space-y-2">
                    <Label>名称</Label>
                    <Input value={deleteRuleName} onChange={(event) => setDeleteRuleName(event.target.value)} />
                  </div>
                  <div className="space-y-2">
                    <Label>应用范围</Label>
                    <select
                      className="h-10 w-full rounded-md border border-white/10 bg-black px-3 text-sm text-white outline-none focus:border-white/40"
                      value={deleteRuleScopeAccountId}
                      onChange={(event) => setDeleteRuleScopeAccountId(event.target.value)}
                    >
                      <option value="all">全局（所有抖音账号）</option>
                      {douyinAccounts.map((account) => {
                        const id = accountIdOf(account)
                        return (
                          <option key={id} value={id}>
                            {accountNameOf(account)}
                          </option>
                        )
                      })}
                    </select>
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
                              <Badge variant="outline">{ruleScopeLabel(rule.account_id, douyinAccounts)}</Badge>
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
              </div>
            </div>
          </PageSection>
        </TabsContent>
      </Tabs>

      <AlertDialog
        open={Boolean(pendingOutboundDelete)}
        onOpenChange={(open) => {
          if (!open && deletingOutboundId === null) setPendingOutboundDelete(null)
        }}
      >
        <AlertDialogContent className="rounded-md">
          <AlertDialogHeader>
            <AlertDialogTitle>删除已发布评论</AlertDialogTitle>
            <AlertDialogDescription>
              删除后抖音评论不可恢复，系统会保留本地生命周期记录。仅删除当前选中的这一条评论。
            </AlertDialogDescription>
          </AlertDialogHeader>
          <div className="rounded-md border border-white/10 bg-white/[0.03] px-3 py-2 text-sm text-white/80">
            {pendingOutboundDelete?.text}
          </div>
          <AlertDialogFooter>
            <AlertDialogCancel disabled={deletingOutboundId !== null}>取消</AlertDialogCancel>
            <AlertDialogAction
              className="bg-red-600 hover:bg-red-500"
              disabled={deletingOutboundId !== null}
              onClick={(event) => {
                event.preventDefault()
                void deleteOutboundComment()
              }}
            >
              {deletingOutboundId !== null ? "正在删除" : "确认删除"}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  )
}
