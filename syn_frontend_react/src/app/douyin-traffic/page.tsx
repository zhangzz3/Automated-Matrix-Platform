"use client"

import { useCallback, useEffect, useMemo, useState } from "react"
import { ExternalLink, MessageSquare, Plus, RefreshCw, Save, Search, Send, SkipForward, Sparkles, Trash2 } from "lucide-react"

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
type TrafficTask = {
  id: number
  name: string
  account_id: string
  keywords: string[]
  comment_templates: string[]
  comment_template_items?: Array<{ text: string; image_paths: string[] }>
  max_videos_per_keyword: number
  daily_send_limit: number
  status: string
  last_error?: string | null
  last_error_screenshot?: string | null
  video_count: number
  pending_review_count: number
  sent_count: number
  failed_count: number
}
type TrafficVideo = { id: number; aweme_id: string; video_url: string; title?: string; author_name?: string; cover_url?: string; status: string; keyword: string }
type TrafficJob = { id: number; video_id: number; aweme_id: string; video_url: string; title?: string; comment_text: string; image_paths?: string[]; status: string; last_error?: string | null; error_screenshot?: string | null; cid?: string | null }
type TrafficComment = {
  id: number
  video_id: number
  aweme_id: string
  video_url: string
  title?: string
  commenter_name?: string | null
  comment_text: string
  like_count: number
  comment_time?: string | null
  comment_level: number
  is_author_comment: number
  matched_keywords: string[]
  filter_status: string
  ai_status: string
  ai_intent?: string | null
  ai_decision?: string | null
  ai_confidence?: number | null
  ai_reply?: string | null
  ai_risk_flags?: string[]
  ai_facts_used?: string[]
  ai_reason?: string | null
  ai_model_name?: string | null
  ai_analyzed_at?: string | null
  ai_error?: string | null
}
type TrafficCommentReplyJob = {
  id: number
  comment_db_id: number
  aweme_id: string
  comment_id: string
  reply_text: string
  status: string
  attempts: number
  last_error?: string | null
  sent_at?: string | null
  comment_text?: string | null
  commenter_name?: string | null
  title?: string | null
  video_url?: string | null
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
  return ({ draft: "草稿", searching: "搜索中", collecting_comments: "评论采集中", ready: "待处理", failed: "失败", discovered: "已发现", queued: "已排队", commented: "已评论", pending_review: "待审核", sending: "发送中", sent: "已发送", skipped: "已跳过" } as Record<string, string>)[status] || status
}
function aiStatusLabel(status: string) {
  return ({ not_analyzed: "待分析", approved: "AI建议通过", manual_review: "人工复核", ignored: "已忽略", failed: "分析失败", queued: "已进入发送队列", sent: "已发送" } as Record<string, string>)[status] || status
}

export default function DouyinTrafficPage() {
  const { toast } = useToast()
  const [accounts, setAccounts] = useState<Account[]>([])
  const [tasks, setTasks] = useState<TrafficTask[]>([])
  const [selectedTaskId, setSelectedTaskId] = useState<number | null>(null)
  const [videos, setVideos] = useState<TrafficVideo[]>([])
  const [jobs, setJobs] = useState<TrafficJob[]>([])
  const [comments, setComments] = useState<TrafficComment[]>([])
  const [commentReplyJobs, setCommentReplyJobs] = useState<TrafficCommentReplyJob[]>([])
  const [loading, setLoading] = useState(true)
  const [busy, setBusy] = useState(false)
  const [selectedVideoIds, setSelectedVideoIds] = useState<number[]>([])
  const [name, setName] = useState("")
  const [account, setAccount] = useState("")
  const [keywords, setKeywords] = useState("")
  const [commentTemplates, setCommentTemplates] = useState<DouyinCommentTemplateDraft[]>([createEmptyDouyinCommentTemplate()])
  const [uploadingCommentImage, setUploadingCommentImage] = useState(false)
  const [maxVideos, setMaxVideos] = useState("10")
  const [dailyLimit, setDailyLimit] = useState("5")
  const [commentOverride, setCommentOverride] = useState("")
  const [commentLimit, setCommentLimit] = useState("20")
  const [commentFilter, setCommentFilter] = useState("all")
  const [selectedCommentIds, setSelectedCommentIds] = useState<number[]>([])
  const [commentDrafts, setCommentDrafts] = useState<Record<number, string>>({})

  const douyinAccounts = useMemo(() => accounts.filter((item) => item.platform === "douyin"), [accounts])
  const selectedTask = tasks.find((item) => item.id === selectedTaskId) || null
  const validCommentTemplates = commentTemplates.filter((item) => item.text.trim())

  const loadTasks = useCallback(async () => {
    const result = await apiFetch<{ items: TrafficTask[] }>("/api/douyin-traffic/tasks?limit=500")
    setTasks(result.items || [])
    setSelectedTaskId((current) => current || result.items?.[0]?.id || null)
  }, [])

  const loadTaskData = useCallback(async (taskId: number) => {
    const [videoResult, jobResult, commentReplyJobResult] = await Promise.all([
      apiFetch<{ items: TrafficVideo[] }>(`/api/douyin-traffic/tasks/${taskId}/videos?limit=1000`),
      apiFetch<{ items: TrafficJob[] }>(`/api/douyin-traffic/tasks/${taskId}/jobs?limit=1000`),
      apiFetch<{ items: TrafficCommentReplyJob[] }>(`/api/douyin-traffic/tasks/${taskId}/comment-reply-jobs?limit=1000`),
    ])
    setVideos(videoResult.items || [])
    setJobs(jobResult.items || [])
    setCommentReplyJobs(commentReplyJobResult.items || [])
    const commentResult = await apiFetch<{ items: TrafficComment[] }>(`/api/douyin-traffic/tasks/${taskId}/comments?limit=1000`)
    const nextComments = commentResult.items || []
    setComments(nextComments)
    setSelectedCommentIds((current) => current.filter((id) => nextComments.some((comment) => comment.id === id)))
    setCommentDrafts((current) => Object.fromEntries(nextComments.map((comment) => {
      const currentDraft = current[comment.id]
      return [comment.id, currentDraft?.trim() ? currentDraft : comment.ai_reply ?? currentDraft ?? ""]
    })))
  }, [])

  const load = useCallback(async () => {
    setLoading(true)
    try {
      const accountPayload = await fetch("/api/accounts?limit=1000").then((response) => response.json())
      const accountItems = Array.isArray(accountPayload) ? accountPayload : Array.isArray(accountPayload?.data) ? accountPayload.data : []
      setAccounts(accountItems)
      await loadTasks()
    } catch (error) {
      toast({ title: "加载失败", description: error instanceof Error ? error.message : String(error), variant: "destructive" })
    } finally {
      setLoading(false)
    }
  }, [loadTasks, toast])

  useEffect(() => { void load() }, [load])
  useEffect(() => { if (selectedTaskId) void loadTaskData(selectedTaskId) }, [loadTaskData, selectedTaskId])
  useEffect(() => {
    setSelectedVideoIds([])
    setSelectedCommentIds([])
    setCommentDrafts({})
    setCommentReplyJobs([])
  }, [selectedTaskId])

  const createTask = async () => {
    setBusy(true)
    try {
      const result = await apiFetch<{ task: TrafficTask }>("/api/douyin-traffic/tasks", {
        method: "POST",
        body: JSON.stringify({
          name: name.trim(), account_id: account, keywords: keywords.split(/\r?\n|,|，/).map((item) => item.trim()).filter(Boolean),
          comment_templates: validCommentTemplates.map(({ text, image_paths }) => ({ text: text.trim(), image_paths })),
          max_videos_per_keyword: Number(maxVideos), daily_send_limit: Number(dailyLimit),
        }),
      })
      setName(""); setKeywords(""); setCommentTemplates([createEmptyDouyinCommentTemplate()]); setSelectedTaskId(result.task.id)
      await loadTasks()
      toast({ title: "任务已创建" })
    } catch (error) {
      toast({ title: "创建失败", description: error instanceof Error ? error.message : String(error), variant: "destructive" })
    } finally { setBusy(false) }
  }

  const searchTask = async () => {
    if (!selectedTaskId) return
    setBusy(true)
    try {
      await apiFetch(`/api/douyin-traffic/tasks/${selectedTaskId}/search`, { method: "POST" })
      await Promise.all([loadTasks(), loadTaskData(selectedTaskId)])
      toast({ title: "视频搜索完成" })
    } catch (error) {
      toast({ title: "搜索失败", description: error instanceof Error ? error.message : String(error), variant: "destructive" })
      await loadTasks()
    } finally { setBusy(false) }
  }

  const queueSelected = async () => {
    if (!selectedTaskId || !selectedVideoIds.length) return
    setBusy(true)
    try {
      await apiFetch(`/api/douyin-traffic/tasks/${selectedTaskId}/queue`, { method: "POST", body: JSON.stringify({ video_ids: selectedVideoIds, comment_text: commentOverride.trim() || null }) })
      setSelectedVideoIds([]); await Promise.all([loadTasks(), loadTaskData(selectedTaskId)])
      toast({ title: "已进入待审核队列" })
    } catch (error) { toast({ title: "排队失败", description: error instanceof Error ? error.message : String(error), variant: "destructive" }) }
    finally { setBusy(false) }
  }

  const collectComments = async () => {
    if (!selectedTaskId || !selectedVideoIds.length) return
    setBusy(true)
    try {
      const result = await apiFetch<{ comments_collected: number; matched_count: number; errors: Array<{ error: string }> }>(
        `/api/douyin-traffic/tasks/${selectedTaskId}/comments/collect`,
        {
          method: "POST",
          body: JSON.stringify({ video_ids: selectedVideoIds, limit: Number(commentLimit) }),
        },
      )
      await Promise.all([loadTasks(), loadTaskData(selectedTaskId)])
      toast({ title: "一级评论采集完成", description: `采集 ${result.comments_collected} 条，关键词命中 ${result.matched_count} 条${result.errors?.length ? `，失败 ${result.errors.length} 个视频` : ""}` })
    } catch (error) {
      toast({ title: "评论采集失败", description: error instanceof Error ? error.message : String(error), variant: "destructive" })
      await loadTasks()
    } finally { setBusy(false) }
  }

  const analyzeComments = async (force = false) => {
    if (!selectedTaskId || !selectedCommentIds.length) return
    setBusy(true)
    try {
      const result = await apiFetch<{ analyzed_count: number; failed_count: number; errors: Array<{ error: string }> }>(
        `/api/douyin-traffic/tasks/${selectedTaskId}/comments/analyze`,
        {
          method: "POST",
          body: JSON.stringify({ comment_ids: selectedCommentIds, force }),
        },
      )
      await Promise.all([loadTasks(), loadTaskData(selectedTaskId)])
      toast({ title: "AI 评论分析完成", description: `处理 ${result.analyzed_count} 条${result.failed_count ? `，失败 ${result.failed_count} 条，已转人工` : ""}` })
    } catch (error) {
      toast({ title: "AI 分析失败", description: error instanceof Error ? error.message : String(error), variant: "destructive" })
      await loadTaskData(selectedTaskId)
    } finally { setBusy(false) }
  }

  const saveCommentDraft = async (commentId: number) => {
    if (!selectedTaskId) return
    const replyText = String(commentDrafts[commentId] || "").trim()
    if (!replyText) return
    setBusy(true)
    try {
      await apiFetch(`/api/douyin-traffic/tasks/${selectedTaskId}/comments/${commentId}/draft`, {
        method: "PATCH",
        body: JSON.stringify({ reply_text: replyText }),
      })
      await loadTaskData(selectedTaskId)
      toast({ title: "回复草稿已保存" })
    } catch (error) {
      toast({ title: "草稿保存失败", description: error instanceof Error ? error.message : String(error), variant: "destructive" })
    } finally { setBusy(false) }
  }

  const queueCommentReply = async (commentId: number) => {
    if (!selectedTaskId) return
    const replyText = String(commentDrafts[commentId] || comments.find((comment) => comment.id === commentId)?.ai_reply || "").trim()
    if (!replyText) return
    setBusy(true)
    try {
      await apiFetch(`/api/douyin-traffic/tasks/${selectedTaskId}/comments/${commentId}/reply/queue`, {
        method: "POST",
        body: JSON.stringify({ reply_text: replyText }),
      })
      setSelectedCommentIds((current) => current.filter((id) => id !== commentId))
      await Promise.all([loadTasks(), loadTaskData(selectedTaskId)])
      toast({ title: "已确认进入回复队列" })
    } catch (error) {
      toast({ title: "进入队列失败", description: error instanceof Error ? error.message : String(error), variant: "destructive" })
    } finally { setBusy(false) }
  }

  const sendCommentReplyJob = async (jobId: number) => {
    setBusy(true)
    try {
      await apiFetch(`/api/douyin-traffic/comment-reply-jobs/${jobId}/send`, { method: "POST" })
      if (selectedTaskId) await Promise.all([loadTasks(), loadTaskData(selectedTaskId)])
      toast({ title: "评论回复已发送" })
    } catch (error) {
      toast({ title: "评论回复发送失败", description: error instanceof Error ? error.message : String(error), variant: "destructive" })
      if (selectedTaskId) await loadTaskData(selectedTaskId)
    } finally { setBusy(false) }
  }

  const skipCommentReplyJob = async (jobId: number) => {
    setBusy(true)
    try {
      await apiFetch(`/api/douyin-traffic/comment-reply-jobs/${jobId}/skip`, { method: "POST" })
      if (selectedTaskId) await Promise.all([loadTasks(), loadTaskData(selectedTaskId)])
      toast({ title: "评论回复任务已跳过" })
    } catch (error) {
      toast({ title: "跳过失败", description: error instanceof Error ? error.message : String(error), variant: "destructive" })
    } finally { setBusy(false) }
  }

  const sendJob = async (jobId: number) => {
    setBusy(true)
    try {
      await apiFetch(`/api/douyin-traffic/jobs/${jobId}/send`, { method: "POST" })
      if (selectedTaskId) await Promise.all([loadTasks(), loadTaskData(selectedTaskId)])
      toast({ title: "引流评论已发送" })
    } catch (error) { toast({ title: "发送失败", description: error instanceof Error ? error.message : String(error), variant: "destructive" }) }
    finally { setBusy(false) }
  }

  const skipJob = async (jobId: number) => {
    setBusy(true)
    try { await apiFetch(`/api/douyin-traffic/jobs/${jobId}/skip`, { method: "POST" }); if (selectedTaskId) await Promise.all([loadTasks(), loadTaskData(selectedTaskId)]) }
    catch (error) { toast({ title: "跳过失败", description: error instanceof Error ? error.message : String(error), variant: "destructive" }) }
    finally { setBusy(false) }
  }

  const deleteTask = async () => {
    if (!selectedTaskId) return
    setBusy(true)
    try { await apiFetch(`/api/douyin-traffic/tasks/${selectedTaskId}`, { method: "DELETE" }); setSelectedTaskId(null); await loadTasks(); toast({ title: "任务已删除" }) }
    catch (error) { toast({ title: "删除失败", description: error instanceof Error ? error.message : String(error), variant: "destructive" }) }
    finally { setBusy(false) }
  }

  return (
    <main className="space-y-6 p-6 text-white">
      <PageHeader title="抖音引流评论" description="按关键词搜索视频，选择目标视频后生成待审核的一级引流评论。" />
      <PageSection title="创建引流任务" description="每行一个关键词或一条评论文案。搜索和发送使用同一个抖音账号及其绑定网络。">
        <div className="grid gap-4 md:grid-cols-2 xl:grid-cols-4">
          <div><Label>任务名称</Label><Input value={name} onChange={(event) => setName(event.target.value)} placeholder="例如：育儿关键词引流" /></div>
          <div><Label>执行账号</Label><Select value={account} onValueChange={setAccount}><SelectTrigger><SelectValue placeholder="选择抖音账号" /></SelectTrigger><SelectContent>{douyinAccounts.map((item) => <SelectItem key={accountId(item)} value={accountId(item)}>{accountName(item)}</SelectItem>)}</SelectContent></Select></div>
          <div><Label>每个关键词最多视频数</Label><Input type="number" min={1} max={30} value={maxVideos} onChange={(event) => setMaxVideos(event.target.value)} /></div>
          <div><Label>每日最多发送数</Label><Input type="number" min={1} max={50} value={dailyLimit} onChange={(event) => setDailyLimit(event.target.value)} /></div>
          <div className="md:col-span-2"><Label>搜索关键词</Label><Textarea value={keywords} onChange={(event) => setKeywords(event.target.value)} placeholder="科学育儿\n儿童营养" /></div>
          <div className="md:col-span-2"><DouyinCommentTemplateEditor value={commentTemplates} onChange={setCommentTemplates} onUploadingChange={setUploadingCommentImage} disabled={busy} /></div>
        </div>
        <Button className="mt-4" onClick={createTask} disabled={busy || uploadingCommentImage || !name.trim() || !account || !keywords.trim() || !validCommentTemplates.length}><Plus className="mr-2 h-4 w-4" />创建任务</Button>
      </PageSection>

      <PageSection title="任务列表" description="先选择任务，再执行搜索。搜索只负责发现视频，不会自动发送评论。">
        {loading ? <div className="text-sm text-white/60">正在加载...</div> : tasks.length === 0 ? <div className="text-sm text-white/60">暂无引流任务</div> : <div className="space-y-2">{tasks.map((task) => <button key={task.id} className={`flex w-full items-center justify-between border p-3 text-left ${selectedTaskId === task.id ? "border-cyan-400/70 bg-cyan-400/10" : "border-white/10 bg-white/[0.03]"}`} onClick={() => setSelectedTaskId(task.id)}><span><span className="font-medium">{task.name}</span><span className="ml-3 text-xs text-white/50">{task.keywords.join("、")}</span></span><span className="flex items-center gap-2"><Badge variant="outline">{statusLabel(task.status)}</Badge><span className="text-xs text-white/50">视频 {task.video_count} · 待审 {task.pending_review_count} · 已发 {task.sent_count}</span></span></button>)}</div>}
      </PageSection>

      {selectedTask && <>
        <PageSection title={`目标视频 · ${selectedTask.name}`} description={`每个关键词最多采集 ${selectedTask.max_videos_per_keyword} 个视频，每日最多发送 ${selectedTask.daily_send_limit} 条。`}>
          <div className="mb-4 flex flex-wrap items-center gap-2"><Badge variant="outline">{statusLabel(selectedTask.status)}</Badge><Button onClick={searchTask} disabled={busy}><Search className="mr-2 h-4 w-4" />重新搜索</Button><Button variant="outline" onClick={() => void loadTaskData(selectedTask.id)} disabled={busy}><RefreshCw className="mr-2 h-4 w-4" />刷新</Button><Button variant="outline" onClick={deleteTask} disabled={busy}><Trash2 className="mr-2 h-4 w-4" />删除任务</Button></div>
          {selectedTask.last_error && <div className="mb-4 border border-red-400/30 bg-red-400/10 p-3 text-sm text-red-200">{selectedTask.last_error}{selectedTask.last_error_screenshot ? `；现场截图：${selectedTask.last_error_screenshot}` : ""}</div>}
          <div className="mb-4 flex flex-wrap items-end gap-3"><div className="min-w-[320px] flex-1"><Label>选中视频使用的评论文案</Label><Input value={commentOverride} onChange={(event) => setCommentOverride(event.target.value)} placeholder="留空则按任务文案轮换" /></div><Button onClick={queueSelected} disabled={busy || !selectedVideoIds.length}><Plus className="mr-2 h-4 w-4" />加入待审核 ({selectedVideoIds.length})</Button></div>
          <div className="mb-4 flex flex-wrap items-end gap-3 border-t border-white/10 pt-4"><div><Label>每个视频采集评论数</Label><Input className="w-32" type="number" min={1} max={100} value={commentLimit} onChange={(event) => setCommentLimit(event.target.value)} /></div><Button variant="outline" onClick={collectComments} disabled={busy || !selectedVideoIds.length}><MessageSquare className="mr-2 h-4 w-4" />采集一级评论 ({selectedVideoIds.length})</Button><span className="pb-2 text-xs text-white/50">只采集一级评论；作者评论不会进入后续回复候选。</span></div>
          <div className="grid gap-3 lg:grid-cols-2">{videos.map((video) => { const checked = selectedVideoIds.includes(video.id); return <div key={video.id} className={`flex gap-3 border p-3 ${checked ? "border-cyan-400/60 bg-cyan-400/10" : "border-white/10"}`}><input type="checkbox" checked={checked} onChange={() => setSelectedVideoIds((current) => checked ? current.filter((id) => id !== video.id) : [...current, video.id])} /><div className="min-w-0 flex-1"><div className="flex items-center justify-between gap-2"><Badge variant="outline">{statusLabel(video.status)}</Badge><a className="text-xs text-cyan-300" href={video.video_url} target="_blank" rel="noreferrer"><ExternalLink className="inline h-3 w-3" />打开视频</a></div><div className="mt-2 line-clamp-2 text-sm">{video.title || `视频 ${video.aweme_id}`}</div><div className="mt-1 text-xs text-white/50">关键词：{video.keyword} · 作者：{video.author_name || "未知"}</div></div></div> })}</div>
          {!videos.length && <div className="text-sm text-white/60">暂无搜索结果，请点击重新搜索。</div>}
        </PageSection>
        <PageSection title="已采集一级评论" description="选择评论后让 AI 筛选回复意向并生成草稿；发送前仍需人工审核。">
          <div className="mb-4 flex flex-wrap items-center gap-3"><Label>筛选</Label><Select value={commentFilter} onValueChange={setCommentFilter}><SelectTrigger className="w-36"><SelectValue /></SelectTrigger><SelectContent><SelectItem value="all">全部评论</SelectItem><SelectItem value="matched">命中关键词</SelectItem><SelectItem value="unmatched">未命中关键词</SelectItem><SelectItem value="excluded">已排除</SelectItem></SelectContent></Select><span className="text-xs text-white/50">共 {comments.length} 条</span><Button onClick={() => void analyzeComments(false)} disabled={busy || !selectedCommentIds.length}><Sparkles className="mr-2 h-4 w-4" />AI分析 ({selectedCommentIds.length})</Button><Button variant="outline" onClick={() => void analyzeComments(true)} disabled={busy || !selectedCommentIds.length}><RefreshCw className="mr-2 h-4 w-4" />重新分析</Button></div>
          <div className="space-y-2">{comments.filter((comment) => commentFilter === "all" || comment.filter_status === commentFilter).map((comment) => { const checked = selectedCommentIds.includes(comment.id); const draft = commentDrafts[comment.id] ?? comment.ai_reply ?? ""; const canEditDraft = ["approved", "manual_review", "failed"].includes(comment.ai_status); const canQueue = ["approved", "manual_review"].includes(comment.ai_status) && Boolean(draft.trim()); return <div key={comment.id} className={`flex gap-3 border p-3 ${checked ? "border-cyan-400/60 bg-cyan-400/10" : "border-white/10"}`}><input type="checkbox" checked={checked} disabled={comment.filter_status === "excluded" || ["queued", "sent"].includes(comment.ai_status)} onChange={() => setSelectedCommentIds((current) => checked ? current.filter((id) => id !== comment.id) : [...current, comment.id])} /><div className="min-w-0 flex-1"><div className="flex flex-wrap items-center gap-2"><Badge variant="outline">{comment.filter_status === "matched" ? "命中关键词" : comment.filter_status === "excluded" ? "已排除" : "未命中关键词"}</Badge><Badge variant="outline">AI：{aiStatusLabel(comment.ai_status)}</Badge><span className="text-xs text-white/50">{comment.commenter_name || "未知用户"} · 赞 {comment.like_count || 0}</span><a className="text-xs text-cyan-300" href={comment.video_url} target="_blank" rel="noreferrer"><ExternalLink className="inline h-3 w-3" />打开视频</a></div><div className="mt-2 text-sm">{comment.comment_text}</div><div className="mt-1 text-xs text-white/50">视频：{comment.title || comment.aweme_id}{comment.matched_keywords?.length ? ` · 命中：${comment.matched_keywords.join("、")}` : ""}{comment.ai_confidence !== null && comment.ai_confidence !== undefined ? ` · AI置信度：${Math.round(comment.ai_confidence * 100)}%` : ""}</div>{comment.ai_reason && <div className="mt-2 text-xs text-amber-200">判断：{comment.ai_reason}</div>}{comment.ai_risk_flags?.length ? <div className="mt-1 text-xs text-red-200">风险：{comment.ai_risk_flags.join("、")}</div> : null}{canEditDraft && <div className="mt-3 space-y-2"><Label>回复草稿</Label><Textarea value={draft} onChange={(event) => setCommentDrafts((current) => ({ ...current, [comment.id]: event.target.value }))} maxLength={300} placeholder="AI 未生成可用草稿，请人工填写。" /><div className="flex flex-wrap gap-2"><Button size="sm" variant="outline" onClick={() => void saveCommentDraft(comment.id)} disabled={busy || !draft.trim()}><Save className="mr-1 h-4 w-4" />保存草稿</Button>{canQueue && <Button size="sm" onClick={() => void queueCommentReply(comment.id)} disabled={busy}><Send className="mr-1 h-4 w-4" />确认加入回复队列</Button>}</div></div>}</div></div> })}{!comments.length && <div className="text-sm text-white/60">暂无评论，请先选择目标视频并采集一级评论。</div>}{comments.length > 0 && !comments.some((comment) => commentFilter === "all" || comment.filter_status === commentFilter) && <div className="text-sm text-white/60">当前筛选条件下没有评论。</div>}</div>
        </PageSection>
        <PageSection title="评论回复队列" description="只有点击发送才会实际回复抖音评论；未绑定账号代理时会在发送前拦截。">
          <div className="space-y-2">{commentReplyJobs.map((job) => <div key={job.id} className="flex flex-col gap-3 border border-white/10 p-3 lg:flex-row lg:items-center"><div className="min-w-0 flex-1"><div className="flex flex-wrap items-center gap-2"><Badge variant="outline">{statusLabel(job.status)}</Badge><span className="text-xs text-white/50">{job.commenter_name || "未知用户"} · 评论 ID {job.comment_id}</span><a className="text-xs text-cyan-300" href={job.video_url || `https://www.douyin.com/video/${job.aweme_id}`} target="_blank" rel="noreferrer"><ExternalLink className="inline h-3 w-3" />打开视频</a></div><div className="mt-2 text-sm text-white/60">原评论：{job.comment_text || ""}</div><div className="mt-1 text-sm text-white/85">回复：{job.reply_text}</div>{job.last_error && <div className="mt-1 text-xs text-red-300">{job.last_error}</div>}</div><div className="flex shrink-0 gap-2">{["queued", "failed"].includes(job.status) && <Button size="sm" onClick={() => void sendCommentReplyJob(job.id)} disabled={busy}><Send className="mr-1 h-4 w-4" />发送</Button>}{["queued", "failed"].includes(job.status) && <Button size="sm" variant="outline" onClick={() => void skipCommentReplyJob(job.id)} disabled={busy}><SkipForward className="mr-1 h-4 w-4" />跳过</Button>}</div></div>)}{!commentReplyJobs.length && <div className="text-sm text-white/60">暂无已确认的评论回复任务。</div>}</div>
        </PageSection>
        <PageSection title="待审核与发送" description="只有点击发送的任务才会发布一级评论；失败任务会保留错误信息和现场截图路径。">
          <div className="space-y-2">{jobs.map((job) => <div key={job.id} className="flex flex-col gap-3 border border-white/10 p-3 lg:flex-row lg:items-center"><div className="min-w-0 flex-1"><div className="flex items-center gap-2"><Badge variant="outline">{statusLabel(job.status)}</Badge><span className="truncate text-sm">{job.title || `视频 ${job.aweme_id}`}</span></div><div className="mt-1 flex flex-wrap items-center gap-2 text-sm text-white/75"><span>{job.comment_text}</span>{job.image_paths?.length ? <DouyinCommentImagePreview paths={job.image_paths} /> : null}</div>{job.last_error && <div className="mt-1 text-xs text-red-300">{job.last_error}{job.error_screenshot ? `；截图：${job.error_screenshot}` : ""}</div>}</div><div className="flex shrink-0 gap-2">{["pending_review", "failed"].includes(job.status) && <Button size="sm" onClick={() => void sendJob(job.id)} disabled={busy}><Send className="mr-1 h-4 w-4" />发送</Button>}{["pending_review", "failed"].includes(job.status) && <Button size="sm" variant="outline" onClick={() => void skipJob(job.id)} disabled={busy}><SkipForward className="mr-1 h-4 w-4" />跳过</Button>}</div></div>)}{!jobs.length && <div className="text-sm text-white/60">暂无待审核任务。</div>}</div>
        </PageSection>
      </>}
    </main>
  )
}
