"use client"

import { useCallback, useEffect, useMemo, useState } from "react"
import { ExternalLink, Play, RefreshCw, Search, Square, Trash2 } from "lucide-react"

import { PageHeader, PageSection } from "@/components/layout/page-scaffold"
import { createEmptyDouyinCommentTemplate, DouyinCommentImagePreview, DouyinCommentTemplateEditor, type DouyinCommentTemplateDraft } from "@/components/douyin-comment-template-editor"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { Textarea } from "@/components/ui/textarea"
import { useToast } from "@/components/ui/use-toast"

type Account = { account_id?: string; id?: string; name?: string; original_name?: string; user_id?: string; platform?: string }
type Task = {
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
type ApiEnvelope<T> = { success?: boolean; message?: string; detail?: string; data?: T }

async function apiFetch<T>(url: string, options?: Parameters<typeof fetch>[1]): Promise<T> {
  const response = await fetch(url, {
    ...options,
    headers: { "Content-Type": "application/json", ...options?.headers },
  })
  const payload = (await response.json().catch(() => ({}))) as ApiEnvelope<T>
  if (!response.ok || payload.success === false) throw new Error(payload.detail || payload.message || `HTTP ${response.status}`)
  return payload.data as T
}

function accountId(account: Account) { return String(account.account_id || account.id || "") }
function accountName(account: Account) { return String(account.name || account.original_name || account.user_id || accountId(account)) }
function statusLabel(status: string) {
  return ({ ready: "待启动", queued: "已排队", running: "执行中", waiting_verification: "等待人工验证", completed: "已完成", failed: "失败", cancelled: "已停止", pending: "待发送", sending: "发送中", sent: "已发送", published_unconfirmed: "已发布待确认" } as Record<string, string>)[status] || status
}
function isActiveRun(status: string) { return ["queued", "running", "waiting_verification"].includes(status) }
function splitLines(value: string) { return value.split(/\r?\n|,|，/).map((item) => item.trim()).filter(Boolean) }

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

  const douyinAccounts = useMemo(() => accounts.filter((item) => item.platform === "douyin"), [accounts])
  const selectedTask = tasks.find((task) => task.id === selectedTaskId) || null
  const selectedTaskAccount = selectedTask ? douyinAccounts.find((item) => accountId(item) === selectedTask.account_id) : null
  const selectedRun = runs.find((run) => run.id === selectedRunId) || null
  const validCommentTemplates = commentTemplates.filter((item) => item.text.trim())

  const loadTasks = useCallback(async () => {
    const payload = await apiFetch<{ items: Task[] }>("/api/douyin-search-outreach/tasks?limit=500")
    const items = payload.items || []
    setTasks(items)
    setSelectedTaskId((current) => current && items.some((item) => item.id === current) ? current : items[0]?.id || null)
  }, [])

  const loadRuns = useCallback(async (taskId: number) => {
    const payload = await apiFetch<{ items: Run[] }>(`/api/douyin-search-outreach/tasks/${taskId}/runs?limit=200`)
    const items = payload.items || []
    setRuns(items)
    setSelectedRunId((current) => current && items.some((item) => item.id === current) ? current : items[0]?.id || null)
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
  useEffect(() => { setResults([]); setSelectedRunId(null) }, [selectedTaskId])
  useEffect(() => {
    if (!runs.some((run) => isActiveRun(run.status))) return
    const timer = window.setInterval(() => { void refresh() }, 3000)
    return () => window.clearInterval(timer)
  }, [refresh, runs])

  const createTask = async () => {
    setBusy(true)
    try {
      const result = await apiFetch<{ task: Task }>("/api/douyin-search-outreach/tasks", {
        method: "POST",
        body: JSON.stringify({
          name: name.trim(),
          account_id: account,
          keywords: splitLines(keywords),
          comment_templates: validCommentTemplates.map(({ text, image_paths }) => ({ text: text.trim(), image_paths })),
          max_videos_per_keyword: Number(maxVideos),
          send_count_per_run: Number(sendCount),
          daily_send_limit: Number(dailyLimit),
        }),
      })
      setName("")
      setKeywords("")
      setCommentTemplates([createEmptyDouyinCommentTemplate()])
      setSelectedTaskId(result.task.id)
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
    <main className="space-y-6 p-6 text-white">
      <PageHeader title="抖音搜索引流" description="独立执行关键词搜索、随机浏览和一级评论发送，不影响原有引流评论与 AI 回复模块。" />

      <PageSection title="创建搜索引流任务" description="关键词和文案均可多行填写。执行时使用账号的养号浏览器环境、稳定指纹和绑定代理。">
        <div className="grid gap-4 md:grid-cols-2 xl:grid-cols-3">
          <div><Label>任务名称</Label><Input value={name} onChange={(event) => setName(event.target.value)} placeholder="例如：育儿搜索引流" /></div>
          <div><Label>执行账号</Label><Select value={account} onValueChange={setAccount}><SelectTrigger><SelectValue placeholder="选择抖音账号" /></SelectTrigger><SelectContent>{douyinAccounts.map((item) => <SelectItem key={accountId(item)} value={accountId(item)}>{accountName(item)}</SelectItem>)}</SelectContent></Select></div>
          <div><Label>每关键词候选视频数</Label><Input type="number" min={1} max={30} value={maxVideos} onChange={(event) => setMaxVideos(event.target.value)} /></div>
          <div><Label>每次发送数量</Label><Input type="number" min={1} max={20} value={sendCount} onChange={(event) => setSendCount(event.target.value)} /></div>
          <div><Label>每日总发送上限</Label><Input type="number" min={1} max={50} value={dailyLimit} onChange={(event) => setDailyLimit(event.target.value)} /></div>
          <div className="flex items-end"><Button onClick={createTask} disabled={busy || uploadingCommentImage || !account || !name.trim() || !keywords.trim() || !validCommentTemplates.length}><Search className="mr-2 h-4 w-4" />创建任务</Button></div>
          <div className="md:col-span-2"><Label>搜索关键词</Label><Textarea value={keywords} onChange={(event) => setKeywords(event.target.value)} placeholder="科学育儿&#10;儿童营养&#10;亲子互动" /></div>
          <div className="md:col-span-2"><DouyinCommentTemplateEditor value={commentTemplates} onChange={setCommentTemplates} onUploadingChange={setUploadingCommentImage} disabled={busy} /></div>
        </div>
      </PageSection>

      <PageSection title="任务列表" description="同一账号不能同时运行养号和搜索引流。代理失效、登录异常、验证码或评论发送失败时会停止后续发送并保留失败记录。">
        {loading ? <div className="text-sm text-white/60">正在加载...</div> : tasks.length === 0 ? <div className="text-sm text-white/60">暂无搜索引流任务</div> : <div className="space-y-2">{tasks.map((task) => <button key={task.id} className={`flex w-full items-center justify-between gap-3 border p-3 text-left ${selectedTaskId === task.id ? "border-cyan-400/70 bg-cyan-400/10" : "border-white/10 bg-white/[0.03]"}`} onClick={() => setSelectedTaskId(task.id)}><span className="min-w-0"><span className="block truncate font-medium">{task.name}</span><span className="text-xs text-white/50">关键词 {task.keywords.join("、")} · 今日已发 {task.daily_sent_count}/{task.daily_send_limit}</span></span><span className="flex shrink-0 items-center gap-2"><Badge variant="outline">{statusLabel(task.status)}</Badge><span className="text-xs text-white/50">累计 {task.total_sent_count} 条</span></span></button>)}</div>}
      </PageSection>

      {selectedTask && <>
        <PageSection title={`任务配置 · ${selectedTask.name}`} description="点击任务后查看该任务当前保存的搜索关键词、执行账号、发送限制和评论文案。">
          <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-4">
            <div className="border border-white/10 p-3"><div className="text-xs text-white/50">执行账号</div><div className="mt-1 break-all text-sm">{selectedTaskAccount ? accountName(selectedTaskAccount) : selectedTask.account_id}</div></div>
            <div className="border border-white/10 p-3"><div className="text-xs text-white/50">每关键词候选视频数</div><div className="mt-1 text-sm">{selectedTask.max_videos_per_keyword} 个</div></div>
            <div className="border border-white/10 p-3"><div className="text-xs text-white/50">单次发送上限</div><div className="mt-1 text-sm">{selectedTask.send_count_per_run} 条</div></div>
            <div className="border border-white/10 p-3"><div className="text-xs text-white/50">每日发送上限</div><div className="mt-1 text-sm">{selectedTask.daily_send_limit} 条，剩余 {selectedTask.daily_remaining} 条</div></div>
          </div>
          <div className="mt-3 border border-white/10 p-3"><div className="text-xs text-white/50">搜索关键词</div><div className="mt-2 flex flex-wrap gap-2">{selectedTask.keywords.map((keyword) => <Badge key={keyword} variant="outline">{keyword}</Badge>)}</div></div>
          <div className="mt-3 space-y-2"><div className="text-xs text-white/50">评论文案</div>{(selectedTask.comment_template_items || selectedTask.comment_templates.map((text) => ({ text, image_paths: [] }))).map((template, index) => <div key={`${index}-${template.text}`} className="flex flex-wrap items-center justify-between gap-2 border border-white/10 p-3"><span className="min-w-0 break-words text-sm">{index + 1}. {template.text}</span><span className="shrink-0 text-xs text-white/50">{template.image_paths?.length ? <DouyinCommentImagePreview paths={template.image_paths} /> : "纯文字"}</span></div>)}</div>
        </PageSection>
        <PageSection title={`执行任务 · ${selectedTask.name}`} description={`单次最多发送 ${selectedTask.send_count_per_run} 条，当前今日剩余 ${selectedTask.daily_remaining} 条。每个关键词会先依次浏览该关键词的全部候选视频，完成后才切换到下一个关键词。`}>
          <div className="flex flex-wrap items-center gap-2"><Badge variant="outline">{statusLabel(selectedTask.status)}</Badge><Button onClick={startTask} disabled={busy || selectedTask.status === "queued" || selectedTask.status === "running" || selectedTask.status === "waiting_verification" || selectedTask.daily_remaining <= 0}><Play className="mr-2 h-4 w-4" />启动搜索引流</Button><Button variant="outline" onClick={() => void refresh()} disabled={busy}><RefreshCw className="mr-2 h-4 w-4" />刷新</Button><Button variant="outline" onClick={deleteTask} disabled={busy || selectedTask.status === "queued" || selectedTask.status === "running" || selectedTask.status === "waiting_verification"}><Trash2 className="mr-2 h-4 w-4" />删除任务</Button></div>
          {selectedTask.last_error && <div className="mt-4 border border-red-400/30 bg-red-400/10 p-3 text-sm text-red-200">{selectedTask.last_error}{selectedTask.last_error_screenshot ? `；现场截图：${selectedTask.last_error_screenshot}` : ""}</div>}
        </PageSection>

        <PageSection title="运行记录" description="运行中会每三秒刷新；等待人工验证时，请在该账号浏览器内完成验证，最多等待三分钟。">
          <div className="space-y-2">{runs.map((run) => <button key={run.id} className={`flex w-full flex-col gap-2 border p-3 text-left lg:flex-row lg:items-center ${selectedRunId === run.id ? "border-cyan-400/70 bg-cyan-400/10" : "border-white/10"}`} onClick={() => setSelectedRunId(run.id)}><span className="min-w-0 flex-1"><span className="flex flex-wrap items-center gap-2"><Badge variant="outline">{statusLabel(run.status)}</Badge><span className="text-xs text-white/50">运行 #{run.id} · {run.started_at}</span></span><span className="mt-1 block text-sm text-white/75">候选 {run.candidate_count} · 选中 {run.selected_count} · 已发 {run.sent_count} · 待确认 {run.unconfirmed_count || 0} · 失败 {run.failed_count}{run.current_keyword ? ` · 当前关键词：${run.current_keyword}` : ""}</span>{run.stopped_reason && <span className="mt-1 block text-xs text-amber-200">{run.stopped_reason}</span>}{run.last_error && <span className="mt-1 block text-xs text-red-300">{run.last_error}{run.error_screenshot ? `；截图：${run.error_screenshot}` : ""}</span>}</span>{isActiveRun(run.status) && <Button size="sm" variant="outline" onClick={(event) => { event.stopPropagation(); void stopRun(run.id) }} disabled={busy}><Square className="mr-1 h-4 w-4" />停止</Button>}</button>)}{!runs.length && <div className="text-sm text-white/60">尚未运行该任务。</div>}</div>
        </PageSection>

        <PageSection title={selectedRun ? `发送明细 · 运行 #${selectedRun.id}` : "发送明细"} description="仅获得抖音评论 CID 的记录才标为已发送。验证码后页面显示已发布但缺少 CID 时，会标为待确认并停止后续发送。">
          {selectedRun ? <div className="space-y-2">{results.map((result) => <div key={result.id} className="flex flex-col gap-2 border border-white/10 p-3 lg:flex-row lg:items-center"><div className="min-w-0 flex-1"><div className="flex flex-wrap items-center gap-2"><Badge variant="outline">{statusLabel(result.status)}</Badge><span className="text-xs text-white/50">关键词：{result.keyword} · 视频 {result.aweme_id}</span><a className="text-xs text-cyan-300" href={result.video_url} target="_blank" rel="noreferrer"><ExternalLink className="inline h-3 w-3" />打开视频</a></div><div className="mt-2 text-sm">{result.title || "未读取到视频标题"}</div><div className="mt-1 flex flex-wrap items-center gap-2 text-sm text-white/70"><span>评论：{result.comment_text}</span>{result.image_paths?.length ? <DouyinCommentImagePreview paths={result.image_paths} /> : null}</div>{result.cid && <div className="mt-1 text-xs text-emerald-300">CID：{result.cid}</div>}{result.last_error && <div className={`mt-1 text-xs ${result.status === "published_unconfirmed" ? "text-amber-200" : "text-red-300"}`}>{result.last_error}{result.error_screenshot ? `；截图：${result.error_screenshot}` : ""}</div>}</div></div>)}{!results.length && <div className="text-sm text-white/60">该运行尚未产生视频发送记录。</div>}</div> : <div className="text-sm text-white/60">请先选择一条运行记录。</div>}
        </PageSection>
      </>}
    </main>
  )
}
