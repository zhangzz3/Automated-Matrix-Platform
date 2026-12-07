"use client"

import { useCallback, useEffect, useMemo, useState } from "react"
import { Copy, ExternalLink, Play, Plus, RefreshCw, Search, Square, Trash2 } from "lucide-react"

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
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog"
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
import {
  canCopyLinkSearchDiagnostics,
  formatLinkSearchDiagnostics,
  type LinkSearchDiagnosticDetails,
} from "@/lib/link-search-diagnostics"

type Account = { account_id?: string; id?: string; name?: string; original_name?: string; user_id?: string; platform?: string }
type Task = OutreachSchedule & {
  id: number
  name: string
  links: string[]
  account_ids: string[]
  comment_templates?: string[]
  comment_template_items?: Array<{ text: string; image_paths: string[] }>
  parallel_limit: number
  status: string
  last_error?: string | null
  last_run_id?: number | null
  run_count: number
  total_success: number
  total_failed: number
  total_entered?: number
  total_sent?: number
  total_unconfirmed?: number
  created_at: string
  updated_at: string
}
type Run = {
  id: number
  task_id: number
  status: string
  total_count: number
  success_count: number
  failed_count: number
  stopped_reason?: string | null
  started_at: string
  finished_at?: string | null
}
type Result = {
  id: number
  run_id: number
  task_id: number
  account_id: string
  link: string
  aweme_id: string
  status: string
  comment_text?: string | null
  image_paths_json?: string | null
  cid?: string | null
  sent_at?: string | null
  last_error?: string | null
  error_screenshot?: string | null
  created_at: string
  updated_at: string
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
  return ({
    ready: "待启动",
    scheduled: "已定时",
    waiting_account: "等待账号空闲",
    schedule_failed: "定时失败",
    queued: "已排队",
    running: "执行中",
    waiting_verification: "等待人工验证",
    completed: "已完成",
    cancelled: "已停止",
    failed: "失败",
    pending: "等待中",
    entered: "已进入视频",
    sent: "评论已发送",
    unconfirmed: "已发布待确认",
  } as Record<string, string>)[status] || status
}
function statusTone(status: string) {
  if (status === "waiting_verification") return "border-amber-400/40 bg-amber-400/10 text-amber-100"
  if (["running", "queued", "scheduled"].includes(status)) return "border-cyan-400/40 bg-cyan-400/10 text-cyan-100"
  if (status === "completed" || status === "entered" || status === "sent") return "border-emerald-400/40 bg-emerald-400/10 text-emerald-100"
  if (status === "failed" || status === "schedule_failed") return "border-red-400/40 bg-red-400/10 text-red-100"
  if (status === "waiting_account") return "border-amber-400/40 bg-amber-400/10 text-amber-100"
  if (status === "cancelled" || status === "unconfirmed") return "border-amber-400/40 bg-amber-400/10 text-amber-100"
  return "border-white/15 bg-white/[0.04] text-white/60"
}
function isActiveTask(status: string) { return ["queued", "running", "waiting_verification"].includes(status) }
function isActiveRun(status: string) { return ["queued", "running", "waiting_verification"].includes(status) }
function splitLines(value: string) { return value.split(/\r?\n|,|，/).map((item) => item.trim()).filter(Boolean) }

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

export default function DouyinLinkSearchPage() {
  const { toast } = useToast()
  const [accounts, setAccounts] = useState<Account[]>([])
  const [tasks, setTasks] = useState<Task[]>([])
  const [selectedTaskId, setSelectedTaskId] = useState<number | null>(null)
  const [runs, setRuns] = useState<Run[]>([])
  const [selectedRunId, setSelectedRunId] = useState<number | null>(null)
  const [results, setResults] = useState<Result[]>([])
  const [loading, setLoading] = useState(true)
  const [busy, setBusy] = useState(false)
  const [activeTab, setActiveTab] = useState("overview")
  const [createOpen, setCreateOpen] = useState(false)
  const [name, setName] = useState("")
  const [links, setLinks] = useState("")
  const [selectedAccounts, setSelectedAccounts] = useState<string[]>([])
  const [accountQuery, setAccountQuery] = useState("")
  const [parallelLimit, setParallelLimit] = useState("3")
  const [commentTemplates, setCommentTemplates] = useState<DouyinCommentTemplateDraft[]>([createEmptyDouyinCommentTemplate()])
  const [uploadingCommentImage, setUploadingCommentImage] = useState(false)
  const [taskQuery, setTaskQuery] = useState("")
  const [taskPage, setTaskPage] = useState(1)
  const [runPage, setRunPage] = useState(1)
  const [resultPage, setResultPage] = useState(1)
  const [resultFilter, setResultFilter] = useState("all")
  const [detailResult, setDetailResult] = useState<Result | null>(null)
  const [screenshotData, setScreenshotData] = useState<string | null>(null)
  const [screenshotLoading, setScreenshotLoading] = useState(false)
  const [diagnosticsLoading, setDiagnosticsLoading] = useState(false)
  const [diagnosticsReport, setDiagnosticsReport] = useState<string | null>(null)

  const douyinAccounts = useMemo(() => accounts.filter((item) => item.platform === "douyin"), [accounts])
  const accountNameById = useMemo(() => {
    const map = new Map<string, string>()
    douyinAccounts.forEach((item) => map.set(accountId(item), accountName(item)))
    return map
  }, [douyinAccounts])
  const selectedTask = tasks.find((task) => task.id === selectedTaskId) || null
  const selectedRun = runs.find((run) => run.id === selectedRunId) || null
  const latestRun = runs[0] || null
  const filteredAccounts = useMemo(() => {
    const query = accountQuery.trim().toLowerCase()
    if (!query) return douyinAccounts
    return douyinAccounts.filter((account) => accountName(account).toLowerCase().includes(query) || accountId(account).includes(query))
  }, [accountQuery, douyinAccounts])

  const filteredTasks = useMemo(() => {
    const query = taskQuery.trim()
    if (!query) return tasks
    return tasks.filter((task) => task.name.includes(query) || task.links.some((link) => link.includes(query)))
  }, [taskQuery, tasks])
  const taskPageCount = Math.max(1, Math.ceil(filteredTasks.length / PAGE_SIZE))
  const currentTaskPage = Math.min(taskPage, taskPageCount)
  const pagedTasks = useMemo(
    () => filteredTasks.slice((currentTaskPage - 1) * PAGE_SIZE, currentTaskPage * PAGE_SIZE),
    [filteredTasks, currentTaskPage],
  )

  const runNumberMap = useMemo(() => {
    const map = new Map<number, number>()
    ;[...runs].sort((a, b) => a.id - b.id).forEach((run, index) => map.set(run.id, index + 1))
    return map
  }, [runs])
  const runNo = (runId: number) => runNumberMap.get(runId) ?? runId

  const runPageCount = Math.max(1, Math.ceil(runs.length / PAGE_SIZE))
  const currentRunPage = Math.min(runPage, runPageCount)
  const pagedRuns = useMemo(() => runs.slice((currentRunPage - 1) * PAGE_SIZE, currentRunPage * PAGE_SIZE), [runs, currentRunPage])

  const filteredResults = useMemo(
    () => (resultFilter === "all" ? results : results.filter((result) => result.status === resultFilter)),
    [resultFilter, results],
  )
  const resultPageCount = Math.max(1, Math.ceil(filteredResults.length / PAGE_SIZE))
  const currentResultPage = Math.min(resultPage, resultPageCount)
  const pagedResults = useMemo(
    () => filteredResults.slice((currentResultPage - 1) * PAGE_SIZE, currentResultPage * PAGE_SIZE),
    [filteredResults, currentResultPage],
  )

  const loadTasks = useCallback(async () => {
    const payload = await apiFetch<{ items: Task[] }>("/api/douyin-link-search/tasks?limit=500")
    const items = payload.items || []
    setTasks(items)
    setSelectedTaskId((current) => (current && items.some((item) => item.id === current) ? current : items[0]?.id || null))
  }, [])

  const loadRuns = useCallback(async (taskId: number) => {
    const payload = await apiFetch<{ items: Run[] }>(`/api/douyin-link-search/tasks/${taskId}/runs?limit=200`)
    const items = payload.items || []
    setRuns(items)
    setSelectedRunId((current) => (current && items.some((item) => item.id === current) ? current : items[0]?.id || null))
  }, [])

  const loadResults = useCallback(async (runId: number) => {
    const payload = await apiFetch<{ items: Result[] }>(`/api/douyin-link-search/runs/${runId}/results?limit=2000`)
    setResults(payload.items || [])
  }, [])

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
  useEffect(() => { setResults([]); setSelectedRunId(null); setActiveTab("overview") }, [selectedTaskId])
  useEffect(() => { setRunPage(1); setResultPage(1) }, [selectedTaskId])
  useEffect(() => { setResultPage(1) }, [selectedRunId, resultFilter])
  useEffect(() => { setTaskPage(1) }, [taskQuery])
  useEffect(() => {
    if (!tasks.some((task) => task.scheduled_at || isActiveTask(task.status)) && !runs.some((run) => isActiveRun(run.status))) return
    const timer = window.setInterval(() => {
      void loadTasks()
      if (selectedTaskId) void loadRuns(selectedTaskId)
      if (selectedRunId) void loadResults(selectedRunId)
    }, 3000)
    return () => window.clearInterval(timer)
  }, [loadResults, loadRuns, loadTasks, runs, selectedRunId, selectedTaskId, tasks])

  const refresh = useCallback(async () => {
    await loadTasks()
    if (selectedTaskId) await loadRuns(selectedTaskId)
    if (selectedRunId) await loadResults(selectedRunId)
  }, [loadResults, loadRuns, loadTasks, selectedRunId, selectedTaskId])

  const toggleAccount = (id: string) => {
    setSelectedAccounts((current) => (current.includes(id) ? current.filter((item) => item !== id) : [...current, id]))
  }

  const createTask = async () => {
    const parsedLinks = splitLines(links)
    if (!parsedLinks.length) {
      toast({ title: "创建失败", description: "至少填写一条抖音作品链接", variant: "destructive" })
      return
    }
    if (!selectedAccounts.length) {
      toast({ title: "创建失败", description: "至少选择一个执行账号", variant: "destructive" })
      return
    }
    const templateItems = commentTemplates.filter((item) => item.text.trim())
    const parallel = Number(parallelLimit)
    if (!Number.isFinite(parallel) || parallel < 1 || parallel > 10) {
      toast({ title: "创建失败", description: "并行账号数量需在 1–10 之间", variant: "destructive" })
      return
    }
    setBusy(true)
    try {
      const result = await apiFetch<{ task: Task }>("/api/douyin-link-search/tasks", {
        method: "POST",
        body: JSON.stringify({
          name: name.trim() || "链接搜索任务",
          links: parsedLinks,
          account_ids: selectedAccounts,
          comment_templates: templateItems.map(({ text, image_paths }) => ({ text: text.trim(), image_paths })),
          parallel_limit: parallel,
        }),
      })
      setName("")
      setLinks("")
      setSelectedAccounts([])
      setCommentTemplates([createEmptyDouyinCommentTemplate()])
      setSelectedTaskId(result.task.id)
      setCreateOpen(false)
      await loadTasks()
      toast({ title: "链接搜索任务已创建" })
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
      const result = await apiFetch<{ task: Task; run: Run }>(`/api/douyin-link-search/tasks/${selectedTaskId}/runs`, { method: "POST" })
      setSelectedRunId(result.run.id)
      setActiveTab("runs")
      await Promise.all([loadTasks(), loadRuns(selectedTaskId)])
      toast({ title: "链接搜索任务已启动", description: "每个账号会打开抖音首页，再新开标签页在地址栏打开链接进入视频。" })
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
      await apiFetch(`/api/douyin-link-search/runs/${runId}/stop`, { method: "POST" })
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
      await apiFetch(`/api/douyin-link-search/tasks/${selectedTaskId}`, { method: "DELETE" })
      setSelectedTaskId(null)
      await loadTasks()
      toast({ title: "链接搜索任务已删除" })
    } catch (error) {
      toast({ title: "删除失败", description: error instanceof Error ? error.message : String(error), variant: "destructive" })
    } finally {
      setBusy(false)
    }
  }

  const openDiagnostics = async (run: Run) => {
    setDiagnosticsLoading(true)
    try {
      const electron = (window as Window & {
        electronAPI?: { app?: { getInfo?: () => Promise<{ version?: string }> } }
      }).electronAPI
      const [resultsData, appInfo, details] = await Promise.all([
        apiFetch<{ items: Result[] }>(`/api/douyin-link-search/runs/${run.id}/results?limit=2000`, {
          signal: AbortSignal.timeout(5000),
        }).catch(() => null),
        Promise.resolve().then(() => electron?.app?.getInfo?.()).catch(() => undefined),
        apiFetch<LinkSearchDiagnosticDetails>(`/api/douyin-link-search/runs/${run.id}/diagnostics`, {
          signal: AbortSignal.timeout(12000),
        }).catch(() => null),
      ])
      const items = Array.isArray(resultsData?.items) ? resultsData.items : null
      setDiagnosticsReport(formatLinkSearchDiagnostics(run, items, appInfo?.version, details))
    } finally {
      setDiagnosticsLoading(false)
    }
  }

  const copyDiagnostics = async () => {
    if (!diagnosticsReport) return
    try {
      await navigator.clipboard.writeText(diagnosticsReport)
      toast({ title: "诊断信息已复制" })
      setDiagnosticsReport(null)
    } catch {
      toast({ title: "无法访问剪贴板", description: "请选中报告文字后按 Ctrl+C 复制。", variant: "destructive" })
    }
  }

  const loadScreenshot = async (path: string) => {
    setScreenshotData(null)
    setScreenshotLoading(true)
    try {
      const data = await apiFetch<{ data_url: string }>(`/api/douyin-link-search/error-screenshot?path=${encodeURIComponent(path)}`)
      setScreenshotData(data.data_url)
    } catch (error) {
      toast({ title: "截图加载失败", description: error instanceof Error ? error.message : String(error), variant: "destructive" })
    } finally {
      setScreenshotLoading(false)
    }
  }

  return (
    <main className="space-y-5 p-6 text-white">
      <PageHeader
        title="链接搜索引流"
        description="可选填写评论文案；未填写时仅打开并浏览作品，填写后会尝试发送评论。"
        actions={<>
          <Button onClick={() => setCreateOpen(true)}><Plus className="mr-2 h-4 w-4" />新建任务</Button>
          <Button variant="outline" onClick={() => void refresh()} disabled={busy}><RefreshCw className="mr-2 h-4 w-4" />刷新</Button>
        </>}
      />

      <div className="grid gap-5 xl:grid-cols-[320px_minmax(0,1fr)]">
        <aside className="border border-white/10 bg-white/[0.025] p-3">
          <div className="relative">
            <Search className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-white/35" />
            <Input value={taskQuery} onChange={(event) => setTaskQuery(event.target.value)} placeholder="搜索任务名或链接" className="h-9 pl-9" />
          </div>
          <div className="mt-3 max-h-[calc(100vh-280px)] space-y-2 overflow-y-auto pr-1">
            {loading ? <div className="p-3 text-sm text-white/50">正在加载...</div> : !filteredTasks.length ? <div className="p-3 text-sm text-white/50">还没有链接搜索任务</div> : pagedTasks.map((task) => {
              const total = task.links.length * task.account_ids.length
              const percent = total > 0 ? Math.min(100, Math.round(((task.total_success + task.total_failed) / total) * 100)) : 0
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
                    <span className="truncate text-sm font-medium">{task.name}</span>
                    <Badge variant="outline" className={statusTone(outreachTaskStatus(task))}>{statusLabel(outreachTaskStatus(task))}</Badge>
                  </div>
                  <div className="mt-2 h-1.5 w-full overflow-hidden rounded bg-white/10">
                    <div className="h-full bg-cyan-300/70" style={{ width: `${percent}%` }} />
                  </div>
                  <div className="mt-1 flex items-center justify-between text-xs text-white/45">
                    <span>{task.account_ids.length} 账号 · {task.links.length} 链接</span>
                    <span>完成 {task.total_success} · 失败 {task.total_failed}</span>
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
                    {selectedTask.account_ids.length} 个账号 · {selectedTask.links.length} 条链接 · 并行 {selectedTask.parallel_limit}
                  </div>
                  <OutreachScheduleInfo task={selectedTask} />
                </div>
                <div className="flex flex-wrap items-center gap-2">
                  <Button size="sm" onClick={() => void startTask()} disabled={busy || isActiveTask(selectedTask.status) || Boolean(selectedTask.scheduled_at)}><Play className="mr-1 h-4 w-4" />启动</Button>
                  <OutreachScheduleControls key={selectedTask.id} task={selectedTask} disabled={busy || isActiveTask(selectedTask.status)} save={async (scheduledAt) => {
                    await apiFetch(`/api/douyin-link-search/tasks/${selectedTask.id}/schedule`, {
                      method: "POST", body: JSON.stringify({ scheduled_at: scheduledAt }),
                    })
                    await refresh()
                  }} />
                  {selectedRun && isActiveRun(selectedRun.status) ? <Button size="sm" variant="outline" onClick={() => void stopRun(selectedRun.id)} disabled={busy}><Square className="mr-1 h-4 w-4" />停止</Button> : null}
                  <Button size="sm" variant="outline" onClick={() => void deleteTask()} disabled={busy || isActiveTask(selectedTask.status)}><Trash2 className="mr-1 h-4 w-4" />删除</Button>
                </div>
              </div>

              <Tabs value={activeTab} onValueChange={setActiveTab} className="px-4 py-3">
                <TabsList className="mb-3">
                  <TabsTrigger value="overview">概览</TabsTrigger>
                  <TabsTrigger value="runs">运行记录</TabsTrigger>
                  <TabsTrigger value="results">结果</TabsTrigger>
                  <TabsTrigger value="config">配置</TabsTrigger>
                </TabsList>

                <TabsContent value="overview">
                  <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-3">
                    <StatCard
                      label="完成率"
                      value={(() => {
                        const finished = selectedTask.total_success + selectedTask.total_failed
                        return finished > 0 ? `${Math.round((selectedTask.total_success / finished) * 100)}%` : "-"
                      })()}
                      hint={`完成 ${selectedTask.total_success} / 共 ${selectedTask.total_success + selectedTask.total_failed}`}
                    />
                    <StatCard label="进入成功" value={`${selectedTask.total_entered ?? 0} 次`} hint="仅表示打开了作品" />
                    <StatCard label="评论已发送" value={`${selectedTask.total_sent ?? 0} 次`} hint="已拿到 CID" />
                    <StatCard label="已发布待确认" value={`${selectedTask.total_unconfirmed ?? 0} 次`} hint="页面显示已发布但无 CID" />
                    <StatCard label="失败" value={`${selectedTask.total_failed} 次`} hint="进入或评论失败" />
                    <StatCard label="运行次数" value={`${selectedTask.run_count} 次`} hint={`账号 ${selectedTask.account_ids.length} · 链接 ${selectedTask.links.length}`} />
                  </div>
                  <div className="mt-2 text-xs text-white/40">
                    完成 = 进入成功 + 评论已发送 + 已发布待确认；纯浏览任务只有「进入成功」，不代表评论已发送。
                  </div>
                  {latestRun ? (
                    <div className="mt-3 border border-white/10 p-3 text-sm">
                      <div className="flex flex-wrap items-center gap-2">
                        <Badge variant="outline" className={statusTone(latestRun.status)}>{statusLabel(latestRun.status)}</Badge>
                        <span className="text-xs text-white/45">运行 #{runNo(latestRun.id)} · {latestRun.started_at}</span>
                        {canCopyLinkSearchDiagnostics(latestRun) ? (
                          <Button size="sm" variant="outline" className="ml-auto" disabled={diagnosticsLoading} onClick={() => void openDiagnostics(latestRun)}>
                            <Copy className="mr-1 h-3 w-3" />复制诊断信息
                          </Button>
                        ) : null}
                      </div>
                      <div className="mt-2 text-white/70">总数 {latestRun.total_count} · 完成 {latestRun.success_count} · 失败 {latestRun.failed_count}</div>
                      {latestRun.stopped_reason ? <div className="mt-2 text-xs text-amber-200">{latestRun.stopped_reason}</div> : null}
                    </div>
                  ) : (
                    <div className="mt-3 border border-white/10 p-6 text-center text-sm text-white/45">还没有运行记录，点击右上角「启动」开始。</div>
                  )}
                </TabsContent>

                <TabsContent value="runs">
                  <Table>
                    <TableHeader>
                      <TableRow>
                        <TableHead>运行</TableHead>
                        <TableHead>状态</TableHead>
                        <TableHead>总数</TableHead>
                        <TableHead>完成</TableHead>
                        <TableHead>失败</TableHead>
                        <TableHead>开始时间</TableHead>
                        <TableHead className="text-right">操作</TableHead>
                      </TableRow>
                    </TableHeader>
                    <TableBody>
                      {pagedRuns.map((run) => (
                        <TableRow key={run.id} className="cursor-pointer" onClick={() => { setSelectedRunId(run.id); setActiveTab("results") }}>
                          <TableCell>#{runNo(run.id)}</TableCell>
                          <TableCell><Badge variant="outline" className={statusTone(run.status)}>{statusLabel(run.status)}</Badge></TableCell>
                          <TableCell>{run.total_count}</TableCell>
                          <TableCell className="text-emerald-300">{run.success_count}</TableCell>
                          <TableCell className={run.failed_count ? "text-red-300" : ""}>{run.failed_count}</TableCell>
                          <TableCell className="whitespace-nowrap text-xs text-white/50">{run.started_at}</TableCell>
                          <TableCell className="text-right">
                            {isActiveRun(run.status) ? <Button size="sm" variant="outline" onClick={(event) => { event.stopPropagation(); void stopRun(run.id) }} disabled={busy}><Square className="mr-1 h-3 w-3" />停止</Button> : null}
                            {canCopyLinkSearchDiagnostics(run) ? (
                              <Button size="sm" variant="outline" disabled={diagnosticsLoading} onClick={(event) => { event.stopPropagation(); void openDiagnostics(run) }}>
                                <Copy className="mr-1 h-3 w-3" />复制诊断信息
                              </Button>
                            ) : null}
                          </TableCell>
                        </TableRow>
                      ))}
                      {!runs.length ? <TableRow><TableCell colSpan={7} className="py-8 text-center text-white/45">尚未运行该任务。</TableCell></TableRow> : null}
                    </TableBody>
                  </Table>
                  <ListPager page={currentRunPage} total={runPageCount} onChange={setRunPage} />
                </TabsContent>

                <TabsContent value="results">
                  <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
                    <div className="flex flex-wrap items-center gap-2">
                      <Select value={selectedRunId ? String(selectedRunId) : undefined} onValueChange={(value) => setSelectedRunId(Number(value))}>
                        <SelectTrigger className="h-8 w-[160px]"><SelectValue placeholder="选择运行" /></SelectTrigger>
                        <SelectContent>{runs.map((run) => <SelectItem key={run.id} value={String(run.id)}>运行 #{runNo(run.id)} · {statusLabel(run.status)}</SelectItem>)}</SelectContent>
                      </Select>
                      <Select value={resultFilter} onValueChange={setResultFilter}>
                        <SelectTrigger className="h-8 w-[120px]"><SelectValue /></SelectTrigger>
                        <SelectContent>
                          <SelectItem value="all">全部结果</SelectItem>
                          <SelectItem value="entered">已进入视频</SelectItem>
                          <SelectItem value="sent">评论已发送</SelectItem>
                          <SelectItem value="unconfirmed">已发布待确认</SelectItem>
                          <SelectItem value="failed">失败</SelectItem>
                          <SelectItem value="pending">等待中</SelectItem>
                        </SelectContent>
                      </Select>
                    </div>
                    <div className="text-xs text-white/45">共 {filteredResults.length} 条</div>
                  </div>
                  {selectedRun ? (
                    <>
                      <Table>
                        <TableHeader>
                          <TableRow>
                            <TableHead>状态</TableHead>
                            <TableHead>账号</TableHead>
                            <TableHead>链接</TableHead>
                            <TableHead>评论</TableHead>
                            <TableHead>失败原因</TableHead>
                          </TableRow>
                        </TableHeader>
                        <TableBody>
                          {pagedResults.map((result) => (
                            <TableRow key={result.id} className="cursor-pointer" onClick={() => { setDetailResult(result); setScreenshotData(null) }}>
                              <TableCell><Badge variant="outline" className={statusTone(result.status)}>{statusLabel(result.status)}</Badge></TableCell>
                              <TableCell className="whitespace-nowrap text-xs text-white/70">{accountNameById.get(result.account_id) || result.account_id}</TableCell>
                              <TableCell className="max-w-[260px] truncate text-xs text-white/55">{result.link}</TableCell>
                              <TableCell className="max-w-[200px] truncate text-xs text-white/70">{result.comment_text || "-"}</TableCell>
                              <TableCell className="max-w-[260px] truncate text-xs text-red-300">{result.last_error || "-"}</TableCell>
                            </TableRow>
                          ))}
                          {!filteredResults.length ? <TableRow><TableCell colSpan={5} className="py-8 text-center text-white/45">没有符合条件的结果。</TableCell></TableRow> : null}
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
                    <StatCard label="并行账号数" value={`${selectedTask.parallel_limit}`} hint="同时打开的浏览器数量" />
                    <StatCard label="执行账号" value={`${selectedTask.account_ids.length} 个`} />
                    <StatCard label="链接数量" value={`${selectedTask.links.length} 条`} />
                    <StatCard label="累计" value={`完成 ${selectedTask.total_success} · 失败 ${selectedTask.total_failed}`} hint={`进入 ${selectedTask.total_entered ?? 0} · 评论 ${selectedTask.total_sent ?? 0} · 待确认 ${selectedTask.total_unconfirmed ?? 0}`} />
                  </div>
                  <div className="mt-4">
                    <div className="text-xs text-white/45">作品链接</div>
                    <div className="mt-2 space-y-1">
                      {selectedTask.links.map((link) => <a key={link} href={link} target="_blank" rel="noreferrer" className="block break-all text-xs text-cyan-300">{link}</a>)}
                    </div>
                  </div>
                  <div className="mt-4">
                    <div className="text-xs text-white/45">执行账号</div>
                    <div className="mt-2 flex flex-wrap gap-2">
                      {selectedTask.account_ids.map((id) => <Badge key={id} variant="outline">{accountNameById.get(id) || id}</Badge>)}
                    </div>
                  </div>
                  <div className="mt-4">
                    <div className="text-xs text-white/45">评论文案（每个账号随机领取一条）</div>
                    <div className="mt-2 space-y-1">
                      {(selectedTask.comment_template_items || []).map((template, index) => (
                        <div key={`${index}-${template.text}`} className="flex items-start justify-between gap-2 border border-white/10 p-2 text-sm">
                          <span className="break-words text-white/80">{index + 1}. {template.text}</span>
                          {template.image_paths?.length ? <DouyinCommentImagePreview paths={template.image_paths} /> : null}
                        </div>
                      ))}
                      {!(selectedTask.comment_template_items || []).length ? <div className="text-xs text-white/40">未配置评论文案（只进入视频，不评论）</div> : null}
                    </div>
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
            <SheetTitle>新建链接搜索任务</SheetTitle>
            <SheetDescription>粘贴作品链接，选择账号；每个账号先打开抖音首页，再新开标签页在地址栏打开链接进入视频；评论文案可选，未填写时仅浏览作品。</SheetDescription>
          </SheetHeader>
          <div className="mt-5 space-y-5">
            <div>
              <Label>任务名称</Label>
              <Input value={name} onChange={(event) => setName(event.target.value)} placeholder="例如：重点作品引流" />
            </div>
            <div>
              <Label>作品链接 <span className="font-normal text-white/40">（每行一条，支持分享口令 / 短链 / video / note 链接，最多 50 条）</span></Label>
              <Textarea
                value={links}
                onChange={(event) => setLinks(event.target.value)}
                placeholder={"5.66 复制打开抖音... https://v.douyin.com/xxxx/ 复制此链接\nhttps://www.douyin.com/video/7691257861309058339\nhttps://www.douyin.com/note/7078964793431870754"}
                className="min-h-[110px]"
              />
            </div>
            <div>
              <div className="flex flex-wrap items-center justify-between gap-2">
                <Label>执行账号 <span className="font-normal text-white/40">（已选 {selectedAccounts.length} 个）</span></Label>
                <div className="flex items-center gap-2">
                  <Input value={accountQuery} onChange={(event) => setAccountQuery(event.target.value)} placeholder="搜索账号" className="h-8 w-[140px] text-xs" />
                  <Button size="sm" variant="outline" onClick={() => setSelectedAccounts(filteredAccounts.map(accountId))}>全选</Button>
                  <Button size="sm" variant="outline" onClick={() => setSelectedAccounts([])}>清空</Button>
                </div>
              </div>
              <div className="mt-2 max-h-48 overflow-y-auto border border-white/10 p-2">
                {filteredAccounts.map((account) => {
                  const id = accountId(account)
                  return (
                    <label key={id} className="flex cursor-pointer items-center gap-2 px-1 py-1.5 text-sm hover:bg-white/5">
                      <Checkbox checked={selectedAccounts.includes(id)} onCheckedChange={() => toggleAccount(id)} />
                      <span className="truncate">{accountName(account)}</span>
                    </label>
                  )
                })}
                {!filteredAccounts.length ? <div className="p-2 text-xs text-white/40">没有匹配的抖音账号</div> : null}
              </div>
            </div>
            <div>
              <Label>评论文案 <span className="font-normal text-white/40">（可选，1–20 条，每条最多 1 张图；不填则只打开作品浏览并保留窗口）</span></Label>
              <div className="mt-2">
                <DouyinCommentTemplateEditor value={commentTemplates} onChange={setCommentTemplates} onUploadingChange={setUploadingCommentImage} disabled={busy} />
              </div>
            </div>
            <div>
              <Label>并行账号数量 <span className="font-normal text-white/40">（1–10；浏览器按 20–30 秒随机间隔依次打开，避免内存突增）</span></Label>
              <Input type="number" min={1} max={10} value={parallelLimit} onChange={(event) => setParallelLimit(event.target.value)} />
            </div>
          </div>
          <SheetFooter className="mt-6 flex-row justify-end gap-2">
            <Button variant="outline" onClick={() => setCreateOpen(false)} disabled={busy}>取消</Button>
            <Button onClick={() => void createTask()} disabled={busy || uploadingCommentImage || !links.trim() || !selectedAccounts.length}>
              {busy ? "创建中..." : "创建任务"}
            </Button>
          </SheetFooter>
        </SheetContent>
      </Sheet>

      <Sheet open={Boolean(detailResult)} onOpenChange={(open) => { if (!open) { setDetailResult(null); setScreenshotData(null) } }}>
        <SheetContent side="right" className="w-full overflow-y-auto sm:max-w-xl">
          <SheetHeader>
            <SheetTitle>链接搜索结果 #{detailResult?.id}</SheetTitle>
            <SheetDescription>{detailResult ? `${statusLabel(detailResult.status)} · ${accountNameById.get(detailResult.account_id) || detailResult.account_id}` : ""}</SheetDescription>
          </SheetHeader>
          {detailResult ? (
            <div className="mt-5 space-y-4 text-sm">
              <div className="flex flex-wrap items-center gap-2">
                <Badge variant="outline" className={statusTone(detailResult.status)}>{statusLabel(detailResult.status)}</Badge>
                <a className="text-xs text-cyan-300" href={detailResult.link} target="_blank" rel="noreferrer"><ExternalLink className="inline h-3 w-3" /> 打开链接</a>
              </div>
              <div>
                <div className="text-xs text-white/45">作品链接</div>
                <div className="mt-1 break-all text-white/80">{detailResult.link}</div>
              </div>
              <div>
                <div className="text-xs text-white/45">视频 ID</div>
                <div className="mt-1 text-white/70">{detailResult.aweme_id}</div>
              </div>
              {detailResult.comment_text ? (
                <div>
                  <div className="text-xs text-white/45">评论内容</div>
                  <div className="mt-1 text-white/80">{detailResult.comment_text}</div>
                </div>
              ) : null}
              {detailResult.cid ? (
                <div>
                  <div className="text-xs text-white/45">CID</div>
                  <div className="mt-1 break-all text-emerald-300">{detailResult.cid}</div>
                </div>
              ) : null}
              {detailResult.sent_at ? (
                <div>
                  <div className="text-xs text-white/45">发送时间</div>
                  <div className="mt-1 text-white/70">{detailResult.sent_at}</div>
                </div>
              ) : null}
              {detailResult.last_error ? <div className="border border-red-400/25 bg-red-400/10 p-3 text-red-200">{detailResult.last_error}</div> : null}
              {detailResult.error_screenshot ? (
                <div>
                  <Button size="sm" variant="outline" onClick={() => {
                    if (screenshotData) { setScreenshotData(null); return }
                    void loadScreenshot(detailResult.error_screenshot!)
                  }} disabled={screenshotLoading}>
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
      <Dialog open={diagnosticsReport !== null} onOpenChange={(open) => { if (!open) setDiagnosticsReport(null) }}>
        <DialogContent className="w-[calc(100%_-_2rem)] sm:max-w-3xl">
          <DialogHeader>
            <DialogTitle>链接搜索诊断信息</DialogTitle>
            <DialogDescription>预览失败明细和本次运行的日志节选，复制后可手动发送给技术支持。</DialogDescription>
          </DialogHeader>
          <Textarea
            aria-label="诊断报告内容"
            readOnly
            rows={20}
            value={diagnosticsReport ?? ""}
            className="max-h-[45vh] resize-none font-mono text-xs"
          />
          <DialogFooter>
            <Button onClick={() => void copyDiagnostics()}><Copy className="mr-1 h-4 w-4" />复制</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </main>
  )
}
