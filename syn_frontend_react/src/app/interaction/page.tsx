"use client"

import { useCallback, useEffect, useState } from "react"

import { PageHeader } from "@/components/layout/page-scaffold"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Textarea } from "@/components/ui/textarea"
import { useToast } from "@/components/ui/use-toast"

type Task = {
  id: number
  name: string
  enabled: boolean
  account_scope: string[]
  triggers: string[]
  filters: Record<string, unknown>
  actions: Array<{ type?: string; content?: string; template?: string }>
  created_at: string
}

type Lead = {
  id: number
  owner_account_id: string
  target_user_key: string
  nickname?: string
  source?: string
  status: string
  last_seen_at: string
}

type MonitorConfig = {
  enabled: boolean
  poll_seconds: number
  account_limit: number
  conversation_limit: number
  restart_required?: boolean
}

type Agent = {
  id: number
  name: string
  identity?: string
  profession?: string
  target_customer?: string
  account_ids?: string[]
  enabled: boolean
}

type Envelope<T> = { success?: boolean; data?: T; detail?: unknown }

async function api<T>(path: string, init?: Parameters<typeof fetch>[1]): Promise<T> {
  const response = await fetch(`/api/interaction/${path}`, {
    ...init,
    headers: { "Content-Type": "application/json", ...init?.headers },
    cache: "no-store",
  })
  const payload = (await response.json().catch(() => ({}))) as Envelope<T>
  if (!response.ok || payload.success === false) {
    throw new Error(typeof payload.detail === "string" ? payload.detail : `请求失败 (${response.status})`)
  }
  return payload.data as T
}

export default function InteractionPage() {
  const { toast } = useToast()
  const [tasks, setTasks] = useState<Task[]>([])
  const [leads, setLeads] = useState<Lead[]>([])
  const [monitor, setMonitor] = useState<MonitorConfig>({ enabled: false, poll_seconds: 30, account_limit: 2, conversation_limit: 20 })
  const [agents, setAgents] = useState<Agent[]>([])
  const [name, setName] = useState("私信自动回复")
  const [keywords, setKeywords] = useState("")
  const [reply, setReply] = useState("")
  const [agentId, setAgentId] = useState("")
  const [useAgent, setUseAgent] = useState(false)
  const [agentName, setAgentName] = useState("")
  const [agentIdentity, setAgentIdentity] = useState("")
  const [agentTargetCustomer, setAgentTargetCustomer] = useState("")
  const [busy, setBusy] = useState(false)

  const load = useCallback(async () => {
    const [taskData, leadData, monitorData, agentData] = await Promise.all([
      api<{ items: Task[] }>("tasks"),
      api<{ items: Lead[] }>("leads?limit=100"),
      api<MonitorConfig>("monitor"),
      api<{ items: Agent[] }>("agents"),
    ])
    setTasks(taskData.items || [])
    setLeads(leadData.items || [])
    setMonitor(monitorData)
    setAgents(agentData.items || [])
  }, [])

  useEffect(() => {
    void load().catch((error) => toast({ title: "加载失败", description: String(error), variant: "destructive" }))
  }, [load, toast])

  const createTask = async () => {
    if (!name.trim() || (!reply.trim() && !useAgent)) {
      toast({ title: useAgent ? "请填写任务名称" : "请填写任务名称和回复内容", variant: "destructive" })
      return
    }
    setBusy(true)
    try {
      await api<Task>("tasks", {
        method: "POST",
        body: JSON.stringify({
          name: name.trim(),
          platform: "douyin",
          triggers: ["dm"],
          filters: { keywords: keywords.split(/[,，\n]/).map((item) => item.trim()).filter(Boolean), match_mode: "any" },
          actions: [{ type: "send_dm", content: reply.trim(), use_agent: useAgent }],
          agent_id: agentId ? Number(agentId) : null,
          enabled: true,
        }),
      })
      setReply("")
      await load()
      toast({ title: "私信自动回复任务已创建" })
    } catch (error) {
      toast({ title: "创建失败", description: String(error), variant: "destructive" })
    } finally {
      setBusy(false)
    }
  }

  const createAgent = async () => {
    if (!agentName.trim()) {
      toast({ title: "请填写智能体名称", variant: "destructive" })
      return
    }
    setBusy(true)
    try {
      const created = await api<Agent>("agents", {
        method: "POST",
        body: JSON.stringify({ name: agentName.trim(), identity: agentIdentity.trim(), target_customer: agentTargetCustomer.trim() }),
      })
      setAgentName("")
      setAgentIdentity("")
      setAgentTargetCustomer("")
      setAgentId(String(created.id))
      await load()
      toast({ title: "AI 智能体已创建" })
    } catch (error) {
      toast({ title: "创建智能体失败", description: String(error), variant: "destructive" })
    } finally {
      setBusy(false)
    }
  }

  const saveMonitor = async () => {
    setBusy(true)
    try {
      const result = await api<MonitorConfig>("monitor", { method: "PUT", body: JSON.stringify(monitor) })
      setMonitor(result)
      toast({ title: "监控配置已保存", description: "重启后端后生效" })
    } catch (error) {
      toast({ title: "保存失败", description: String(error), variant: "destructive" })
    } finally {
      setBusy(false)
    }
  }

  const toggleTask = async (task: Task) => {
    try {
      await api<Task>(`tasks/${task.id}`, { method: "PATCH", body: JSON.stringify({ enabled: !task.enabled }) })
      await load()
      toast({ title: task.enabled ? "互动任务已停用" : "互动任务已启用" })
    } catch (error) {
      toast({ title: "更新任务失败", description: String(error), variant: "destructive" })
    }
  }

  const updateLeadStatus = async (lead: Lead, status: string) => {
    try {
      await api<Lead>(`leads/${lead.id}`, { method: "PATCH", body: JSON.stringify({ status }) })
      await load()
    } catch (error) {
      toast({ title: "更新线索失败", description: String(error), variant: "destructive" })
    }
  }

  return (
    <div className="space-y-5 p-6">
      <PageHeader title="互动自动化" description="统一管理私信事件、自动回复任务和线索。第一阶段先接入抖音私信。" />

      <div className="grid gap-5 xl:grid-cols-[minmax(0,1fr)_360px]">
        <Card className="border-white/10 bg-black/30">
          <CardHeader>
            <CardTitle>新建私信自动回复</CardTitle>
            <CardDescription>收到新私信后按关键词匹配并发送一条文字回复。</CardDescription>
          </CardHeader>
          <CardContent className="space-y-4">
            <div className="grid gap-4 md:grid-cols-2">
              <div className="space-y-2"><Label>任务名称</Label><Input value={name} onChange={(event) => setName(event.target.value)} /></div>
              <div className="space-y-2"><Label>关键词（逗号或换行分隔，可留空）</Label><Input value={keywords} onChange={(event) => setKeywords(event.target.value)} placeholder="价格, 购买, 多少钱" /></div>
            </div>
            <div className="space-y-2"><Label>AI 智能体（可选）</Label><select className="h-10 w-full rounded-md border border-white/10 bg-black px-3 text-sm text-white" value={agentId} onChange={(event) => setAgentId(event.target.value)}><option value="">暂不绑定</option>{agents.filter((agent) => agent.enabled).map((agent) => <option key={agent.id} value={agent.id}>{agent.name} · {agent.target_customer || "未设置目标客户"}</option>)}</select><p className="text-xs text-white/45">智能体保存身份和目标客户；本阶段回复仍使用下方模板，后续可接入 AI 文案生成。</p></div>
            <div className="space-y-2"><Label>回复内容</Label><Textarea value={reply} onChange={(event) => setReply(event.target.value)} placeholder={useAgent ? "可选：留空时由 AI 智能体生成" : "支持 {nickname}、{content}、{account_id} 占位符"} /></div>
            <label className="flex items-center gap-2 text-sm text-white/70"><input type="checkbox" checked={useAgent} disabled={!agentId} onChange={(event) => setUseAgent(event.target.checked)} />使用绑定的 AI 智能体调用模型生成回复{!agentId ? "（请先选择智能体）" : ""}</label>
            <Button onClick={() => void createTask()} disabled={busy}>{busy ? "保存中…" : "创建并启用"}</Button>
          </CardContent>
        </Card>

        <Card className="border-white/10 bg-black/30">
          <CardHeader><CardTitle>后台私信监控</CardTitle><CardDescription>监控发现新消息后才会触发自动回复。</CardDescription></CardHeader>
          <CardContent className="space-y-4">
            <label className="flex items-center gap-2 text-sm"><input type="checkbox" checked={monitor.enabled} onChange={(event) => setMonitor((current) => ({ ...current, enabled: event.target.checked }))} />启用后台监控</label>
            <div className="grid grid-cols-3 gap-2">
              <div><Label className="text-xs">间隔秒数</Label><Input type="number" min={1} value={monitor.poll_seconds} onChange={(event) => setMonitor((current) => ({ ...current, poll_seconds: Number(event.target.value || 30) }))} /></div>
              <div><Label className="text-xs">账号数</Label><Input type="number" min={1} value={monitor.account_limit} onChange={(event) => setMonitor((current) => ({ ...current, account_limit: Number(event.target.value || 2) }))} /></div>
              <div><Label className="text-xs">会话数</Label><Input type="number" min={5} value={monitor.conversation_limit} onChange={(event) => setMonitor((current) => ({ ...current, conversation_limit: Number(event.target.value || 20) }))} /></div>
            </div>
            <Button variant="outline" onClick={() => void saveMonitor()} disabled={busy}>保存监控配置</Button>
          </CardContent>
        </Card>

        <Card className="border-white/10 bg-black/30">
          <CardHeader><CardTitle>AI 智能体</CardTitle><CardDescription>配置身份、职业和目标客户，供互动任务绑定。</CardDescription></CardHeader>
          <CardContent className="space-y-3">
            <Input value={agentName} onChange={(event) => setAgentName(event.target.value)} placeholder="例如：装修顾问" />
            <Input value={agentIdentity} onChange={(event) => setAgentIdentity(event.target.value)} placeholder="身份/职业，例如：家装设计师" />
            <Textarea value={agentTargetCustomer} onChange={(event) => setAgentTargetCustomer(event.target.value)} placeholder="目标客户，例如：准备装修新房的用户" />
            <Button variant="outline" onClick={() => void createAgent()} disabled={busy}>创建智能体</Button>
            {agents.length ? <div className="space-y-1 text-xs text-white/55">已有 {agents.length} 个智能体：{agents.map((agent) => <div key={agent.id}>{agent.name} · 已绑定 {agent.account_ids?.length || 0} 个账号</div>)}</div> : null}
          </CardContent>
        </Card>
      </div>

      <Card className="border-white/10 bg-black/30"><CardHeader><CardTitle>互动任务</CardTitle></CardHeader><CardContent className="space-y-2">{tasks.length ? tasks.map((task) => <div key={task.id} className="flex flex-wrap items-center justify-between gap-3 rounded-md border border-white/10 px-3 py-3"><div><div className="font-medium">{task.name}</div><div className="text-xs text-white/45">触发：{task.triggers.join("、")} · 关键词：{((task.filters?.keywords as string[]) || []).join("、") || "全部"}</div></div><div className="flex items-center gap-2"><Badge variant={task.enabled ? "default" : "outline"}>{task.enabled ? "运行中" : "已停用"}</Badge><Button size="sm" variant="outline" onClick={() => void toggleTask(task)}>{task.enabled ? "停用" : "启用"}</Button></div></div>) : <div className="text-sm text-white/45">还没有互动任务。</div>}</CardContent></Card>

      <Card className="border-white/10 bg-black/30"><CardHeader><CardTitle>线索库</CardTitle><CardDescription>私信、评论、关键词搜索和链接搜索命中的用户/作品会进入这里。</CardDescription></CardHeader><CardContent>{leads.length ? <div className="space-y-2">{leads.map((lead) => <div key={lead.id} className="flex flex-wrap items-center justify-between gap-3 rounded-md border border-white/10 px-3 py-3"><div><div className="font-medium">{lead.nickname || lead.target_user_key}</div><div className="text-xs text-white/45">账号：{lead.owner_account_id} · 来源：{lead.source || "dm"} · 最近发现：{lead.last_seen_at}</div></div><div className="flex items-center gap-2"><select className="h-8 rounded border border-white/10 bg-black px-2 text-xs text-white" value={lead.status} onChange={(event) => void updateLeadStatus(lead, event.target.value)}><option value="new">新线索</option><option value="contacted">已联系</option><option value="qualified">已确认</option><option value="closed">已完成</option><option value="ignored">忽略</option></select><Badge variant="outline">{lead.source || "dm"}</Badge></div></div>)}</div> : <div className="text-sm text-white/45">还没有线索。</div>}</CardContent></Card>
    </div>
  )
}
