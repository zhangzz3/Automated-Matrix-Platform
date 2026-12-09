"use client"

import type { ReactNode } from "react"
import { Suspense, useCallback, useEffect, useMemo, useRef, useState } from "react"
import { useSearchParams } from "next/navigation"
import {
  ChevronLeft,
  ChevronRight,
  Bookmark,
  Eye,
  Heart,
  Link2,
  ListChecks,
  MessageCircle,
  Play,
  RefreshCw,
  Search,
  ShieldCheck,
  Sparkles,
  Square,
  Trash2,
  UserPlus,
  UserRoundCog,
} from "lucide-react"
import type { LucideIcon } from "lucide-react"

import { PageHeader } from "@/components/layout/page-scaffold"
import { useAppConfirm } from "@/components/app-confirm-provider"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card"
import { Checkbox } from "@/components/ui/checkbox"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { Switch } from "@/components/ui/switch"
import { Tabs, TabsContent } from "@/components/ui/tabs"
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table"
import { Textarea } from "@/components/ui/textarea"
import { useToast } from "@/components/ui/use-toast"
import { cn } from "@/lib/utils"

type WarmupRules = {
  active_stage?: "1_3" | "4_7"
  copy_library?: {
    comment_templates?: string[]
    search_keywords?: string[]
    blocked_keywords?: string[]
  }
  probabilities?: Record<string, number>
  timing?: Record<string, number>
  runtime?: {
    max_daily_minutes?: number
    allowed_windows?: Array<{ start: string; end: string }>
    forbidden_windows?: Array<{ start: string; end: string }>
    publish_min_time?: string
    publish_max_time?: string
  }
  suggestions?: Record<string, boolean>
  boosts?: Record<string, number>
  interaction_mode?: string
  rule_sets?: Record<string, StageRule>
}

type StageRule = {
  suggestions?: Record<string, boolean>
  probabilities?: Record<string, number>
  timing?: Record<string, number>
  boosts?: Record<string, number>
  runtime?: {
    max_daily_minutes?: number
    allowed_windows?: Array<{ start: string; end: string }>
    forbidden_windows?: Array<{ start: string; end: string }>
    publish_min_time?: string
    publish_max_time?: string
  }
}

type Persona = {
  id: string
  name: string
  positioning: string
  description: string
  status: string
  sort_order: number
  business_unit: string
  creator: string
  remark: string
  rules: WarmupRules
  created_at: string
  updated_at: string
}

type WarmupPlatform = "douyin" | "xiaohongshu" | "kuaishou" | "tiktok" | "instagram"

type WarmupAccount = {
  account_id: string
  name: string
  user_id: string
  note?: string
  avatar?: string
  status?: string
  platform: WarmupPlatform
  platform_name?: string
}

type Binding = {
  id: string
  platform: WarmupPlatform
  account_id: string
  account_name: string
  persona_id: string
  persona_name: string
  note: string
  enabled: boolean
  created_at: string
  account?: WarmupAccount
  persona?: Persona
}

type WarmupRecord = {
  id: string
  platform: WarmupPlatform
  binding_id: string
  account_id: string
  account_name: string
  persona_id: string
  persona_name: string
  keyword: string
  search_url: string
  planned_minutes: number
  active_stage?: WarmupStage
  warmup_day?: number
  stage_label?: string
  status: "queued" | "running" | "finished" | "failed" | "cancelled" | "pending" | "skipped"
  content_note: string
  summary: string
  action_counts: Record<string, number>
  started_at: string
  finished_at?: string
  updated_at?: string
  attempt_count?: number
  failure_count?: number
  max_attempts?: number
  queue_position?: number | null
  queue_order?: number | null
}

type Summary = {
  personas: number
  bindings: number
  records: number
  running: number
  finished: number
  mode: string
  warmup_concurrency?: number
  recommended_concurrency?: number
  capacity_note?: string
  warmup_active?: number
  warmup_queued?: number
}

type WarmupSection = "overview" | "personas" | "bindings" | "operate" | "records"
type WarmupStage = "1_3" | "4_7"

const warmupSectionLabels: Record<WarmupSection, { title: string; description: string }> = {
  overview: {
    title: "养号管理看板",
    description: "集中查看账号辅助任务、人设配置、运行状态和近期结果",
  },
  personas: {
    title: "人设管理",
    description: "维护账号人设、关键词库、话术库和不同阶段的辅助规则",
  },
  bindings: {
    title: "账号关联",
    description: "按平台关联账号与人设，配置独立执行策略",
  },
  operate: {
    title: "养号操作",
    description: "选择账号后，系统按人设规则自动读取关键词和计划时长",
  },
  records: {
    title: "养号记录",
    description: "查看每次任务的执行过程、结果统计、失败原因和截图路径",
  },
}

const defaultForm = {
  name: "宝妈-长高",
  positioning: "90 后普通工薪全职宝妈，家里有一名 6 岁男宝",
  description: "定位于儿童记忆力提升与家庭学习教育领域，面向 3-12 岁孩子家长，持续输出记忆训练、背诵技巧、专注力等内容。",
  status: "normal",
  sort_order: "0",
  business_unit: "",
  creator: "系统",
  remark: "-",
  comments: "这个知识点讲得很清楚，感谢分享。\n内容比较实用，已经记下来了。",
  keywords: "育儿科普\n儿童营养\n家庭教育\n宝妈干货\n学习习惯\n儿童健康辟谣\n家庭护理常识\n科学育儿",
  blocked: "搞笑\n娱乐\n剧情\n带货\n直播切片\n玄学\n偏方\n相亲\n电影解说\n游戏",
}

type StageRuleForm = {
  autoLike: boolean
  autoFavorite: boolean
  autoComment: boolean
  autoFollow: boolean
  browseComment: boolean
  liveVisit: boolean
  publish: boolean
  likeRate: string
  commentRate: string
  favoriteRate: string
  followRate: string
  browseCommentRate: string
  browseMinMinutes: string
  browseMaxMinutes: string
  videoMinSeconds: string
  videoMaxSeconds: string
  liveMinSeconds: string
  liveMaxSeconds: string
  qualifiedWatchSeconds: string
  keywordSwitchMinSwipes: string
  keywordSwitchMaxSwipes: string
  likeBoost: string
  commentBoost: string
  favoriteBoost: string
  followBoost: string
  browseCommentBoost: string
  maxDailyMinutes: string
  allowedWindows: string
  forbiddenWindows: string
  publishMinTime: string
  publishMaxTime: string
}

const defaultStageRule: StageRuleForm = {
  autoLike: true,
  autoFavorite: true,
  autoComment: true,
  autoFollow: true,
  browseComment: true,
  liveVisit: true,
  publish: false,
  likeRate: "0.13",
  commentRate: "0.11",
  favoriteRate: "0.12",
  followRate: "0.1",
  browseCommentRate: "0.11",
  browseMinMinutes: "20",
  browseMaxMinutes: "30",
  videoMinSeconds: "8",
  videoMaxSeconds: "25",
  liveMinSeconds: "180",
  liveMaxSeconds: "300",
  qualifiedWatchSeconds: "0",
  keywordSwitchMinSwipes: "4",
  keywordSwitchMaxSwipes: "8",
  likeBoost: "1.15",
  commentBoost: "1",
  favoriteBoost: "1.1",
  followBoost: "1",
  browseCommentBoost: "1",
  maxDailyMinutes: "60",
  allowedWindows: "00:00-12:00\n12:00-24:00",
  forbiddenWindows: "00:00-06:00",
  publishMinTime: "19:00",
  publishMaxTime: "20:00",
}

const defaultTikTokStageRule: StageRuleForm = {
  ...defaultStageRule,
  videoMinSeconds: "15",
  videoMaxSeconds: "25",
  qualifiedWatchSeconds: "5",
}

const stageRuleLabels = [
  { key: "douyin_1_3", group: "抖音账号养号规则", label: "1-3 天预览规则" },
  { key: "douyin_4_7", group: "抖音账号养号规则", label: "4-7 天预览规则" },
  { key: "xiaohongshu_1_3", group: "小红书账号养号规则", label: "1-3 天预览规则" },
  { key: "xiaohongshu_4_7", group: "小红书账号养号规则", label: "4-7 天预览规则" },
  { key: "kuaishou_1_3", group: "快手账号养号规则", label: "1-3 天预览规则" },
  { key: "kuaishou_4_7", group: "快手账号养号规则", label: "4-7 天预览规则" },
  { key: "tiktok_1_3", group: "TikTok账号养号规则", label: "1-3 天预览规则" },
  { key: "tiktok_4_7", group: "TikTok账号养号规则", label: "4-7 天预览规则" },
  { key: "instagram_1_3", group: "Instagram 账号养号规则", label: "1-3 天预览规则" },
  { key: "instagram_4_7", group: "Instagram 账号养号规则", label: "4-7 天预览规则" },
] as const

type StageRuleKey = (typeof stageRuleLabels)[number]["key"]

const platformStageRuleGroups = [
  {
    key: "douyin",
    title: "抖音账号养号策略",
    description: "抖音账号执行养号任务时，只读取这里配置的两个阶段规则。",
    stages: [stageRuleLabels[0], stageRuleLabels[1]],
  },
  {
    key: "xiaohongshu",
    title: "小红书账号养号策略",
    description: "小红书账号执行养号任务时，只读取这里配置的两个阶段规则。",
    stages: [stageRuleLabels[2], stageRuleLabels[3]],
  },
  {
    key: "kuaishou",
    title: "快手账号养号策略",
    description: "快手账号执行养号任务时，只读取这里配置的两个阶段规则。",
    stages: [stageRuleLabels[4], stageRuleLabels[5]],
  },
  {
    key: "tiktok",
    title: "TikTok账号养号策略",
    description: "TikTok账号执行养号任务时，只读取这里配置的两个阶段规则。",
    stages: [stageRuleLabels[6], stageRuleLabels[7]],
  },
  {
    key: "instagram",
    title: "Instagram 账号养号策略",
    description: "Instagram 账号按对应阶段执行这里的浏览和互动规则。直播和发布时间用于策略预览。",
    stages: [stageRuleLabels[8], stageRuleLabels[9]],
  },
] as const

function cloneDefaultStageRule(stageKey?: string): StageRuleForm {
  return { ...(/^(tiktok|instagram)_/.test(stageKey || "") ? defaultTikTokStageRule : defaultStageRule) }
}

function lines(value: string) {
  return value
    .split(/\r?\n|,/)
    .map((item) => item.trim())
    .filter(Boolean)
}

function num(value: string, fallback = 0) {
  const parsed = Number(value)
  return Number.isFinite(parsed) ? parsed : fallback
}

function parseWindows(value: string) {
  return lines(value)
    .map((item) => {
      const [start, end] = item.split("-").map((part) => part.trim())
      return start && end ? { start, end } : null
    })
    .filter((item): item is { start: string; end: string } => Boolean(item))
}

function buildStageRule(rule: StageRuleForm): StageRule {
  return {
    suggestions: {
      like: rule.autoLike,
      favorite: rule.autoFavorite,
      comment: rule.autoComment,
      follow: rule.autoFollow,
      browse_comment: rule.browseComment,
      live_visit: rule.liveVisit,
      publish: rule.publish,
    },
    probabilities: {
      like: num(rule.likeRate, 0.13),
      comment: num(rule.commentRate, 0.11),
      favorite: num(rule.favoriteRate, 0.12),
      follow: num(rule.followRate, 0.1),
      browse_comment: num(rule.browseCommentRate, 0.11),
    },
    timing: {
      browse_min_minutes: num(rule.browseMinMinutes, 20),
      browse_max_minutes: num(rule.browseMaxMinutes, 30),
      video_min_seconds: num(rule.videoMinSeconds, 8),
      video_max_seconds: num(rule.videoMaxSeconds, 25),
      live_min_seconds: num(rule.liveMinSeconds, 180),
      live_max_seconds: num(rule.liveMaxSeconds, 300),
      qualified_watch_seconds: num(rule.qualifiedWatchSeconds, 0),
      keyword_switch_min_swipes: num(rule.keywordSwitchMinSwipes, 4),
      keyword_switch_max_swipes: num(rule.keywordSwitchMaxSwipes, 8),
    },
    boosts: {
      like: num(rule.likeBoost, 1.15),
      comment: num(rule.commentBoost, 1),
      favorite: num(rule.favoriteBoost, 1.1),
      follow: num(rule.followBoost, 1),
      browse_comment: num(rule.browseCommentBoost, 1),
    },
    runtime: {
      max_daily_minutes: num(rule.maxDailyMinutes, 60),
      allowed_windows: parseWindows(rule.allowedWindows),
      forbidden_windows: parseWindows(rule.forbiddenWindows),
      publish_min_time: rule.publishMinTime,
      publish_max_time: rule.publishMaxTime,
    },
  }
}

function textValue(value: unknown, fallback: string) {
  if (value === undefined || value === null || value === "") return fallback
  return String(value)
}

function boolValue(value: unknown, fallback: boolean) {
  return typeof value === "boolean" ? value : fallback
}

function windowsToText(value: Array<{ start?: string; end?: string }> | undefined, fallback: string) {
  if (!Array.isArray(value) || value.length === 0) return fallback
  const joined = value
    .map((item) => {
      if (!item || typeof item !== "object") return ""
      const start = "start" in item ? String(item.start || "") : ""
      const end = "end" in item ? String(item.end || "") : ""
      return start && end ? `${start}-${end}` : ""
    })
    .filter(Boolean)
    .join("\n")
  return joined || fallback
}

function legacyRuleFromPersona(persona: Persona): StageRule {
  return {
    suggestions: persona.rules?.suggestions,
    probabilities: persona.rules?.probabilities,
    timing: persona.rules?.timing,
    boosts: persona.rules?.boosts,
    runtime: persona.rules?.runtime,
  }
}

function stageRuleToForm(rule?: StageRule, stageKey?: string): StageRuleForm {
  const base = cloneDefaultStageRule(stageKey)
  const suggestions = rule?.suggestions || {}
  const probabilities = rule?.probabilities || {}
  const timing = rule?.timing || {}
  const boosts = rule?.boosts || {}
  const runtime = rule?.runtime || {}
  return {
    ...base,
    autoLike: boolValue(suggestions.like, base.autoLike),
    autoFavorite: boolValue(suggestions.favorite, base.autoFavorite),
    autoComment: boolValue(suggestions.comment, base.autoComment),
    autoFollow: boolValue(suggestions.follow, base.autoFollow),
    browseComment: boolValue(suggestions.browse_comment, base.browseComment),
    liveVisit: boolValue(suggestions.live_visit, base.liveVisit),
    publish: boolValue(suggestions.publish, base.publish),
    likeRate: textValue(probabilities.like, base.likeRate),
    commentRate: textValue(probabilities.comment, base.commentRate),
    favoriteRate: textValue(probabilities.favorite, base.favoriteRate),
    followRate: textValue(probabilities.follow, base.followRate),
    browseCommentRate: textValue(probabilities.browse_comment, base.browseCommentRate),
    browseMinMinutes: textValue(timing.browse_min_minutes, base.browseMinMinutes),
    browseMaxMinutes: textValue(timing.browse_max_minutes, base.browseMaxMinutes),
    videoMinSeconds: textValue(timing.video_min_seconds, base.videoMinSeconds),
    videoMaxSeconds: textValue(timing.video_max_seconds, base.videoMaxSeconds),
    liveMinSeconds: textValue(timing.live_min_seconds, base.liveMinSeconds),
    liveMaxSeconds: textValue(timing.live_max_seconds, base.liveMaxSeconds),
    qualifiedWatchSeconds: textValue(timing.qualified_watch_seconds, base.qualifiedWatchSeconds),
    keywordSwitchMinSwipes: textValue(timing.keyword_switch_min_swipes, base.keywordSwitchMinSwipes),
    keywordSwitchMaxSwipes: textValue(timing.keyword_switch_max_swipes, base.keywordSwitchMaxSwipes),
    likeBoost: textValue(boosts.like, base.likeBoost),
    commentBoost: textValue(boosts.comment, base.commentBoost),
    favoriteBoost: textValue(boosts.favorite, base.favoriteBoost),
    followBoost: textValue(boosts.follow, base.followBoost),
    browseCommentBoost: textValue(boosts.browse_comment, base.browseCommentBoost),
    maxDailyMinutes: textValue(runtime.max_daily_minutes, base.maxDailyMinutes),
    allowedWindows: windowsToText(runtime.allowed_windows, base.allowedWindows),
    forbiddenWindows: windowsToText(runtime.forbidden_windows, base.forbiddenWindows),
    publishMinTime: textValue(runtime.publish_min_time, base.publishMinTime),
    publishMaxTime: textValue(runtime.publish_max_time, base.publishMaxTime),
  }
}

function personaToForm(persona: Persona) {
  return {
    ...defaultForm,
    name: persona.name || "",
    positioning: persona.positioning || "",
    description: persona.description || "",
    status: persona.status || "normal",
    sort_order: String(persona.sort_order ?? 0),
    business_unit: persona.business_unit || "",
    creator: persona.creator || "",
    remark: persona.remark || "",
    comments: (persona.rules?.copy_library?.comment_templates || []).join("\n"),
    keywords: (persona.rules?.copy_library?.search_keywords || []).join("\n"),
    blocked: (persona.rules?.copy_library?.blocked_keywords || []).join("\n"),
  }
}

function personaToStageRules(persona: Persona): Record<StageRuleKey, StageRuleForm> {
  const legacyRule = legacyRuleFromPersona(persona)
  return Object.fromEntries(
    stageRuleLabels.map((stage) => {
      const savedRule = persona.rules?.rule_sets?.[stage.key] || (stage.key === "douyin_1_3" ? legacyRule : undefined)
      return [stage.key, stageRuleToForm(savedRule, stage.key)]
    }),
  ) as Record<StageRuleKey, StageRuleForm>
}

type ApiErrorDetail = {
  message?: string
  skipped?: Array<{ reason?: string }>
}

function formatApiError(payload: { detail?: unknown; message?: unknown }): string {
  const detail = payload?.detail
  if (typeof detail === "string" && detail.trim()) return detail
  if (detail && typeof detail === "object") {
    const record = detail as ApiErrorDetail
    const message = typeof record.message === "string" && record.message.trim() ? record.message : "请求失败"
    const reasons = Array.from(new Set(
      (Array.isArray(record.skipped) ? record.skipped : [])
        .map((item) => (typeof item?.reason === "string" ? item.reason.trim() : ""))
        .filter(Boolean),
    ))
    return reasons.length ? `${message}：${reasons.join("；")}` : message
  }
  const message = payload?.message
  return typeof message === "string" && message.trim() ? message : "请求失败"
}

async function api<T>(path: string, options?: Parameters<typeof fetch>[1]): Promise<T> {
  const normalizedPath = path.replace(/^\/+/, "")
  const response = await fetch(`/api/v1/account-warmup/${normalizedPath}`, {
    ...options,
    headers: {
      "Content-Type": "application/json",
      ...(options?.headers || {}),
    },
    cache: "no-store",
  })
  const payload = await response.json().catch(() => ({}))
  if (!response.ok || payload?.success === false) {
    throw new Error(formatApiError(payload))
  }
  return payload
}

function formatDateTime(raw?: string) {
  if (!raw) return "-"
  const value = raw.replace("T", " ").replace("+08:00", "")
  return value.slice(0, 19)
}

function parseDateTime(raw?: string) {
  if (!raw) return null
  const value = new Date(raw)
  return Number.isNaN(value.getTime()) ? null : value
}

function formatDuration(startedAt?: string, finishedAt?: string) {
  const start = parseDateTime(startedAt)
  const end = parseDateTime(finishedAt)
  if (!start || !end) return "-"
  const totalSeconds = Math.max(0, Math.round((end.getTime() - start.getTime()) / 1000))
  const minutes = Math.floor(totalSeconds / 60)
  const seconds = totalSeconds % 60
  if (minutes <= 0) return `${seconds} 秒`
  return `${minutes} 分 ${seconds} 秒`
}

function isRunningProgressNote(note?: string) {
  const value = (note || "").trim()
  return value.startsWith("正在") || value.includes("预计") || value.startsWith("达到换词")
}

function isQueuedRecord(record: WarmupRecord) {
  if (record.status === "queued") return true
  if (record.status !== "running") return false
  const note = (record.content_note || "").trim()
  const summary = (record.summary || "").trim()
  const counts = record.action_counts || {}
  const hasActions = Object.values(counts).some((value) => Number(value || 0) > 0)
  return !hasActions && !note && summary.includes("已排队")
}

function getRecordStatusLabel(record: WarmupRecord) {
  if (isQueuedRecord(record)) return "排队中"
  if (record.status === "running") return "运行中"
  if (record.status === "finished") return "已完成"
  if (record.status === "cancelled") return "已停止"
  if (record.status === "skipped") return "已跳过"
  if (record.status === "pending") return "待执行"
  return "失败"
}

function getRecordStatusClass(record: WarmupRecord) {
  if (isQueuedRecord(record)) return "bg-amber-500/15 text-amber-200"
  if (record.status === "running") return "bg-blue-500/15 text-blue-200"
  if (record.status === "finished") return "bg-emerald-500/15 text-emerald-200"
  if (record.status === "failed") return "bg-red-500/15 text-red-200"
  if (record.status === "skipped") return "bg-zinc-500/20 text-zinc-200"
  return "bg-zinc-500/20 text-zinc-200"
}

function getRecordDisplayNote(record: WarmupRecord) {
  if (isQueuedRecord(record)) {
    const position = record.queue_position ? `当前第 ${record.queue_position} 位` : "等待分配浏览器"
    return `${record.summary || "任务已排队，等待浏览器执行槽"}（${position}）`
  }
  if (record.status === "running") {
    return record.content_note || record.summary || "-"
  }
  if (record.status === "failed") {
    const attempts = record.failure_count ? `失败 ${record.failure_count}/${record.max_attempts || 2} 次` : ""
    const note = record.content_note || record.summary || "-"
    return attempts ? `${note}（${attempts}）` : note
  }
  if (record.content_note && !isRunningProgressNote(record.content_note)) {
    return record.content_note
  }
  return record.summary || record.content_note || "-"
}

function localDateKey(raw?: string | Date) {
  const date = raw ? new Date(raw) : new Date()
  if (Number.isNaN(date.getTime())) return ""
  const year = date.getFullYear()
  const month = `${date.getMonth() + 1}`.padStart(2, "0")
  const day = `${date.getDate()}`.padStart(2, "0")
  return `${year}-${month}-${day}`
}

function firstText(items?: string[], fallback = "-") {
  if (!items || items.length === 0) return fallback
  return items.slice(0, 4).join("、")
}

const platformLabels: Record<WarmupPlatform, string> = {
  douyin: "抖音",
  xiaohongshu: "小红书",
  kuaishou: "快手",
  tiktok: "TikTok",
  instagram: "Instagram",
}

const recordPageSizeOptions = [10, 20, 50]

function platformLabel(platform?: string) {
  return platformLabels[(platform as WarmupPlatform) || "douyin"] || platform || "未知平台"
}

function platformBadgeClass(platform?: WarmupPlatform | string) {
  return cn(
    "bg-cyan-500/15 text-cyan-200",
    platform === "xiaohongshu" && "bg-rose-500/15 text-rose-200",
    platform === "kuaishou" && "bg-amber-500/15 text-amber-200",
    platform === "tiktok" && "bg-white/10 text-white/80",
    platform === "instagram" && "bg-fuchsia-500/15 text-fuchsia-200",
  )
}

function chipList(items?: string[]) {
  if (!items || items.length === 0) return <span className="text-white/35">未配置</span>
  return (
    <div className="flex flex-wrap gap-2">
      {items.map((item) => (
        <Badge key={item} variant="secondary" className="border border-white/10 bg-white/5 text-white/70">
          {item}
        </Badge>
      ))}
    </div>
  )
}

function AccountWarmupPageContent() {
  const { toast } = useToast()
  const confirm = useAppConfirm()
  const searchParams = useSearchParams()
  const sectionParam = searchParams.get("section") as WarmupSection | null
  const activeSection: WarmupSection = sectionParam && sectionParam in warmupSectionLabels ? sectionParam : "overview"
  const activeContentTab = activeSection === "overview" ? "personas" : activeSection
  const pageCopy = warmupSectionLabels[activeSection]
  const [summary, setSummary] = useState<Summary | null>(null)
  const [warmupConcurrencyInput, setWarmupConcurrencyInput] = useState("5")
  const [savingWarmupConcurrency, setSavingWarmupConcurrency] = useState(false)
  const [probingCapacity, setProbingCapacity] = useState(false)
  const warmupConcurrencyEditing = useRef(false)
  const [personas, setPersonas] = useState<Persona[]>([])
  const [accounts, setAccounts] = useState<WarmupAccount[]>([])
  const [bindings, setBindings] = useState<Binding[]>([])
  const [records, setRecords] = useState<WarmupRecord[]>([])
  const [loading, setLoading] = useState(false)
  const [stopAllBusy, setStopAllBusy] = useState(false)
  const refreshInFlight = useRef(false)
  const [form, setForm] = useState(defaultForm)
  const [stageRules, setStageRules] = useState<Record<StageRuleKey, StageRuleForm>>({
    douyin_1_3: cloneDefaultStageRule(),
    douyin_4_7: cloneDefaultStageRule(),
    xiaohongshu_1_3: cloneDefaultStageRule(),
    xiaohongshu_4_7: cloneDefaultStageRule(),
    kuaishou_1_3: cloneDefaultStageRule(),
    kuaishou_4_7: cloneDefaultStageRule(),
    tiktok_1_3: cloneDefaultStageRule("tiktok_1_3"),
    tiktok_4_7: cloneDefaultStageRule("tiktok_4_7"),
    instagram_1_3: cloneDefaultStageRule("instagram_1_3"),
    instagram_4_7: cloneDefaultStageRule("instagram_4_7"),
  })
  const [bindingAccountIds, setBindingAccountIds] = useState<string[]>([])
  const [bindingAccountSearch, setBindingAccountSearch] = useState("")
  const [bindingPersona, setBindingPersona] = useState("")
  const [bindingPage, setBindingPage] = useState(1)
  const [startBinding, setStartBinding] = useState("")
  const [selectedStartBindingIds, setSelectedStartBindingIds] = useState<string[]>([])
  const [startBindingSearch, setStartBindingSearch] = useState("")
  const [personaSearch, setPersonaSearch] = useState("")
  const [personaPage, setPersonaPage] = useState(1)
  const [recordAccountFilter, setRecordAccountFilter] = useState("all")
  const [recordPersonaFilter, setRecordPersonaFilter] = useState("all")
  const [recordStartDateFilter, setRecordStartDateFilter] = useState("")
  const [recordEndDateFilter, setRecordEndDateFilter] = useState("")
  const [recordStatusFilter, setRecordStatusFilter] = useState("all")
  const [recordPage, setRecordPage] = useState(1)
  const [recordPageSize, setRecordPageSize] = useState(10)
  const [personaDialogOpen, setPersonaDialogOpen] = useState(false)
  const [startBindingDialogOpen, setStartBindingDialogOpen] = useState(false)
  const [editingPersona, setEditingPersona] = useState<Persona | null>(null)
  const [detailPersona, setDetailPersona] = useState<Persona | null>(null)
  const [detailRecord, setDetailRecord] = useState<WarmupRecord | null>(null)

  const loadAll = useCallback(async () => {
    setLoading(true)
    try {
      const [summaryRes, personaRes, accountRes, bindingRes, recordRes] = await Promise.all([
        api<{ data: Summary }>("summary"),
        api<{ data: Persona[] }>("personas"),
        api<{ data: WarmupAccount[] }>("accounts"),
        api<{ data: Binding[] }>("bindings"),
        api<{ data: WarmupRecord[] }>("records"),
      ])
      setSummary(summaryRes.data)
      setPersonas(personaRes.data || [])
      setAccounts(accountRes.data || [])
      setBindings(bindingRes.data || [])
      setRecords(recordRes.data || [])
      setBindingPersona((current) => current || personaRes.data?.[0]?.id || "")
      setBindingAccountIds((current) => {
        const boundAccountIds = new Set((bindingRes.data || []).map((item) => item.account_id))
        const validAccountIds = new Set((accountRes.data || []).map((item) => item.account_id))
        return current.filter((id) => validAccountIds.has(id) && !boundAccountIds.has(id))
      })
      setStartBinding((current) => current || bindingRes.data?.[0]?.id || "")
      setSelectedStartBindingIds((current) => {
        const validIds = new Set((bindingRes.data || []).map((item) => item.id))
        const kept = current.filter((id) => validIds.has(id))
        if (kept.length > 0) return kept
        return bindingRes.data?.[0]?.id ? [bindingRes.data[0].id] : []
      })
    } catch (error) {
      toast({
        title: "加载养号数据失败",
        description: error instanceof Error ? error.message : String(error),
        variant: "destructive",
      })
    } finally {
      setLoading(false)
    }
  }, [toast])

  const refreshRecords = useCallback(async () => {
    if (refreshInFlight.current) return
    refreshInFlight.current = true
    try {
      const [summaryRes, recordRes] = await Promise.all([
        api<{ data: Summary }>("summary"),
        api<{ data: WarmupRecord[] }>("records"),
      ])
      setSummary(summaryRes.data)
      if (!warmupConcurrencyEditing.current) {
        setWarmupConcurrencyInput(String(summaryRes.data.warmup_concurrency ?? 5))
      }
      setRecords(recordRes.data || [])
    } catch (error) {
      console.warn("刷新养号记录失败", error)
    } finally {
      refreshInFlight.current = false
    }
  }, [])

  useEffect(() => {
    loadAll()
  }, [loadAll])

  const activeWarmupCount = Math.max(
    records.filter((record) => record.status === "running" || isQueuedRecord(record)).length,
    (summary?.warmup_active ?? 0) + (summary?.warmup_queued ?? 0),
  )
  const shouldPollRecords = activeSection === "operate" || activeWarmupCount > 0

  useEffect(() => {
    if (!shouldPollRecords) return
    const timer = window.setInterval(() => {
      refreshRecords()
    }, 1500)
    return () => window.clearInterval(timer)
  }, [refreshRecords, shouldPollRecords])

  useEffect(() => {
    if (!detailRecord) return
    const latest = records.find((record) => record.id === detailRecord.id)
    if (latest && latest !== detailRecord) {
      setDetailRecord(latest)
    }
  }, [detailRecord, records])

  const selectedStartBindings = useMemo(
    () => bindings.filter((item) => selectedStartBindingIds.includes(item.id)),
    [bindings, selectedStartBindingIds],
  )
  const selectedWarmupRecords = useMemo(() => selectedStartBindings.flatMap(binding => {
    const matching = records.filter(record => record.account_id === binding.account_id)
    const current = matching.find(record => record.status === "running" || isQueuedRecord(record)) ?? matching[0]
    return current ? [current] : []
  }), [selectedStartBindings, records])

  const saveWarmupConcurrency = async () => {
    const maxConcurrency = Number(warmupConcurrencyInput)
    if (!Number.isInteger(maxConcurrency) || maxConcurrency < 1 || maxConcurrency > 20) {
      toast({ title: "并发数量无效", description: "请输入 1 到 20 之间的整数", variant: "destructive" })
      return
    }
    setSavingWarmupConcurrency(true)
    try {
      const response = await api<{ data: { warmup_concurrency: number } }>("queue-config", {
        method: "PUT",
        body: JSON.stringify({ max_concurrency: maxConcurrency }),
      })
      setSummary((current) => current ? { ...current, warmup_concurrency: response.data.warmup_concurrency } : current)
      setWarmupConcurrencyInput(String(response.data.warmup_concurrency))
      warmupConcurrencyEditing.current = false
      toast({ title: "并发数量已保存", description: `养号队列上限为 ${response.data.warmup_concurrency} 个账号` })
    } catch (error) {
      toast({ title: "保存并发数量失败", description: error instanceof Error ? error.message : String(error), variant: "destructive" })
    } finally {
      setSavingWarmupConcurrency(false)
    }
  }
  const runningAccountIds = useMemo(
    () => new Set(records.filter((record) => record.status === "running" || isQueuedRecord(record)).map((record) => record.account_id)),
    [records],
  )
  const startableBindings = useMemo(
    () => bindings.filter((binding) => !runningAccountIds.has(binding.account_id)),
    [bindings, runningAccountIds],
  )
  const recordAccountOptions = useMemo(() => {
    const map = new Map<string, string>()
    for (const record of records) {
      if (!record.account_id) continue
      map.set(record.account_id, record.account_name || record.account_id)
    }
    return Array.from(map.entries()).map(([accountId, accountName]) => ({ accountId, accountName }))
  }, [records])
  const recordPersonaOptions = useMemo(() => {
    const map = new Map<string, string>()
    for (const record of records) {
      const personaKey = record.persona_id || record.persona_name
      if (!personaKey) continue
      map.set(personaKey, record.persona_name || personaKey)
    }
    return Array.from(map.entries()).map(([personaId, personaName]) => ({ personaId, personaName }))
  }, [records])
  const filteredRecords = useMemo(
    () =>
      records.filter((record) => {
        if (recordAccountFilter !== "all" && record.account_id !== recordAccountFilter) return false
        const personaKey = record.persona_id || record.persona_name
        if (recordPersonaFilter !== "all" && personaKey !== recordPersonaFilter) return false
        const startedDate = localDateKey(record.started_at)
        if (recordStartDateFilter && startedDate < recordStartDateFilter) return false
        if (recordEndDateFilter && startedDate > recordEndDateFilter) return false
        if (recordStatusFilter === "queued" && !isQueuedRecord(record)) return false
        if (recordStatusFilter !== "all" && recordStatusFilter !== "queued" && record.status !== recordStatusFilter) return false
        return true
      }),
    [recordAccountFilter, recordEndDateFilter, recordPersonaFilter, recordStartDateFilter, recordStatusFilter, records],
  )
  const recordTotalPages = Math.max(1, Math.ceil(filteredRecords.length / recordPageSize))
  const safeRecordPage = Math.min(recordPage, recordTotalPages)
  const pagedRecords = useMemo(() => {
    const start = (safeRecordPage - 1) * recordPageSize
    return filteredRecords.slice(start, start + recordPageSize)
  }, [filteredRecords, recordPageSize, safeRecordPage])
  const recordStartNo = filteredRecords.length === 0 ? 0 : (safeRecordPage - 1) * recordPageSize + 1
  const recordEndNo = Math.min(filteredRecords.length, safeRecordPage * recordPageSize)

  useEffect(() => {
    if (recordPage > recordTotalPages) {
      setRecordPage(recordTotalPages)
    }
  }, [recordPage, recordTotalPages])

  useEffect(() => {
    setRecordPage(1)
  }, [recordAccountFilter, recordEndDateFilter, recordPersonaFilter, recordStartDateFilter, recordStatusFilter])

  const filteredPersonas = useMemo(() => {
    const keyword = personaSearch.trim().toLowerCase()
    if (!keyword) return personas
    return personas.filter((persona) => (persona.name || "").toLowerCase().includes(keyword))
  }, [personaSearch, personas])
  const personaPageSize = 10
  const personaTotalPages = Math.max(1, Math.ceil(filteredPersonas.length / personaPageSize))
  const safePersonaPage = Math.min(personaPage, personaTotalPages)
  const pagedPersonas = useMemo(() => {
    const start = (safePersonaPage - 1) * personaPageSize
    return filteredPersonas.slice(start, start + personaPageSize)
  }, [filteredPersonas, safePersonaPage])
  const personaStartNo = filteredPersonas.length === 0 ? 0 : (safePersonaPage - 1) * personaPageSize + 1
  const personaEndNo = Math.min(filteredPersonas.length, safePersonaPage * personaPageSize)

  useEffect(() => {
    if (personaPage > personaTotalPages) {
      setPersonaPage(personaTotalPages)
    }
  }, [personaPage, personaTotalPages])

  useEffect(() => {
    setPersonaPage(1)
  }, [personaSearch])

  const boundPersonaIds = useMemo(() => new Set(bindings.map((item) => item.persona_id)), [bindings])
  const personaBindingCounts = useMemo(
    () =>
      bindings.reduce<Record<string, number>>((counts, binding) => {
        counts[binding.persona_id] = (counts[binding.persona_id] || 0) + 1
        return counts
      }, {}),
    [bindings],
  )
  const bindingByAccountId = useMemo(() => {
    const map = new Map<string, Binding>()
    for (const binding of bindings) {
      map.set(binding.account_id, binding)
    }
    return map
  }, [bindings])
  const unboundAccounts = useMemo(
    () => accounts.filter((account) => !bindingByAccountId.has(account.account_id)),
    [accounts, bindingByAccountId],
  )
  const filteredUnboundAccounts = useMemo(() => {
    const keyword = bindingAccountSearch.trim().toLowerCase()
    if (!keyword) return unboundAccounts
    return unboundAccounts.filter((account) =>
      [account.name, account.note].some((value) => String(value || "").toLowerCase().includes(keyword)),
    )
  }, [bindingAccountSearch, unboundAccounts])

  const groupedUnboundAccounts = useMemo(() => {
    const map: Record<string, WarmupAccount[]> = {}
    for (const acc of filteredUnboundAccounts) {
      const p = acc.platform || "other"
      if (!map[p]) map[p] = []
      map[p].push(acc)
    }
    return Object.entries(map).sort(([a], [b]) => a.localeCompare(b))
  }, [filteredUnboundAccounts])

  const filteredStartBindings = useMemo(() => {
    const keyword = startBindingSearch.trim().toLowerCase()
    if (!keyword) return bindings

    return bindings.filter((binding) =>
      [
        binding.account?.name,
        binding.account_name,
        binding.account?.user_id,
        binding.account_id,
        binding.account?.note,
      ].some((value) => String(value || "").toLowerCase().includes(keyword)),
    )
  }, [bindings, startBindingSearch])

  const groupedStartBindings = useMemo(() => {
    const map: Record<string, Binding[]> = {}
    for (const b of filteredStartBindings) {
      const p = b.platform || "other"
      if (!map[p]) map[p] = []
      map[p].push(b)
    }
    return Object.entries(map).sort(([a], [b]) => a.localeCompare(b))
  }, [filteredStartBindings])
  const bindingPageSize = 10
  const bindingTotalPages = Math.max(1, Math.ceil(bindings.length / bindingPageSize))
  const safeBindingPage = Math.min(bindingPage, bindingTotalPages)
  const pagedBindings = useMemo(() => {
    const start = (safeBindingPage - 1) * bindingPageSize
    return bindings.slice(start, start + bindingPageSize)
  }, [bindings, safeBindingPage])
  const bindingStartNo = bindings.length === 0 ? 0 : (safeBindingPage - 1) * bindingPageSize + 1
  const bindingEndNo = Math.min(bindings.length, safeBindingPage * bindingPageSize)

  useEffect(() => {
    if (bindingPage > bindingTotalPages) {
      setBindingPage(bindingTotalPages)
    }
  }, [bindingPage, bindingTotalPages])

  const dashboard = useMemo(() => {
    const todayPrefix = localDateKey()
    const todayRecords = records.filter((record) => localDateKey(record.started_at) === todayPrefix)
    const actionTotals = records.reduce(
      (totals, record) => {
        totals.view += record.action_counts?.view ?? 0
        totals.like += record.action_counts?.like ?? 0
        totals.favorite += record.action_counts?.favorite ?? 0
        totals.comment += record.action_counts?.comment ?? 0
        totals.follow += record.action_counts?.follow ?? 0
        return totals
      },
      { view: 0, like: 0, favorite: 0, comment: 0, follow: 0 },
    )
    const finished = records.filter((record) => record.status === "finished").length
    const failed = records.filter((record) => record.status === "failed").length
    const running = records.filter((record) => record.status === "running" && !isQueuedRecord(record)).length
    const completionRate = records.length > 0 ? Math.round((finished / records.length) * 100) : 0
    return {
      todayRecords,
      actionTotals,
      finished,
      failed,
      running,
      completionRate,
      activeBindings: bindings.filter((binding) => binding.enabled).length,
      douyinBindings: bindings.filter((binding) => binding.platform === "douyin").length,
      xhsBindings: bindings.filter((binding) => binding.platform === "xiaohongshu").length,
      kuaishouBindings: bindings.filter((binding) => binding.platform === "kuaishou").length,
      tiktokBindings: bindings.filter((binding) => binding.platform === "tiktok").length,
      instagramBindings: bindings.filter((binding) => binding.platform === "instagram").length,
      recentRecords: records.slice(0, 5),
    }
  }, [bindings, records])

  const toggleStartBinding = (binding: Binding, checked: boolean) => {
    if (runningAccountIds.has(binding.account_id)) return
    setSelectedStartBindingIds((current) => {
      const next = checked ? Array.from(new Set([...current, binding.id])) : current.filter((id) => id !== binding.id)
      setStartBinding(next[0] || "")
      return next
    })
  }

  const resetPersonaForm = () => {
    setForm({ ...defaultForm })
    setStageRules({
      douyin_1_3: cloneDefaultStageRule(),
      douyin_4_7: cloneDefaultStageRule(),
      xiaohongshu_1_3: cloneDefaultStageRule(),
      xiaohongshu_4_7: cloneDefaultStageRule(),
      kuaishou_1_3: cloneDefaultStageRule(),
      kuaishou_4_7: cloneDefaultStageRule(),
      tiktok_1_3: cloneDefaultStageRule("tiktok_1_3"),
      tiktok_4_7: cloneDefaultStageRule("tiktok_4_7"),
      instagram_1_3: cloneDefaultStageRule("instagram_1_3"),
      instagram_4_7: cloneDefaultStageRule("instagram_4_7"),
    })
  }

  const openCreatePersona = () => {
    setEditingPersona(null)
    resetPersonaForm()
    setPersonaDialogOpen(true)
  }

  const openEditPersona = (persona: Persona) => {
    setEditingPersona(persona)
    setForm(personaToForm(persona))
    setStageRules(personaToStageRules(persona))
    setDetailPersona(null)
    setPersonaDialogOpen(true)
  }

  const buildPersonaPayload = (activeStage: WarmupStage = "1_3") => {
    const primaryRule = buildStageRule(stageRules.douyin_1_3)
    const ruleSets = Object.fromEntries(stageRuleLabels.map((stage) => [stage.key, buildStageRule(stageRules[stage.key])]))
    return {
      name: form.name,
      positioning: form.positioning,
      description: form.description,
      status: form.status,
      sort_order: Number(form.sort_order) || 0,
      business_unit: form.business_unit,
      creator: form.creator,
      remark: form.remark,
      rules: {
        active_stage: activeStage,
        suggestions: primaryRule.suggestions,
        probabilities: primaryRule.probabilities,
        timing: primaryRule.timing,
        boosts: primaryRule.boosts,
        runtime: primaryRule.runtime,
        copy_library: {
          comment_templates: lines(form.comments),
          search_keywords: lines(form.keywords),
          blocked_keywords: lines(form.blocked),
        },
        rule_sets: ruleSets,
      },
    }
  }

  const savePersona = async () => {
    try {
      const activeStage = editingPersona?.rules?.active_stage || "1_3"
      await api(editingPersona ? `personas/${editingPersona.id}` : "personas", {
        method: editingPersona ? "PATCH" : "POST",
        body: JSON.stringify(buildPersonaPayload(activeStage)),
      })
      toast({ title: editingPersona ? "人设已更新" : "人设已保存" })
      setPersonaDialogOpen(false)
      setEditingPersona(null)
      await loadAll()
    } catch (error) {
      toast({
        title: "保存失败",
        description: error instanceof Error ? error.message : String(error),
        variant: "destructive",
      })
    }
  }

  const deletePersona = async (persona: Persona) => {
    const bound = boundPersonaIds.has(persona.id)
    const message = bound
      ? `“${persona.name}”已经关联账号，后端会阻止直接删除。请先确认是否继续尝试删除？`
      : `确定删除人设“${persona.name}”吗？`
    if (
      !(await confirm({
        title: "确认删除人设",
        description: message,
        confirmText: "删除",
        destructive: true,
      }))
    ) {
      return
    }
    try {
      await api(`personas/${persona.id}`, { method: "DELETE" })
      toast({ title: "人设已删除" })
      await loadAll()
    } catch (error) {
      toast({
        title: "删除失败",
        description: error instanceof Error ? error.message : String(error),
        variant: "destructive",
      })
    }
  }

  const createBinding = async () => {
    const selectedAccountIds = bindingAccountIds.filter((accountId) => !bindingByAccountId.has(accountId))
    if (selectedAccountIds.length === 0 || !bindingPersona) {
      toast({ title: "请选择至少一个未关联账号和人设", variant: "destructive" })
      return
    }
    try {
      await Promise.all(
        selectedAccountIds.map((accountId) =>
          api("bindings", {
            method: "POST",
            body: JSON.stringify({ account_id: accountId, persona_id: bindingPersona }),
          }),
        ),
      )
      toast({ title: `已关联 ${selectedAccountIds.length} 个账号` })
      setBindingAccountIds([])
      await loadAll()
    } catch (error) {
      toast({
        title: "关联失败",
        description: error instanceof Error ? error.message : String(error),
        variant: "destructive",
      })
    }
  }

  const deleteBinding = async (bindingId: string) => {
    try {
      await api(`bindings/${bindingId}`, { method: "DELETE" })
      toast({ title: "关联已删除" })
      await loadAll()
    } catch (error) {
      toast({
        title: "删除失败",
        description: error instanceof Error ? error.message : String(error),
        variant: "destructive",
      })
    }
  }

  const startRecord = async () => {
    const bindingIds = selectedStartBindingIds.filter((id) => {
      const binding = bindings.find((item) => item.id === id)
      return binding && !runningAccountIds.has(binding.account_id)
    })
    if (bindingIds.length === 0) {
      toast({ title: "请选择至少一个未运行的账号关联", variant: "destructive" })
      return
    }
    try {
      const res = await api<{ data: { created: WarmupRecord[]; skipped: Array<{ reason: string }> } }>("records/start-batch", {
        method: "POST",
        body: JSON.stringify({
          binding_ids: bindingIds,
          auto_run: true,
        }),
      })
      const createdCount = res.data?.created?.length || 0
      const skipped = res.data?.skipped ?? []
      const skippedReasons = Array.from(new Set(
        skipped
          .map((item) => (typeof item?.reason === "string" ? item.reason.trim() : ""))
          .filter(Boolean),
      ))
      toast({
        title: `已启动 ${createdCount} 个账号`,
        description: skipped.length
          ? `${skipped.length} 个账号已跳过：${skippedReasons.length ? skippedReasons.join("；") : "原因未知"}`
          : "系统会分别打开账号浏览器态并行辅助操作。",
      })
      await loadAll()
    } catch (error) {
      toast({
        title: "创建任务失败",
        description: error instanceof Error ? error.message : String(error),
        variant: "destructive",
      })
    }
  }

  const runRecord = async (recordId: string) => {
    try {
      await api(`records/${recordId}/run`, { method: "POST" })
      toast({ title: "自动辅助已启动" })
      await loadAll()
    } catch (error) {
      toast({
        title: "启动失败",
        description: error instanceof Error ? error.message : String(error),
        variant: "destructive",
      })
    }
  }

  const cancelRecord = async (recordId: string) => {
    try {
      await api(`records/${recordId}/cancel`, { method: "POST" })
      toast({ title: "已发送停止指令" })
      await loadAll()
    } catch (error) {
      await refreshRecords()
      toast({
        title: "停止失败",
        description: error instanceof Error ? error.message : String(error),
        variant: "destructive",
      })
    }
  }

  const cancelAllRecords = async () => {
    if (activeWarmupCount === 0) {
      toast({ title: "当前没有运行中的养号任务" })
      return
    }
    if (
      !(await confirm({
        title: "确认停止全部养号操作",
        description: `将停止 ${activeWarmupCount} 个运行中或排队中的养号任务，历史已完成记录不会删除。`,
        confirmText: "停止全部",
        destructive: true,
      }))
    ) {
      return
    }
    setStopAllBusy(true)
    try {
      const result = await api<{ data?: { cancelled_count?: number } }>("records/cancel-all", { method: "POST" })
      toast({ title: `已停止 ${result.data?.cancelled_count ?? activeWarmupCount} 个养号任务` })
      await loadAll()
    } catch (error) {
      toast({
        title: "停止全部养号失败",
        description: error instanceof Error ? error.message : String(error),
        variant: "destructive",
      })
    } finally {
      setStopAllBusy(false)
    }
  }

  const deleteRecord = async (recordId: string) => {
    if (
      !(await confirm({
        title: "确认删除养号记录",
        description: "确定删除这条养号记录吗？删除后将无法在列表中继续查看该记录。",
        confirmText: "删除",
        destructive: true,
      }))
    ) {
      return
    }
    try {
      await api(`records/${recordId}`, { method: "DELETE" })
      toast({ title: "养号记录已删除" })
      await loadAll()
    } catch (error) {
      toast({
        title: "删除失败",
        description: error instanceof Error ? error.message : String(error),
        variant: "destructive",
      })
    }
  }

  const updateStageRule = (stageKey: StageRuleKey, updates: Partial<StageRuleForm>) => {
    setStageRules((current) => ({
      ...current,
      [stageKey]: {
        ...current[stageKey],
        ...updates,
      },
    }))
  }

  return (
    <div className="space-y-6 px-4 py-4 md:px-6 md:py-6">
      <Dialog open={Boolean(detailRecord)} onOpenChange={(open) => !open && setDetailRecord(null)}>
        <DialogContent className="max-h-[82vh] max-w-2xl overflow-y-auto" onInteractOutside={(event) => event.preventDefault()}>
          <DialogHeader>
            <DialogTitle>执行结果详情</DialogTitle>
            <DialogDescription>
              {detailRecord
                ? `${platformLabel(detailRecord.platform)} / ${detailRecord.account_name || "-"} / ${detailRecord.persona_name || "-"}`
                : "查看本次养号任务的完整执行结果。"}
            </DialogDescription>
          </DialogHeader>
          {detailRecord && (
            <div className="space-y-4">
              <div className="grid gap-2 text-sm text-white/60 sm:grid-cols-2">
                <div>开始时间：{formatDateTime(detailRecord.started_at)}</div>
                <div>结束时间：{detailRecord.finished_at ? formatDateTime(detailRecord.finished_at) : "-"}</div>
                <div className="flex items-center gap-2">
                  状态：
                  <Badge className={getRecordStatusClass(detailRecord)}>
                    {getRecordStatusLabel(detailRecord)}
                  </Badge>
                </div>
                <div>计划时长：{detailRecord.planned_minutes} 分钟</div>
              </div>
              <div className="rounded-lg border border-white/10 bg-white/[0.03] p-3 text-xs text-white/45">
                浏览 {detailRecord.action_counts?.view ?? 0} / 赞 {detailRecord.action_counts?.like ?? 0} / 藏{" "}
                {detailRecord.action_counts?.favorite ?? 0} / 评 {detailRecord.action_counts?.comment ?? 0} / 关{" "}
                {detailRecord.action_counts?.follow ?? 0}
                {detailRecord.platform === "instagram" && ` / 浏览评论区 ${detailRecord.action_counts?.browse_comment ?? 0}`}
              </div>
              <pre className="whitespace-pre-wrap break-words rounded-lg border border-white/10 bg-black/40 p-4 text-sm leading-6 text-white/80">
                {getRecordDisplayNote(detailRecord)}
              </pre>
            </div>
          )}
          <DialogFooter>
            <Button variant="outline" onClick={() => setDetailRecord(null)}>
              关闭
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <PageHeader
        title={pageCopy.title}
        description={pageCopy.description}
        actions={
          <Button onClick={loadAll} variant="outline" className="gap-2" disabled={loading}>
            <RefreshCw className={cn("h-4 w-4", loading && "animate-spin")} />
            刷新
          </Button>
        }
      />

      {activeSection === "overview" && (
        <div className="space-y-4">
          <div className="grid gap-4 md:grid-cols-4">
            <StatCard icon={UserRoundCog} label="人设数量" value={summary?.personas ?? 0} />
            <StatCard icon={Link2} label="有效账号关联" value={dashboard.activeBindings} />
            <StatCard icon={ListChecks} label="今日任务" value={dashboard.todayRecords.length} />
            <StatCard icon={ShieldCheck} label="完成率" value={`${dashboard.completionRate}%`} />
          </div>

          <Card className="border-white/10 bg-black/40">
            <CardHeader>
              <CardTitle>累计动作</CardTitle>
              <CardDescription>来自全部养号记录的动作计数</CardDescription>
            </CardHeader>
            <CardContent className="grid gap-3 sm:grid-cols-2 lg:grid-cols-5">
              <ActionTotalItem icon={Eye} label="浏览" value={dashboard.actionTotals.view} tone="slate" />
              <ActionTotalItem icon={Heart} label="点赞" value={dashboard.actionTotals.like} tone="pink" />
              <ActionTotalItem icon={Bookmark} label="收藏" value={dashboard.actionTotals.favorite} tone="amber" />
              <ActionTotalItem icon={MessageCircle} label="评论" value={dashboard.actionTotals.comment} tone="cyan" />
              <ActionTotalItem icon={UserPlus} label="关注" value={dashboard.actionTotals.follow} tone="emerald" />
            </CardContent>
          </Card>

          <Card className="border-amber-500/20 bg-amber-500/5">
            <CardContent className="flex items-start gap-3 py-4 text-sm text-amber-100/85">
              <ShieldCheck className="mt-0.5 h-5 w-5 shrink-0 text-amber-300" />
              <div>
                当前功能用于无障碍辅助操作：在用户授权并启动任务后，系统会按配置辅助完成搜索、浏览、点赞、收藏、评论、关注等网页操作，并保留操作记录。
              </div>
            </CardContent>
          </Card>

          <div className="grid gap-4 xl:grid-cols-[1.2fr_0.8fr]">
            <Card className="border-white/10 bg-black/40">
              <CardHeader>
                <CardTitle>任务状态</CardTitle>
                <CardDescription>按最近记录统计当前执行健康度</CardDescription>
              </CardHeader>
              <CardContent className="grid gap-3 md:grid-cols-3">
                <MetricBlock label="运行中" value={dashboard.running} tone="blue" />
                <MetricBlock label="已完成" value={dashboard.finished} tone="green" />
                <MetricBlock label="失败" value={dashboard.failed} tone="red" />
              </CardContent>
              <CardContent className="border-t border-white/10 pt-3 text-sm text-white/55">
                养号浏览器队列：{summary?.warmup_active ?? dashboard.running}/{summary?.warmup_concurrency ?? 5} 个运行中，
                等待 {summary?.warmup_queued ?? records.filter((record) => isQueuedRecord(record)).length} 个
                {summary?.recommended_concurrency ? (
                  <span className="ml-2 text-white/40">
                    （本机建议并发 {summary.recommended_concurrency}，超过会排队）
                  </span>
                ) : null}
              </CardContent>
            </Card>

            <Card className="border-white/10 bg-black/40">
              <CardHeader>
                <CardTitle>平台覆盖</CardTitle>
                <CardDescription>当前已接入养号账号来源</CardDescription>
              </CardHeader>
              <CardContent className="space-y-3 text-sm">
                <RuleRow label="抖音账号">{dashboard.douyinBindings} 个关联</RuleRow>
                <RuleRow label="小红书账号">{dashboard.xhsBindings} 个关联</RuleRow>
                <RuleRow label="快手账号">{dashboard.kuaishouBindings} 个关联</RuleRow>
                <RuleRow label="TikTok账号">{dashboard.tiktokBindings} 个关联</RuleRow>
                <RuleRow label="Instagram 账号">{dashboard.instagramBindings} 个关联</RuleRow>
              </CardContent>
            </Card>
          </div>

          <div className="grid gap-4">
            <Card className="border-white/10 bg-black/40">
              <CardHeader>
                <CardTitle>最近任务</CardTitle>
                <CardDescription>快速查看最近 5 条执行结果</CardDescription>
              </CardHeader>
              <CardContent className="space-y-3">
                {dashboard.recentRecords.map((record) => (
                  <div key={record.id} className="flex items-center justify-between gap-3 rounded-lg border border-white/10 bg-white/[0.03] p-3">
                    <div className="min-w-0">
                      <div className="truncate text-sm font-medium text-white">{record.account_name || record.account_id}</div>
                      <div className="truncate text-xs text-white/45">
                        {platformLabel(record.platform)} · {record.keyword || "默认关键词"} · {formatDateTime(record.started_at)}
                      </div>
                      <div className="truncate text-xs text-white/35">{getRecordDisplayNote(record)}</div>
                    </div>
                    <Badge
                      className={getRecordStatusClass(record)}
                    >
                      {getRecordStatusLabel(record)}
                    </Badge>
                  </div>
                ))}
                {dashboard.recentRecords.length === 0 && <div className="py-8 text-center text-sm text-white/45">暂无养号记录</div>}
              </CardContent>
            </Card>
          </div>
        </div>
      )}

      {activeSection !== "overview" && (
        <Tabs value={activeContentTab} className="space-y-4">

        <TabsContent value="personas">
          <div className="space-y-4">
            <Card className="border-white/10 bg-black/40">
              <CardHeader className="flex flex-col gap-3 md:flex-row md:items-center md:justify-between">
                <div>
                  <CardTitle>人设列表</CardTitle>
                  <CardDescription>列表只展示核心信息，完整话术、关键词和规则在详情中查看</CardDescription>
                </div>
                <Button onClick={openCreatePersona} className="gap-2">
                  <Sparkles className="h-4 w-4" />
                  增加人设
                </Button>
              </CardHeader>
              <CardContent className="space-y-4">
                <div className="flex flex-col gap-3 rounded-lg border border-white/10 bg-white/[0.03] p-3 md:flex-row md:items-end md:justify-between">
                  <Field label="按人设名称搜索">
                    <Input
                      value={personaSearch}
                      onChange={(event) => setPersonaSearch(event.target.value)}
                      placeholder="输入人设名称"
                      className="min-w-[280px] border-white/10 bg-black/30"
                    />
                  </Field>
                  <div className="text-sm text-white/45">
                    当前显示 {filteredPersonas.length} / {personas.length} 条人设
                  </div>
                </div>
                <Table>
                  <TableHeader>
                    <TableRow>
                      <TableHead>人设名称</TableHead>
                      <TableHead>定位</TableHead>
                      <TableHead>状态</TableHead>
                      <TableHead>当前策略</TableHead>
                      <TableHead>关联账号</TableHead>
                      <TableHead>更新时间</TableHead>
                      <TableHead className="text-right">操作</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {pagedPersonas.map((persona) => {
                      return (
                        <TableRow key={persona.id}>
                          <TableCell className="min-w-[180px]">
                            <div className="font-medium text-white">{persona.name}</div>
                          </TableCell>
                          <TableCell className="max-w-[420px]">
                            <div className="truncate text-white/75">{persona.positioning || "-"}</div>
                            <div className="mt-1 truncate text-xs text-white/45">{persona.description || "暂无描述"}</div>
                          </TableCell>
                          <TableCell>
                            <Badge className={persona.status === "disabled" ? "bg-zinc-500/15 text-zinc-300" : "bg-emerald-500/15 text-emerald-300"}>
                              {persona.status === "disabled" ? "停用" : "正常"}
                            </Badge>
                          </TableCell>
                          <TableCell>
                            <Badge className="bg-blue-500/15 text-blue-200">全自动</Badge>
                            <div className="mt-1 text-xs text-white/40">按账号养号记录自动切换</div>
                          </TableCell>
                          <TableCell>
                            <Badge variant="outline" className="border-sky-400/20 text-sky-200">
                              {personaBindingCounts[persona.id] || 0} 个
                            </Badge>
                          </TableCell>
                          <TableCell className="text-white/55">{formatDateTime(persona.updated_at)}</TableCell>
                          <TableCell className="text-right">
                            <div className="flex justify-end gap-2">
                              <Button variant="outline" size="sm" onClick={() => setDetailPersona(persona)}>
                                查看详情
                              </Button>
                              <Button variant="outline" size="sm" onClick={() => openEditPersona(persona)}>
                                编辑
                              </Button>
                              <Button variant="ghost" size="sm" className="text-red-300 hover:text-red-200" onClick={() => deletePersona(persona)}>
                                <Trash2 className="h-4 w-4" />
                              </Button>
                            </div>
                          </TableCell>
                        </TableRow>
                      )
                    })}
                    {filteredPersonas.length === 0 && (
                      <TableRow>
                        <TableCell colSpan={7} className="py-10 text-center text-white/45">
                          {personas.length === 0 ? "暂无人设，请点击右上角增加人设" : "没有匹配的人设"}
                        </TableCell>
                      </TableRow>
                    )}
                  </TableBody>
                </Table>
                {filteredPersonas.length > 0 && (
                  <div className="flex flex-col gap-3 border-t border-white/10 pt-4 text-sm text-white/55 md:flex-row md:items-center md:justify-between">
                    <div>
                      共 {filteredPersonas.length} 条，显示第 {personaStartNo}-{personaEndNo} 条，第 {safePersonaPage} / {personaTotalPages} 页
                    </div>
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="text-white/45">每页 10 条</span>
                      <Button
                        variant="outline"
                        size="sm"
                        className="gap-1"
                        disabled={safePersonaPage <= 1}
                        onClick={() => setPersonaPage((page) => Math.max(1, page - 1))}
                      >
                        <ChevronLeft className="h-4 w-4" />
                        上一页
                      </Button>
                      <Button
                        variant="outline"
                        size="sm"
                        className="gap-1"
                        disabled={safePersonaPage >= personaTotalPages}
                        onClick={() => setPersonaPage((page) => Math.min(personaTotalPages, page + 1))}
                      >
                        下一页
                        <ChevronRight className="h-4 w-4" />
                      </Button>
                    </div>
                  </div>
                )}
              </CardContent>
            </Card>

            <Dialog open={personaDialogOpen} onOpenChange={setPersonaDialogOpen}>
              <DialogContent className="max-h-[90vh] max-w-5xl overflow-y-auto" onInteractOutside={(event) => event.preventDefault()}>
                <DialogHeader>
                  <DialogTitle>{editingPersona ? "编辑人设" : "增加人设"}</DialogTitle>
                  <DialogDescription>{editingPersona ? "修改后会覆盖当前人设配置，已关联账号会继续使用这套规则。" : "填写基础信息、文案库和各平台的阶段规则。"}</DialogDescription>
                </DialogHeader>
                <PersonaFormFields form={form} setForm={setForm} stageRules={stageRules} updateStageRule={updateStageRule} />
                <DialogFooter>
                  <Button variant="outline" onClick={() => setPersonaDialogOpen(false)}>
                    取消
                  </Button>
                  <Button onClick={savePersona} className="gap-2">
                    <Sparkles className="h-4 w-4" />
                    保存
                  </Button>
                </DialogFooter>
              </DialogContent>
            </Dialog>

            <Dialog open={Boolean(detailPersona)} onOpenChange={(open) => !open && setDetailPersona(null)}>
              <DialogContent className="max-h-[90vh] max-w-5xl overflow-y-auto" onInteractOutside={(event) => event.preventDefault()}>
                <DialogHeader>
                  <DialogTitle>{detailPersona?.name || "人设详情"}</DialogTitle>
                  <DialogDescription>完整查看人设基础信息、话术库、关键词和全部平台阶段规则。</DialogDescription>
                </DialogHeader>
                {detailPersona && <PersonaDetail persona={detailPersona} />}
                <DialogFooter>
                  <Button variant="outline" onClick={() => setDetailPersona(null)}>
                    关闭
                  </Button>
                  {detailPersona && <Button onClick={() => openEditPersona(detailPersona)}>编辑</Button>}
                </DialogFooter>
              </DialogContent>
            </Dialog>
          </div>
        </TabsContent>

        <TabsContent value="bindings">
          <div className="grid gap-4 lg:grid-cols-[420px_1fr]">
            <Card className="border-white/10 bg-black/40">
              <CardHeader>
                <CardTitle>关联账号与人设</CardTitle>
                <CardDescription>可一次选择多个未关联账号绑定到同一人设；已关联账号不可重复选择</CardDescription>
              </CardHeader>
              <CardContent className="space-y-4">
                <Field label="账号">
                  <div className="rounded-md border border-white/10 bg-white/[0.03]">
                    <div className="flex items-center justify-between border-b border-white/10 px-3 py-2 text-xs text-white/55">
                      <span>
                        已选择 {bindingAccountIds.length} / {unboundAccounts.length} 个未关联账号
                      </span>
                      <div className="flex items-center gap-2">
                        <Button
                          type="button"
                          variant="ghost"
                          size="sm"
                          className="h-7 px-2 text-xs"
                          onClick={() => setBindingAccountIds(unboundAccounts.map((account) => account.account_id))}
                        >
                          全选未关联
                        </Button>
                        <Button
                          type="button"
                          variant="ghost"
                          size="sm"
                          className="h-7 px-2 text-xs"
                          onClick={() => setBindingAccountIds([])}
                        >
                          清空
                        </Button>
                      </div>
                    </div>
                    <div className="border-b border-white/10 p-2">
                      <div className="relative">
                        <Search className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-white/35" />
                        <Input
                          value={bindingAccountSearch}
                          onChange={(event) => setBindingAccountSearch(event.target.value)}
                          placeholder="搜索账号名称或备注"
                          className="h-9 pl-9"
                          aria-label="搜索关联账号"
                        />
                      </div>
                    </div>
                    <div className="max-h-64 divide-y divide-white/10 overflow-auto">
                      {groupedUnboundAccounts.map(([platform, accs]) => (
                        <div key={platform}>
                          <div className="sticky top-0 bg-black/60 px-3 py-1.5 text-xs font-medium text-white/50">
                            {platformLabel(platform)}
                          </div>
                          {accs.map((account) => {
                            const existingBinding = bindingByAccountId.get(account.account_id)
                            const checked = bindingAccountIds.includes(account.account_id)
                            return (
                              <label
                                key={account.account_id}
                                className={cn(
                                  "flex cursor-pointer items-center gap-3 px-3 py-3 text-sm",
                                  existingBinding && "cursor-not-allowed opacity-50",
                                )}
                              >
                                <Checkbox
                                  checked={checked}
                                  disabled={Boolean(existingBinding)}
                                  onCheckedChange={(value) => {
                                    if (existingBinding) return
                                    setBindingAccountIds((current) =>
                                      value === true
                                        ? Array.from(new Set([...current, account.account_id]))
                                        : current.filter((id) => id !== account.account_id),
                                    )
                                  }}
                                />
                                  <div className="min-w-0 flex-1">
                                    <div className="truncate font-medium text-white">{account.name}</div>
                                    <div className="truncate text-xs text-white/45">{account.user_id || account.account_id}</div>
                                    {account.note && <div className="truncate text-xs text-white/35">备注：{account.note}</div>}
                                  </div>
                                {existingBinding && (
                                  <Badge variant="outline" className="border-white/10 text-white/55">
                                    已关联 {existingBinding.persona_name}
                                  </Badge>
                                )}
                              </label>
                            )
                          })}
                        </div>
                      ))}
                      {unboundAccounts.length === 0 && <div className="px-3 py-8 text-center text-sm text-white/45">暂无可关联账号</div>}
                      {unboundAccounts.length > 0 && filteredUnboundAccounts.length === 0 && (
                        <div className="px-3 py-8 text-center text-sm text-white/45">没有匹配的账号</div>
                      )}
                    </div>
                  </div>
                </Field>
                <Field label="人设">
                  <Select value={bindingPersona} onValueChange={setBindingPersona}>
                    <SelectTrigger>
                      <SelectValue placeholder="选择人设" />
                    </SelectTrigger>
                    <SelectContent>
                      {personas.map((persona) => (
                        <SelectItem key={persona.id} value={persona.id}>
                          {persona.name}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                </Field>
                <Button onClick={createBinding} className="w-full gap-2" disabled={bindingAccountIds.length === 0}>
                  <Link2 className="h-4 w-4" />
                  保存 {bindingAccountIds.length || ""} 个关联
                </Button>
              </CardContent>
            </Card>

            <Card className="border-white/10 bg-black/40">
              <CardHeader>
                <CardTitle>账号关联列表</CardTitle>
                <CardDescription>每个账号仅保留一条人设关联，用于后续生成对应关键词任务</CardDescription>
              </CardHeader>
              <CardContent className="space-y-4">
                <Table>
                  <TableHeader>
                    <TableRow>
                      <TableHead>平台</TableHead>
                      <TableHead>账号</TableHead>
                      <TableHead>账号备注</TableHead>
                      <TableHead>关联人设</TableHead>
                      <TableHead>关键词</TableHead>
                      <TableHead>创建时间</TableHead>
                      <TableHead className="text-right">操作</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {pagedBindings.map((binding) => (
                      <TableRow key={binding.id}>
                        <TableCell>
                          <Badge className={platformBadgeClass(binding.platform)}>
                            {platformLabel(binding.platform)}
                          </Badge>
                        </TableCell>
                        <TableCell className="font-medium text-white">{binding.account?.name || binding.account_name}</TableCell>
                        <TableCell className="max-w-[220px] truncate text-white/60" title={binding.account?.note || ""}>
                          {binding.account?.note || "-"}
                        </TableCell>
                        <TableCell>{binding.persona?.name || binding.persona_name}</TableCell>
                        <TableCell className="max-w-[320px] truncate text-white/60">
                          {firstText(binding.persona?.rules?.copy_library?.search_keywords)}
                        </TableCell>
                        <TableCell>{formatDateTime(binding.created_at)}</TableCell>
                        <TableCell className="text-right">
                          <Button variant="ghost" size="sm" className="text-red-300" onClick={() => deleteBinding(binding.id)}>
                            <Trash2 className="h-4 w-4" />
                          </Button>
                        </TableCell>
                      </TableRow>
                    ))}
                    {bindings.length === 0 && (
                      <TableRow>
                        <TableCell colSpan={7} className="py-10 text-center text-white/45">
                          暂无关联，请先选择账号和人设
                        </TableCell>
                      </TableRow>
                    )}
                  </TableBody>
                </Table>
                {bindings.length > 0 && (
                  <div className="flex flex-col gap-3 border-t border-white/10 pt-4 text-sm text-white/55 md:flex-row md:items-center md:justify-between">
                    <div>
                      共 {bindings.length} 条，显示第 {bindingStartNo}-{bindingEndNo} 条，第 {safeBindingPage} / {bindingTotalPages} 页
                    </div>
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="text-white/45">每页 10 条</span>
                      <Button
                        variant="outline"
                        size="sm"
                        className="gap-1"
                        disabled={safeBindingPage <= 1}
                        onClick={() => setBindingPage((page) => Math.max(1, page - 1))}
                      >
                        <ChevronLeft className="h-4 w-4" />
                        上一页
                      </Button>
                      <Button
                        variant="outline"
                        size="sm"
                        className="gap-1"
                        disabled={safeBindingPage >= bindingTotalPages}
                        onClick={() => setBindingPage((page) => Math.min(bindingTotalPages, page + 1))}
                      >
                        下一页
                        <ChevronRight className="h-4 w-4" />
                      </Button>
                    </div>
                  </div>
                )}
              </CardContent>
            </Card>
          </div>
        </TabsContent>

        <TabsContent value="operate">
          <div className="space-y-4">
            <Card className="border-white/10 bg-black/40">
              <CardHeader>
                <CardTitle>开始自动辅助任务</CardTitle>
                <CardDescription>选择账号后，系统会按人设关键词、阶段时长和账号记录自动匹配策略</CardDescription>
              </CardHeader>
              <CardContent>
                <div className="grid gap-4 xl:grid-cols-[minmax(420px,1fr)_220px_220px] xl:items-end">
                  <Field label="账号关联">
                    <div className="flex min-h-[76px] items-center justify-between gap-3 rounded-md border border-white/10 bg-white/[0.03] px-4 py-3">
                      <div className="min-w-0">
                        <div className="text-sm font-medium text-white">
                          已选择 {selectedStartBindings.length} / {bindings.length} 个账号
                        </div>
                        <div className="mt-1 truncate text-xs text-white/45">
                          {selectedStartBindings.length > 0
                            ? selectedStartBindings.map((binding) => binding.account?.name || binding.account_name).join("、")
                            : "点击按钮选择要执行的账号"}
                        </div>
                      </div>
                      <Button type="button" variant="outline" className="shrink-0" onClick={() => setStartBindingDialogOpen(true)}>
                        选择账号
                      </Button>
                    </div>
                  </Field>
                  <Field label="同时运行账号数">
                    <div className="flex min-h-[76px] items-center gap-2 rounded-md border border-white/10 bg-white/[0.03] px-3 py-3">
                      <Input
                        type="number"
                        min={1}
                        max={20}
                        step={1}
                        value={warmupConcurrencyInput}
                        onFocus={() => { warmupConcurrencyEditing.current = true }}
                        onChange={(event) => setWarmupConcurrencyInput(event.target.value)}
                        aria-label="养号并发数量"
                      />
                      <Button type="button" variant="outline" onClick={() => void saveWarmupConcurrency()} disabled={savingWarmupConcurrency}>
                        {savingWarmupConcurrency ? "保存中..." : "确定"}
                      </Button>
                    </div>
                    {summary?.recommended_concurrency ? (
                      <p className={
                        Number(warmupConcurrencyInput) > summary.recommended_concurrency
                          ? "mt-1 text-xs text-amber-300"
                          : "mt-1 text-xs text-white/40"
                      }>
                        {summary.capacity_note || `本机建议并发 ${summary.recommended_concurrency}`}
                        {Number(warmupConcurrencyInput) > summary.recommended_concurrency
                          ? "；当前设置偏高，超出部分会排队，可能导致机器卡顿"
                          : ""}
                      </p>
                    ) : null}
                    <div className="mt-1 flex flex-wrap items-center gap-2">
                      <Button
                        type="button"
                        variant="outline"
                        className="h-7 px-2 text-xs"
                        disabled={probingCapacity}
                        onClick={async () => {
                          setProbingCapacity(true)
                          try {
                            const res = await api<{ data: { per_account_mb: number; recommended_concurrency: number } }>("capacity-probe", {
                              method: "POST",
                              body: JSON.stringify({ accounts: 3, seconds: 45 }),
                            })
                            toast({
                              title: "本机测速完成",
                              description: `每账号约 ${res.data.per_account_mb}MB，建议并发 ${res.data.recommended_concurrency} 个`,
                            })
                            await refreshRecords()
                          } catch (error) {
                            toast({
                              title: "测速失败",
                              description: error instanceof Error ? error.message : String(error),
                              variant: "destructive",
                            })
                          } finally {
                            setProbingCapacity(false)
                          }
                        }}
                      >
                        {probingCapacity ? "测速中（约 1 分钟）…" : "检测本机能力"}
                      </Button>
                      <span className="text-xs text-white/35">实开 3 个静默浏览器，实测每账号真实占用</span>
                    </div>
                  </Field>
                  <div className="flex flex-col gap-2">
                    <Button onClick={startRecord} className="w-full gap-2">
                      <Play className="h-4 w-4" />
                      批量开始自动辅助
                    </Button>
                    <Button
                      type="button"
                      variant="destructive"
                      className="w-full gap-2"
                      onClick={() => void cancelAllRecords()}
                      disabled={stopAllBusy || activeWarmupCount === 0}
                    >
                      <Square className="h-4 w-4" />
                      {stopAllBusy ? "停止中..." : `停止全部养号${activeWarmupCount > 0 ? `（${activeWarmupCount}）` : ""}`}
                    </Button>
                    {activeWarmupCount === 0 && (
                      <p className="text-center text-xs text-white/50">当前没有运行或排队的养号任务</p>
                    )}
                  </div>
                </div>
                {selectedWarmupRecords.length > 0 && (
                  <div className="mt-4 divide-y divide-white/10 border-t border-white/10">
                    {selectedWarmupRecords.map(record => (
                      <div key={record.id} className="flex items-center justify-between gap-4 py-3">
                        <div className="min-w-0 space-y-1">
                          <div className="flex flex-wrap items-center gap-2 text-sm">
                            <span>{record.account_name || platformLabel(record.platform)}</span>
                            <Badge className={getRecordStatusClass(record)}>{getRecordStatusLabel(record)}</Badge>
                          </div>
                          <p className="break-words text-xs text-white/55">{getRecordDisplayNote(record)}</p>
                        </div>
                        {(record.status === "running" || isQueuedRecord(record)) && (
                          <Button variant="outline" size="sm" className="shrink-0" onClick={() => void cancelRecord(record.id)}>
                            停止该账号
                          </Button>
                        )}
                      </div>
                    ))}
                  </div>
                )}
              </CardContent>
            </Card>

            <Dialog open={startBindingDialogOpen} onOpenChange={setStartBindingDialogOpen}>
              <DialogContent className="max-w-2xl" onInteractOutside={(event) => event.preventDefault()}>
                <DialogHeader>
                  <DialogTitle>选择账号</DialogTitle>
                  <DialogDescription>选择本次要执行自动辅助的账号，运行中的账号不可重复启动。</DialogDescription>
                </DialogHeader>
                <div className="relative">
                  <Search className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-white/40" />
                  <Input
                    value={startBindingSearch}
                    onChange={(event) => setStartBindingSearch(event.target.value)}
                    placeholder="搜索账号名称、账号 ID 或备注"
                    className="pl-9"
                  />
                </div>
                <div className="rounded-md border border-white/10 bg-white/[0.03]">
                  <div className="flex items-center justify-between border-b border-white/10 px-3 py-2 text-xs text-white/55">
                    <span>已选择 {selectedStartBindings.length} / {bindings.length} 个账号</span>
                    <div className="flex items-center gap-2">
                      <Button
                        type="button"
                        variant="ghost"
                        size="sm"
                        className="h-7 px-2 text-xs"
                        onClick={() => {
                          const ids = startableBindings.map((binding) => binding.id)
                          setSelectedStartBindingIds(ids)
                          setStartBinding(ids[0] || "")
                        }}
                      >
                        全选可运行
                      </Button>
                      <Button
                        type="button"
                        variant="ghost"
                        size="sm"
                        className="h-7 px-2 text-xs"
                        onClick={() => {
                          setSelectedStartBindingIds([])
                          setStartBinding("")
                        }}
                      >
                        清空
                      </Button>
                    </div>
                  </div>
                  <div className="max-h-[52vh] divide-y divide-white/10 overflow-auto">
                    {groupedStartBindings.map(([platform, bindingList]) => (
                      <div key={platform}>
                        <div className="sticky top-0 bg-black/60 px-3 py-1.5 text-xs font-medium text-white/50">
                          {platformLabel(platform)}
                        </div>
                        {bindingList.map((binding) => {
                          const running = runningAccountIds.has(binding.account_id)
                          const checked = selectedStartBindingIds.includes(binding.id)
                          return (
                            <label
                              key={binding.id}
                              className={cn(
                                "flex cursor-pointer items-center gap-3 px-3 py-3 text-sm",
                                running && "cursor-not-allowed opacity-50",
                              )}
                            >
                              <Checkbox
                                checked={checked}
                                disabled={running}
                                onCheckedChange={(value) => toggleStartBinding(binding, value === true)}
                              />
                              <div className="min-w-0 flex-1">
                                <div className="truncate font-medium text-white">{binding.account?.name || binding.account_name}</div>
                                <div className="truncate text-xs text-white/45">{binding.persona?.name || binding.persona_name}</div>
                              </div>
                              {running && <Badge className="bg-blue-500/15 text-blue-200">运行中</Badge>}
                            </label>
                          )
                        })}
                      </div>
                    ))}
                    {bindings.length === 0 && (
                      <div className="px-3 py-8 text-center text-sm text-white/45">请先关联账号与人设</div>
                    )}
                    {bindings.length > 0 && filteredStartBindings.length === 0 && (
                      <div className="px-3 py-8 text-center text-sm text-white/45">未找到匹配的账号</div>
                    )}
                  </div>
                </div>
                <DialogFooter>
                  <Button variant="outline" onClick={() => setStartBindingDialogOpen(false)}>
                    取消
                  </Button>
                  <Button onClick={() => setStartBindingDialogOpen(false)}>确定</Button>
                </DialogFooter>
              </DialogContent>
            </Dialog>

            <Card className="border-white/10 bg-black/40">
              <CardHeader>
                <CardTitle>当前规则预览</CardTitle>
                <CardDescription>按已选择账号逐行核对即将执行的人设规则</CardDescription>
              </CardHeader>
              <CardContent>
                <Table>
                  <TableHeader>
                    <TableRow>
                      <TableHead>平台</TableHead>
                      <TableHead>账号</TableHead>
                      <TableHead>人设</TableHead>
                      <TableHead>策略</TableHead>
                      <TableHead>搜索关键词</TableHead>
                      <TableHead>预设评论</TableHead>
                      <TableHead>黑名单</TableHead>
                      <TableHead>辅助动作</TableHead>
                      <TableHead>状态</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {selectedStartBindings.map((binding) => {
                      const persona = binding.persona
                      const running = runningAccountIds.has(binding.account_id)
                      return (
                        <TableRow key={binding.id}>
                          <TableCell>
                            <Badge className={platformBadgeClass(binding.platform)}>
                              {platformLabel(binding.platform)}
                            </Badge>
                          </TableCell>
                          <TableCell className="min-w-[150px]">
                            <div className="font-medium text-white">{binding.account?.name || binding.account_name}</div>
                            <div className="mt-1 text-xs text-white/35">{binding.account?.user_id || binding.account_id}</div>
                          </TableCell>
                          <TableCell className="min-w-[130px] text-white/75">{persona?.name || binding.persona_name}</TableCell>
                          <TableCell>
                            <Badge className="bg-blue-500/15 text-blue-200">全自动</Badge>
                            <div className="mt-1 text-xs text-white/35">按账号记录切换</div>
                          </TableCell>
                          <TableCell className="max-w-[240px] text-white/60">
                            <div className="truncate">{firstText(persona?.rules?.copy_library?.search_keywords)}</div>
                          </TableCell>
                          <TableCell className="max-w-[260px] text-white/60">
                            <div className="truncate">{firstText(persona?.rules?.copy_library?.comment_templates)}</div>
                          </TableCell>
                          <TableCell className="max-w-[220px] text-white/60">
                            <div className="truncate">{firstText(persona?.rules?.copy_library?.blocked_keywords)}</div>
                          </TableCell>
                          <TableCell className="min-w-[220px] text-white/65">浏览、点赞、收藏、评论、关注</TableCell>
                          <TableCell>
                            {running ? (
                              <Badge className="bg-blue-500/15 text-blue-200">运行中</Badge>
                            ) : (
                              <Badge variant="outline" className="border-emerald-400/20 text-emerald-200">
                                可启动
                              </Badge>
                            )}
                          </TableCell>
                        </TableRow>
                      )
                    })}
                    {selectedStartBindings.length === 0 && (
                      <TableRow>
                        <TableCell colSpan={9} className="py-10 text-center text-white/45">
                          请先在上方选择至少一个账号
                        </TableCell>
                      </TableRow>
                    )}
                  </TableBody>
                </Table>
              </CardContent>
            </Card>
          </div>
        </TabsContent>

        <TabsContent value="records">
          <Card className="border-white/10 bg-black/40">
            <CardHeader>
              <CardTitle>养号记录</CardTitle>
              <CardDescription>记录每次自动辅助执行的账号、人设、时间和结果</CardDescription>
            </CardHeader>
            <CardContent className="space-y-4">
              <div className="flex flex-col gap-4 rounded-lg border border-white/10 bg-white/[0.03] p-3">
                <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-[1fr_1fr_1.4fr_1fr]">
                  <Field label="按账号查询">
                    <Select
                      value={recordAccountFilter}
                      onValueChange={(value) => {
                        setRecordAccountFilter(value)
                        setRecordPage(1)
                      }}
                    >
                      <SelectTrigger className="min-w-[220px] border-white/10 bg-black/30">
                        <SelectValue placeholder="选择账号" />
                      </SelectTrigger>
                      <SelectContent>
                        <SelectItem value="all">全部账号</SelectItem>
                        {recordAccountOptions.map((account) => (
                          <SelectItem key={account.accountId} value={account.accountId}>
                            {account.accountName} ({account.accountId})
                          </SelectItem>
                        ))}
                      </SelectContent>
                    </Select>
                  </Field>
                  <Field label="按人设查询">
                    <Select
                      value={recordPersonaFilter}
                      onValueChange={(value) => {
                        setRecordPersonaFilter(value)
                        setRecordPage(1)
                      }}
                    >
                      <SelectTrigger className="min-w-[220px] border-white/10 bg-black/30">
                        <SelectValue placeholder="选择人设" />
                      </SelectTrigger>
                      <SelectContent>
                        <SelectItem value="all">全部人设</SelectItem>
                        {recordPersonaOptions.map((persona) => (
                          <SelectItem key={persona.personaId} value={persona.personaId}>
                            {persona.personaName}
                          </SelectItem>
                        ))}
                      </SelectContent>
                    </Select>
                  </Field>
                  <Field label="按日期段查询">
                    <div className="grid gap-2 sm:grid-cols-2">
                      <Input
                        type="date"
                        value={recordStartDateFilter}
                        onChange={(event) => {
                          setRecordStartDateFilter(event.target.value)
                          setRecordPage(1)
                        }}
                        className="border-white/10 bg-black/30"
                      />
                      <Input
                        type="date"
                        value={recordEndDateFilter}
                        onChange={(event) => {
                          setRecordEndDateFilter(event.target.value)
                          setRecordPage(1)
                        }}
                        className="border-white/10 bg-black/30"
                      />
                    </div>
                  </Field>
                  <Field label="按状态查询">
                    <Select
                      value={recordStatusFilter}
                      onValueChange={(value) => {
                        setRecordStatusFilter(value)
                        setRecordPage(1)
                      }}
                    >
                      <SelectTrigger className="min-w-[180px] border-white/10 bg-black/30">
                        <SelectValue placeholder="选择状态" />
                      </SelectTrigger>
                      <SelectContent>
                        <SelectItem value="all">全部状态</SelectItem>
                        <SelectItem value="queued">排队中</SelectItem>
                        <SelectItem value="running">运行中</SelectItem>
                        <SelectItem value="finished">已完成</SelectItem>
                        <SelectItem value="failed">失败</SelectItem>
                        <SelectItem value="cancelled">已停止</SelectItem>
                        <SelectItem value="skipped">已跳过</SelectItem>
                      </SelectContent>
                    </Select>
                  </Field>
                </div>
                <div className="flex flex-col gap-2 text-sm text-white/45 md:flex-row md:items-center md:justify-between">
                  <span>当前显示 {filteredRecords.length} / {records.length} 条记录</span>
                  {(recordAccountFilter !== "all" ||
                    recordPersonaFilter !== "all" ||
                    recordStartDateFilter ||
                    recordEndDateFilter ||
                    recordStatusFilter !== "all") && (
                    <Button
                      type="button"
                      variant="ghost"
                      size="sm"
                      className="h-8 self-start px-2 text-xs md:self-auto"
                      onClick={() => {
                        setRecordAccountFilter("all")
                        setRecordPersonaFilter("all")
                        setRecordStartDateFilter("")
                        setRecordEndDateFilter("")
                        setRecordStatusFilter("all")
                        setRecordPage(1)
                      }}
                    >
                      清空筛选
                    </Button>
                  )}
                </div>
              </div>
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead>账号</TableHead>
                    <TableHead>人设</TableHead>
                    <TableHead>计划时长</TableHead>
                    <TableHead>开始时间</TableHead>
                    <TableHead>执行结果</TableHead>
                    <TableHead>状态</TableHead>
                    <TableHead className="text-right">操作</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {pagedRecords.map((record) => (
                    <TableRow key={record.id}>
                      <TableCell className="font-medium text-white">{record.account_name}</TableCell>
                      <TableCell>{record.persona_name}</TableCell>
                      <TableCell>{record.planned_minutes} 分钟</TableCell>
                      <TableCell>{formatDateTime(record.started_at)}</TableCell>
                      <TableCell className="max-w-[340px] text-white/65">
                        <div className="flex min-w-0 items-center gap-2">
                          <div className="min-w-0 flex-1 truncate">{getRecordDisplayNote(record)}</div>
                          <Button
                            type="button"
                            variant="ghost"
                            size="sm"
                            className="h-7 shrink-0 px-2 text-xs text-white/60 hover:text-white"
                            onClick={() => setDetailRecord(record)}
                          >
                            查看详情
                          </Button>
                        </div>
                        <div className="mt-1 text-xs text-white/45">
                          浏览 {record.action_counts?.view ?? 0} / 赞 {record.action_counts?.like ?? 0} / 藏{" "}
                          {record.action_counts?.favorite ?? 0} / 评 {record.action_counts?.comment ?? 0} / 关{" "}
                          {record.action_counts?.follow ?? 0}
                          {record.platform === "instagram" && ` / 浏览评论区 ${record.action_counts?.browse_comment ?? 0}`}
                        </div>
                        <div className="mt-1 text-xs text-white/35">
                          {record.finished_at
                            ? `结束于 ${formatDateTime(record.finished_at)} · 耗时 ${formatDuration(record.started_at, record.finished_at)}`
                            : isQueuedRecord(record)
                              ? "任务正在排队中"
                              : "任务仍在执行中"}
                        </div>
                      </TableCell>
                      <TableCell>
                        <Badge
                          className={getRecordStatusClass(record)}
                        >
                          {getRecordStatusLabel(record)}
                        </Badge>
                      </TableCell>
                      <TableCell className="space-x-2 text-right">
                        {(record.status === "running" || isQueuedRecord(record)) && (
                          <Button size="sm" variant="destructive" className="gap-1" onClick={() => cancelRecord(record.id)}>
                            <Trash2 className="h-4 w-4" />
                            停止
                          </Button>
                        )}
                        {record.status !== "running" && !isQueuedRecord(record) && (
                          <Button size="sm" className="gap-1" onClick={() => runRecord(record.id)}>
                            <Play className="h-4 w-4" />
                            再执行
                          </Button>
                        )}
                        <Button size="sm" variant="destructive" className="gap-1" onClick={() => deleteRecord(record.id)}>
                          <Trash2 className="h-4 w-4" />
                          删除
                        </Button>
                      </TableCell>
                    </TableRow>
                  ))}
                  {filteredRecords.length === 0 && (
                    <TableRow>
                      <TableCell colSpan={7} className="py-10 text-center text-white/45">
                        {records.length === 0 ? "暂无养号记录" : "当前筛选条件下暂无养号记录"}
                      </TableCell>
                    </TableRow>
                  )}
                </TableBody>
              </Table>
              {filteredRecords.length > 0 && (
                <div className="mt-4 flex flex-col gap-3 border-t border-white/10 pt-4 text-sm text-white/55 md:flex-row md:items-center md:justify-between">
                  <div>
                    共 {filteredRecords.length} 条，显示第 {recordStartNo}-{recordEndNo} 条，第 {safeRecordPage} / {recordTotalPages} 页
                  </div>
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="text-white/45">每页</span>
                    <Select
                      value={String(recordPageSize)}
                      onValueChange={(value) => {
                        setRecordPageSize(Number(value))
                        setRecordPage(1)
                      }}
                    >
                      <SelectTrigger className="h-9 w-[86px] border-white/10 bg-white/5">
                        <SelectValue />
                      </SelectTrigger>
                      <SelectContent>
                        {recordPageSizeOptions.map((size) => (
                          <SelectItem key={size} value={String(size)}>
                            {size} 条
                          </SelectItem>
                        ))}
                      </SelectContent>
                    </Select>
                    <Button
                      variant="outline"
                      size="sm"
                      className="gap-1"
                      disabled={safeRecordPage <= 1}
                      onClick={() => setRecordPage((page) => Math.max(1, page - 1))}
                    >
                      <ChevronLeft className="h-4 w-4" />
                      上一页
                    </Button>
                    <Button
                      variant="outline"
                      size="sm"
                      className="gap-1"
                      disabled={safeRecordPage >= recordTotalPages}
                      onClick={() => setRecordPage((page) => Math.min(recordTotalPages, page + 1))}
                    >
                      下一页
                      <ChevronRight className="h-4 w-4" />
                    </Button>
                  </div>
                </div>
              )}
            </CardContent>
          </Card>
        </TabsContent>
        </Tabs>
      )}
    </div>
  )
}

export default function AccountWarmupPage() {
  return (
    <Suspense fallback={<div className="px-6 py-6 text-sm text-white/50">加载中...</div>}>
      <AccountWarmupPageContent />
    </Suspense>
  )
}

function Field({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="space-y-2">
      <Label className="text-white/70">{label}</Label>
      {children}
    </div>
  )
}

function PersonaFormFields({
  form,
  setForm,
  stageRules,
  updateStageRule,
}: {
  form: typeof defaultForm
  setForm: (form: typeof defaultForm) => void
  stageRules: Record<StageRuleKey, StageRuleForm>
  updateStageRule: (stageKey: StageRuleKey, updates: Partial<StageRuleForm>) => void
}) {
  return (
    <div className="space-y-4">
      <div className="grid gap-4 md:grid-cols-2">
        <Field label="人设名称">
          <Input value={form.name} onChange={(event) => setForm({ ...form, name: event.target.value })} />
        </Field>
        <Field label="人设定位">
          <Input value={form.positioning} onChange={(event) => setForm({ ...form, positioning: event.target.value })} />
        </Field>
      </div>
      <div className="grid gap-4 md:grid-cols-2">
        <Field label="状态">
          <Select value={form.status} onValueChange={(value) => setForm({ ...form, status: value })}>
            <SelectTrigger>
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value="normal">正常</SelectItem>
              <SelectItem value="disabled">停用</SelectItem>
            </SelectContent>
          </Select>
        </Field>
        <Field label="排序">
          <Input value={form.sort_order} onChange={(event) => setForm({ ...form, sort_order: event.target.value })} inputMode="numeric" />
        </Field>
      </div>
      <Field label="人设描述">
        <Textarea value={form.description} onChange={(event) => setForm({ ...form, description: event.target.value })} rows={3} />
      </Field>
      <Field label="备注">
        <Input value={form.remark} onChange={(event) => setForm({ ...form, remark: event.target.value })} />
      </Field>
      <div className="text-base font-semibold text-white">文案库</div>
      <Field label="预设评论">
        <Textarea value={form.comments} onChange={(event) => setForm({ ...form, comments: event.target.value })} rows={3} />
      </Field>
      <Field label="搜索关键词">
        <Textarea value={form.keywords} onChange={(event) => setForm({ ...form, keywords: event.target.value })} rows={4} />
      </Field>
      <Field label="黑名单关键词">
        <Textarea value={form.blocked} onChange={(event) => setForm({ ...form, blocked: event.target.value })} rows={3} />
      </Field>
      <div className="space-y-5">
        <div className="text-base font-semibold text-white">平台养号策略</div>
        {platformStageRuleGroups.map((platformGroup) => (
          <section key={platformGroup.key} className="space-y-3 rounded-lg border border-white/10 bg-white/[0.025] p-4">
            <div className="flex flex-col gap-2 md:flex-row md:items-center md:justify-between">
              <div>
                <div className="text-sm font-semibold text-white">{platformGroup.title}</div>
                <div className="mt-1 text-xs text-white/45">{platformGroup.description}</div>
              </div>
              <Badge className={platformBadgeClass(platformGroup.key)}>{platformLabel(platformGroup.key)}</Badge>
            </div>
            <div className="grid gap-3 xl:grid-cols-2">
              {platformGroup.stages.map((stage) => (
                <StageRuleEditor
                  key={stage.key}
                  label={stage.label}
                  rule={stageRules[stage.key]}
                  defaultOpen={false}
                  onChange={(updates) => updateStageRule(stage.key, updates)}
                />
              ))}
            </div>
          </section>
        ))}
      </div>
    </div>
  )
}

function PersonaDetail({ persona }: { persona: Persona }) {
  return (
    <div className="space-y-3 text-sm">
      <RuleRow label="基础信息">
        排序 {persona.sort_order ?? 0} / 备注 {persona.remark || "-"}
      </RuleRow>
      <RuleRow label="人设定位">{persona.positioning || "-"}</RuleRow>
      <RuleRow label="人设描述">{persona.description || "-"}</RuleRow>
      <RuleRow label="运行策略">
        <div className="flex flex-wrap items-center gap-2">
          <Badge className="bg-blue-500/15 text-blue-200">全自动</Badge>
          <span className="text-xs text-white/45">开始任务时按账号自己的养号记录自动选择 1-3 天或 4-7 天策略</span>
        </div>
      </RuleRow>
      <RuleRow label="预设评论">{chipList(persona.rules?.copy_library?.comment_templates)}</RuleRow>
      <RuleRow label="搜索关键词">{chipList(persona.rules?.copy_library?.search_keywords)}</RuleRow>
      <RuleRow label="黑名单关键词">{chipList(persona.rules?.copy_library?.blocked_keywords)}</RuleRow>
      {platformStageRuleGroups.map((platformGroup) => (
        <section key={platformGroup.key} className="space-y-2 rounded-lg border border-white/10 bg-white/[0.025] p-3">
          <div className="flex items-center justify-between gap-2">
            <span className="text-sm font-semibold text-white">{platformGroup.title}</span>
            <Badge className={platformBadgeClass(platformGroup.key)}>{platformLabel(platformGroup.key)}</Badge>
          </div>
          <div className="grid gap-2 xl:grid-cols-2">
            {platformGroup.stages.map((stage) => (
              <StageRuleSummary key={stage.key} label={stage.label} rule={persona.rules?.rule_sets?.[stage.key]} />
            ))}
          </div>
        </section>
      ))}
    </div>
  )
}

function StageRuleEditor({
  label,
  rule,
  defaultOpen,
  onChange,
}: {
  label: string
  rule: StageRuleForm
  defaultOpen?: boolean
  onChange: (updates: Partial<StageRuleForm>) => void
}) {
  return (
    <section>
      <details open={defaultOpen} className="rounded-lg border border-white/10 bg-white/[0.03]">
        <summary className="cursor-pointer border-b border-white/10 px-4 py-3 text-sm font-medium text-white/80">
          {label}
        </summary>
        <div className="space-y-5 p-4">
          <div className="grid gap-2 md:grid-cols-2">
            <ToggleCell label="自动点赞" checked={rule.autoLike} onCheckedChange={(autoLike) => onChange({ autoLike })} />
            <ToggleCell label="自动收藏" checked={rule.autoFavorite} onCheckedChange={(autoFavorite) => onChange({ autoFavorite })} />
            <ToggleCell label="自动评论" checked={rule.autoComment} onCheckedChange={(autoComment) => onChange({ autoComment })} />
            <ToggleCell label="自动关注" checked={rule.autoFollow} onCheckedChange={(autoFollow) => onChange({ autoFollow })} />
            <ToggleCell label="仅浏览评论区" checked={rule.browseComment} onCheckedChange={(browseComment) => onChange({ browseComment })} />
            <ToggleCell label="进入直播间" checked={rule.liveVisit} onCheckedChange={(liveVisit) => onChange({ liveVisit })} />
            <ToggleCell label="是否发布" checked={rule.publish} onCheckedChange={(publish) => onChange({ publish })} />
          </div>

          <RuleSection title="互动概率">
            <NumberCell label="点赞概率" value={rule.likeRate} onChange={(likeRate) => onChange({ likeRate })} />
            <NumberCell label="评论概率" value={rule.commentRate} onChange={(commentRate) => onChange({ commentRate })} />
            <NumberCell label="收藏概率" value={rule.favoriteRate} onChange={(favoriteRate) => onChange({ favoriteRate })} />
            <NumberCell label="关注概率" value={rule.followRate} onChange={(followRate) => onChange({ followRate })} />
            <NumberCell label="仅浏览评论区概率" value={rule.browseCommentRate} onChange={(browseCommentRate) => onChange({ browseCommentRate })} />
          </RuleSection>

          <RuleSection title="时间与时长">
            <NumberCell label="单次最小浏览(分)" value={rule.browseMinMinutes} onChange={(browseMinMinutes) => onChange({ browseMinMinutes })} />
            <NumberCell label="单次最大浏览(分)" value={rule.browseMaxMinutes} onChange={(browseMaxMinutes) => onChange({ browseMaxMinutes })} />
            <NumberCell label="视频最小观看(秒)" value={rule.videoMinSeconds} onChange={(videoMinSeconds) => onChange({ videoMinSeconds })} />
            <NumberCell label="视频最大观看(秒)" value={rule.videoMaxSeconds} onChange={(videoMaxSeconds) => onChange({ videoMaxSeconds })} />
            <NumberCell label="直播最小停留(秒)" value={rule.liveMinSeconds} onChange={(liveMinSeconds) => onChange({ liveMinSeconds })} />
            <NumberCell label="直播最大停留(秒)" value={rule.liveMaxSeconds} onChange={(liveMaxSeconds) => onChange({ liveMaxSeconds })} />
            <NumberCell label="可互动最低观看(秒)" value={rule.qualifiedWatchSeconds} onChange={(qualifiedWatchSeconds) => onChange({ qualifiedWatchSeconds })} />
            <NumberCell label="换搜索词最小滑动" value={rule.keywordSwitchMinSwipes} onChange={(keywordSwitchMinSwipes) => onChange({ keywordSwitchMinSwipes })} />
            <NumberCell label="换搜索词最大滑动" value={rule.keywordSwitchMaxSwipes} onChange={(keywordSwitchMaxSwipes) => onChange({ keywordSwitchMaxSwipes })} />
          </RuleSection>

          <RuleSection title="运行时段">
            <NumberCell label="每日最大浏览(分)" value={rule.maxDailyMinutes} onChange={(maxDailyMinutes) => onChange({ maxDailyMinutes })} />
            <TextCell label="允许运行窗口" value={rule.allowedWindows} onChange={(allowedWindows) => onChange({ allowedWindows })} />
            <TextCell label="禁止运行窗口" value={rule.forbiddenWindows} onChange={(forbiddenWindows) => onChange({ forbiddenWindows })} />
            <NumberCell label="最小发布时间" value={rule.publishMinTime} onChange={(publishMinTime) => onChange({ publishMinTime })} />
            <NumberCell label="最大发布时间" value={rule.publishMaxTime} onChange={(publishMaxTime) => onChange({ publishMaxTime })} />
          </RuleSection>
        </div>
      </details>
    </section>
  )
}

function StageRuleSummary({ label, rule }: { label: string; rule?: StageRule }) {
  const suggestions = rule?.suggestions || {}
  const probabilities = rule?.probabilities || {}
  const timing = rule?.timing || {}
  const runtime = rule?.runtime || {}
  const forbiddenWindows = runtime.forbidden_windows?.map((item) => `${item.start}-${item.end}`).join("、") || "-"
  const allowedWindows = runtime.allowed_windows?.map((item) => `${item.start}-${item.end}`).join("、") || "-"

  return (
    <details className="group rounded-lg border border-white/10 bg-black/20">
      <summary className="flex cursor-pointer list-none flex-wrap items-center gap-2 px-3 py-3">
        <Badge variant="outline" className="border-white/10 text-white/60">
          {label}
        </Badge>
        <span className="ml-auto text-xs text-white/35 group-open:hidden">展开</span>
        <span className="ml-auto hidden text-xs text-white/35 group-open:inline">收起</span>
      </summary>
      <div className="space-y-2 border-t border-white/10 p-3">
        <RuleRow label="操作开关">
          点赞 {onOff(suggestions.like)} / 收藏 {onOff(suggestions.favorite)} / 评论 {onOff(suggestions.comment)} / 关注{" "}
          {onOff(suggestions.follow)} / 评论区 {onOff(suggestions.browse_comment)} / 直播间 {onOff(suggestions.live_visit)} / 发布{" "}
          {onOff(suggestions.publish)}
        </RuleRow>
        <RuleRow label="互动概率">
          点赞 {probabilities.like ?? 0} / 评论 {probabilities.comment ?? 0} / 收藏 {probabilities.favorite ?? 0} / 关注{" "}
          {probabilities.follow ?? 0} / 评论区 {probabilities.browse_comment ?? 0}
        </RuleRow>
        <RuleRow label="时间与时长">
          单次 {timing.browse_min_minutes ?? 0}-{timing.browse_max_minutes ?? 0} 分钟；视频 {timing.video_min_seconds ?? 0}-
          {timing.video_max_seconds ?? 0} 秒；直播 {timing.live_min_seconds ?? 0}-{timing.live_max_seconds ?? 0} 秒；换词滑动{" "}
          {timing.keyword_switch_min_swipes ?? 0}-{timing.keyword_switch_max_swipes ?? 0}
        </RuleRow>
        <RuleRow label="运行时段">
          每日最多 {runtime.max_daily_minutes ?? 0} 分钟；允许 {allowedWindows}；禁止 {forbiddenWindows}；发布{" "}
          {runtime.publish_min_time || "-"}-{runtime.publish_max_time || "-"}
        </RuleRow>
      </div>
    </details>
  )
}

function onOff(value?: boolean) {
  return value ? "开" : "关"
}

function RuleSection({ title, children }: { title: string; children: ReactNode }) {
  return (
    <div className="space-y-3">
      <div className="text-base font-semibold text-white">{title}</div>
      <div className="grid gap-2 md:grid-cols-2">{children}</div>
    </div>
  )
}

function ToggleCell({
  label,
  checked,
  onCheckedChange,
}: {
  label: string
  checked: boolean
  onCheckedChange: (checked: boolean) => void
}) {
  return (
    <div className="grid grid-cols-[1fr_auto] items-center gap-3 rounded-lg border border-white/10 bg-black/20 px-3 py-2">
      <span className="text-sm text-white/70">{label}</span>
      <div className="flex items-center gap-2">
        <span className={cn("text-xs", checked ? "text-emerald-300" : "text-white/45")}>{checked ? "开" : "关"}</span>
        <Switch checked={checked} onCheckedChange={onCheckedChange} />
      </div>
    </div>
  )
}

function NumberCell({ label, value, onChange }: { label: string; value: string; onChange: (value: string) => void }) {
  return (
    <div className="grid gap-2 rounded-lg border border-white/10 bg-black/20 p-3 sm:grid-cols-[1fr_140px] sm:items-center">
      <span className="text-sm text-white/70">{label}</span>
      <Input value={value} onChange={(event) => onChange(event.target.value)} className="h-9" />
    </div>
  )
}

function TextCell({ label, value, onChange }: { label: string; value: string; onChange: (value: string) => void }) {
  return (
    <div className="grid gap-2 rounded-lg border border-white/10 bg-black/20 p-3 md:col-span-2">
      <span className="text-sm text-white/70">{label}</span>
      <Textarea value={value} onChange={(event) => onChange(event.target.value)} rows={2} />
    </div>
  )
}

function RuleRow({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="grid gap-2 rounded-lg border border-white/10 bg-black/20 p-3 md:grid-cols-[120px_1fr]">
      <div className="text-white/45">{label}</div>
      <div className="text-white/75">{children}</div>
    </div>
  )
}

function MetricBlock({
  label,
  value,
  tone = "neutral",
}: {
  label: string
  value: string | number
  tone?: "neutral" | "blue" | "green" | "red"
}) {
  return (
    <div
      className={cn(
        "rounded-lg border border-white/10 bg-white/[0.03] p-4",
        tone === "blue" && "border-blue-400/20 bg-blue-500/5",
        tone === "green" && "border-emerald-400/20 bg-emerald-500/5",
        tone === "red" && "border-red-400/20 bg-red-500/5",
      )}
    >
      <div className="text-xs text-white/45">{label}</div>
      <div className="mt-2 text-2xl font-semibold text-white">{value}</div>
    </div>
  )
}

function ActionTotalItem({
  icon: Icon,
  label,
  value,
  tone,
}: {
  icon: LucideIcon
  label: string
  value: string | number
  tone: "slate" | "pink" | "amber" | "cyan" | "emerald"
}) {
  const toneClass = {
    slate: "border-white/10 bg-white/[0.04] text-white/75",
    pink: "border-pink-400/15 bg-pink-500/5 text-pink-200",
    amber: "border-amber-400/15 bg-amber-500/5 text-amber-200",
    cyan: "border-cyan-400/15 bg-cyan-500/5 text-cyan-200",
    emerald: "border-emerald-400/15 bg-emerald-500/5 text-emerald-200",
  }[tone]

  return (
    <div className={cn("min-w-0 rounded-lg border p-3", toneClass)}>
      <div className="flex items-center gap-2 text-xs text-white/50">
        <Icon className="h-3.5 w-3.5 shrink-0" />
        <span className="truncate">{label}</span>
      </div>
      <div className="mt-2 truncate text-2xl font-semibold leading-none text-white tabular-nums">{value}</div>
    </div>
  )
}

function StatCard({ icon: Icon, label, value }: { icon: LucideIcon; label: string; value: string | number }) {
  return (
    <Card className="border-white/10 bg-black/40">
      <CardContent className="flex items-center gap-3 p-5">
        <div className="flex h-10 w-10 items-center justify-center rounded-lg border border-white/10 bg-white/5">
          <Icon className="h-5 w-5 text-white/75" />
        </div>
        <div>
          <div className="text-xs text-white/45">{label}</div>
          <div className="text-xl font-semibold text-white">{value}</div>
        </div>
      </CardContent>
    </Card>
  )
}
