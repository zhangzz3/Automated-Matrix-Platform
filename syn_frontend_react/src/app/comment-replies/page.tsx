"use client"

import { useCallback, useEffect, useMemo, useState } from "react"
import { Bot, Check, ChevronDown, ChevronUp, History, Play, Plus, RefreshCw, Save, Send, Square, Trash2 } from "lucide-react"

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
import { commentSyncFeedback, type CommentSyncResult } from "@/lib/comment-sync-result"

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
  ai_status?: string | null
  ai_decision?: string | null
  ai_intent?: string | null
  ai_confidence?: number | null
  ai_reply?: string | null
  ai_risk_flags?: string[]
  ai_facts_used?: string[]
  ai_reason?: string | null
  ai_model_name?: string | null
  ai_analyzed_at?: string | null
  ai_error?: string | null
}

type AIAuditItem = {
  id: number
  event_type: string
  platform: string
  account_id?: string | null
  video_id?: string | null
  comment_db_id?: number | null
  comment_id?: string | null
  profile_hash?: string | null
  model_name?: string | null
  ai_status?: string | null
  ai_decision?: string | null
  risk_flags?: string[]
  facts_used?: string[]
  reply_text?: string | null
  send_status?: string | null
  error_reason?: string | null
  metadata?: Record<string, unknown>
  created_at: string
}

type AIProfile = {
  summary?: string
  facts?: unknown[]
  faq?: unknown[]
  forbidden_claims?: unknown[]
  missing_facts?: unknown[]
  confidence?: number
  approval_status?: "draft" | "review" | "ready"
  source_text?: string
  model_name?: string | null
  analyzed_at?: string | null
  last_error?: string | null
  analysis_scope?: string
  video_duration?: number | null
  frame_count?: number
  transcript_status?: string | null
  transcript?: string
  analysis_warnings?: string[]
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
  supports_auto_delete_gate?: boolean
  config?: {
    account_id?: string
    account_ids?: string[]
    all_accounts?: boolean
    video_id?: string | null
    limit?: number
    interval_seconds?: number
    ai_reply?: boolean
    auto_delete?: boolean
    started_at?: string
  }
  last_result?: {
    synced_count?: number
    level1_count?: number
    level2_count?: number
    auto_reply_count?: number
    auto_delete_count?: number
    ai_job_result?: {
      processed?: number
      sent?: number
      failed?: number
      retry_scheduled?: number
    }
    ai_job_stats?: {
      pending_count?: number
      retry_waiting_count?: number
      sending_count?: number
      failed_count?: number
      sent_count?: number
      manual_review_count?: number
      profile_required_count?: number
    }
    last_sync_at?: string
  } | null
  ai_job_stats?: {
    pending_count?: number
    retry_waiting_count?: number
    sending_count?: number
    failed_count?: number
    sent_count?: number
    manual_review_count?: number
    profile_required_count?: number
  }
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
const AI_REPLY_ON_SYNC_STORAGE_KEY = "commentReplies:aiReplyOnSync"

const aiStatusText: Record<string, string> = {
  not_analyzed: "未分析",
  profile_required: "待确认画像",
  approved: "可自动发送",
  queued: "待发送",
  sent: "AI已发送",
  manual_review: "待人工审核",
  ignored: "已忽略",
  failed: "AI分析失败",
}

const aiAuditEventText: Record<string, string> = {
  profile_generated: "生成画像",
  profile_confirmed: "确认画像",
  profile_saved: "保存画像",
  profile_generation_failed: "画像生成失败",
  comment_analyzed: "完成评论分析",
  comment_blocked_profile: "画像未确认，已拦截",
  comment_ignored: "评论已忽略",
  comment_analysis_failed: "评论分析失败",
  reply_queued: "进入回复队列",
  manual_approved: "人工批准回复",
  reply_sent: "回复发送成功",
  reply_retry_scheduled: "安排重试",
  reply_blocked_before_send: "发送前校验拦截",
  reply_failed: "回复发送失败",
  reply_stale_timeout: "发送超时，转人工",
}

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
    (!!accountUserId && comment.account_unique_id === accountUserId) ||
    (!!accountUserId && comment.account_uid === accountUserId) ||
    (!!accountId && comment.account_id === accountId)
  )
}

function inboundCommentIdentityBelongsToAccount(comment: CommentItem, account: Account) {
  const accountUserId = String(account.user_id || "").trim()
  return (
    (!!accountUserId && comment.account_unique_id === accountUserId) ||
    (!!accountUserId && comment.account_uid === accountUserId)
  )
}

function findInboundCommentAccount(comment: CommentItem, accounts: Account[]) {
  return (
    accounts.find((account) => inboundCommentIdentityBelongsToAccount(comment, account)) ||
    accounts.find((account) => accountIdOf(account) && comment.account_id === accountIdOf(account))
  )
}

function inboundCommentAccountKey(comment: CommentItem, accounts: Account[]) {
  const matchedAccount = findInboundCommentAccount(comment, accounts)
  return String(
    matchedAccount?.user_id ||
      (matchedAccount ? accountIdOf(matchedAccount) : "") ||
      comment.account_unique_id ||
      comment.account_uid ||
      comment.account_id,
  ).trim()
}

function currentAccountIdForComment(comment: CommentItem, accounts: Account[]) {
  const matchedAccount = findInboundCommentAccount(comment, accounts)
  return accountIdOf(matchedAccount || {}) || comment.account_id
}

function normalizeProfileList(value: unknown): unknown[] {
  if (Array.isArray(value)) return value
  if (value === null || value === undefined || value === "") return []
  if (typeof value === "string") {
    const trimmed = value.trim()
    if (!trimmed) return []
    try {
      const parsed = JSON.parse(trimmed)
      if (Array.isArray(parsed)) return parsed
    } catch {
      // Legacy profiles may contain a plain text value instead of a JSON array.
    }
    return trimmed.split(/\r?\n/).map((item) => item.trim()).filter(Boolean)
  }
  return [value]
}

function normalizeTextList(value: unknown): string[] {
  return normalizeProfileList(value)
    .map(profileValueToText)
    .map((item) => item.trim())
    .filter(Boolean)
}

function profileValueToText(item: unknown) {
  if (typeof item === "string") return item
  try {
    return JSON.stringify(item) || String(item ?? "")
  } catch {
    return String(item ?? "")
  }
}

function normalizeCommentItem(item: unknown): CommentItem | null {
  if (!item || typeof item !== "object" || Array.isArray(item)) return null
  const value = item as Record<string, unknown>
  const parsedId = Number(value.id)
  const parsedLevel = Number(value.comment_level)
  return {
    ...value,
    id: Number.isFinite(parsedId) ? parsedId : 0,
    account_id: String(value.account_id || ""),
    video_id: String(value.video_id || ""),
    comment_id: String(value.comment_id || ""),
    comment_text: String(value.comment_text || ""),
    status: String(value.status || "new"),
    video_cover_url: typeof value.video_cover_url === "string" ? value.video_cover_url : null,
    comment_level: Number.isFinite(parsedLevel) && parsedLevel > 0 ? parsedLevel : 1,
    is_author_comment: value.is_author_comment === true || value.is_author_comment === 1 || value.is_author_comment === "1",
    ai_risk_flags: normalizeTextList(value.ai_risk_flags),
    ai_facts_used: normalizeTextList(value.ai_facts_used),
  } as CommentItem
}

function normalizeAIAuditItem(item: unknown): AIAuditItem | null {
  if (!item || typeof item !== "object" || Array.isArray(item)) return null
  const value = item as Record<string, unknown>
  const parsedId = Number(value.id)
  return {
    ...value,
    id: Number.isFinite(parsedId) ? parsedId : 0,
    event_type: String(value.event_type || "unknown"),
    platform: String(value.platform || "douyin"),
    risk_flags: normalizeTextList(value.risk_flags),
    facts_used: normalizeTextList(value.facts_used),
    metadata: value.metadata && typeof value.metadata === "object" && !Array.isArray(value.metadata)
      ? value.metadata as Record<string, unknown>
      : {},
    created_at: String(value.created_at || ""),
  } as AIAuditItem
}

function normalizeRuleItem(item: unknown): RuleItem | null {
  if (!item || typeof item !== "object" || Array.isArray(item)) return null
  const value = item as Record<string, unknown>
  const parsedId = Number(value.id)
  return {
    ...value,
    id: Number.isFinite(parsedId) ? parsedId : 0,
    name: String(value.name || ""),
    keywords: normalizeTextList(value.keywords),
    match_mode: String(value.match_mode || "any"),
    reply_template: String(value.reply_template || ""),
    enabled: value.enabled === true || value.enabled === 1 || value.enabled === "1" || value.enabled === "true",
    auto_reply: value.auto_reply === true || value.auto_reply === 1 || value.auto_reply === "1" || value.auto_reply === "true",
    priority: Number(value.priority) || 0,
  } as RuleItem
}

function normalizeDeleteRuleItem(item: unknown): DeleteRuleItem | null {
  if (!item || typeof item !== "object" || Array.isArray(item)) return null
  const value = item as Record<string, unknown>
  const parsedId = Number(value.id)
  return {
    ...value,
    id: Number.isFinite(parsedId) ? parsedId : 0,
    name: String(value.name || ""),
    keywords: normalizeTextList(value.keywords),
    match_mode: String(value.match_mode || "any"),
    enabled: value.enabled === true || value.enabled === 1 || value.enabled === "1" || value.enabled === "true",
    auto_delete: value.auto_delete === true || value.auto_delete === 1 || value.auto_delete === "1" || value.auto_delete === "true",
    priority: Number(value.priority) || 0,
  } as DeleteRuleItem
}

function normalizeAIProfile(profile: unknown): AIProfile | null {
  if (!profile || typeof profile !== "object" || Array.isArray(profile)) return null
  const value = profile as AIProfile
  return {
    ...value,
    facts: normalizeProfileList(value.facts),
    faq: normalizeProfileList(value.faq),
    forbidden_claims: normalizeProfileList(value.forbidden_claims),
    missing_facts: normalizeProfileList(value.missing_facts),
    analysis_warnings: normalizeProfileList(value.analysis_warnings).map((item) => String(item)),
  }
}

function profileListToText(value: unknown) {
  return normalizeProfileList(value)
    .map(profileValueToText)
    .filter(Boolean)
    .join("\n")
}

function mergeCommentUpdate(current: CommentItem, updated: CommentItem) {
  return {
    ...current,
    ...updated,
    video_cover_url: updated.video_cover_url || current.video_cover_url || null,
  }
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
  const [deleteRuleAutoDelete, setDeleteRuleAutoDelete] = useState(false)
  const [deleteRuleScopeAccountId, setDeleteRuleScopeAccountId] = useState("all")
  const [autoDeleteOnSync, setAutoDeleteOnSync] = useState(false)
  const [pendingDeleteOperation, setPendingDeleteOperation] = useState<"sync" | "start" | null>(null)
  const [lastSyncError, setLastSyncError] = useState<string | null>(null)
  const [autoReplyOnSync, setAutoReplyOnSync] = useState(() => {
    if (typeof window === "undefined") return false
    try {
      return window.localStorage.getItem(AUTO_REPLY_ON_SYNC_STORAGE_KEY) === "1"
    } catch {
      return false
    }
  })
  const [aiReplyOnSync, setAIReplyOnSync] = useState(() => {
    if (typeof window === "undefined") return false
    try {
      return window.localStorage.getItem(AI_REPLY_ON_SYNC_STORAGE_KEY) === "1"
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
  const [aiProfile, setAIProfile] = useState<AIProfile | null>(null)
  const [aiProfileBusy, setAIProfileBusy] = useState(false)
  const [aiProfileSummary, setAIProfileSummary] = useState("")
  const [aiProfileFacts, setAIProfileFacts] = useState("")
  const [aiCommentBusyId, setAICommentBusyId] = useState<number | null>(null)
  const [aiAuditLogs, setAIAuditLogs] = useState<Record<number, AIAuditItem[]>>({})
  const [aiAuditBusyId, setAIAuditBusyId] = useState<number | null>(null)
  const [expandedAIAuditIds, setExpandedAIAuditIds] = useState<Set<number>>(() => new Set())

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

  useEffect(() => {
    try {
      window.localStorage.setItem(AI_REPLY_ON_SYNC_STORAGE_KEY, aiReplyOnSync ? "1" : "0")
    } catch {
      // Ignore storage access failures in embedded/browser privacy modes.
    }
  }, [aiReplyOnSync])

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
      const commentItems = Array.isArray(commentsPayload?.items)
        ? commentsPayload.items.map(normalizeCommentItem).filter((item): item is CommentItem => item !== null)
        : []
      const outboundItems = Array.isArray(outboundPayload?.items) ? outboundPayload.items : []
      const ruleItems = Array.isArray(rulesPayload?.items)
        ? rulesPayload.items.map(normalizeRuleItem).filter((item): item is RuleItem => item !== null)
        : []
      const deleteRuleItems = Array.isArray(deleteRulesPayload?.items)
        ? deleteRulesPayload.items.map(normalizeDeleteRuleItem).filter((item): item is DeleteRuleItem => item !== null)
        : []
      setComments(commentItems)
      setOutboundComments(outboundItems)
      setCommentsTotal(Number(commentsPayload.total || commentItems.length || 0))
      setOutboundTotal(Number(outboundPayload.total || outboundItems.length || 0))
      setRules(ruleItems)
      setDeleteRules(deleteRuleItems)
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
      const commentItems = Array.isArray(commentsPayload?.items)
        ? commentsPayload.items.map(normalizeCommentItem).filter((item): item is CommentItem => item !== null)
        : []
      const outboundItems = Array.isArray(outboundPayload?.items) ? outboundPayload.items : []
      setComments(commentItems)
      setOutboundComments(outboundItems)
      setCommentsTotal(Number(commentsPayload.total || commentItems.length || 0))
      setOutboundTotal(Number(outboundPayload.total || outboundItems.length || 0))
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

  const syncComments = async (deleteConfirmed = false) => {
    if (!selectedAccountId) {
      toast({ title: "请选择账号", variant: "destructive" })
      return
    }
    if (syncing) return
    if (!autoStatus?.supports_auto_delete_gate) {
      toast({ title: "请先更新或重启后端", description: "当前后端未确认支持独立删除开关，已阻止同步，避免误删评论。", variant: "destructive" })
      return
    }
    if (autoDeleteOnSync && !deleteConfirmed) {
      setPendingDeleteOperation("sync")
      return
    }
    setSyncing(true)
    setLastSyncError(null)
    try {
      const result = await apiFetch<CommentSyncResult>(
        "/api/comment-replies/douyin/sync",
        {
        method: "POST",
        body: JSON.stringify({
          account_id: selectedAccountId,
          video_id: videoId.trim() || null,
          limit,
          auto_reply: autoReplyOnSync,
          ai_reply: aiReplyOnSync,
          auto_delete: autoDeleteOnSync && deleteConfirmed,
        }),
      },
      )
      const feedback = commentSyncFeedback(result)
      if (feedback.variant === "destructive") setLastSyncError(feedback.description)
      toast(feedback)
    } catch (error) {
      const message = error instanceof Error ? error.message : String(error)
      setLastSyncError(message)
      toast({
        title: "同步失败",
        description: message,
        variant: "destructive",
      })
    } finally {
      // A failed/partial sync may still have saved comments before the error.
      await loadData()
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
      setDeleteRuleAutoDelete(false)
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
    const text = (replyDrafts[comment.id] || comment.ai_reply || comment.suggested_reply || comment.reply_text || "").trim()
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

  const startAutoReply = async (deleteConfirmed = false) => {
    if (!selectedAccountId) {
      toast({ title: "请选择账号", variant: "destructive" })
      return
    }
    if (autoBusy) return
    if (!autoStatus?.supports_auto_delete_gate) {
      toast({ title: "请先更新或重启后端", description: "当前后端未确认支持独立删除开关，已阻止启动任务，避免误删评论。", variant: "destructive" })
      return
    }
    if (autoDeleteOnSync && !deleteConfirmed) {
      setPendingDeleteOperation("start")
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
          ai_reply: aiReplyOnSync,
          auto_delete: autoDeleteOnSync && deleteConfirmed,
        }),
      })
      setAutoStatus(result)
      toast({
        title: "自动回复已启动",
        description: (aiReplyOnSync ? "系统会每 5 分钟分析一级评论，并只发送低风险结果" : "系统会每 5 分钟同步并回复命中规则的新评论")
          + (result.config?.auto_delete ? "；已开启规则自动删除" : "；自动删除已关闭"),
      })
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
          accountId: currentAccountIdForComment(comment, douyinAccounts),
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
  const selectedProfileAccountId = selectedVideoGroup?.accountId || ""
  const selectedProfileVideoId = selectedVideoGroup?.videoId || ""

  const applyAIProfile = (profile: AIProfile | null) => {
    const normalizedProfile = normalizeAIProfile(profile)
    setAIProfile(normalizedProfile)
    setAIProfileSummary(normalizedProfile?.summary || "")
    setAIProfileFacts(profileListToText(normalizedProfile?.facts))
  }

  useEffect(() => {
    let disposed = false
    if (!selectedProfileAccountId || !selectedProfileVideoId) {
      applyAIProfile(null)
      return () => {
        disposed = true
      }
    }
    void apiFetch<{ profile: AIProfile | null }>(
      `/api/comment-replies/ai/profiles/${encodeURIComponent(selectedProfileAccountId)}/${encodeURIComponent(selectedProfileVideoId)}`,
    )
      .then((result) => {
        if (!disposed) applyAIProfile(result.profile || null)
      })
      .catch(() => {
        if (!disposed) applyAIProfile(null)
      })
    return () => {
      disposed = true
    }
  }, [selectedProfileAccountId, selectedProfileVideoId])

  const generateAIProfile = async () => {
    if (!selectedProfileAccountId || !selectedProfileVideoId) return
    setAIProfileBusy(true)
    try {
      const result = await apiFetch<{ profile: AIProfile }>(
        `/api/comment-replies/ai/profiles/${encodeURIComponent(selectedProfileAccountId)}/${encodeURIComponent(selectedProfileVideoId)}/analyze`,
        { method: "POST" },
      )
      applyAIProfile(result.profile)
      toast({ title: "作品商品画像已生成", description: "请核实商品事实后确认，确认前不会自动发送。" })
    } catch (error) {
      toast({
        title: "生成失败",
        description: error instanceof Error ? error.message : String(error),
        variant: "destructive",
      })
    } finally {
      setAIProfileBusy(false)
    }
  }

  const saveAIProfile = async (approvalStatus: "draft" | "ready") => {
    if (!selectedProfileAccountId || !selectedProfileVideoId) return
    setAIProfileBusy(true)
    try {
      const facts = aiProfileFacts
        .split(/\n/)
        .map((item) => item.trim())
        .filter(Boolean)
      const result = await apiFetch<{ profile: AIProfile }>(
        `/api/comment-replies/ai/profiles/${encodeURIComponent(selectedProfileAccountId)}/${encodeURIComponent(selectedProfileVideoId)}`,
        {
          method: "PUT",
          body: JSON.stringify({
            summary: aiProfileSummary.trim(),
            facts,
            faq: aiProfile?.faq || [],
            forbidden_claims: aiProfile?.forbidden_claims || [],
            missing_facts: aiProfile?.missing_facts || [],
            confidence: Number(aiProfile?.confidence || 0),
            approval_status: approvalStatus,
            source_text: aiProfile?.source_text || "",
          }),
        },
      )
      let persistedProfile = result.profile
      if (approvalStatus === "ready") {
        const persisted = await apiFetch<{ profile: AIProfile | null }>(
          `/api/comment-replies/ai/profiles/${encodeURIComponent(selectedProfileAccountId)}/${encodeURIComponent(selectedProfileVideoId)}`,
        )
        if (persisted.profile?.approval_status !== "ready") {
          throw new Error("画像确认未成功持久化，请重试")
        }
        persistedProfile = persisted.profile
      }
      applyAIProfile(persistedProfile)
      if (approvalStatus === "ready") {
        await loadData()
      }
      toast({ title: approvalStatus === "ready" ? "商品画像已确认，可用于自动回复" : "商品画像已保存" })
    } catch (error) {
      toast({
        title: "保存失败",
        description: error instanceof Error ? error.message : String(error),
        variant: "destructive",
      })
    } finally {
      setAIProfileBusy(false)
    }
  }

  const analyzeCommentWithAI = async (comment: CommentItem) => {
    setAICommentBusyId(comment.id)
    try {
      const result = await apiFetch<{ comment: CommentItem }>(`/api/comment-replies/comments/${comment.id}/ai/analyze`, {
        method: "POST",
        body: JSON.stringify({ queue_for_send: false, force: true }),
      })
      setComments((current) => current.map((item) => (
        item.id === comment.id ? mergeCommentUpdate(item, result.comment) : item
      )))
      if (result.comment.ai_reply) {
        setReplyDrafts((current) => ({ ...current, [comment.id]: result.comment.ai_reply || "" }))
      }
      toast({ title: "AI 分析完成" })
    } catch (error) {
      toast({
        title: "AI 分析失败",
        description: error instanceof Error ? error.message : String(error),
        variant: "destructive",
      })
    } finally {
      setAICommentBusyId(null)
    }
  }

  const loadAIAudit = async (comment: CommentItem) => {
    setAIAuditBusyId(comment.id)
    try {
      const result = await apiFetch<{ items: unknown[] }>(
        `/api/comment-replies/ai/audit?comment_db_id=${encodeURIComponent(comment.id)}&limit=100`,
      )
      const items = Array.isArray(result?.items)
        ? result.items.map(normalizeAIAuditItem).filter((item): item is AIAuditItem => item !== null)
        : []
      setAIAuditLogs((current) => ({ ...current, [comment.id]: items }))
      setExpandedAIAuditIds((current) => {
        const next = new Set(current)
        next.add(comment.id)
        return next
      })
    } catch (error) {
      toast({
        title: "加载 AI 记录失败",
        description: error instanceof Error ? error.message : String(error),
        variant: "destructive",
      })
    } finally {
      setAIAuditBusyId(null)
    }
  }

  const toggleAIAudit = (comment: CommentItem) => {
    if (expandedAIAuditIds.has(comment.id)) {
      setExpandedAIAuditIds((current) => {
        const next = new Set(current)
        next.delete(comment.id)
        return next
      })
      return
    }
    if (aiAuditLogs[comment.id]) {
      setExpandedAIAuditIds((current) => {
        const next = new Set(current)
        next.add(comment.id)
        return next
      })
      return
    }
    void loadAIAudit(comment)
  }

  const approveAIReply = async (comment: CommentItem) => {
    setAICommentBusyId(comment.id)
    try {
      const result = await apiFetch<{
        comment: CommentItem
        execution?: { processed?: number; sent?: number; failed?: number; retry_scheduled?: number }
      }>(`/api/comment-replies/comments/${comment.id}/ai/approve`, {
        method: "POST",
        body: JSON.stringify({
          reply_text: (replyDrafts[comment.id] || comment.ai_reply || "").trim() || null,
          send_now: true,
        }),
      })
      setComments((current) => current.map((item) => (
        item.id === comment.id ? mergeCommentUpdate(item, result.comment) : item
      )))
      if (result.comment.status === "replied" || result.execution?.sent) {
        toast({ title: "AI 回复已发送" })
      } else if (result.execution?.retry_scheduled) {
        toast({
          title: "AI 回复已安排重试",
          description: result.comment.ai_error || "网络暂时不可用，系统会稍后重试",
        })
      } else if (result.execution?.failed) {
        toast({
          title: "AI 回复发送失败",
          description: result.comment.ai_error || result.comment.reply_error || "请查看 AI 操作记录",
          variant: "destructive",
        })
      } else {
        toast({ title: "AI 回复已进入发送队列" })
      }
      await loadData()
    } catch (error) {
      toast({
        title: "发送失败",
        description: error instanceof Error ? error.message : String(error),
        variant: "destructive",
      })
    } finally {
      setAICommentBusyId(null)
    }
  }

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
    const isFirstLevel = (comment.comment_level || 1) <= 1
    const canApproveAI = isFirstLevel && ["manual_review", "approved"].includes(String(comment.ai_status || "")) && !!comment.ai_reply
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
             {!isFirstLevel && <Badge variant="secondary">回复</Badge>}
             {comment.is_author_comment && <Badge variant="outline">作者</Badge>}
             <Badge variant="outline">{statusText[comment.status] || comment.status}</Badge>
             {isFirstLevel && comment.ai_status && comment.ai_status !== "not_analyzed" && (
               <Badge variant="outline">AI：{aiStatusText[comment.ai_status] || comment.ai_status}</Badge>
             )}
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
      {isFirstLevel && comment.ai_error && (
        <div className="mt-3 rounded-md border border-amber-400/30 bg-amber-400/10 px-3 py-2 text-xs text-amber-100">
          AI 处理提示：{comment.ai_error}
        </div>
      )}
      {comment.delete_error && (
        <div className="mt-3 rounded-md border border-red-500/30 bg-red-500/10 px-3 py-2 text-xs text-red-200">
          {comment.delete_error}
        </div>
      )}
      {isFirstLevel && comment.ai_reason && (
        <div className="mt-3 rounded-md border border-cyan-400/20 bg-cyan-400/5 px-3 py-2 text-xs text-cyan-50/80">
          <div>{comment.ai_reason}</div>
          {comment.ai_risk_flags && comment.ai_risk_flags.length > 0 && <div className="mt-1">风险：{comment.ai_risk_flags.join("、")}</div>}
        </div>
      )}
      {isFirstLevel && (
        <div className="mt-3 border-t border-white/10 pt-3">
          <Button
            variant="ghost"
            size="sm"
            onClick={() => toggleAIAudit(comment)}
            disabled={aiAuditBusyId === comment.id}
            title="查看 AI 分析和发送记录"
            className="px-0 text-white/60 hover:bg-transparent hover:text-white"
          >
            <History className={cn("h-4 w-4", aiAuditBusyId === comment.id && "animate-pulse")} />
            {aiAuditBusyId === comment.id ? "加载记录" : expandedAIAuditIds.has(comment.id) ? "收起 AI 记录" : "查看 AI 记录"}
          </Button>
          {expandedAIAuditIds.has(comment.id) && (
            <div className="mt-2 space-y-2 text-xs text-white/65">
              {(aiAuditLogs[comment.id] || []).length === 0 ? (
                <div className="text-white/40">暂无 AI 操作记录</div>
              ) : (
                (aiAuditLogs[comment.id] || []).map((audit) => (
                  <div key={audit.id} className="border-l border-white/15 pl-3">
                    <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
                      <span className="text-white/85">{aiAuditEventText[audit.event_type] || audit.event_type}</span>
                      {audit.send_status && <Badge variant="outline">{audit.send_status}</Badge>}
                      <span className="text-white/40">{audit.created_at}</span>
                    </div>
                    {audit.reply_text && <div className="mt-1 break-words">回复：{audit.reply_text}</div>}
                    {audit.risk_flags && audit.risk_flags.length > 0 && (
                      <div className="mt-1 break-words text-amber-200/80">风险：{audit.risk_flags.join("、")}</div>
                    )}
                    {audit.error_reason && <div className="mt-1 break-words text-red-200/85">原因：{audit.error_reason}</div>}
                    {audit.metadata?.attempt !== undefined && <div className="mt-1 text-white/40">尝试次数：{String(audit.metadata.attempt)}</div>}
                  </div>
                ))
              )}
            </div>
          )}
        </div>
      )}
      <div className="mt-4 grid gap-3 md:grid-cols-[minmax(0,1fr)_auto_auto_auto_auto_auto]">
        <Textarea
          value={replyDrafts[comment.id] ?? comment.ai_reply ?? comment.suggested_reply ?? comment.reply_text ?? ""}
          onChange={(event) =>
            setReplyDrafts((drafts) => ({ ...drafts, [comment.id]: event.target.value }))
          }
          placeholder="回复内容"
          className="min-h-11"
          disabled={comment.status === "deleted" || comment.is_author_comment || !isFirstLevel}
        />
        {isFirstLevel && (
          <Button
            variant="outline"
            onClick={() => analyzeCommentWithAI(comment)}
            disabled={
              comment.status === "deleted" ||
              comment.status === "replied" ||
              comment.is_author_comment ||
              ["queued", "sent"].includes(String(comment.ai_status || "")) ||
              aiCommentBusyId === comment.id
            }
            title="AI 分析一级评论"
          >
            <Bot className="h-4 w-4" />
            {comment.ai_status === "failed" ? "重新分析" : "分析"}
          </Button>
        )}
        {canApproveAI && (
          <Button
            variant="outline"
            onClick={() => approveAIReply(comment)}
            disabled={comment.status === "deleted" || aiCommentBusyId === comment.id}
            title="确认 AI 回复并发送"
          >
            <Check className="h-4 w-4" />
            确认发送
          </Button>
        )}
        <Button
          variant="outline"
          onClick={() => replyComment(comment, false)}
          disabled={comment.status === "deleted" || comment.is_author_comment || !isFirstLevel}
        >
          <Save className="h-4 w-4" />
          保存
        </Button>
        <Button
          onClick={() => replyComment(comment, true)}
          disabled={comment.status === "deleted" || comment.is_author_comment || !isFirstLevel}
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
            <Button onClick={() => void syncComments()} disabled={syncing || autoBusy || !selectedAccountId} className="flex-1">
              <RefreshCw className={cn("h-4 w-4", syncing && "animate-spin")} />
              同步评论
            </Button>
            {autoStatus?.running ? (
              <Button variant="outline" onClick={stopAutoReply} disabled={autoBusy} title="停止后台自动化">
                <Square className="h-4 w-4" />
                停止
              </Button>
            ) : (
              <Button variant="outline" onClick={() => void startAutoReply()} disabled={autoBusy || syncing || !selectedAccountId} title="启动后台自动化">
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
              onChange={(event) => {
                setAutoReplyOnSync(event.target.checked)
                if (event.target.checked) setAIReplyOnSync(false)
              }}
            />
            同步后立即按规则自动回复选中范围
          </label>
          <label className="flex items-center gap-2">
            <input
              type="checkbox"
              checked={aiReplyOnSync}
              onChange={(event) => {
                setAIReplyOnSync(event.target.checked)
                if (event.target.checked) setAutoReplyOnSync(false)
              }}
            />
            同步后使用 AI 分析一级评论并自动发送低风险回复
          </label>
          <label className="flex items-center gap-2 text-red-300">
            <input
              type="checkbox"
              checked={autoDeleteOnSync}
              disabled={syncing || autoBusy}
              onChange={(event) => setAutoDeleteOnSync(event.target.checked)}
            />
            允许本次同步 / 新启动任务按规则自动删除（执行前需确认）
          </label>
          <span className="text-xs text-white/45">默认只标记命中的删除规则，不删除平台评论；自动删除独立于自动回复开关。</span>
          {autoStatus && !autoStatus.supports_auto_delete_gate && (
            <span className="text-red-300" role="alert">当前后端尚未支持独立删除开关，请更新或重启后端后再同步、启动任务；已有旧任务请先停止。</span>
          )}
          <span>
            后台自动：{autoStatus?.running ? "运行中" : "已停止"}
            {autoStatus?.running ? `，任务自动删除：${autoStatus.config?.auto_delete ? "已开启（停止任务后关闭）" : "已关闭"}` : ""}
            {autoStatus?.last_result
              ? `，上次同步 一级 ${autoStatus.last_result.level1_count || 0} 条、回复 ${autoStatus.last_result.level2_count || 0} 条，自动回复 ${autoStatus.last_result.auto_reply_count || 0} 条，删除 ${autoStatus.last_result.auto_delete_count || 0} 条${autoStatus.last_result.last_sync_at ? `，时间 ${autoStatus.last_result.last_sync_at}` : ""}`
              : ""}
            {autoStatus?.last_result?.ai_job_result
              ? `，AI处理 ${autoStatus.last_result.ai_job_result.processed || 0} 条，发送 ${autoStatus.last_result.ai_job_result.sent || 0} 条，失败 ${autoStatus.last_result.ai_job_result.failed || 0} 条，重试 ${autoStatus.last_result.ai_job_result.retry_scheduled || 0} 条`
              : ""}
            {autoStatus?.ai_job_stats
              ? `；队列待发送 ${autoStatus.ai_job_stats.pending_count || 0}，重试等待 ${autoStatus.ai_job_stats.retry_waiting_count || 0}，发送中 ${autoStatus.ai_job_stats.sending_count || 0}，失败 ${autoStatus.ai_job_stats.failed_count || 0}，待人工审核 ${autoStatus.ai_job_stats.manual_review_count || 0}，待确认画像 ${autoStatus.ai_job_stats.profile_required_count || 0}`
              : ""}
          </span>
          {autoStatus?.last_error && <span className="text-red-300">错误：{autoStatus.last_error}</span>}
          {lastSyncError && <span className="text-red-300" role="alert">上次手动同步异常：{lastSyncError}</span>}
        </div>
      </PageSection>

      <PageSection
        title="作品 AI 内容画像"
        description={selectedVideoGroup ? `${selectedVideoGroup.title} · 先生成并确认画像，AI 才允许自动发送` : "先在下方选择一个作品"}
        contentClassName="space-y-4"
      >
        {!selectedVideoGroup ? (
          <div className="flex h-20 items-center justify-center rounded-md border border-dashed border-white/10 text-sm text-white/50">
            暂无选中的作品
          </div>
        ) : (
          <>
            <div className="flex flex-wrap items-center gap-3 text-sm text-white/65">
              <Badge variant="outline">状态：{aiProfile?.approval_status === "ready" ? "已确认" : aiProfile ? "待确认" : "未生成"}</Badge>
              {aiProfile?.analysis_scope === "full_video" && <Badge variant="outline">已解析完整视频</Badge>}
              {aiProfile?.model_name && <span>模型：{aiProfile.model_name}</span>}
              {aiProfile?.analyzed_at && <span>分析时间：{aiProfile.analyzed_at}</span>}
              {aiProfile?.confidence !== undefined && <span>置信度：{Math.round(Number(aiProfile.confidence || 0) * 100)}%</span>}
              {aiProfile?.frame_count ? <span>关键帧：{aiProfile.frame_count} 张</span> : null}
              {aiProfile?.video_duration ? <span>时长：{Number(aiProfile.video_duration).toFixed(1)} 秒</span> : null}
              {aiProfile?.transcript_status === "completed" && <span>音频：已转写</span>}
              {aiProfile?.transcript_status === "no_audio" && <span>音频：无音轨</span>}
              {aiProfile?.transcript_status === "failed" && <span className="text-amber-200">音频：转写失败</span>}
            </div>
            <div className="grid gap-4 lg:grid-cols-2">
              <div className="space-y-2">
                <Label>内容摘要</Label>
                <Textarea
                  value={aiProfileSummary}
                  onChange={(event) => setAIProfileSummary(event.target.value)}
                  placeholder="模型生成后请核对，不确定的内容不要保留为事实"
                  className="min-h-28"
                />
              </div>
              <div className="space-y-2">
                <Label>可引用事实（一行一条）</Label>
                <Textarea
                  value={aiProfileFacts}
                  onChange={(event) => setAIProfileFacts(event.target.value)}
                  placeholder="只填写作品或商品资料中明确出现的事实"
                  className="min-h-28"
                />
              </div>
            </div>
            {aiProfile?.transcript ? (
              <div className="space-y-2">
                <Label>整段视频音频转写</Label>
                <Textarea value={aiProfile.transcript} readOnly className="min-h-24" />
              </div>
            ) : null}
            {(aiProfile?.forbidden_claims?.length || aiProfile?.missing_facts?.length) ? (
              <div className="grid gap-3 text-xs text-white/65 md:grid-cols-2">
                <div className="rounded-md border border-amber-400/20 bg-amber-400/5 px-3 py-2">
                  禁止承诺：{profileListToText(aiProfile?.forbidden_claims) || "未识别"}
                </div>
                <div className="rounded-md border border-amber-400/20 bg-amber-400/5 px-3 py-2">
                  缺少信息：{profileListToText(aiProfile?.missing_facts) || "无"}
                </div>
              </div>
            ) : null}
            <div className="flex flex-wrap gap-2">
              <Button variant="outline" onClick={generateAIProfile} disabled={aiProfileBusy}>
                <Bot className="h-4 w-4" />
                {aiProfileBusy ? "处理中" : "生成画像"}
              </Button>
              <Button variant="outline" onClick={() => saveAIProfile("draft")} disabled={aiProfileBusy || !aiProfileSummary.trim()}>
                <Save className="h-4 w-4" />
                保存修改
              </Button>
              <Button onClick={() => saveAIProfile("ready")} disabled={aiProfileBusy || !aiProfileSummary.trim()}>
                <Check className="h-4 w-4" />
                确认画像
              </Button>
            </div>
          </>
        )}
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
                  <p className="text-xs text-white/45">仅设置此规则的删除权限。执行时还需开启同步 / 任务的自动删除并确认；关键词按包含匹配。</p>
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

      <AlertDialog open={pendingDeleteOperation !== null} onOpenChange={(open) => { if (!open) setPendingDeleteOperation(null) }}>
        <AlertDialogContent className="rounded-md">
          <AlertDialogHeader>
            <AlertDialogTitle>确认允许自动删除评论？</AlertDialogTitle>
            <AlertDialogDescription>
              {pendingDeleteOperation === "start" ? "新启动的后台任务将在每轮同步时" : "本次同步将"}
              删除选中范围内命中“自动删除”规则的访客评论（包含二级评论），且平台删除不可恢复。
              关键词按包含匹配，不是整句相等。取消后不会执行此操作。
            </AlertDialogDescription>
          </AlertDialogHeader>
          <p className="text-sm text-white/80">
            账号范围：{selectedAccountId === "all" ? "所有抖音账号" : accountNameOf(douyinAccounts.find((account) => accountIdOf(account) === selectedAccountId) || { account_id: selectedAccountId })}
            ；作品范围：{videoId.trim() || "本地最近作品"}
          </p>
          <AlertDialogFooter>
            <AlertDialogCancel>取消</AlertDialogCancel>
            <AlertDialogAction className="bg-red-600 hover:bg-red-500" onClick={() => {
              const operation = pendingDeleteOperation
              setPendingDeleteOperation(null)
              if (operation === "sync") void syncComments(true)
              if (operation === "start") void startAutoReply(true)
            }}>确认执行（含自动删除）</AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>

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
