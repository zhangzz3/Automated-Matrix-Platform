"use client"

import { useState, useMemo } from "react"
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query"
import {
    Globe,
    Plus,
    RefreshCcw,
    CheckCircle2,
    XCircle,
    AlertCircle,
    Search,
    MoreHorizontal,
    Trash2,
    Link as LinkIcon,
    ShieldCheck,
    Activity,
    Server,
    MapPin,
    CloudLightning,
    LogOut
} from "lucide-react"

import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Badge } from "@/components/ui/badge"
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card"
import {
    Sheet,
    SheetContent,
    SheetDescription,
    SheetHeader,
    SheetTitle,
    SheetFooter,
} from "@/components/ui/sheet"
import {
    Table,
    TableBody,
    TableCell,
    TableHead,
    TableHeader,
    TableRow,
} from "@/components/ui/table"
import {
    Dialog,
    DialogContent,
    DialogDescription,
    DialogFooter,
    DialogHeader,
    DialogTitle,
    DialogTrigger,
} from "@/components/ui/dialog"
import {
    DropdownMenu,
    DropdownMenuContent,
    DropdownMenuItem,
    DropdownMenuLabel,
    DropdownMenuSeparator,
    DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import {
    Select,
    SelectContent,
    SelectItem,
    SelectTrigger,
    SelectValue,
} from "@/components/ui/select"
import { Label } from "@/components/ui/label"
import { Checkbox } from "@/components/ui/checkbox"
import { ScrollArea } from "@/components/ui/scroll-area"
import { useToast } from "@/components/ui/use-toast"
import { cn } from "@/lib/utils"
import { Textarea } from "@/components/ui/textarea"
import { PageHeader } from "@/components/layout/page-scaffold"

// Types
interface ProxyIP {
    id: string
    ip: string
    port: number
    protocol: string
    status: "available" | "in_use" | "failed" | "banned" | "checking"
    ip_type: string
    country: string
    region?: string
    city?: string
    outbound_ip?: string
    bound_account_ids: string[]
    max_bindings: number
    success_rate?: number
    last_used_at?: string
    last_check_at?: string
    created_at: string
    success_count: number
    fail_count: number
    total_used: number
    provider?: string
    note?: string | null
    vmess_uuid?: string
    vmess_alter_id?: number
    vmess_security?: string
    vmess_network?: string
    vmess_header_type?: string
    vmess_host?: string
    vmess_path?: string
    vmess_tls?: boolean
    vmess_sni?: string
    vmess_allow_insecure?: boolean
}

interface IPStats {
    total: number
    total_with_direct?: number
    direct?: number
    available: number
    in_use: number
    failed: number
    banned: number
    total_bindings: number
    avg_success_rate: number
}

interface Account {
    id: string
    account_id?: string | number
    platform: string
    name: string
    nickname?: string
    avatar_url?: string
}

// Stats Card Component
function StatsCard({ title, value, icon: Icon, description, trend }: any) {
    return (
        <Card className="bg-black/40 border-white/10">
            <CardHeader className="flex flex-row items-center justify-between space-y-0 pb-2">
                <CardTitle className="text-sm font-medium text-white/70">{title}</CardTitle>
                <Icon className="h-4 w-4 text-white/50" />
            </CardHeader>
            <CardContent>
                <div className="text-2xl font-bold">{value}</div>
                {description && (
                    <p className="text-xs text-white/50 mt-1">{description}</p>
                )}
            </CardContent>
        </Card>
    )
}

export default function IPPoolPage() {
    const { toast } = useToast()
    const queryClient = useQueryClient()
    const [isAddDialogOpen, setIsAddDialogOpen] = useState(false)
    const [bindDialogIP, setBindDialogIP] = useState<ProxyIP | null>(null)
    const [replaceTargetIP, setReplaceTargetIP] = useState<ProxyIP | null>(null)
    const [editingNoteId, setEditingNoteId] = useState<string | null>(null)
    const [noteDraft, setNoteDraft] = useState("")
    const [savingNoteId, setSavingNoteId] = useState<string | null>(null)
    const [addMode, setAddMode] = useState<'qingguo' | 'manual'>('qingguo')

    // Queries
    const { data: stats } = useQuery<IPStats>({
        queryKey: ["ip-pool", "stats"],
        queryFn: async () => {
            const res = await fetch("/api/v1/ip-pool/stats")
            return res.json()
        },
        refetchInterval: 15000
    })

    const { data: ipListResponse } = useQuery({
        queryKey: ["ip-pool", "list"],
        queryFn: async () => {
            const res = await fetch("/api/v1/ip-pool/list")
            return res.json()
        },
        refetchInterval: 15000
    })

    const { data: accountsResponse } = useQuery({
        queryKey: ["accounts"],
        queryFn: async () => {
            const res = await fetch("/api/v1/accounts?limit=1000")
            return res.json()
        }
    })

    // Mutations
    const addIPMutation = useMutation({
        mutationFn: async (data: any) => {
            const res = await fetch("/api/v1/ip-pool/add", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify(data)
            })
            if (!res.ok) throw new Error(await res.text())
            return res.json()
        },
        onSuccess: () => {
            queryClient.invalidateQueries({ queryKey: ["ip-pool"] })
            setIsAddDialogOpen(false)
            toast({ title: "添加成功", description: "新的IP已添加到资源池" })
        },
        onError: (err) => {
            toast({ variant: "destructive", title: "添加失败", description: err.message })
        }
    })

    const fetchQingGuoMutation = useMutation({
        mutationFn: async (data: { url: string }) => {
            const res = await fetch("/api/v1/ip-pool/fetch-from-url", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify(data)
            })
            const result = await res.json()
            if (result.status === "error") throw new Error(result.message)
            return result
        },
        onSuccess: (data) => {
            queryClient.invalidateQueries({ queryKey: ["ip-pool"] })
            setIsAddDialogOpen(false)

            if (replaceTargetIP) {
                // 如果是更换模式，执行迁移逻辑
                if (data.result && data.result.ip && data.result.ip.id) {
                    const newIpId = data.result.ip.id
                    // 1. 迁移绑定
                    if (replaceTargetIP.bound_account_ids.length > 0) {
                        bindAccountsMutation.mutate({
                            ipId: newIpId,
                            accountIds: replaceTargetIP.bound_account_ids
                        })
                    }
                    // 2. 删除旧IP
                    deleteIPMutation.mutate(replaceTargetIP.id)
                    toast({ title: "更换成功", description: "已自动迁移账号绑定并删除旧IP" })
                }
                setReplaceTargetIP(null)
            } else {
                toast({ title: "提取成功", description: data.result.message })
            }
        },
        onError: (err) => {
            toast({ variant: "destructive", title: "提取失败", description: err.message })
        }
    })

    const checkHealthMutation = useMutation({
        mutationFn: async (id: string) => {
            const res = await fetch(`/api/v1/ip-pool/check-health/${id}`, { method: "POST" })
            return res.json()
        },
        onSuccess: (data) => {
            queryClient.invalidateQueries({ queryKey: ["ip-pool"] })
            toast({
                title: data.result.healthy ? "检测通过" : "检测失败",
                description: data.result.message,
                variant: data.result.healthy ? "default" : "destructive"
            })
        }
    })

    const deleteIPMutation = useMutation({
        mutationFn: async (id: string) => {
            const res = await fetch(`/api/v1/ip-pool/${id}`, { method: "DELETE" })
            return res.json()
        },
        onSuccess: () => {
            queryClient.invalidateQueries({ queryKey: ["ip-pool"] })
            toast({ title: "删除成功", description: "IP已从资源池移除" })
        }
    })

    const releaseQGIPMutation = useMutation({
        mutationFn: async (ip: ProxyIP) => {
            // 这里假设 key 是预埋的或者从某处获取，简化起见我们只从后端删，或者如果要调用释放接口需要 key
            // 按照用户需求 6. 释放接口，需要 key。我们暂时从 ip provider info 获取或者全局配置
            // 这里为了演示，先只做本地删除，因为我们没存用户的 AuthKey
            // 如果用户愿意，我们可以在后端 QG Service 存一个默认 key
            // 现在先等同于删除
            return deleteIPMutation.mutateAsync(ip.id)
        }
    })

    const bindAccountsMutation = useMutation({
        mutationFn: async ({ ipId, accountIds }: { ipId: string, accountIds: string[] }) => {
            const res = await fetch("/api/v1/ip-pool/bind-batch", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ ip_id: ipId, account_ids: accountIds })
            })
            return res.json()
        },
        onSuccess: () => {
            queryClient.invalidateQueries({ queryKey: ["ip-pool"] })
            setBindDialogIP(null)
            toast({ title: "绑定成功", description: "账号绑定关系已更新" })
        }
    })

    const checkAllHealthMutation = useMutation({
        mutationFn: async () => {
            const res = await fetch("/api/v1/ip-pool/check-all", { method: "POST" })
            return res.json()
        },
        onSuccess: (data) => {
            queryClient.invalidateQueries({ queryKey: ["ip-pool"] })
            toast({
                title: "批量检测完成",
                description: data.result.message
            })
        }
    })

    const saveIPNote = async (ip: ProxyIP) => {
        const note = noteDraft.trim()
        setSavingNoteId(ip.id)
        try {
            const res = await fetch(`/api/v1/ip-pool/${ip.id}/note`, {
                method: "PATCH",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ note }),
            })
            if (!res.ok) throw new Error(await res.text())
            queryClient.invalidateQueries({ queryKey: ["ip-pool", "list"] })
            setEditingNoteId(null)
            toast({ title: "备注已保存" })
        } catch (error) {
            toast({
                variant: "destructive",
                title: "保存备注失败",
                description: error instanceof Error ? error.message : String(error),
            })
        } finally {
            setSavingNoteId(null)
        }
    }

    const ips: ProxyIP[] = ipListResponse?.result?.items || []
    const accounts: Account[] = accountsResponse?.result?.items || accountsResponse?.items || []
    const isDirectIP = (ip: ProxyIP) => ip.protocol === "direct"
    const isVmessIP = (ip: ProxyIP) => ip.protocol === "vmess"
    const directCount = stats?.direct ?? ips.filter(isDirectIP).length
    const healthPercent = (ip: ProxyIP) => {
        if (isDirectIP(ip)) return 0
        if (ip.total_used === 0) return 0
        return ip.success_rate ?? Math.round((ip.success_count / ip.total_used) * 10000) / 100
    }

    // Add IP Form State
    const [addForm, setAddForm] = useState({
        ip: "",
        port: "",
        protocol: "http",
        username: "",
        password: "",
        type: "residential",
        max_bindings: 30,
        vmess_uuid: "",
        vmess_alter_id: 0,
        vmess_security: "auto",
        vmess_network: "tcp",
        vmess_header_type: "none",
        vmess_host: "",
        vmess_path: "",
        vmess_tls: false,
        vmess_sni: "",
        vmess_allow_insecure: false,
        note: "",
    })

    const [qgLink, setQgLink] = useState("")

    return (
        <div className="space-y-8 px-4 py-4 md:px-6 md:py-6">
            <PageHeader
                title="IP资源池"
                // description="管理代理IP资源及其账号绑定关系"
                actions={
                    <div className="flex items-center gap-2">
                        <Button
                            variant="outline"
                            className="rounded-xl border-white/10 bg-white/5 hover:bg-white/10"
                            onClick={() => checkAllHealthMutation.mutate()}
                            disabled={checkAllHealthMutation.isPending}
                        >
                            <RefreshCcw className={cn("mr-2 h-4 w-4", checkAllHealthMutation.isPending && "animate-spin")} />
                            批量检测
                        </Button>
                        <Button
                            className="rounded-xl bg-primary hover:bg-primary/90 text-primary-foreground shadow-lg shadow-primary/20"
                            onClick={() => setIsAddDialogOpen(true)}
                        >
                            <Plus className="mr-2 h-4 w-4" />
                            添加IP
                        </Button>
                    </div>
                }
            />

            {/* Stats */}
            <div className="grid gap-4 md:grid-cols-2 lg:grid-cols-4">
                <StatsCard
                    title="代理IP数量"
                    value={stats?.total || 0}
                    icon={Server}
                    description={`${stats?.available || 0} 可用，${directCount} 直连配置`}
                />
                <StatsCard
                    title="总绑定账号"
                    value={stats?.total_bindings || 0}
                    icon={LinkIcon}
                    description="跨平台账号绑定"
                />
                <StatsCard
                    title="平均成功率"
                    value={`${stats?.avg_success_rate || 0}%`}
                    icon={Activity}
                    description="累计健康检测"
                />
                <StatsCard
                    title="异常/失效"
                    value={(stats?.failed || 0) + (stats?.banned || 0)}
                    icon={AlertCircle}
                    description="需及时处理"
                />
            </div>

            {/* Main Table */}
            <Card className="bg-black/40 border-white/10">
                <CardHeader>
                    <CardTitle>IP 列表</CardTitle>
                </CardHeader>
                <CardContent>
                    <Table>
                        <TableHeader>
                            <TableRow className="hover:bg-white/5 border-white/10">
                                <TableHead>IP地址</TableHead>
                                <TableHead>位置</TableHead>
                                <TableHead>类型</TableHead>
                                <TableHead>状态</TableHead>
                                <TableHead>健康度</TableHead>
                                <TableHead>绑定数</TableHead>
                                <TableHead>最后检测</TableHead>
                                <TableHead>备注</TableHead>
                                <TableHead className="text-right">操作</TableHead>
                            </TableRow>
                        </TableHeader>
                        <TableBody>
                            {ips.map((ip) => (
                                <TableRow key={ip.id} className="hover:bg-white/5 border-white/10">
                                    <TableCell>
                                        <div className="flex flex-col">
                                            <span className="font-medium">
                                                {isDirectIP(ip) ? "本机直连" : `${ip.ip}:${ip.port}`}
                                            </span>
                                            <span className="text-xs text-muted-foreground uppercase">
                                                {isDirectIP(ip) ? "DIRECT - 不使用代理" : isVmessIP(ip) ? "VMess - Xray本机适配" : ip.protocol}
                                            </span>
                                        </div>
                                    </TableCell>
                                    <TableCell>
                                        <div className="flex items-center gap-1 text-sm">
                                            <MapPin className="h-3 w-3 text-muted-foreground" />
                                            {ip.country || '待检测'} {ip.region}
                                        </div>
                                    </TableCell>
                                    <TableCell>
                                        <Badge variant="outline" className="text-xs">
                                            {ip.ip_type === 'residential' ? '住宅' :
                                                ip.ip_type === 'dynamic_residential' ? '动态住宅' :
                                                    ip.ip_type === 'datacenter' ? '机房' : '移动'}
                                        </Badge>
                                    </TableCell>
                                    <TableCell>
                                        <Badge
                                            variant="secondary"
                                            className={cn(
                                                "text-xs",
                                                isDirectIP(ip) && "bg-zinc-500/15 text-zinc-300 border-zinc-500/30",
                                                !isDirectIP(ip) && ip.status === 'available' && "bg-emerald-500/15 text-emerald-400 border-emerald-500/30",
                                                ip.status === 'failed' && "bg-red-500/15 text-red-400 border-red-500/30",
                                                ip.status === 'banned' && "bg-orange-500/15 text-orange-400 border-orange-500/30",
                                                ip.status === 'checking' && "bg-sky-500/15 text-sky-300 border-sky-500/30",
                                            )}
                                        >
                                            {isDirectIP(ip) ? '直连' :
                                                ip.status === 'available' ? '可用' :
                                                ip.status === 'failed' ? '失效' :
                                                    ip.status === 'banned' ? '封禁' :
                                                        ip.status === 'checking' ? '检测中' : ip.status}
                                        </Badge>
                                    </TableCell>
                                    <TableCell>
                                        <div className="flex items-center gap-2">
                                            <div className="w-16 h-1.5 rounded-full bg-white/10 overflow-hidden">
                                                <div
                                                    className={cn(
                                                        "h-full rounded-full",
                                                        isDirectIP(ip) ? "bg-zinc-500" :
                                                            healthPercent(ip) > 80 ? "bg-emerald-500" :
                                                                healthPercent(ip) > 50 ? "bg-yellow-500" : "bg-red-500"
                                                    )}
                                                    style={{ width: `${isDirectIP(ip) ? 100 : healthPercent(ip)}%` }}
                                                />
                                            </div>
                                            <span className="text-xs text-muted-foreground">
                                                {isDirectIP(ip) ? '不计入' : `${healthPercent(ip)}%`}
                                            </span>
                                        </div>
                                    </TableCell>
                                    <TableCell>
                                        <div className="flex items-center gap-1">
                                            <LinkIcon className="h-3 w-3 text-muted-foreground" />
                                            <span>{ip.bound_account_ids.length}</span>
                                            <span className="text-muted-foreground text-xs">/ {ip.max_bindings}</span>
                                        </div>
                                    </TableCell>
                                    <TableCell className="text-xs text-muted-foreground">
                                        {(() => {
                                            if (!ip.last_check_at) return '-'
                                            const date = new Date(ip.last_check_at)
                                            return Number.isNaN(date.getTime()) ? '-' : date.toLocaleString()
                                        })()}
                                    </TableCell>
                                    <TableCell className="min-w-[190px]">
                                        {editingNoteId === ip.id ? (
                                            <div className="flex items-center gap-2">
                                                <Input
                                                    value={noteDraft}
                                                    maxLength={200}
                                                    aria-label={`${ip.ip}备注`}
                                                    onChange={(event) => setNoteDraft(event.target.value)}
                                                    onKeyDown={(event) => {
                                                        if (event.key === "Enter") { event.preventDefault(); void saveIPNote(ip) }
                                                        if (event.key === "Escape") setEditingNoteId(null)
                                                    }}
                                                    autoFocus
                                                />
                                                <Button size="sm" onClick={() => void saveIPNote(ip)} disabled={savingNoteId === ip.id}>
                                                    {savingNoteId === ip.id ? "..." : "保存"}
                                                </Button>
                                                <Button size="sm" variant="ghost" onClick={() => setEditingNoteId(null)} disabled={savingNoteId === ip.id}>取消</Button>
                                            </div>
                                        ) : (
                                            <button
                                                type="button"
                                                className="max-w-[260px] truncate text-left text-sm hover:text-primary"
                                                title={ip.note || "点击填写备注"}
                                                onClick={() => { setEditingNoteId(ip.id); setNoteDraft(ip.note || "") }}
                                            >
                                                {ip.note || <span className="text-muted-foreground">添加备注</span>}
                                            </button>
                                        )}
                                    </TableCell>
                                    <TableCell className="text-right">
                                        <DropdownMenu>
                                            <DropdownMenuTrigger asChild>
                                                <Button variant="ghost" className="h-8 w-8 p-0">
                                                    <MoreHorizontal className="h-4 w-4" />
                                                </Button>
                                            </DropdownMenuTrigger>
                                            <DropdownMenuContent align="end">
                                                <DropdownMenuLabel>操作</DropdownMenuLabel>
                                                <DropdownMenuItem onClick={() => setBindDialogIP(ip)}>
                                                    <LinkIcon className="mr-2 h-4 w-4" />
                                                    绑定账号
                                                </DropdownMenuItem>
                                                <DropdownMenuItem onClick={() => checkHealthMutation.mutate(ip.id)}>
                                                    <Activity className="mr-2 h-4 w-4" />
                                                    检测健康
                                                </DropdownMenuItem>

                                                <DropdownMenuItem onClick={() => {
                                                    setReplaceTargetIP(ip)
                                                    setIsAddDialogOpen(true)
                                                }}>
                                                    <RefreshCcw className="mr-2 h-4 w-4" />
                                                    更换 IP
                                                </DropdownMenuItem>

                                                <DropdownMenuSeparator />

                                                {/* 如果是青果IP，显示释放选项 */}
                                                {ip.provider === "qg.net" && (
                                                    <DropdownMenuItem
                                                        onClick={() => deleteIPMutation.mutate(ip.id)}
                                                        className="text-orange-400 focus:text-orange-400"
                                                    >
                                                        <LogOut className="mr-2 h-4 w-4" />
                                                        释放并删除
                                                    </DropdownMenuItem>
                                                )}

                                                <DropdownMenuItem
                                                    className="text-red-400 focus:text-red-400"
                                                    onClick={() => deleteIPMutation.mutate(ip.id)}
                                                >
                                                    <Trash2 className="mr-2 h-4 w-4" />
                                                    删除
                                                </DropdownMenuItem>
                                            </DropdownMenuContent>
                                        </DropdownMenu>
                                    </TableCell>
                                </TableRow>
                            ))}
                            {ips.length === 0 && (
                                <TableRow>
                                    <TableCell colSpan={9} className="h-24 text-center text-muted-foreground">
                                        暂无IP资源，请先添加
                                    </TableCell>
                                </TableRow>
                            )}
                        </TableBody>
                    </Table>
                </CardContent>
            </Card>

            {/* Add IP Dialog */}
            <Dialog open={isAddDialogOpen} onOpenChange={(open) => {
                setIsAddDialogOpen(open)
                if (!open) setReplaceTargetIP(null) // 关闭时重置
            }}>
                <DialogContent>
                    <DialogHeader>
                        <DialogTitle>{replaceTargetIP ? `更换 IP: ${replaceTargetIP.ip}` : "添加代理IP"}</DialogTitle>
                        <DialogDescription>
                            {replaceTargetIP ? "提取新IP后，系统将自动迁移原IP绑定的账号并删除原IP。" : "支持代理服务商API提取、手动添加代理，或登记本机直连。"}
                        </DialogDescription>
                    </DialogHeader>

                    {/* Quick Action for Local Direct */}
                    <div className="bg-zinc-500/10 border border-white/10 rounded-lg p-3 mb-4 flex items-center justify-between">
                        <div className="flex items-center gap-2">
                            <ShieldCheck className="h-5 w-5 text-zinc-300" />
                            <div className="text-sm">
                                <span className="font-medium text-zinc-200 block">本机直连不是代理IP</span>
                                <span className="text-white/50 text-xs">仅用于登记账号不走代理的绑定关系</span>
                            </div>
                        </div>
                        <Button
                            size="sm"
                            variant="secondary"
                            className="bg-white/10 hover:bg-white/15 text-zinc-100 border-none"
                            onClick={() => {
                                setAddForm({
                                    ip: "127.0.0.1",
                                    port: "",
                                    protocol: "direct",
                                    username: "",
                                    password: "",
                                    type: "dynamic_residential",
                                    max_bindings: 15,
                                    vmess_uuid: "",
                                    vmess_alter_id: 0,
                                    vmess_security: "auto",
                                    vmess_network: "tcp",
                                    vmess_header_type: "none",
                                    vmess_host: "",
                                    vmess_path: "",
                                    vmess_tls: false,
                                    vmess_sni: "",
                                    vmess_allow_insecure: false,
                                    note: ""
                                })
                                setAddMode('manual')
                            }}
                        >
                            一键填充
                        </Button>
                    </div>

                    <div className="flex gap-2 p-1 bg-white/5 rounded-lg mb-4">
                        <button
                            onClick={() => setAddMode('qingguo')}
                            className={cn(
                                "flex-1 px-3 py-1.5 text-sm font-medium rounded-md transition-all",
                                addMode === 'qingguo' ? "bg-primary text-primary-foreground shadow-md" : "text-muted-foreground hover:bg-white/5"
                            )}
                        >
                            ⚡️ API 自动提取
                        </button>
                        <button
                            onClick={() => setAddMode('manual')}
                            className={cn(
                                "flex-1 px-3 py-1.5 text-sm font-medium rounded-md transition-all",
                                addMode === 'manual' ? "bg-primary text-primary-foreground shadow-md" : "text-muted-foreground hover:bg-white/5"
                            )}
                        >
                            🖐 手动添加
                        </button>
                    </div>

                    {addMode === 'qingguo' ? (
                        <div className="space-y-4 py-2">
                            <div className="space-y-2">
                                <Label>提取 API 链接 (Universal API)</Label>
                                <Textarea
                                    className="h-24 resize-none font-mono text-xs"
                                    placeholder="https://api.provider.com/get_ip?..."
                                    value={qgLink}
                                    onChange={e => setQgLink(e.target.value)}
                                />
                                <p className="text-xs text-muted-foreground">
                                    支持任意代理服务商的提取链接 (JSON或文本)，系统会自动识别 IP:Port。
                                </p>
                            </div>
                        </div>
                    ) : (
                        <div className="grid gap-4 py-2">
                            <div className="grid grid-cols-2 gap-4">
                                <div className="space-y-2">
                                    <Label>IP地址</Label>
                                    <Input
                                        value={addForm.ip}
                                        onChange={e => setAddForm(prev => ({ ...prev, ip: e.target.value }))}
                                        placeholder="1.2.3.4"
                                    />
                                </div>
                                <div className="space-y-2">
                                    <Label>端口 (Port)</Label>
                                    <Input
                                        value={addForm.port}
                                        onChange={e => setAddForm(prev => ({ ...prev, port: e.target.value }))}
                                        placeholder="8888"
                                    />
                                </div>
                            </div>

                            <div className="grid grid-cols-2 gap-4">
                                <div className="space-y-2">
                                    <Label>协议</Label>
                                    <Select
                                        value={addForm.protocol}
                                        onValueChange={v => setAddForm(prev => ({ ...prev, protocol: v }))}
                                    >
                                        <SelectTrigger>
                                            <SelectValue />
                                        </SelectTrigger>
                                        <SelectContent>
                                            <SelectItem value="http">HTTP</SelectItem>
                                            <SelectItem value="https">HTTPS</SelectItem>
                                            <SelectItem value="socks5">SOCKS5</SelectItem>
                                            <SelectItem value="vmess">VMess（Xray本机适配）</SelectItem>
                                            <SelectItem value="direct">本机直连 (Direct)</SelectItem>
                                        </SelectContent>
                                    </Select>
                                </div>
                                <div className="space-y-2">
                                    <Label>类型</Label>
                                    <Select
                                        value={addForm.type}
                                        onValueChange={v => setAddForm(prev => ({ ...prev, type: v }))}
                                    >
                                        <SelectTrigger>
                                            <SelectValue />
                                        </SelectTrigger>
                                        <SelectContent>
                                            <SelectItem value="residential">住宅IP</SelectItem>
                                            <SelectItem value="dynamic_residential">动态住宅</SelectItem>
                                            <SelectItem value="datacenter">机房IP</SelectItem>
                                        </SelectContent>
                                    </Select>
                                </div>
                            </div>

                            {addForm.protocol === "vmess" ? (
                                <div className="space-y-4 rounded-lg border border-sky-400/20 bg-sky-400/5 p-3">
                                    <p className="text-xs text-sky-200/80">
                                        VMess节点会由本机Xray转换为独立SOCKS5端口，浏览器不会直接连接VMess服务器。
                                    </p>
                                    <div className="space-y-2">
                                        <Label>用户 ID（UUID）</Label>
                                        <Input value={addForm.vmess_uuid} onChange={e => setAddForm(prev => ({ ...prev, vmess_uuid: e.target.value }))} placeholder="UUID" autoComplete="off" />
                                    </div>
                                    <div className="grid grid-cols-2 gap-4">
                                        <div className="space-y-2">
                                            <Label>额外 ID（alterId）</Label>
                                            <Input type="number" min={0} value={addForm.vmess_alter_id} onChange={e => setAddForm(prev => ({ ...prev, vmess_alter_id: parseInt(e.target.value || "0") }))} />
                                        </div>
                                        <div className="space-y-2">
                                            <Label>加密方式</Label>
                                            <Select value={addForm.vmess_security} onValueChange={v => setAddForm(prev => ({ ...prev, vmess_security: v }))}>
                                                <SelectTrigger><SelectValue /></SelectTrigger>
                                                <SelectContent>
                                                    <SelectItem value="auto">auto</SelectItem>
                                                    <SelectItem value="aes-128-gcm">aes-128-gcm</SelectItem>
                                                    <SelectItem value="chacha20-poly1305">chacha20-poly1305</SelectItem>
                                                    <SelectItem value="none">none</SelectItem>
                                                </SelectContent>
                                            </Select>
                                        </div>
                                    </div>
                                    <div className="grid grid-cols-2 gap-4">
                                        <div className="space-y-2">
                                            <Label>传输协议</Label>
                                            <Select value={addForm.vmess_network} onValueChange={v => setAddForm(prev => ({ ...prev, vmess_network: v }))}>
                                                <SelectTrigger><SelectValue /></SelectTrigger>
                                                <SelectContent>
                                                    <SelectItem value="tcp">tcp</SelectItem>
                                                    <SelectItem value="ws">ws</SelectItem>
                                                    <SelectItem value="grpc">grpc</SelectItem>
                                                </SelectContent>
                                            </Select>
                                        </div>
                                        {addForm.vmess_network === "tcp" ? (
                                            <div className="space-y-2">
                                                <Label>伪装类型</Label>
                                                <Select value={addForm.vmess_header_type} onValueChange={v => setAddForm(prev => ({ ...prev, vmess_header_type: v }))}>
                                                    <SelectTrigger><SelectValue /></SelectTrigger>
                                                    <SelectContent>
                                                        <SelectItem value="none">none</SelectItem>
                                                        <SelectItem value="http">http</SelectItem>
                                                    </SelectContent>
                                                </Select>
                                            </div>
                                        ) : (
                                            <div className="space-y-2">
                                                <Label>{addForm.vmess_network === "ws" ? "伪装域名（Host）" : "服务名"}</Label>
                                                <Input value={addForm.vmess_host} onChange={e => setAddForm(prev => ({ ...prev, vmess_host: e.target.value }))} placeholder="可选" />
                                            </div>
                                        )}
                                    </div>
                                    {addForm.vmess_network !== "tcp" && (
                                        <div className="space-y-2">
                                            <Label>{addForm.vmess_network === "ws" ? "路径（Path）" : "gRPC服务名"}</Label>
                                            <Input value={addForm.vmess_path} onChange={e => setAddForm(prev => ({ ...prev, vmess_path: e.target.value }))} placeholder={addForm.vmess_network === "ws" ? "/" : "serviceName"} />
                                        </div>
                                    )}
                                    <div className="grid grid-cols-2 gap-4">
                                        <div className="space-y-2">
                                            <Label>TLS SNI（可选）</Label>
                                            <Input value={addForm.vmess_sni} onChange={e => setAddForm(prev => ({ ...prev, vmess_sni: e.target.value }))} placeholder="留空使用服务器地址" />
                                        </div>
                                        <label className="flex items-center gap-2 pt-8 text-sm">
                                            <Checkbox checked={addForm.vmess_tls} onCheckedChange={v => setAddForm(prev => ({ ...prev, vmess_tls: Boolean(v) }))} />
                                            启用 TLS
                                        </label>
                                    </div>
                                    <label className="flex items-center gap-2 text-sm">
                                        <Checkbox checked={addForm.vmess_allow_insecure} onCheckedChange={v => setAddForm(prev => ({ ...prev, vmess_allow_insecure: Boolean(v) }))} />
                                        跳过 TLS 证书校验（仅节点明确要求时使用）
                                    </label>
                                </div>
                            ) : addForm.protocol !== "direct" && (
                                <div className="grid grid-cols-2 gap-4">
                                    <div className="space-y-2">
                                        <Label>代理用户名（可选）</Label>
                                        <Input
                                            value={addForm.username}
                                            onChange={e => setAddForm(prev => ({ ...prev, username: e.target.value }))}
                                            placeholder="需要账号密码时填写"
                                            autoComplete="off"
                                        />
                                    </div>
                                    <div className="space-y-2">
                                        <Label>代理密码（可选）</Label>
                                        <Input
                                            type="password"
                                            value={addForm.password}
                                            onChange={e => setAddForm(prev => ({ ...prev, password: e.target.value }))}
                                            placeholder="需要账号密码时填写"
                                            autoComplete="new-password"
                                        />
                                    </div>
                                </div>
                            )}

                            <div className="space-y-2">
                                <Label>最大绑定数</Label>
                                <Input
                                    type="number"
                                    value={addForm.max_bindings}
                                    onChange={e => setAddForm(prev => ({ ...prev, max_bindings: parseInt(e.target.value) }))}
                                />
                            </div>
                            <div className="space-y-2">
                                <Label>备注</Label>
                                <Input
                                    value={addForm.note}
                                    maxLength={200}
                                    onChange={e => setAddForm(prev => ({ ...prev, note: e.target.value }))}
                                    placeholder="例如：地区、线路、供应商说明"
                                />
                            </div>
                        </div>
                    )}

                    <DialogFooter>
                        <Button variant="outline" onClick={() => setIsAddDialogOpen(false)}>取消</Button>
                        {addMode === 'qingguo' ? (
                            <Button
                                onClick={() => fetchQingGuoMutation.mutate({ url: qgLink })}
                                disabled={fetchQingGuoMutation.isPending || !qgLink.trim()}
                            >
                                {fetchQingGuoMutation.isPending ? (
                                    <RefreshCcw className="mr-2 h-4 w-4 animate-spin" />
                                ) : (
                                    <CloudLightning className="mr-2 h-4 w-4" />
                                )}
                                立即提取
                            </Button>
                        ) : (
                            <Button onClick={() => {
                                const { type, username, password, ...rest } = addForm
                                addIPMutation.mutate({
                                    ...rest,
                                    username: username.trim() || null,
                                    password: password.trim() || null,
                                    ip_type: type,
                                    port: addForm.port === "" ? 0 : parseInt(addForm.port)
                                })
                            }}>
                                确认添加
                            </Button>
                        )}
                    </DialogFooter>
                </DialogContent>
            </Dialog>

            {/* Bind Accounts Dialog */}
            {bindDialogIP && (
                <BindAccountSheet
                    ip={bindDialogIP}
                    allAccounts={accounts}
                    open={!!bindDialogIP}
                    onOpenChange={(open) => !open && setBindDialogIP(null)}
                    onConfirm={(ids) => {
                        bindAccountsMutation.mutate({ ipId: bindDialogIP.id, accountIds: ids })
                        setBindDialogIP(null)
                    }}
                />
            )}
        </div>
    )
}

// Bind Account Sheet Component
function BindAccountSheet({
    ip,
    allAccounts,
    open,
    onOpenChange,
    onConfirm
}: {
    ip: ProxyIP
    allAccounts: Account[]
    open: boolean
    onOpenChange: (open: boolean) => void
    onConfirm: (ids: string[]) => void
}) {
    const [selectedIds, setSelectedIds] = useState<Set<string>>(new Set(ip.bound_account_ids))
    const [searchTerm, setSearchTerm] = useState("")

    // Group accounts by platform
    // Group accounts by platform with deduplication
    const accountsByPlatform = useMemo(() => {
        const groups: Record<string, Account[]> = {}
        const seenIds = new Set<string>()

        // 调试：打印前几个账号看看结构
        if (allAccounts?.length > 0) {
            // console.log("First account:", allAccounts[0])
        }

        allAccounts.forEach(acc => {
            const rawId = acc.account_id ?? acc.id
            if (rawId === undefined || rawId === null) return
            const idStr = String(rawId)

            if (seenIds.has(idStr)) return

            const normalizedAccount: Account = {
                ...acc,
                id: idStr,
                name: acc.name || acc.nickname || idStr
            }

            // 搜索过滤
            if (searchTerm) {
                const term = searchTerm.toLowerCase()

                const name = normalizedAccount.name
                const matchName = name.toLowerCase().includes(term)

                const matchId = idStr.toLowerCase().includes(term)

                if (!matchName && !matchId) return
            }

            seenIds.add(idStr)

            const p = acc.platform || 'other'
            if (!groups[p]) groups[p] = []
            groups[p].push(normalizedAccount)
        })
        return groups
    }, [allAccounts, searchTerm])

    const toggleAccount = (id: string) => {
        const newSet = new Set(selectedIds)
        if (newSet.has(id)) newSet.delete(id)
        else newSet.add(id)
        setSelectedIds(newSet)
    }

    const togglePlatform = (platform: string, accounts: Account[]) => {
        const newSet = new Set(selectedIds)
        const allSelected = accounts.every(a => selectedIds.has(a.id))

        accounts.forEach(a => {
            if (allSelected) newSet.delete(a.id)
            else newSet.add(a.id)
        })
        setSelectedIds(newSet)
    }

    // 计算总过滤后的账号数
    const totalFiltered = Object.values(accountsByPlatform).reduce((acc, curr) => acc + curr.length, 0)

    return (
        <Sheet open={open} onOpenChange={onOpenChange}>
            <SheetContent className="sm:max-w-[50vw] w-[90vw] flex flex-col p-6 bg-black border-l border-white/10 text-zinc-100 dark">
                <SheetHeader className="mb-4">
                    <SheetTitle className="text-zinc-100">绑定账号到 IP</SheetTitle>
                    <SheetDescription className="text-zinc-400">
                        {ip.ip}:{ip.port} ({ip.region || ip.country})
                    </SheetDescription>



                    {/* 搜索框 */}
                    <div className="pt-4">
                        <div className="relative">
                            <Search className="absolute left-2.5 top-2.5 h-4 w-4 text-zinc-500" />
                            <Input
                                placeholder="搜索账号名称或ID..."
                                className="pl-9 h-9 bg-zinc-900 border-white/10 text-zinc-100 placeholder:text-zinc-600 focus-visible:ring-offset-0 focus-visible:ring-1 focus-visible:ring-white/20"
                                value={searchTerm}
                                onChange={(e) => setSearchTerm(e.target.value)}
                            />
                        </div>
                    </div>
                </SheetHeader>

                <ScrollArea className="flex-1 pr-4 -mr-4 p-1">
                    <div className="space-y-8">
                        {totalFiltered === 0 ? (
                            <div className="text-center py-10 text-muted-foreground">
                                没有找到匹配的账号
                            </div>
                        ) : (
                            Object.entries(accountsByPlatform).map(([platform, accounts]) => (
                                <div key={platform} className="space-y-3">
                                    <div className="flex items-center justify-between sticky top-0 bg-black/95 backdrop-blur p-2 z-10 border-b border-white/10 my-2">
                                        <div className="flex items-center gap-2">
                                            <Badge variant="outline" className="capitalize text-base px-3 py-1 border-white/10 text-zinc-300 bg-zinc-900/50">{platform}</Badge>
                                            <span className="text-sm text-zinc-500">{accounts.length}个账号</span>
                                        </div>
                                        <Button
                                            variant="ghost"
                                            size="sm"
                                            className="h-8 text-xs text-zinc-400 hover:text-zinc-100 hover:bg-white/5"
                                            onClick={() => togglePlatform(platform, accounts)}
                                        >
                                            {accounts.every(a => selectedIds.has(a.id)) ? "取消全选" : "全选本组"}
                                        </Button>
                                    </div>

                                    <div className="grid grid-cols-2 lg:grid-cols-3 gap-3">
                                        {accounts.map(account => (
                                            <div
                                                key={account.id}
                                                className={cn(
                                                    "flex items-center gap-3 p-3 rounded-xl cursor-pointer transition-all duration-200 relative group",
                                                    selectedIds.has(account.id)
                                                        ? "bg-white/10 ring-1 ring-white/20"
                                                        : "bg-zinc-900/40 hover:bg-zinc-900 ring-1 ring-white/5 hover:ring-white/10"
                                                )}
                                                onClick={() => toggleAccount(account.id)}
                                            >
                                                <Checkbox checked={selectedIds.has(account.id)} className="mt-1 self-start" />
                                                <div className="flex flex-col overflow-hidden w-full">
                                                    <div className="flex items-center justify-between w-full">
                                                        <span className="text-sm font-medium truncate" title={account.name}>{account.name}</span>
                                                    </div>
                                                    <span className="text-xs text-muted-foreground truncate opacity-70 font-mono mt-0.5">
                                                        {String(account.id || '')}
                                                    </span>
                                                </div>
                                            </div>
                                        ))}
                                    </div>
                                </div>
                            ))
                        )}
                    </div>
                </ScrollArea>

                <SheetFooter className="mt-4 pt-4 border-t flex-row justify-between items-center sm:justify-between">
                    <div className="flex items-center gap-2">
                        <span className={cn(
                            "text-sm font-medium",
                            selectedIds.size > ip.max_bindings ? "text-red-400" : "text-muted-foreground"
                        )}>
                            当前选中: {selectedIds.size} / {ip.max_bindings}
                        </span>
                        {selectedIds.size > ip.max_bindings && (
                            <span className="text-xs text-red-400">超过建议值</span>
                        )}
                    </div>
                    <div className="flex gap-2">
                        <Button variant="outline" onClick={() => onOpenChange(false)}>取消</Button>
                        <Button onClick={() => onConfirm(Array.from(selectedIds))}>确认绑定</Button>
                    </div>
                </SheetFooter>
            </SheetContent>
        </Sheet>
    )
}

