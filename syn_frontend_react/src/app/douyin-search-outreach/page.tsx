"use client"

import { useCallback, useEffect, useMemo, useState } from "react"
import { ExternalLink, Play, Plus, RefreshCw, Search, Square, Trash2 } from "lucide-react"

import { PageHeader } from "@/components/layout/page-scaffold"
import { OutreachScheduleControls, OutreachScheduleInfo, outreachTaskStatus, type OutreachSchedule } from "@/components/outreach-schedule-controls"
import {
  createEmptyDouyinCommentTemplate,
  DouyinCommentImagePreview,
  DouyinCommentTemplateEditor,
  type DouyinCommentTemplateDraft,
} from "@/components/douyin-comment-template-editor"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Checkbox } from "@/components/ui/checkbox"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetFooter,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet"
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs"
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table"
import { Textarea } from "@/components/ui/textarea"
import { useToast } from "@/components/ui/use-toast"

type Account = { account_id?: string; id?: string; name?: string; original_name?: string; user_id?: string; platform?: string }
type Task = OutreachSchedule & {
  id: number
  name: string
  account_id: string
  keywords: string[]
  comment_templates: string[]
  comment_template_items?: Array<{ text: string; image_paths: string[] }>
  max_videos_per_keyword: number
  send_count_per_run: number
  daily_send_limit: number
  daily_sent_count: number
  daily_remaining: number
  status: string
  last_error?: string | null
  last_error_screenshot?: string | null
  last_run_id?: number | null
  run_count: number
  total_sent_count: number
}
type Run = {
  id: number
  task_id: number
  status: string
  requested_count: number
  candidate_count: number
  selected_count: number
  sent_count: number
  unconfirmed_count: number
  failed_count: number
  current_keyword?: string | null
  outbound_ip?: string | null
  stopped_reason?: string | null
  last_error?: string | null
  error_screenshot?: string | null
  started_at: string
  finished_at?: string | null
}
type Result = {
  id: number
  run_id: number
  keyword: string
  aweme_id: string
  video_url: string
  title?: string | null
  author_name?: string | null
  comment_text: string
  status: string
  cid?: string | null
  last_error?: string | null
  error_screenshot?: string | null
  sent_at?: string | null
  image_paths?: string[]
}
type ApiEnvelope<T> = { success?: boolean; message?: string; detail?: unknown; data?: T }

async function apiFetch<T>(url: string, options?: Parameters<typeof fetch>[1]): Promise<T> {
  const response = await fetch(url, {
    ...options,
    headers: { "Content-Type": "application/json", ...options?.headers },
  })
  const payload = (await response.json().catch(() => ({}))) as ApiEnvelope<T>
  if (!response.ok || payload.success === false) throw new Error(formatApiError(payload) || `HTTP ${response.status}`)
  return payload.data as T
}

function formatApiError(payload: ApiEnvelope<unknown>) {
  if (payload.detail) {
    if (typeof payload.detail === "string") return payload.detail
    if (Array.isArray(payload.detail)) {
      return payload.detail
        .map((item) => {
          if (typeof item === "string") return item
          const record = (item || {}) as { loc?: unknown[]; msg?: string }
          const loc = Array.isArray(record.loc) ? record.loc.filter((part) => part !== "body").join(".") : ""
          return `${loc ? `${loc}: ` : ""}${record.msg || JSON.stringify(item)}`
        })
        .join("；")
    }
    return JSON.stringify(payload.detail)
  }
  return payload.message || ""
}

function accountId(account: Account) { return String(account.account_id || account.id || "") }
function accountName(account: Account) { return String(account.name || account.original_name || account.user_id || accountId(account)) }
function statusLabel(status: string) {
  return ({ ready: "待启动", scheduled: "已定时", waiting_account: "等待账号空闲", schedule_failed: "定时失败", queued: "已排队", running: "执行中", waiting_verification: "等待人工验证", completed: "已完成", failed: "失败", cancelled: "已停止", pending: "待发送", sending: "发送中", sent: "已发送", published_unconfirmed: "已发布待确认" } as Record<string, string>)[status] || status
}
function isActiveRun(status: string) { return ["queued", "running", "waiting_verification"].includes(status) }
function isActiveTask(status: string) { return ["queued", "running", "waiting_verification"].includes(status) }
function statusTone(status: string) {
  if (["running", "queued", "sending", "scheduled"].includes(status)) return "border-cyan-400/40 bg-cyan-400/10 text-cyan-100"
  if (status === "waiting_verification") return "border-amber-400/40 bg-amber-400/10 text-amber-100"
  if (status === "failed" || status === "schedule_failed") return "border-red-400/40 bg-red-400/10 text-red-100"
  if (status === "waiting_account") return "border-amber-400/40 bg-amber-400/10 text-amber-100"
  if (["completed", "sent"].includes(status)) return "border-emerald-400/40 bg-emerald-400/10 text-emerald-100"
  if (status === "published_unconfirmed") return "border-amber-400/40 bg-amber-400/10 text-amber-100"
  return "border-white/15 bg-white/[0.04] text-white/60"
}
function splitLines(value: string) { return value.split(/\r?\n|,|，/).map((item) => item.trim()).filter(Boolean) }
function shortText(value: string | null | undefined, limit = 26) {
  const text = String(value || "").replace(/\s+/g, " ").trim()
  return text.length > limit ? `${text.slice(0, limit)}…` : text
}

const PAGE_SIZE = 5

function ListPager({ page, total, onChange }: { page: number; total: number; onChange: (page: number) => void }) {
  const [jump, setJump] = useState("")
  if (total <= 1) return null
  const commit = () => {
    const value = Number.parseInt(jump, 10)
    if (Number.isFinite(value) && value >= 1 && value <= total) onChange(value)
    setJump("")
  }
  return (
    <div className="mt-3 flex flex-wrap items-center justify-end gap-2 text-xs text-white/60">
      <span>第 {page}/{total} 页</span>
      <Input
        value={jump}
        onChange={(event) => setJump(event.target.value.replace(/[^\d]/g, ""))}
        onKeyDown={(event) => { if (event.key === "Enter") commit() }}
        placeholder="页码"
        className="h-7 w-14 text-center text-xs"
      />
      <Button size="sm" variant="outline" onClick={commit}>跳转</Button>
      <Button size="sm" variant="outline" disabled={page <= 1} onClick={() => onChange(page - 1)}>上一页</Button>
      <Button size="sm" variant="outline" disabled={page >= total} onClick={() => onChange(page + 1)}>下一页</Button>
    </div>
  )
}

function StatCard({ label, value, hint }: { label: string; value: string; hint?: string }) {
  return (
    <div className="border border-white/10 bg-white/[0.03] px-3 py-2">
      <div className="text-xs text-white/45">{label}</div>
      <div className="mt-1 text-lg font-semibold">{value}</div>
      {hint ? <div className="mt-1 text-xs text-white/40">{hint}</div> : null}
    </div>
  )
}

export default function DouyinSearchOutreachPage() {
  const { toast } = useToast()
  const [accounts, setAccounts] = useState<Account[]>([])
  const [tasks, setTasks] = useState<Task[]>([])
  const [selectedTaskId, setSelectedTaskId] = useState<number | null>(null)
  const [runs, setRuns] = useState<Run[]>([])
  const [selectedRunId, setSelectedRunId] = useState<number | null>(null)
  const [results, setResults] = useState<Result[]>([])
  const [loading, setLoading] = useState(true)
  const [busy, setBusy] = useState(false)
  const [name, setName] = useState("")
  const [account, setAccount] = useState("")
  const [keywords, setKeywords] = useState("")
  const [commentTemplates, setCommentTemplates] = useState<DouyinCommentTemplateDraft[]>([createEmptyDouyinCommentTemplate()])
  const [uploadingCommentImage, setUploadingCommentImage] = useState(false)
  const [maxVideos, setMaxVideos] = useState("10")
  const [sendCount, setSendCount] = useState("3")
  const [dailyLimit, setDailyLimit] = useState("5")
  const [activeTab, setActiveTab] = useState("overview")
  const [createOpen, setCreateOpen] = useState(false)
  const [detailResult, setDetailResult] = useState<Result | null>(null)
  const [screenshotData, setScreenshotData] = useState<string | null>(null)
  const [screenshotLoading, setScreenshotLoading] = useState(false)
  const [taskQuery, setTaskQuery] = useState("")
  const [taskFilter, setTaskFilter] = useState("all")
  const [taskPage, setTaskPage] = useState(1)
  const [runPage, setRunPage] = useState(1)
  const [resultPage, setResultPage] = useState(1)
  const [runFilter, setRunFilter] = useState("all")
  const [resultFilter, setResultFilter] = useState("all")
  const [resultQuery, setResultQuery] = useState("")
  const [selectedTaskIds, setSelectedTaskIds] = useState<number[]>([])
  const [selectedRunIds, setSelectedRunIds] = useState<number[]>([])

  const douyinAccounts = useMemo(() => accounts.filter((item) => item.platform === "douyin"), [accounts])
  const selectedTask = tasks.find((task) => task.id === selectedTaskId) || null
  const selectedTaskAccount = selectedTask ? douyinAccounts.find((item) => accountId(item) === selectedTask.account_id) : null
  const selectedRun = runs.find((run) => run.id === selectedRunId) || null
  const latestRun = runs[0] || null
  const validCommentTemplates = commentTemplates.filter((item) => item.text.trim())

  const filteredTasks = useMemo(() => {
    const query = taskQuery.trim()
    return tasks.filter((task) => {
      const matchQuery = !query || task.name.includes(query) || task.keywords.some((keyword) => keyword.includes(query))
      const matchFilter =
        taskFilter === "all" ||
        (taskFilter === "active" ? isActiveTask(task.status) : outreachTaskStatus(task) === taskFilter)
      return matchQuery && matchFilter
    })
  }, [taskFilter, taskQuery, tasks])

  const taskPageCount = Math.max(1, Math.ceil(filteredTasks.length / PAGE_SIZE))
  const currentTaskPage = Math.min(taskPage, taskPageCount)
  const pagedTasks = useMemo(
    () => filteredTasks.slice((currentTaskPage - 1) * PAGE_SIZE, currentTaskPage * PAGE_SIZE),
    [filteredTasks, currentTaskPage],
  )
  const filteredRuns = useMemo(() => {
    if (runFilter === "all") return runs
    if (runFilter === "active") return runs.filter((run) => isActiveRun(run.status))
    return runs.filter((run) => run.status === runFilter)
  }, [runFilter, runs])
  const runPageCount = Math.max(1, Math.ceil(filteredRuns.length / PAGE_SIZE))
  const currentRunPage = Math.min(runPage, runPageCount)
  const pagedRuns = useMemo(
    () => filteredRuns.slice((currentRunPage - 1) * PAGE_SIZE, currentRunPage * PAGE_SIZE),
    [filteredRuns, currentRunPage],
  )
  const filteredResults = useMemo(() => {
    const query = resultQuery.trim().toLowerCase()
    return results.filter((result) => {
      const matchFilter = resultFilter === "all" || result.status === resultFilter
      const matchQuery =
        !query ||
        result.keyword.toLowerCase().includes(query) ||
        result.aweme_id.includes(query) ||
        String(result.title || "").toLowerCase().includes(query) ||
        result.comment_text.toLowerCase().includes(query)
      return matchFilter && matchQuery
    })
  }, [resultFilter, resultQuery, results])
  const resultPageCount = Math.max(1, Math.ceil(filteredResults.length / PAGE_SIZE))
  const currentResultPage = Math.min(resultPage, resultPageCount)
  const pagedResults = useMemo(
    () => filteredResults.slice((currentResultPage - 1) * PAGE_SIZE, currentResultPage * PAGE_SIZE),
    [filteredResults, currentResultPage],
  )

  const recentRuns = useMemo(() => runs.slice(0, 8).reverse(), [runs])
  const runNumberMap = useMemo(() => {
    const map = new Map<number, number>()
    ;[...runs].sort((a, b) => a.id - b.id).forEach((run, index) => map.set(run.id, index + 1))
    return map
  }, [runs])
  const runNo = (runId: number) => runNumberMap.get(runId) ?? runId
  const latestDuration = useMemo(() => {
    if (!latestRun?.started_at) return "-"
    const started = new Date(latestRun.started_at).getTime()
    const ended = latestRun.finished_at ? new Date(latestRun.finished_at).getTime() : Date.now()
    if (!Number.isFinite(started) || !Number.isFinite(ended) || ended < started) return "-"
    const seconds = Math.round((ended - started) / 1000)
    if (seconds < 60) return `${seconds}s`
    const minutes = Math.floor(seconds / 60)
    return `${minutes}m ${seconds % 60}s`
  }, [latestRun])

  const loadTasks = useCallback(async () => {
    const payload = await apiFetch<{ items: Task[] }>("/api/douyin-search-outreach/tasks?limit=500")
    const items = payload.items || []
    setTasks(items)
    setSelectedTaskId((current) => (current && items.some((item) => item.id === current) ? current : items[0]?.id || null))
  }, [])

  const loadRuns = useCallback(async (taskId: number) => {
    const payload = await apiFetch<{ items: Run[] }>(`/api/douyin-search-outreach/tasks/${taskId}/runs?limit=200`)
    const items = payload.items || []
    setRuns(items)
    setSelectedRunId((current) => (current && items.some((item) => item.id === current) ? current : items[0]?.id || null))
  }, [])

  const loadResults = useCallback(async (runId: number) => {
    const payload = await apiFetch<{ items: Result[] }>(`/api/douyin-search-outreach/runs/${runId}/results?limit=500`)
    setResults(payload.items || [])
  }, [])

  const refresh = useCallback(async () => {
    await loadTasks()
    if (selectedTaskId) await loadRuns(selectedTaskId)
    if (selectedRunId) await loadResults(selectedRunId)
  }, [loadResults, loadRuns, loadTasks, selectedRunId, selectedTaskId])

  const load = useCallback(async () => {
    setLoading(true)
    try {
      const accountsPayload = await fetch("/api/accounts?limit=1000").then((response) => response.json())
      const items = Array.isArray(accountsPayload) ? accountsPayload : Array.isArray(accountsPayload?.data) ? accountsPayload.data : []
      setAccounts(items)
      await loadTasks()
    } catch (error) {
      toast({ title: "加载失败", description: error instanceof Error ? error.message : String(error), variant: "destructive" })
    } finally {
      setLoading(false)
    }
  }, [loadTasks, toast])

  useEffect(() => { void load() }, [load])
  useEffect(() => { if (selectedTaskId) void loadRuns(selectedTaskId) }, [loadRuns, selectedTaskId])
  useEffect(() => { if (selectedRunId) void loadResults(selectedRunId) }, [loadResults, selectedRunId])
  useEffect(() => { setResults([]); setSelectedRunId(null); setActiveTab("overview"); setScreenshotData(null) }, [selectedTaskId])
  useEffect(() => { setRunPage(1); setResultPage(1) }, [selectedTaskId])
  useEffect(() => { setResultPage(1) }, [selectedRunId])
  useEffect(() => { setTaskPage(1) }, [taskQuery, taskFilter])
  useEffect(() => { setRunPage(1) }, [runFilter])
  useEffect(() => { setResultPage(1) }, [resultFilter, resultQuery])
  useEffect(() => { setSelectedTaskIds([]); setSelectedRunIds([]) }, [selectedTaskId])
  useEffect(() => {
    if (!tasks.some((task) => task.scheduled_at || isActiveTask(task.status)) && !runs.some((run) => isActiveRun(run.status))) return
    const timer = window.setInterval(() => { void refresh() }, 3000)
    return () => window.clearInterval(timer)
  }, [refresh, runs, tasks])

  const toggleId = (ids: number[], id: number) => (ids.includes(id) ? ids.filter((item) => item !== id) : [...ids, id])

  const toggleAllTasks = (checked: boolean) => {
    setSelectedTaskIds(checked ? filteredTasks.map((task) => task.id) : [])
  }

  const batchDeleteTasks = async () => {
    if (!selectedTaskIds.length) return
    if (!window.confirm(`确认删除选中的 ${selectedTaskIds.length} 个任务？`)) return
    setBusy(true)
    try {
      const outcomes = await Promise.allSettled(
        selectedTaskIds.map((taskId) => apiFetch(`/api/douyin-search-outreach/tasks/${taskId}`, { method: "DELETE" })),
      )
      const succeeded = outcomes.filter((outcome) => outcome.status === "fulfilled").length
      setSelectedTaskIds([])
      await loadTasks()
      toast({ title: `已删除 ${succeeded} 个任务`, description: succeeded < selectedTaskIds.length ? "运行中的任务无法删除，已跳过" : undefined })
    } catch (error) {
      toast({ title: "批量删除失败", description: error instanceof Error ? error.message : String(error), variant: "destructive" })
    } finally {
      setBusy(false)
    }
  }

  const batchStartTasks = async () => {
    if (!selectedTaskIds.length) return
    setBusy(true)
    try {
      const outcomes = await Promise.allSettled(
        selectedTaskIds.map((taskId) => apiFetch<{ task: Task; run: Run }>(`/api/douyin-search-outreach/tasks/${taskId}/runs`, { method: "POST" })),
      )
      const succeeded = outcomes.filter((outcome) => outcome.status === "fulfilled").length
      const failures = outcomes
        .filter((outcome): outcome is PromiseRejectedResult => outcome.status === "rejected")
        .map((outcome) => (outcome.reason instanceof Error ? outcome.reason.message : String(outcome.reason)))
      setSelectedTaskIds([])
      await refresh()
      toast({
        title: `已启动 ${succeeded} 个任务`,
        description: failures.length ? `失败 ${failures.length} 个：${failures.slice(0, 2).join("；")}` : undefined,
        variant: failures.length ? "destructive" : undefined,
      })
    } catch (error) {
      toast({ title: "批量启动失败", description: error instanceof Error ? error.message : String(error), variant: "destructive" })
    } finally {
      setBusy(false)
    }
  }

  const batchStopTasks = async () => {
    if (!selectedTaskIds.length) return
    const targets = selectedTaskIds
      .map((taskId) => tasks.find((task) => task.id === taskId))
      .filter((task): task is Task => {
        if (!task) return false
        return isActiveTask(task.status) && Boolean(task.last_run_id)
      })
    if (!targets.length) {
      toast({ title: "没有可暂停的任务", description: "选中的任务都不在执行中", variant: "destructive" })
      return
    }
    setBusy(true)
    try {
      const outcomes = await Promise.allSettled(
        targets.map((task) => apiFetch(`/api/douyin-search-outreach/runs/${Number(task.last_run_id)}/stop`, { method: "POST" })),
      )
      const succeeded = outcomes.filter((outcome) => outcome.status === "fulfilled").length
      const failures = outcomes
        .filter((outcome): outcome is PromiseRejectedResult => outcome.status === "rejected")
        .map((outcome) => (outcome.reason instanceof Error ? outcome.reason.message : String(outcome.reason)))
      setSelectedTaskIds([])
      await refresh()
      toast({
        title: `已暂停 ${succeeded} 个任务`,
        description: failures.length ? `失败 ${failures.length} 个：${failures.slice(0, 2).join("；")}` : undefined,
        variant: failures.length ? "destructive" : undefined,
      })
    } catch (error) {
      toast({ title: "批量暂停失败", description: error instanceof Error ? error.message : String(error), variant: "destructive" })
    } finally {
      setBusy(false)
    }
  }

  const toggleAllRuns = (checked: boolean) => {
    setSelectedRunIds(checked ? filteredRuns.filter((run) => isActiveRun(run.status)).map((run) => run.id) : [])
  }

  const batchStopRuns = async () => {
    const stoppable = selectedRunIds.filter((runId) => runs.some((run) => run.id === runId && isActiveRun(run.status)))
    if (!stoppable.length) {
      toast({ title: "没有可停止的运行", description: "只有排队/执行中/等待验证的运行可以停止", variant: "destructive" })
      return
    }
    setBusy(true)
    try {
      const outcomes = await Promise.allSettled(
        stoppable.map((runId) => apiFetch(`/api/douyin-search-outreach/runs/${runId}/stop`, { method: "POST" })),
      )
      const succeeded = outcomes.filter((outcome) => outcome.status === "fulfilled").length
      setSelectedRunIds([])
      await refresh()
      toast({ title: `已停止 ${succeeded} 条运行` })
    } catch (error) {
      toast({ title: "批量停止失败", description: error instanceof Error ? error.message : String(error), variant: "destructive" })
    } finally {
      setBusy(false)
    }
  }

  const openCreate = () => {
    setCreateOpen(true)
  }

  const toggleScreenshot = (path: string) => {
    if (screenshotData) {
      setScreenshotData(null)
      return
    }
    void loadScreenshot(path)
  }

  const loadScreenshot = async (path: string) => {
    setScreenshotData(null)
    setScreenshotLoading(true)
    try {
      const data = await apiFetch<{ data_url: string }>(
        `/api/douyin-search-outreach/error-screenshot?path=${encodeURIComponent(path)}`,
      )
      setScreenshotData(data.data_url)
    } catch (error) {
      toast({ title: "截图加载失败", description: error instanceof Error ? error.message : String(error), variant: "destructive" })
    } finally {
      setScreenshotLoading(false)
    }
  }

  const createTask = async () => {
    const videoLimit = Number(maxVideos)
    const perRun = Number(sendCount)
    const daily = Number(dailyLimit)
    if (!Number.isFinite(videoLimit) || videoLimit < 1 || videoLimit > 30) {
      toast({ title: "创建失败", description: "每关键词候选视频数需在 1–30 之间", variant: "destructive" })
      return
    }
    if (!Number.isFinite(perRun) || perRun < 1 || perRun > 20) {
      toast({ title: "创建失败", description: "每次发送数量需在 1–20 之间", variant: "destructive" })
      return
    }
    if (!Number.isFinite(daily) || daily < 1 || daily > 50) {
      toast({ title: "创建失败", description: "每日总发送上限需在 1–50 之间", variant: "destructive" })
      return
    }
    setBusy(true)
    try {
      const result = await apiFetch<{ task: Task }>("/api/douyin-search-outreach/tasks", {
        method: "POST",
        body: JSON.stringify({
          name: name.trim(),
          account_id: account,
          keywords: splitLines(keywords),
          comment_templates: validCommentTemplates.map(({ text, image_paths }) => ({ text: text.trim(), image_paths })),
          max_videos_per_keyword: videoLimit,
          send_count_per_run: perRun,
          daily_send_limit: daily,
        }),
      })
      setName("")
      setKeywords("")
      setCommentTemplates([createEmptyDouyinCommentTemplate()])
      setSelectedTaskId(result.task.id)
      setCreateOpen(false)
      await loadTasks()
      toast({ title: "搜索引流任务已创建" })
    } catch (error) {
      toast({ title: "创建失败", description: error instanceof Error ? error.message : String(error), variant: "destructive" })
    } finally {
      setBusy(false)
    }
  }

  const startTask = async () => {
    if (!selectedTaskId) return
    setBusy(true)
    try {
      const result = await apiFetch<{ task: Task; run: Run }>(`/api/douyin-search-outreach/tasks/${selectedTaskId}/runs`, { method: "POST" })
      setSelectedRunId(result.run.id)
      setActiveTab("runs")
      await Promise.all([loadTasks(), loadRuns(selectedTaskId)])
      toast({ title: "搜索引流任务已启动", description: "正在按关键词搜索，并浏览当前关键词的全部候选视频。" })
    } catch (error) {
      toast({ title: "启动失败", description: error instanceof Error ? error.message : String(error), variant: "destructive" })
      await refresh()
    } finally {
      setBusy(false)
    }
  }

  const stopRun = async (runId: number) => {
    setBusy(true)
    try {
      await apiFetch(`/api/douyin-search-outreach/runs/${runId}/stop`, { method: "POST" })
      await refresh()
      toast({ title: "已发送停止指令" })
    } catch (error) {
      toast({ title: "停止失败", description: error instanceof Error ? error.message : String(error), variant: "destructive" })
    } finally {
      setBusy(false)
    }
  }

  const deleteTask = async () => {
    if (!selectedTaskId) return
    setBusy(true)
    try {
      await apiFetch(`/api/douyin-search-outreach/tasks/${selectedTaskId}`, { method: "DELETE" })
      setSelectedTaskId(null)
      await loadTasks()
      toast({ title: "搜索引流任务已删除" })
    } catch (error) {
      toast({ title: "删除失败", description: error instanceof Error ? error.message : String(error), variant: "destructive" })
    } finally {
      setBusy(false)
    }
  }

  return (
    <main className="space-y-5 p-6 text-white">
      <PageHeader
        title="抖音搜索引流"
        description="关键词搜索 → 浏览候选 → 一级评论；每轮只处理当前任务的候选视频。"
        actions={<>
          <Button onClick={openCreate}><Plus className="mr-2 h-4 w-4" />新建任务</Button>
          <Button variant="outline" onClick={() => void refresh()} disabled={busy}><RefreshCw className="mr-2 h-4 w-4" />刷新</Button>
        </>}
      />

      <div className="grid gap-5 xl:grid-cols-[320px_minmax(0,1fr)]">
        <aside className="border border-white/10 bg-white/[0.025] p-3">
          <div className="flex gap-2">
            <div className="relative flex-1">
              <Search className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-white/35" />
              <Input value={taskQuery} onChange={(event) => setTaskQuery(event.target.value)} placeholder="搜索任务名或关键词" className="h-9 pl-9" />
            </div>
            <Select value={taskFilter} onValueChange={setTaskFilter}>
              <SelectTrigger className="h-9 w-[104px]"><SelectValue /></SelectTrigger>
              <SelectContent>
                <SelectItem value="all">全部</SelectItem>
                <SelectItem value="active">执行中</SelectItem>
                <SelectItem value="ready">待启动</SelectItem>
                <SelectItem value="scheduled">已定时</SelectItem>
                <SelectItem value="waiting_account">等待账号空闲</SelectItem>
                <SelectItem value="schedule_failed">定时失败</SelectItem>
                <SelectItem value="failed">失败</SelectItem>
                <SelectItem value="completed">已完成</SelectItem>
              </SelectContent>
            </Select>
          </div>

          <div className="mt-2 flex flex-wrap items-center justify-between gap-2 text-xs text-white/50">
            <label className="flex cursor-pointer items-center gap-2">
              <Checkbox
                checked={filteredTasks.length > 0 && filteredTasks.every((task) => selectedTaskIds.includes(task.id))}
                onCheckedChange={(checked) => toggleAllTasks(checked === true)}
              />
              <span>全选筛选结果</span>
            </label>
            {selectedTaskIds.length ? (
              <div className="flex flex-wrap items-center gap-1">
                <Button size="sm" onClick={() => void batchStartTasks()} disabled={busy} title="启动选中的任务">
                  <Play className="mr-1 h-3 w-3" />启动 {selectedTaskIds.length}
                </Button>
                <Button size="sm" variant="outline" onClick={() => void batchStopTasks()} disabled={busy} title="暂停选中的执行中任务">
                  <Square className="mr-1 h-3 w-3" />暂停 {selectedTaskIds.length}
                </Button>
                <Button size="sm" variant="outline" onClick={() => void batchDeleteTasks()} disabled={busy} title="删除选中的任务">
                  <Trash2 className="mr-1 h-3 w-3" />删除 {selectedTaskIds.length}
                </Button>
              </div>
            ) : null}
          </div>

          <div className="mt-3 max-h-[calc(100vh-280px)] space-y-2 overflow-y-auto pr-1">
            {loading ? <div className="p-3 text-sm text-white/50">正在加载...</div> : !filteredTasks.length ? <div className="p-3 text-sm text-white/50">没有匹配的任务</div> : pagedTasks.map((task) => {
              const percent = task.daily_send_limit > 0 ? Math.min(100, Math.round((task.daily_sent_count / task.daily_send_limit) * 100)) : 0
              return (
                <div
                  key={task.id}
                  role="button"
                  tabIndex={0}
                  onClick={() => setSelectedTaskId(task.id)}
                  onKeyDown={(event) => { if (event.key === "Enter") setSelectedTaskId(task.id) }}
                  className={`w-full cursor-pointer border p-3 text-left transition ${selectedTaskId === task.id ? "border-cyan-400/60 bg-cyan-400/10" : "border-white/10 bg-white/[0.02] hover:border-white/25"}`}
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="flex min-w-0 items-center gap-2">
                      <span
                        onClick={(event) => { event.stopPropagation() }}
                        className="shrink-0"
                      >
                        <Checkbox
                          checked={selectedTaskIds.includes(task.id)}
                          onCheckedChange={() => setSelectedTaskIds((current) => toggleId(current, task.id))}
                        />
                      </span>
                      <span className="truncate text-sm font-medium">{task.name}</span>
                    </span>
                    <Badge variant="outline" className={statusTone(outreachTaskStatus(task))}>{statusLabel(outreachTaskStatus(task))}</Badge>
                  </div>
                  <div className="mt-2 h-1.5 w-full overflow-hidden rounded bg-white/10">
                    <div className="h-full bg-cyan-300/70" style={{ width: `${percent}%` }} />
                  </div>
                  <div className="mt-1 flex items-center justify-between text-xs text-white/45">
                    <span>今日 {task.daily_sent_count}/{task.daily_send_limit}</span>
                    <span>累计 {task.total_sent_count} · 运行 {task.run_count}</span>
                  </div>
                </div>
              )
            })}
          </div>
          <ListPager page={currentTaskPage} total={taskPageCount} onChange={setTaskPage} />
        </aside>

        <section className="min-w-0 border border-white/10 bg-white/[0.02]">
          {!selectedTask ? (
            <div className="flex h-full min-h-[420px] items-center justify-center text-sm text-white/45">选择左侧任务查看详情，或点击「新建任务」</div>
          ) : (
            <>
              <div className="flex flex-wrap items-center justify-between gap-3 border-b border-white/10 px-4 py-3">
                <div className="min-w-0">
                  <div className="flex items-center gap-2">
                    <span className="truncate text-lg font-semibold">{selectedTask.name}</span>
                    <Badge variant="outline" className={statusTone(outreachTaskStatus(selectedTask))}>{statusLabel(outreachTaskStatus(selectedTask))}</Badge>
                  </div>
                  <div className="mt-1 text-xs text-white/45">
                    {selectedTaskAccount ? accountName(selectedTaskAccount) : selectedTask.account_id} · 关键词 {selectedTask.keywords.length} 个 · 单次上限 {selectedTask.send_count_per_run} 条
                  </div>
                  <OutreachScheduleInfo task={selectedTask} />
                </div>
                <div className="flex flex-wrap items-center gap-2">
                  <Button size="sm" onClick={startTask} disabled={busy || isActiveTask(selectedTask.status) || Boolean(selectedTask.scheduled_at) || selectedTask.daily_remaining <= 0}><Play className="mr-1 h-4 w-4" />启动</Button>
                  <OutreachScheduleControls key={selectedTask.id} task={selectedTask} disabled={busy || isActiveTask(selectedTask.status)} save={async (scheduledAt) => {
                    await apiFetch(`/api/douyin-search-outreach/tasks/${selectedTask.id}/schedule`, {
                      method: "POST", body: JSON.stringify({ scheduled_at: scheduledAt }),
                    })
                    await refresh()
                  }} />
                  {selectedRun && isActiveRun(selectedRun.status) ? <Button size="sm" variant="outline" onClick={() => void stopRun(selectedRun.id)} disabled={busy}><Square className="mr-1 h-4 w-4" />停止</Button> : null}
                  <Button size="sm" variant="outline" onClick={deleteTask} disabled={busy || isActiveTask(selectedTask.status)}><Trash2 className="mr-1 h-4 w-4" />删除</Button>
                </div>
              </div>

              <Tabs value={activeTab} onValueChange={setActiveTab} className="px-4 py-3">
                <TabsList className="mb-3">
                  <TabsTrigger value="overview">概览</TabsTrigger>
                  <TabsTrigger value="runs">运行记录</TabsTrigger>
                  <TabsTrigger value="results">发送明细</TabsTrigger>
                  <TabsTrigger value="config">配置</TabsTrigger>
                </TabsList>

                <TabsContent value="overview">
                  <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-3">
                    <StatCard label="今日已发" value={`${selectedTask.daily_sent_count}/${selectedTask.daily_send_limit}`} hint={`剩余 ${selectedTask.daily_remaining} 条`} />
                    <StatCard label="累计发送" value={`${selectedTask.total_sent_count} 条`} hint={`运行 ${selectedTask.run_count} 次`} />
                    <StatCard label="最近运行" value={latestRun ? `#${runNo(latestRun.id)}` : "-"} hint={latestRun ? statusLabel(latestRun.status) : "尚未运行"} />
                    <StatCard label="最近结果" value={latestRun ? `已发 ${latestRun.sent_count} · 失败 ${latestRun.failed_count}` : "-"} hint={latestRun?.current_keyword ? `关键词 ${latestRun.current_keyword}` : ""} />
                    <StatCard label="最近耗时" value={latestDuration} hint={latestRun?.finished_at ? "已结束" : "进行中"} />
                    <StatCard
                      label="最近成功率"
                      value={latestRun ? `${Math.round((latestRun.sent_count / Math.max(latestRun.selected_count, latestRun.requested_count, 1)) * 100)}%` : "-"}
                      hint={latestRun ? `已发 ${latestRun.sent_count} / 选中 ${latestRun.selected_count}` : ""}
                    />
                  </div>

                  <div className="mt-3 border border-white/10 p-3">
                    <div className="flex items-center justify-between text-xs text-white/45">
                      <span>最近运行成功率（已发 / 选中）</span>
                      <span>最多最近 8 次</span>
                    </div>
                    <div className="mt-3 flex h-28 items-end gap-2">
                      {recentRuns.map((run) => {
                        const denominator = Math.max(run.selected_count, run.requested_count, 1)
                        const percent = Math.min(100, Math.round((run.sent_count / denominator) * 100))
                        return (
                          <div key={run.id} className="flex min-w-0 flex-1 flex-col items-center gap-1">
                            <div className="flex h-20 w-full max-w-[46px] items-end rounded-t bg-white/5">
                              <div className="w-full rounded-t bg-cyan-300/70" style={{ height: `${Math.max(4, percent)}%` }} title={`运行 #${runNo(run.id)} 成功率 ${percent}%`} />
                            </div>
                            <span className="text-[10px] text-white/40">#{runNo(run.id)}</span>
                            <span className="text-[10px] text-white/40">{percent}%</span>
                          </div>
                        )
                      })}
                      {!recentRuns.length ? <div className="text-xs text-white/40">暂无运行数据</div> : null}
                    </div>
                  </div>
                </TabsContent>

                <TabsContent value="runs">
                  <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
                    <div className="flex flex-wrap items-center gap-2">
                      <Select value={runFilter} onValueChange={setRunFilter}>
                        <SelectTrigger className="h-8 w-[120px]"><SelectValue /></SelectTrigger>
                        <SelectContent>
                          <SelectItem value="all">全部状态</SelectItem>
                          <SelectItem value="active">执行中</SelectItem>
                          <SelectItem value="completed">已完成</SelectItem>
                          <SelectItem value="failed">失败</SelectItem>
                          <SelectItem value="cancelled">已停止</SelectItem>
                        </SelectContent>
                      </Select>
                      <label className="flex cursor-pointer items-center gap-2 text-xs text-white/55">
                        <Checkbox
                          checked={filteredRuns.some((run) => isActiveRun(run.status)) && filteredRuns.filter((run) => isActiveRun(run.status)).every((run) => selectedRunIds.includes(run.id))}
                          onCheckedChange={(checked) => toggleAllRuns(checked === true)}
                        />
                        全选可停止的
                      </label>
                      <span className="text-xs text-white/40">共 {filteredRuns.length} 条</span>
                    </div>
                    {selectedRunIds.length ? (
                      <Button size="sm" variant="outline" onClick={() => void batchStopRuns()} disabled={busy}>
                        <Square className="mr-1 h-3 w-3" />停止选中 {selectedRunIds.length}
                      </Button>
                    ) : null}
                  </div>
                  <Table>
                    <TableHeader>
                      <TableRow>
                        <TableHead className="w-8"></TableHead>
                        <TableHead>运行</TableHead>
                        <TableHead>状态</TableHead>
                        <TableHead>候选</TableHead>
                        <TableHead>选中</TableHead>
                        <TableHead>已发</TableHead>
                        <TableHead>失败</TableHead>
                        <TableHead>开始时间</TableHead>
                        <TableHead className="text-right">操作</TableHead>
                      </TableRow>
                    </TableHeader>
                    <TableBody>
                      {pagedRuns.map((run) => (
                        <TableRow
                          key={run.id}
                          className={`cursor-pointer ${selectedRunId === run.id ? "bg-cyan-400/10" : ""}`}
                          onClick={() => { setSelectedRunId(run.id); setActiveTab("results") }}
                        >
                          <TableCell onClick={(event) => event.stopPropagation()}>
                            <Checkbox
                              checked={selectedRunIds.includes(run.id)}
                              onCheckedChange={() => setSelectedRunIds((current) => toggleId(current, run.id))}
                            />
                          </TableCell>
                          <TableCell>#{runNo(run.id)}</TableCell>
                          <TableCell><Badge variant="outline" className={statusTone(run.status)}>{statusLabel(run.status)}</Badge></TableCell>
                          <TableCell>{run.candidate_count}</TableCell>
                          <TableCell>{run.selected_count}</TableCell>
                          <TableCell>{run.sent_count}</TableCell>
                          <TableCell className={run.failed_count ? "text-red-300" : ""}>{run.failed_count}</TableCell>
                          <TableCell className="whitespace-nowrap text-xs text-white/50">{run.started_at}</TableCell>
                          <TableCell className="text-right">
                            {isActiveRun(run.status) ? <Button size="sm" variant="outline" onClick={(event) => { event.stopPropagation(); void stopRun(run.id) }} disabled={busy}><Square className="mr-1 h-3 w-3" />停止</Button> : null}
                          </TableCell>
                        </TableRow>
                      ))}
                      {!filteredRuns.length ? <TableRow><TableCell colSpan={9} className="py-8 text-center text-white/45">没有符合条件的运行记录。</TableCell></TableRow> : null}
                    </TableBody>
                  </Table>
                  <ListPager page={currentRunPage} total={runPageCount} onChange={setRunPage} />
                </TabsContent>

                <TabsContent value="results">
                  <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
                    <div className="flex flex-wrap items-center gap-2">
                      <Select value={selectedRunId ? String(selectedRunId) : undefined} onValueChange={(value) => setSelectedRunId(Number(value))}>
                        <SelectTrigger className="h-8 w-[150px]"><SelectValue placeholder="选择运行" /></SelectTrigger>
                        <SelectContent>{runs.map((run) => <SelectItem key={run.id} value={String(run.id)}>运行 #{runNo(run.id)} · {statusLabel(run.status)}</SelectItem>)}</SelectContent>
                      </Select>
                      <Select value={resultFilter} onValueChange={setResultFilter}>
                        <SelectTrigger className="h-8 w-[130px]"><SelectValue /></SelectTrigger>
                        <SelectContent>
                          <SelectItem value="all">全部明细</SelectItem>
                          <SelectItem value="sent">已发送</SelectItem>
                          <SelectItem value="failed">失败</SelectItem>
                          <SelectItem value="published_unconfirmed">待确认</SelectItem>
                        </SelectContent>
                      </Select>
                      <div className="relative">
                        <Search className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-white/35" />
                        <Input value={resultQuery} onChange={(event) => setResultQuery(event.target.value)} placeholder="搜索关键词/视频/评论" className="h-8 w-[210px] pl-8 text-xs" />
                      </div>
                    </div>
                    <div className="text-xs text-white/45">
                      {selectedRun ? `运行 #${runNo(selectedRun.id)} · ` : ""}共 {filteredResults.length} 条
                    </div>
                  </div>
                  {selectedRun ? (
                    <>
                      <Table>
                        <TableHeader>
                          <TableRow>
                            <TableHead>状态</TableHead>
                            <TableHead>关键词</TableHead>
                            <TableHead>视频</TableHead>
                            <TableHead>评论摘要</TableHead>
                            <TableHead>时间</TableHead>
                          </TableRow>
                        </TableHeader>
                        <TableBody>
                          {pagedResults.map((result) => (
                            <TableRow key={result.id} className="cursor-pointer" onClick={() => { setDetailResult(result); setScreenshotData(null) }}>
                              <TableCell><Badge variant="outline" className={statusTone(result.status)}>{statusLabel(result.status)}</Badge></TableCell>
                              <TableCell className="whitespace-nowrap text-xs text-white/60">{result.keyword}</TableCell>
                              <TableCell className="whitespace-nowrap text-xs text-white/60">{result.aweme_id}</TableCell>
                              <TableCell className="max-w-[320px] truncate text-sm text-white/75">{shortText(result.comment_text, 40)}</TableCell>
                              <TableCell className="whitespace-nowrap text-xs text-white/45">{result.sent_at || "-"}</TableCell>
                            </TableRow>
                          ))}
                          {!filteredResults.length ? <TableRow><TableCell colSpan={5} className="py-8 text-center text-white/45">没有符合条件的发送记录。</TableCell></TableRow> : null}
                        </TableBody>
                      </Table>
                      <ListPager page={currentResultPage} total={resultPageCount} onChange={setResultPage} />
                    </>
                  ) : (
                    <div className="border border-white/10 p-8 text-center text-sm text-white/45">请选择一条运行记录</div>
                  )}
                </TabsContent>

                <TabsContent value="config">
                  <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
                    <StatCard label="执行账号" value={selectedTaskAccount ? accountName(selectedTaskAccount) : selectedTask.account_id} />
                    <StatCard label="每关键词候选" value={`${selectedTask.max_videos_per_keyword} 个`} />
                    <StatCard label="单次发送上限" value={`${selectedTask.send_count_per_run} 条`} />
                    <StatCard label="每日发送上限" value={`${selectedTask.daily_send_limit} 条`} hint={`今日剩余 ${selectedTask.daily_remaining}`} />
                  </div>
                  <div className="mt-4">
                    <div className="text-xs text-white/45">搜索关键词</div>
                    <div className="mt-2 flex flex-wrap gap-2">{selectedTask.keywords.map((keyword) => <Badge key={keyword} variant="outline">{keyword}</Badge>)}</div>
                  </div>
                  <div className="mt-4 space-y-2">
                    <div className="text-xs text-white/45">评论文案</div>
                    {(selectedTask.comment_template_items || selectedTask.comment_templates.map((text) => ({ text, image_paths: [] }))).map((template, index) => (
                      <div key={`${index}-${template.text}`} className="flex flex-wrap items-center justify-between gap-2 border border-white/10 p-3">
                        <span className="min-w-0 break-words text-sm">{index + 1}. {template.text}</span>
                        <span className="shrink-0 text-xs text-white/50">{template.image_paths?.length ? <DouyinCommentImagePreview paths={template.image_paths} /> : "纯文字"}</span>
                      </div>
                    ))}
                  </div>
                </TabsContent>
              </Tabs>
            </>
          )}
        </section>
      </div>

      <Sheet open={createOpen} onOpenChange={setCreateOpen}>
        <SheetContent side="right" className="w-full overflow-y-auto sm:max-w-2xl">
          <SheetHeader>
            <SheetTitle>新建搜索引流任务</SheetTitle>
            <SheetDescription>关键词与文案可多行填写；执行时复用账号的浏览器环境、指纹与绑定代理。</SheetDescription>
          </SheetHeader>
          <div className="mt-5 space-y-5">
            <div className="space-y-3">
              <div className="text-xs uppercase tracking-widest text-white/40">基本信息</div>
              <div className="grid gap-3 sm:grid-cols-2">
                <div><Label>任务名称</Label><Input value={name} onChange={(event) => setName(event.target.value)} placeholder="例如：育儿搜索引流" /></div>
                <div>
                  <Label>执行账号</Label>
                  <Select value={account} onValueChange={setAccount}>
                    <SelectTrigger><SelectValue placeholder="选择抖音账号" /></SelectTrigger>
                    <SelectContent>{douyinAccounts.map((item) => <SelectItem key={accountId(item)} value={accountId(item)}>{accountName(item)}</SelectItem>)}</SelectContent>
                  </Select>
                </div>
              </div>
            </div>
            <div className="space-y-3">
              <div className="text-xs uppercase tracking-widest text-white/40">发送限制</div>
              <div className="grid gap-3 sm:grid-cols-3">
                <div><Label>每关键词候选视频数 <span className="font-normal text-white/40">（1–30）</span></Label><Input type="number" min={1} max={30} value={maxVideos} onChange={(event) => setMaxVideos(event.target.value)} /></div>
                <div><Label>每次发送数量 <span className="font-normal text-white/40">（1–20）</span></Label><Input type="number" min={1} max={20} value={sendCount} onChange={(event) => setSendCount(event.target.value)} /></div>
                <div><Label>每日总发送上限 <span className="font-normal text-white/40">（1–50）</span></Label><Input type="number" min={1} max={50} value={dailyLimit} onChange={(event) => setDailyLimit(event.target.value)} /></div>
              </div>
            </div>
            <div className="space-y-2">
              <Label>搜索关键词 <span className="font-normal text-white/40">（1–20 个，每行一个）</span></Label>
              <Textarea value={keywords} onChange={(event) => setKeywords(event.target.value)} placeholder={"科学育儿\n儿童营养\n亲子互动"} className="min-h-[96px]" />
            </div>
            <div className="space-y-2">
              <Label>评论文案 <span className="font-normal text-white/40">（1–20 条，每条最多 1 张图）</span></Label>
              <DouyinCommentTemplateEditor value={commentTemplates} onChange={setCommentTemplates} onUploadingChange={setUploadingCommentImage} disabled={busy} />
            </div>
          </div>
          <SheetFooter className="mt-6 flex-row justify-end gap-2">
            <Button variant="outline" onClick={() => setCreateOpen(false)} disabled={busy}>取消</Button>
            <Button onClick={createTask} disabled={busy || uploadingCommentImage || !account || !name.trim() || !keywords.trim() || !validCommentTemplates.length}>
              {busy ? "创建中..." : "创建任务"}
            </Button>
          </SheetFooter>
        </SheetContent>
      </Sheet>

      <Sheet open={Boolean(detailResult)} onOpenChange={(open) => { if (!open) { setDetailResult(null); setScreenshotData(null) } }}>
        <SheetContent side="right" className="w-full overflow-y-auto sm:max-w-xl">
          <SheetHeader>
            <SheetTitle>发送明细 #{detailResult?.id}</SheetTitle>
            <SheetDescription>{detailResult ? `${statusLabel(detailResult.status)} · 关键词 ${detailResult.keyword}` : ""}</SheetDescription>
          </SheetHeader>
          {detailResult ? (
            <div className="mt-5 space-y-4 text-sm">
              <div className="flex flex-wrap items-center gap-2">
                <Badge variant="outline" className={statusTone(detailResult.status)}>{statusLabel(detailResult.status)}</Badge>
                <a className="text-xs text-cyan-300" href={detailResult.video_url} target="_blank" rel="noreferrer"><ExternalLink className="inline h-3 w-3" /> 打开视频 {detailResult.aweme_id}</a>
              </div>
              <div>
                <div className="text-xs text-white/45">作品标题</div>
                <div className="mt-1 text-white/80">{detailResult.title || "未读取到标题"}</div>
              </div>
              <div>
                <div className="text-xs text-white/45">评论内容</div>
                <div className="mt-1 flex flex-wrap items-center gap-2 text-white/80">
                  <span>{detailResult.comment_text}</span>
                  {detailResult.image_paths?.length ? <DouyinCommentImagePreview paths={detailResult.image_paths} /> : null}
                </div>
              </div>
              {detailResult.cid ? <div><div className="text-xs text-white/45">CID</div><div className="mt-1 break-all text-emerald-300">{detailResult.cid}</div></div> : null}
              {detailResult.sent_at ? <div><div className="text-xs text-white/45">发送时间</div><div className="mt-1 text-white/70">{detailResult.sent_at}</div></div> : null}
              {detailResult.last_error ? <div className="border border-red-400/25 bg-red-400/10 p-3 text-red-200">{detailResult.last_error}</div> : null}
              {detailResult.error_screenshot ? (
                <div>
                  <Button size="sm" variant="outline" onClick={() => toggleScreenshot(detailResult.error_screenshot!)} disabled={screenshotLoading}>
                    {screenshotLoading ? "加载中..." : screenshotData ? "收起截图" : "查看报错截图"}
                  </Button>
                  {screenshotData ? (
                    <div className="mt-2">
                      <img src={screenshotData} alt="报错截图" className="max-h-[420px] w-full border border-white/10 object-contain" />
                      <a href={screenshotData} target="_blank" rel="noreferrer" className="mt-1 inline-block text-xs text-cyan-300">在新窗口打开</a>
                    </div>
                  ) : null}
                </div>
              ) : null}
            </div>
          ) : null}
        </SheetContent>
      </Sheet>
    </main>
  )
}
