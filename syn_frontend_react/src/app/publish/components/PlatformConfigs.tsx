import { Label } from "@/components/ui/label"
import { Input } from "@/components/ui/input"
import { Button } from "@/components/ui/button"
import { Badge } from "@/components/ui/badge"
import { MapPin, Link, Gamepad2, Smartphone, Store, FileText, Music2, Play, Pause, Search, Check, RefreshCw } from "lucide-react"
import { Switch } from "@/components/ui/switch"
import { useEffect, useRef, useState } from "react"
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle, DialogTrigger } from "@/components/ui/dialog"
import { AlertDialog, AlertDialogAction, AlertDialogCancel, AlertDialogContent, AlertDialogDescription, AlertDialogFooter, AlertDialogHeader, AlertDialogTitle, AlertDialogTrigger } from "@/components/ui/alert-dialog"
import { ScrollArea } from "@/components/ui/scroll-area"
import { cn } from "@/lib/utils"
import { useQuery } from "@tanstack/react-query"

interface ConfigProps {
    data: any
    onChange: (data: any) => void
    imagePaths?: string[]
    /** Full account records are provided by the matrix page so selectors can
     * show the platform nickname while keeping account_id as the value. */
    accounts?: Array<{
        id?: string
        account_id?: string
        name?: string | null
        original_name?: string | null
        nickname?: string | null
        user_id?: string | null
        platform?: string | null
    }>
    accountRecords?: Array<{
        id?: string
        account_id?: string
        name?: string | null
        original_name?: string | null
        nickname?: string | null
        user_id?: string | null
        platform?: string | null
    }>
}

// 抖音小程序/游戏/应用选择对话框
interface MountableItem {
    id: number
    name: string
    type: "游戏" | "小程序" | "应用" | "第三方应用"
    icon: string
    description?: string
}

function MiniProgramDialog({ onSelect, platform = "douyin" }: { onSelect: (item: MountableItem) => void, platform?: string }) {
    const [search, setSearch] = useState("")
    const [activeTab, setActiveTab] = useState<string>("all")

    // 抖音平台的挂载内容
    const douyinItems: MountableItem[] = [
        { id: 1, name: "芒果斗地主", type: "游戏", icon: "🎮", description: "热门休闲游戏" },
        { id: 2, name: "开心消消乐", type: "游戏", icon: "🎮", description: "经典消除游戏" },
        { id: 3, name: "羊了个羊", type: "游戏", icon: "🐑", description: "火爆益智游戏" },
        { id: 4, name: "抖音商城", type: "小程序", icon: "📱", description: "官方电商小程序" },
        { id: 5, name: "美团外卖", type: "小程序", icon: "🍔", description: "在线订餐服务" },
        { id: 6, name: "饿了么", type: "小程序", icon: "🍜", description: "外卖配送平台" },
        { id: 7, name: "滴滴出行", type: "小程序", icon: "🚗", description: "出行服务平台" },
        { id: 8, name: "京东购物", type: "应用", icon: "🛒", description: "电商购物应用" },
        { id: 9, name: "淘宝", type: "应用", icon: "🛍️", description: "综合购物平台" },
        { id: 10, name: "拼多多", type: "第三方应用", icon: "🎁", description: "团购电商平台" },
    ]

    // 快手平台的挂载内容
    const kuaishouItems: MountableItem[] = [
        { id: 11, name: "快手小店", type: "应用", icon: "🏪", description: "快手电商" },
        { id: 12, name: "球球大作战", type: "游戏", icon: "⚽", description: "竞技对战游戏" },
        { id: 13, name: "天天酷跑", type: "游戏", icon: "🏃", description: "跑酷游戏" },
        { id: 14, name: "快手商城", type: "小程序", icon: "🛒", description: "官方商城" },
    ]

    const items = platform === "kuaishou" ? kuaishouItems : douyinItems

    const filteredItems = items.filter(item => {
        const matchesSearch = item.name.toLowerCase().includes(search.toLowerCase())
        const matchesTab = activeTab === "all" || item.type === activeTab
        return matchesSearch && matchesTab
    })

    const tabs = [
        { key: "all", label: "全部" },
        { key: "游戏", label: "游戏" },
        { key: "小程序", label: "小程序" },
        { key: "应用", label: "应用" },
    ]

    return (
        <Dialog>
            <DialogTrigger asChild>
                <Button variant="outline" className="w-full justify-start text-white/50 border-white/10 bg-black/20 h-9 hover:bg-white/5 hover:text-white">
                    <Gamepad2 className="w-3 h-3 mr-2" />
                    <span className="text-xs">选择小程序/游戏/应用</span>
                </Button>
            </DialogTrigger>
            <DialogContent className="bg-[#0A0A0A] border-white/10 text-white max-w-2xl">
                <DialogHeader>
                    <DialogTitle>选择挂载内容</DialogTitle>
                </DialogHeader>

                {/* 标签页 */}
                <div className="flex gap-2 border-b border-white/10 pb-2">
                    {tabs.map(tab => (
                        <button
                            key={tab.key}
                            onClick={() => setActiveTab(tab.key)}
                            className={cn(
                                "px-3 py-1 text-xs rounded-md transition-all",
                                activeTab === tab.key
                                    ? "bg-white text-black"
                                    : "text-white/60 hover:text-white hover:bg-white/5"
                            )}
                        >
                            {tab.label}
                        </button>
                    ))}
                </div>

                <Input
                    placeholder="搜索小程序、游戏或应用..."
                    value={search}
                    onChange={(e) => setSearch(e.target.value)}
                    className="bg-black/20 border-white/10"
                />
                <ScrollArea className="h-[400px]">
                    <div className="grid grid-cols-2 gap-3">
                        {filteredItems.map(item => (
                            <div
                                key={item.id}
                                onClick={() => {
                                    onSelect(item)
                                }}
                                className="flex items-center gap-3 p-3 rounded-lg border border-white/10 bg-black hover:bg-white/10 cursor-pointer transition-all"
                            >
                                <span className="text-2xl">{item.icon}</span>
                                <div className="flex-1 min-w-0">
                                    <div className="text-sm font-medium truncate">{item.name}</div>
                                    <div className="text-xs text-white/50 truncate">{item.description || item.type}</div>
                                </div>
                                <Badge variant="outline" className="text-[10px] shrink-0 border-white/20">
                                    {item.type}
                                </Badge>
                            </div>
                        ))}
                        {filteredItems.length === 0 && (
                            <div className="col-span-2 text-center py-8 text-white/40">
                                未找到相关内容
                            </div>
                        )}
                    </div>
                </ScrollArea>
            </DialogContent>
        </Dialog>
    )
}

// POI地点选择对话框
function POIDialog({ onSelect }: { onSelect: (poi: any) => void }) {
    const [search, setSearch] = useState("")

    const pois = [
        { id: 1, name: "北京三里屯", address: "朝阳区三里屯路", distance: "1.2km" },
        { id: 2, name: "上海外滩", address: "黄浦区中山东一路", distance: "3.5km" },
        { id: 3, name: "广州塔", address: "海珠区阅江西路", distance: "5.8km" },
    ]

    return (
        <Dialog>
            <DialogTrigger asChild>
                <Button variant="outline" className="w-full justify-start text-white/50 border-white/10 bg-black/20 h-9 hover:bg-white/5 hover:text-white">
                    <MapPin className="w-3 h-3 mr-2" />
                    <span className="text-xs">添加位置信息</span>
                </Button>
            </DialogTrigger>
            <DialogContent className="bg-[#0A0A0A] border-white/10 text-white">
                <DialogHeader>
                    <DialogTitle>选择地点</DialogTitle>
                </DialogHeader>
                <Input
                    placeholder="搜索地点..."
                    value={search}
                    onChange={(e) => setSearch(e.target.value)}
                    className="bg-black/20 border-white/10"
                />
                <ScrollArea className="h-[300px]">
                    <div className="space-y-2">
                        {pois
                            .filter(poi => poi.name.toLowerCase().includes(search.toLowerCase()))
                            .map(poi => (
                                <div
                                    key={poi.id}
                                    onClick={() => onSelect(poi)}
                                    className="flex items-center gap-3 p-3 rounded-lg border border-white/10 bg-black hover:bg-white/10 cursor-pointer transition-all"
                                >
                                    <MapPin className="w-5 h-5 text-primary" />
                                    <div className="flex-1">
                                        <div className="text-sm font-medium">{poi.name}</div>
                                        <div className="text-xs text-white/50">{poi.address} · {poi.distance}</div>
                                    </div>
                                </div>
                            ))}
                    </div>
                </ScrollArea>
            </DialogContent>
        </Dialog>
    )
}

interface DouyinMusic {
    music_id: string
    music_name: string
    music_author: string
    duration: number
    source: "recommend" | "rank" | "fav"
    category_id?: string
    play_url?: string
    user_count?: number
}

const MUSIC_TABS: Array<{ key: DouyinMusic["source"], label: string }> = [
    { key: "recommend", label: "推荐" },
    { key: "rank", label: "热门榜" },
    { key: "fav", label: "收藏" },
]

function formatMusicDuration(seconds: number) {
    const total = Math.max(0, Math.floor(seconds || 0))
    return `${String(Math.floor(total / 60)).padStart(2, "0")}:${String(total % 60).padStart(2, "0")}`
}

function DouyinMusicDialog({
    selectedMusic,
    accounts,
    selectedAccountId,
    onAccountChange,
    onSelect,
}: {
    selectedMusic: DouyinMusic | null
    accounts: Array<{ id: string, label: string }>
    selectedAccountId: string
    onAccountChange: (accountId: string) => void
    onSelect: (music: DouyinMusic | null) => void
}) {
    const [activeTab, setActiveTab] = useState<DouyinMusic["source"]>("recommend")
    const [keyword, setKeyword] = useState("")
    const [playingId, setPlayingId] = useState<string | null>(null)
    const [open, setOpen] = useState(false)
    const [previewError, setPreviewError] = useState("")
    const audioRef = useRef<HTMLAudioElement | null>(null)

    const musicQuery = useQuery<DouyinMusic[]>({
        // One request/browser per account reads all three tabs. React Query
        // shares in-flight requests and keeps metadata across dialog remounts.
        queryKey: ["douyin-music", selectedAccountId],
        enabled: open && Boolean(selectedAccountId),
        queryFn: async () => {
            const response = await fetch(`/api/v1/accounts/${encodeURIComponent(selectedAccountId)}/douyin/music?source=all&limit=50`)
            const payload = await response.json()
            if (!response.ok) throw new Error(payload?.detail || payload?.error || "读取抖音音乐失败")
            const items = payload?.data?.items ?? payload?.result?.items
            if (!Array.isArray(items)) throw new Error("抖音音乐数据格式异常，请重试")
            return items
        },
        staleTime: 5 * 60 * 1000,
        gcTime: 10 * 60 * 1000,
        refetchOnWindowFocus: false,
        refetchOnReconnect: false,
        retry: false,
    })
    const music = musicQuery.data || []
    const loading = musicQuery.isFetching && !musicQuery.data
    const loadError = musicQuery.error?.message || ""

    useEffect(() => () => { audioRef.current?.pause() }, [open, selectedAccountId])

    const filteredMusic = music.filter((music) => {
        if (music.source !== activeTab) return false
        const query = keyword.trim().toLowerCase()
        return !query || `${music.music_name} ${music.music_author}`.toLowerCase().includes(query)
    })

    const togglePreview = (item: DouyinMusic) => {
        setPreviewError("")
        if (!item.play_url) return
        if (playingId === item.music_id) {
            audioRef.current?.pause()
            setPlayingId(null)
            return
        }
        if (!audioRef.current) audioRef.current = new Audio()
        audioRef.current.pause()
        audioRef.current.src = item.play_url
        audioRef.current.onended = () => setPlayingId(null)
        void audioRef.current.play().then(() => setPlayingId(item.music_id)).catch(() => setPreviewError("试听音乐失败，可刷新歌单后重试"))
    }

    const chooseMusic = (music: DouyinMusic) => {
        onSelect(music)
        setOpen(false)
    }

    return (
        <Dialog open={open} onOpenChange={(nextOpen) => {
            setOpen(nextOpen)
            setPlayingId(null)
            setPreviewError("")
        }}>
            <DialogTrigger asChild>
                <Button variant="outline" className="w-full justify-start text-white/70 border-white/10 bg-black/20 h-10 hover:bg-white/5 hover:text-white">
                    <Music2 className="w-4 h-4 mr-2 text-pink-300" />
                    <span className="text-xs">{selectedMusic ? "更换背景音乐" : "选择背景音乐"}</span>
                </Button>
            </DialogTrigger>
            <DialogContent className="bg-[#0A0A0A] border-white/10 text-white max-w-2xl">
                <DialogHeader>
                    <DialogTitle className="flex items-center gap-2">
                        <Music2 className="w-5 h-5 text-pink-300" />
                        当前账号音乐
                    </DialogTitle>
                    <p className="text-xs text-white/45">一次读取推荐、热门榜和收藏，切换分类无需等待；5 分钟内复用歌单，可手动刷新。</p>
                </DialogHeader>

                <select
                    value={selectedAccountId}
                    onChange={(event) => {
                        setPlayingId(null)
                        setPreviewError("")
                        onAccountChange(event.target.value)
                    }}
                    className="h-9 rounded-md border border-white/10 bg-black px-3 text-xs text-white"
                    aria-label="选择抖音账号"
                >
                    <option value="">请选择抖音账号</option>
                    {accounts.map((account) => <option key={account.id} value={account.id}>{account.label}</option>)}
                </select>

                <div className="flex items-center gap-2 rounded-lg border border-white/10 bg-white/[0.03] px-3">
                    <Search className="w-4 h-4 text-white/40" />
                    <Input
                        value={keyword}
                        onChange={(event) => setKeyword(event.target.value)}
                        placeholder="搜索歌曲名称或作者"
                        className="border-0 bg-transparent px-0 focus-visible:ring-0"
                    />
                </div>

                <div className="flex gap-2 border-b border-white/10 pb-2">
                    {MUSIC_TABS.map((tab) => (
                        <button
                            key={tab.key}
                            type="button"
                            onClick={() => setActiveTab(tab.key)}
                            className={cn(
                                "rounded-md px-3 py-1.5 text-xs transition-all",
                                activeTab === tab.key ? "bg-white text-black" : "text-white/55 hover:bg-white/5 hover:text-white"
                            )}
                        >
                            {tab.label}
                        </button>
                    ))}
                    <Button
                        type="button"
                        variant="ghost"
                        size="sm"
                        disabled={!selectedAccountId || musicQuery.isFetching}
                        onClick={() => { setPreviewError(""); void musicQuery.refetch() }}
                        className="ml-auto h-8 px-2 text-xs text-white/60 hover:text-white"
                    >
                        <RefreshCw className={cn("mr-1 h-3.5 w-3.5", musicQuery.isFetching && "animate-spin")} />
                        {musicQuery.isFetching ? "读取中" : "刷新歌单"}
                    </Button>
                </div>

                <ScrollArea className="h-[310px] pr-3">
                    <div className="space-y-2">
                        {loading && <div className="py-12 text-center text-sm text-white/40">正在读取该账号的三个歌单，首次加载需要一些时间...</div>}
                        {!loading && loadError && <div role="alert" className="py-3 text-center text-sm text-red-300">{musicQuery.data ? "刷新失败，仍显示上次歌单：" : ""}{loadError}</div>}
                        {previewError && <div role="alert" className="py-2 text-center text-sm text-red-300">{previewError}</div>}
                        {!loading && filteredMusic.map((item) => {
                            const isSelected = selectedMusic?.music_id === item.music_id
                            const isPlaying = playingId === item.music_id
                            return (
                                <div key={item.music_id} className={cn(
                                    "flex items-center gap-3 rounded-lg border px-3 py-3 transition-colors",
                                    isSelected ? "border-pink-400/60 bg-pink-400/10" : "border-white/10 bg-black hover:bg-white/[0.06]"
                                )}>
                                    <button
                                        type="button"
                                        aria-label={isPlaying ? "暂停试听" : "试听音乐"}
                                        onClick={() => togglePreview(item)}
                                        className="flex h-8 w-8 shrink-0 items-center justify-center rounded-full bg-blue-500/90 text-white hover:bg-blue-400"
                                    >
                                        {isPlaying ? <Pause className="h-3.5 w-3.5" /> : <Play className="h-3.5 w-3.5 ml-0.5" />}
                                    </button>
                                    <div className="min-w-0 flex-1">
                                        <div className="truncate text-sm font-medium text-white">{item.music_name}</div>
                                        <div className="mt-1 flex items-center gap-2 text-xs text-white/50">
                                            <span className="truncate">{item.music_author}</span>
                                            <span>·</span>
                                            <span>{formatMusicDuration(item.duration)}</span>
                                        </div>
                                    </div>
                                    <Button
                                        type="button"
                                        size="sm"
                                        variant={isSelected ? "secondary" : "outline"}
                                        className="h-8 shrink-0 border-white/15 text-xs"
                                        onClick={() => chooseMusic(item)}
                                    >
                                        {isSelected ? <><Check className="mr-1 h-3.5 w-3.5" />已选择</> : "使用"}
                                    </Button>
                                </div>
                            )
                        })}
                        {!loading && !loadError && filteredMusic.length === 0 && <div className="py-12 text-center text-sm text-white/40">{!selectedAccountId ? "请先选择抖音账号" : activeTab === "fav" && !keyword.trim() ? "该账号暂无收藏音乐" : "没有匹配的音乐"}</div>}
                    </div>
                </ScrollArea>
            </DialogContent>
        </Dialog>
    )
}

export function DouyinConfig({ data, onChange, accountRecords = [] }: ConfigProps) {
    const sourceAccounts = Array.isArray(data?.accounts) ? data.accounts : []
    const douyinAccounts = accountRecords
        .filter((account: any) => String(account?.platform || "").toLowerCase() === "douyin")
        .filter((account: any) => data?.accounts?.includes(String(account?.id || account?.account_id)))
        .map((account: any) => {
            const id = String(account?.id || account?.account_id || "")
            const label = String(
                (account?.original_name && !String(account.original_name).startsWith("account_")
                    ? account.original_name
                    : account?.nickname) ||
                (account?.name && !String(account.name).startsWith("account_") ? account.name : "") ||
                account?.user_id || id
            ).trim()
            return { id, label: label || id }
        })
        .filter((account: { id: string, label: string }) => account.id)
    // Backward-compatible fallback for callers that only provide selected IDs.
    const douyinAccountOptions = douyinAccounts.length > 0
        ? douyinAccounts
        : sourceAccounts.filter(Boolean).map((id: any) => ({ id: String(id), label: String(id) }))
    const musicByAccount: Record<string, DouyinMusic> = data?.platformSettings?.douyin?.musicByAccount || {}
    const selectedAccountId = String(data?.platformSettings?.douyin?.musicAccountId || douyinAccountOptions[0]?.id || "")
    const selectedAccountLabel = douyinAccountOptions.find((account: { id: string }) => account.id === selectedAccountId)?.label || selectedAccountId
    const legacyMusic = (
        data?.platformSettings?.douyin?.music && !Object.keys(musicByAccount).length
            ? data.platformSettings.douyin.music
            : null
    )
    // Materialize the old single-account selection before editing a different
    // row, otherwise clearing that row could discard the legacy selection.
    const effectiveMusicByAccount: Record<string, DouyinMusic> = legacyMusic && selectedAccountId
        ? { [selectedAccountId]: legacyMusic }
        : musicByAccount
    const selectedMusic = effectiveMusicByAccount[selectedAccountId] || null
    // Only the selected publishing accounts belong in this overview; cached
    // music for an account removed from this plan must not look like a task.
    const accountMusicRows = douyinAccountOptions.map((account: { id: string, label: string }) => ({
        ...account,
        music: effectiveMusicByAccount[account.id] || null,
    }))
    const configuredMusicCount = accountMusicRows.filter((account: { music: DouyinMusic | null }) => account.music).length

    const updateAccountMusic = (current: Record<string, DouyinMusic>) => {
        onChange({
            platformSettings: {
                ...(data?.platformSettings || {}),
                douyin: {
                    ...(data?.platformSettings?.douyin || {}),
                    // Keep the legacy field only as a compatibility snapshot;
                    // clearing an account must not leave its old music active.
                    music: current[selectedAccountId] || null,
                    musicByAccount: current,
                    musicMode: Object.keys(current).length ? "account_recommendation" : "none",
                },
            },
        })
    }
    const handleMusicChange = (music: DouyinMusic | null, accountId = selectedAccountId) => {
        if (!accountId) return
        const current = { ...effectiveMusicByAccount }
        if (music) current[accountId] = music
        else delete current[accountId]
        updateAccountMusic(current)
    }

    return (
        <div className="space-y-4 p-5 bg-black rounded-2xl border border-white/10 animate-in fade-in slide-in-from-bottom-4 duration-500">
            <div className="flex items-center justify-between">
                <h3 className="text-sm font-medium text-white/80">抖音配置</h3>
                <Badge variant="outline" className="text-[10px] border-blue-500/30 text-blue-400">抖音</Badge>
            </div>

            <div className="grid gap-4">
                <div className="space-y-2">
                    <Label className="text-xs text-white/60 flex items-center gap-2">
                        <Music2 className="w-3 h-3" />
                        背景音乐
                    </Label>
                    <DouyinMusicDialog
                        selectedMusic={selectedMusic}
                        accounts={douyinAccountOptions}
                        selectedAccountId={selectedAccountId}
                        onAccountChange={(accountId) => onChange({
                            platformSettings: {
                                ...(data?.platformSettings || {}),
                                douyin: { ...(data?.platformSettings?.douyin || {}), musicAccountId: accountId },
                            },
                        })}
                        onSelect={handleMusicChange}
                    />
                    {selectedMusic && (
                        <div className="flex items-center gap-2 rounded-lg border border-pink-400/30 bg-pink-400/10 p-3">
                            <Music2 className="h-4 w-4 shrink-0 text-pink-300" />
                            <div className="min-w-0 flex-1">
                                <div className="mb-1 truncate text-[10px] text-white/55">当前账号：{selectedAccountLabel}</div>
                                <div className="truncate text-xs font-medium text-white">{selectedMusic.music_name}</div>
                                <div className="truncate text-[10px] text-white/55">{selectedMusic.music_author}</div>
                            </div>
                            <Button type="button" size="sm" variant="ghost" className="h-7 shrink-0 px-2 text-xs text-white/60 hover:text-white" onClick={() => handleMusicChange(null)}>
                                清除当前账号
                            </Button>
                        </div>
                    )}
                    <div className="flex flex-wrap items-center justify-between gap-2">
                        <div className="text-[10px] text-white/45" aria-live="polite">
                            已为 {configuredMusicCount} / {accountMusicRows.length} 个抖音账号选择音乐；各账号独立保存。
                        </div>
                        <Dialog>
                            <DialogTrigger asChild>
                                <Button type="button" variant="outline" size="sm" className="h-8 border-white/15 text-xs">
                                    <Music2 className="mr-1.5 h-3.5 w-3.5" />
                                    查看所有账号音乐
                                </Button>
                            </DialogTrigger>
                            <DialogContent className="max-w-2xl" onInteractOutside={(event) => event.preventDefault()}>
                                <DialogHeader>
                                    <DialogTitle>所有账号的背景音乐</DialogTitle>
                                    <DialogDescription>
                                        当前选择的抖音账号及各自音乐，共 {accountMusicRows.length} 个账号，已配置 {configuredMusicCount} 个。
                                    </DialogDescription>
                                </DialogHeader>
                                <div className="max-h-[min(60vh,480px)] space-y-2 overflow-y-auto pr-1">
                                    {accountMusicRows.map((account: { id: string, label: string, music: DouyinMusic | null }) => (
                                        <div key={account.id} className="rounded-xl border border-white/10 bg-white/[0.03] p-3">
                                            <div className="mb-2 flex items-start justify-between gap-3">
                                                <div className="min-w-0 break-words text-sm font-medium text-white">{account.label}</div>
                                                {account.music && (
                                                    <Button type="button" size="sm" variant="ghost" className="h-7 shrink-0 px-2 text-xs text-white/60 hover:text-white" aria-label={`清除 ${account.label} 的音乐`} onClick={() => handleMusicChange(null, account.id)}>
                                                        清除
                                                    </Button>
                                                )}
                                            </div>
                                            {account.music ? (
                                                <div className="flex items-start gap-2">
                                                    <Music2 className="mt-0.5 h-4 w-4 shrink-0 text-pink-300" />
                                                    <div className="min-w-0">
                                                        <div className="break-words text-sm text-white/80">{account.music.music_name}</div>
                                                        <div className="mt-1 break-words text-xs text-white/50">{account.music.music_author || "未知作者"}</div>
                                                    </div>
                                                </div>
                                            ) : (
                                                <div className="text-xs text-white/45">未选择音乐</div>
                                            )}
                                        </div>
                                    ))}
                                    {accountMusicRows.length === 0 && <div className="py-8 text-center text-sm text-white/45">请先选择抖音账号</div>}
                                </div>
                                <div className="flex justify-end border-t border-white/10 pt-3">
                                    <AlertDialog>
                                        <AlertDialogTrigger asChild>
                                            <Button type="button" variant="outline" size="sm" disabled={Object.keys(effectiveMusicByAccount).length === 0} className="text-xs text-red-400">
                                                清空全部音乐
                                            </Button>
                                        </AlertDialogTrigger>
                                        <AlertDialogContent>
                                            <AlertDialogHeader>
                                                <AlertDialogTitle>确认清空全部音乐？</AlertDialogTitle>
                                                <AlertDialogDescription>将清空当前发布配置中所有账号已选择的背景音乐，包括暂未勾选账号保留的音乐。不会删除歌曲收藏，也不会影响已创建的任务。</AlertDialogDescription>
                                            </AlertDialogHeader>
                                            <AlertDialogFooter>
                                                <AlertDialogCancel>取消</AlertDialogCancel>
                                                <AlertDialogAction onClick={() => updateAccountMusic({})}>确认清空</AlertDialogAction>
                                            </AlertDialogFooter>
                                        </AlertDialogContent>
                                    </AlertDialog>
                                </div>
                            </DialogContent>
                        </Dialog>
                    </div>
                </div>

            </div>
        </div>
    )
}

interface TikTokMusic {
    music_id: string
    music_name: string
    music_author: string
    duration: number
    source: "recommend" | "fav" | "recent"
    play_url?: string
    cover_url?: string
    user_count?: number
}

const TIKTOK_MUSIC_TABS: Array<{ key: TikTokMusic["source"], label: string }> = [
    { key: "recommend", label: "推荐" },
    { key: "fav", label: "收藏" },
    { key: "recent", label: "最近使用" },
]

function TikTokMusicDialog({
    selectedMusic,
    accounts,
    selectedAccountId,
    imagePaths,
    onAccountChange,
    onSelect,
}: {
    selectedMusic: TikTokMusic | null
    accounts: Array<{ id: string, label: string }>
    selectedAccountId: string
    imagePaths: string[]
    onAccountChange: (accountId: string) => void
    onSelect: (music: TikTokMusic | null) => void
}) {
    const [activeTab, setActiveTab] = useState<TikTokMusic["source"]>("recommend")
    const [keyword, setKeyword] = useState("")
    const [playingId, setPlayingId] = useState<string | null>(null)
    const [open, setOpen] = useState(false)
    const [previewError, setPreviewError] = useState("")
    const audioRef = useRef<HTMLAudioElement | null>(null)
    const musicQuery = useQuery<TikTokMusic[]>({
        queryKey: ["tiktok-photo-music", selectedAccountId, activeTab, activeTab === "recommend" ? imagePaths : []],
        enabled: open && Boolean(selectedAccountId) && imagePaths.length > 0,
        queryFn: async () => {
            const response = await fetch(`/api/v1/accounts/${encodeURIComponent(selectedAccountId)}/tiktok/music`, {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ image_paths: imagePaths, source: activeTab, limit: 50 }),
            })
            const payload = await response.json()
            if (!response.ok) throw new Error(payload?.detail || payload?.error || "读取 TikTok 音乐失败")
            const items = payload?.data?.items ?? payload?.result?.items
            if (!Array.isArray(items)) throw new Error("TikTok 音乐数据格式异常，请重试")
            return items
        },
        staleTime: 5 * 60 * 1000,
        gcTime: 10 * 60 * 1000,
        refetchOnWindowFocus: false,
        refetchOnReconnect: false,
        retry: false,
    })
    const music = musicQuery.data || []
    const loading = musicQuery.isFetching && !musicQuery.data
    const loadError = musicQuery.error?.message || ""
    const filteredMusic = music.filter((item) => {
        if (item.source !== activeTab) return false
        const query = keyword.trim().toLowerCase()
        return !query || `${item.music_name} ${item.music_author}`.toLowerCase().includes(query)
    })

    useEffect(() => () => { audioRef.current?.pause() }, [open, selectedAccountId])

    const togglePreview = (item: TikTokMusic) => {
        setPreviewError("")
        if (!item.play_url) return
        if (playingId === item.music_id) {
            audioRef.current?.pause()
            setPlayingId(null)
            return
        }
        if (!audioRef.current) audioRef.current = new Audio()
        audioRef.current.pause()
        audioRef.current.src = item.play_url
        audioRef.current.onended = () => setPlayingId(null)
        void audioRef.current.play().then(() => setPlayingId(item.music_id)).catch(() => setPreviewError("试听音乐失败，可刷新歌单后重试"))
    }

    return (
        <Dialog open={open} onOpenChange={(nextOpen) => {
            setOpen(nextOpen)
            setPlayingId(null)
            setPreviewError("")
        }}>
            <DialogTrigger asChild>
                <Button variant="outline" className="w-full justify-start border-white/10 bg-black/20 text-white/70 hover:bg-white/5 hover:text-white">
                    <Music2 className="mr-2 h-4 w-4 text-pink-300" />
                    <span className="text-xs">{selectedMusic ? "更换 TikTok 背景音乐" : "选择 TikTok 背景音乐"}</span>
                </Button>
            </DialogTrigger>
            <DialogContent className="max-w-2xl border-white/10 bg-[#0A0A0A] text-white">
                <DialogHeader>
                    <DialogTitle className="flex items-center gap-2"><Music2 className="h-5 w-5 text-pink-300" />当前账号 TikTok 音乐</DialogTitle>
                    <p className="text-xs text-white/45">每个歌单读取后缓存 5 分钟。推荐歌单根据当前图片生成。</p>
                </DialogHeader>
                <select value={selectedAccountId} onChange={(event) => { setPlayingId(null); onAccountChange(event.target.value) }} className="h-9 rounded-md border border-white/10 bg-black px-3 text-xs text-white" aria-label="选择 TikTok 账号">
                    <option value="">请选择 TikTok 账号</option>
                    {accounts.map((account) => <option key={account.id} value={account.id}>{account.label}</option>)}
                </select>
                <div className="flex items-center gap-2 rounded-lg border border-white/10 bg-white/[0.03] px-3">
                    <Search className="h-4 w-4 text-white/40" />
                    <Input value={keyword} onChange={(event) => setKeyword(event.target.value)} placeholder="搜索歌曲名称或作者" className="border-0 bg-transparent px-0 focus-visible:ring-0" />
                </div>
                <div className="flex gap-2 border-b border-white/10 pb-2">
                    {TIKTOK_MUSIC_TABS.map((tab) => <button key={tab.key} type="button" onClick={() => setActiveTab(tab.key)} className={cn("rounded-md px-3 py-1.5 text-xs transition-all", activeTab === tab.key ? "bg-white text-black" : "text-white/55 hover:bg-white/5 hover:text-white")}>{tab.label}</button>)}
                    <Button type="button" variant="ghost" size="sm" disabled={!selectedAccountId || imagePaths.length === 0 || musicQuery.isFetching} onClick={() => { setPreviewError(""); void musicQuery.refetch() }} className="ml-auto h-8 px-2 text-xs text-white/60 hover:text-white">
                        <RefreshCw className={cn("mr-1 h-3.5 w-3.5", musicQuery.isFetching && "animate-spin")} />{musicQuery.isFetching ? "读取中" : "刷新当前歌单"}
                    </Button>
                </div>
                <ScrollArea className="h-[310px] pr-3">
                    <div className="space-y-2">
                        {!imagePaths.length && <div className="py-12 text-center text-sm text-amber-300">请先选择图文图片，再读取 TikTok 音乐</div>}
                        {loading && <div className="py-12 text-center text-sm text-white/40">正在读取{TIKTOK_MUSIC_TABS.find((tab) => tab.key === activeTab)?.label}歌单…</div>}
                        {!loading && loadError && <div role="alert" className="py-3 text-center text-sm text-red-300">{loadError}</div>}
                        {previewError && <div role="alert" className="py-2 text-center text-sm text-red-300">{previewError}</div>}
                        {!loading && filteredMusic.map((item) => {
                            const selected = selectedMusic?.music_id === item.music_id && selectedMusic?.source === item.source
                            const playing = playingId === item.music_id
                            return <div key={`${item.source}-${item.music_id}`} className={cn("flex items-center gap-3 rounded-lg border px-3 py-3", selected ? "border-pink-400/60 bg-pink-400/10" : "border-white/10 bg-black hover:bg-white/[0.06]")}>
                                <button type="button" aria-label={playing ? "暂停试听" : "试听音乐"} onClick={() => togglePreview(item)} className="flex h-8 w-8 shrink-0 items-center justify-center rounded-full bg-blue-500/90 text-white hover:bg-blue-400">{playing ? <Pause className="h-3.5 w-3.5" /> : <Play className="ml-0.5 h-3.5 w-3.5" />}</button>
                                <div className="min-w-0 flex-1"><div className="truncate text-sm font-medium text-white">{item.music_name}</div><div className="mt-1 flex items-center gap-2 text-xs text-white/50"><span className="truncate">{item.music_author || "未知作者"}</span><span>·</span><span>{formatMusicDuration(item.duration)}</span></div></div>
                                <Button type="button" size="sm" variant={selected ? "secondary" : "outline"} className="h-8 shrink-0 border-white/15 text-xs" onClick={() => { onSelect(item); setOpen(false) }}>{selected ? <><Check className="mr-1 h-3.5 w-3.5" />已选择</> : "使用"}</Button>
                            </div>
                        })}
                        {!loading && !loadError && selectedAccountId && filteredMusic.length === 0 && <div className="py-12 text-center text-sm text-white/40">{activeTab === "fav" || activeTab === "recent" ? "该账号暂无记录" : "没有匹配的音乐"}</div>}
                    </div>
                </ScrollArea>
            </DialogContent>
        </Dialog>
    )
}

export function TikTokConfig({ data, onChange, accountRecords = [], imagePaths = [] }: ConfigProps) {
    const sourceAccounts = Array.isArray(data?.accounts) ? data.accounts : []
    const tiktokAccounts = accountRecords
        .filter((account: any) => ["tiktok", "tk"].includes(String(account?.platform || "").toLowerCase()))
        .filter((account: any) => sourceAccounts.includes(String(account?.id || account?.account_id)))
        .map((account: any) => ({ id: String(account?.id || account?.account_id || ""), label: String(account?.original_name || account?.nickname || account?.name || account?.user_id || account?.id || "").trim() }))
        .filter((account: { id: string }) => account.id)
    const accountOptions = tiktokAccounts.length > 0 ? tiktokAccounts : sourceAccounts.filter(Boolean).map((id: any) => ({ id: String(id), label: String(id) }))
    const musicByAccount: Record<string, TikTokMusic> = data?.platformSettings?.tiktok?.musicByAccount || {}
    const selectedAccountId = String(data?.platformSettings?.tiktok?.musicAccountId || accountOptions[0]?.id || "")
    const selectedMusic = musicByAccount[selectedAccountId] || null
    const updateMusic = (music: TikTokMusic | null, accountId = selectedAccountId) => {
        if (!accountId) return
        const current = { ...musicByAccount }
        if (music) current[accountId] = music
        else delete current[accountId]
        onChange({ platformSettings: { ...(data?.platformSettings || {}), tiktok: { ...(data?.platformSettings?.tiktok || {}), musicAccountId: accountId, musicByAccount: current, music: current[accountId] || null, musicMode: Object.keys(current).length ? "account_photo_music" : "none" } } })
    }
    return <div className="space-y-4 rounded-2xl border border-white/10 bg-black p-5 animate-in fade-in slide-in-from-bottom-4 duration-500">
        <div className="flex items-center justify-between"><h3 className="text-sm font-medium text-white/80">TikTok 配置</h3><Badge variant="outline" className="border-pink-500/30 text-[10px] text-pink-300">TikTok 图文</Badge></div>
        <div className="space-y-2"><Label className="flex items-center gap-2 text-xs text-white/60"><Music2 className="h-3 w-3" />背景音乐</Label><p className="text-[11px] leading-5 text-white/45">推荐音乐由当前图片上传上下文生成；收藏和最近使用按账号读取，发布时按音乐 ID 重新核对。</p>
            <TikTokMusicDialog selectedMusic={selectedMusic} accounts={accountOptions} selectedAccountId={selectedAccountId} imagePaths={imagePaths} onAccountChange={(accountId) => onChange({ platformSettings: { ...(data?.platformSettings || {}), tiktok: { ...(data?.platformSettings?.tiktok || {}), musicAccountId: accountId } } })} onSelect={(music) => updateMusic(music)} />
            {selectedMusic && <div className="flex items-center gap-2 rounded-lg border border-pink-400/30 bg-pink-400/10 p-3"><Music2 className="h-4 w-4 shrink-0 text-pink-300" /><div className="min-w-0 flex-1"><div className="truncate text-xs font-medium text-white">{selectedMusic.music_name}</div><div className="truncate text-[10px] text-white/55">{selectedMusic.music_author || "未知作者"} · {selectedMusic.source === "recommend" ? "推荐" : selectedMusic.source === "fav" ? "收藏" : "最近使用"}</div></div><Button type="button" size="sm" variant="ghost" className="h-7 px-2 text-xs text-white/60 hover:text-white" onClick={() => updateMusic(null)}>清除</Button></div>}
        </div>
    </div>
}

interface KuaishouMusic {
    music_id?: string
    music_name: string
    music_author?: string
    source: "kuaishou"
}

export function KuaishouConfig({ data, onChange, accountRecords = [] }: ConfigProps) {
    const [selectedGame, setSelectedGame] = useState<MountableItem | null>(null)
    const [selectedPOI, setSelectedPOI] = useState<any>(null)
    const sourceAccounts = Array.isArray(data?.accounts) ? data.accounts : []
    const kuaishouAccounts = accountRecords
        .filter((account: any) => String(account?.platform || "").toLowerCase() === "kuaishou")
        .filter((account: any) => sourceAccounts.includes(String(account?.id || account?.account_id)))
        .map((account: any) => ({
            id: String(account?.id || account?.account_id || ""),
            label: String(account?.original_name || account?.nickname || account?.name || account?.user_id || account?.id || "").trim(),
        }))
        .filter((account: { id: string }) => account.id)
    const accountOptions = kuaishouAccounts.length > 0
        ? kuaishouAccounts
        : sourceAccounts.filter(Boolean).map((id: any) => ({ id: String(id), label: String(id) }))
    const musicByAccount: Record<string, KuaishouMusic> = data?.platformSettings?.kuaishou?.musicByAccount || {}
    const selectedAccountId = String(data?.platformSettings?.kuaishou?.musicAccountId || accountOptions[0]?.id || "")
    const selectedMusic = musicByAccount[selectedAccountId]
        || (data?.platformSettings?.kuaishou?.music && !Object.keys(musicByAccount).length
            ? data.platformSettings.kuaishou.music
            : null)
    const [musicName, setMusicName] = useState(String(selectedMusic?.music_name || ""))
    const [musicAuthor, setMusicAuthor] = useState(String(selectedMusic?.music_author || ""))

    useEffect(() => {
        setMusicName(String(selectedMusic?.music_name || ""))
        setMusicAuthor(String(selectedMusic?.music_author || ""))
    }, [selectedAccountId, selectedMusic?.music_name, selectedMusic?.music_author])

    const updateMusic = (next: KuaishouMusic | null) => {
        const current = { ...musicByAccount }
        if (next?.music_name.trim()) current[selectedAccountId] = next
        else delete current[selectedAccountId]
        onChange({
            platformSettings: {
                ...(data?.platformSettings || {}),
                kuaishou: {
                    ...(data?.platformSettings?.kuaishou || {}),
                    musicAccountId: selectedAccountId,
                    musicByAccount: current,
                    music: current[selectedAccountId] || null,
                    musicMode: Object.keys(current).length ? "account_search" : "none",
                },
            },
        })
    }

    return (
        <div className="space-y-4 p-5 bg-black rounded-2xl border border-white/10 animate-in fade-in slide-in-from-bottom-4 duration-500">
            <div className="flex items-center justify-between">
                <h3 className="text-sm font-medium text-white/80">快手配置</h3>
                <Badge variant="outline" className="text-[10px] border-orange-500/30 text-orange-400">快手</Badge>
            </div>

            <div className="grid gap-4">
                <div className="space-y-2 rounded-lg border border-pink-400/20 bg-pink-400/[0.04] p-3">
                    <Label className="text-xs text-white/70 flex items-center gap-2">
                        <Music2 className="w-3 h-3 text-pink-300" />
                        图文背景音乐
                    </Label>
                    <p className="text-[11px] leading-5 text-white/45">
                        发布时会在快手图文编辑页打开配乐搜索，按音乐名称精确选择；每个快手账号独立保存。
                    </p>
                    <select
                        value={selectedAccountId}
                        onChange={(event) => onChange({
                            platformSettings: {
                                ...(data?.platformSettings || {}),
                                kuaishou: { ...(data?.platformSettings?.kuaishou || {}), musicAccountId: event.target.value },
                            },
                        })}
                        className="h-9 w-full rounded-md border border-white/10 bg-black px-3 text-xs text-white"
                        aria-label="选择快手账号配置音乐"
                    >
                        <option value="">请选择快手账号</option>
                        {accountOptions.map((account: { id: string, label: string }) => <option key={account.id} value={account.id}>{account.label}</option>)}
                    </select>
                    <div className="grid gap-2 sm:grid-cols-2">
                        <Input
                            value={musicName}
                            onChange={(event) => setMusicName(event.target.value)}
                            placeholder="音乐名称（必填）"
                            className="border-white/10 bg-black/30 text-xs"
                        />
                        <Input
                            value={musicAuthor}
                            onChange={(event) => setMusicAuthor(event.target.value)}
                            placeholder="作者（可选，用于精确匹配）"
                            className="border-white/10 bg-black/30 text-xs"
                        />
                    </div>
                    <div className="flex items-center gap-2">
                        <Button
                            type="button"
                            size="sm"
                            className="h-8 text-xs"
                            disabled={!selectedAccountId || !musicName.trim()}
                            onClick={() => updateMusic({ music_name: musicName.trim(), music_author: musicAuthor.trim(), source: "kuaishou" })}
                        >
                            <Music2 className="mr-1 h-3.5 w-3.5" />保存音乐
                        </Button>
                        {selectedMusic && <Button type="button" size="sm" variant="ghost" className="h-8 text-xs text-white/60" onClick={() => { setMusicName(""); setMusicAuthor(""); updateMusic(null) }}>清除</Button>}
                        {selectedMusic && <span className="truncate text-xs text-pink-200/80">已配置：{selectedMusic.music_name}</span>}
                    </div>
                </div>

                {/* 挂载游戏/应用 */}
                <div className="space-y-2">
                    <Label className="text-xs text-white/60 flex items-center gap-2">
                        <Gamepad2 className="w-3 h-3" />
                        挂载游戏或应用
                    </Label>
                    <MiniProgramDialog onSelect={setSelectedGame} platform="kuaishou" />
                    {selectedGame && (
                        <div className="flex items-center gap-2 p-3 rounded-lg bg-gradient-to-r from-orange-500/10 to-red-500/10 border border-orange-500/30">
                            <span className="text-2xl">{selectedGame.icon}</span>
                            <div className="flex-1 min-w-0">
                                <div className="text-xs font-medium text-white">{selectedGame.name}</div>
                                <div className="text-[10px] text-white/50">{selectedGame.description}</div>
                            </div>
                            <Badge variant="outline" className="text-[10px] shrink-0 border-orange-400/50 text-orange-400">
                                {selectedGame.type}
                            </Badge>
                            <Button
                                size="sm"
                                variant="ghost"
                                className="h-6 w-6 p-0 hover:bg-white/10 shrink-0"
                                onClick={() => setSelectedGame(null)}
                            >
                                ×
                            </Button>
                        </div>
                    )}
                </div>

                {/* 添加地点 */}
                <div className="space-y-2">
                    <Label className="text-xs text-white/60 flex items-center gap-2">
                        <MapPin className="w-3 h-3" />
                        添加地点
                    </Label>
                    <POIDialog onSelect={setSelectedPOI} />
                    {selectedPOI && (
                        <div className="flex items-center gap-2 p-3 rounded-lg bg-gradient-to-r from-green-500/10 to-emerald-500/10 border border-green-500/30">
                            <MapPin className="w-4 h-4 text-green-400" />
                            <div className="flex-1 min-w-0">
                                <div className="text-xs text-white truncate">{selectedPOI.name}</div>
                                <div className="text-[10px] text-white/50 truncate">{selectedPOI.address}</div>
                            </div>
                            <Button
                                size="sm"
                                variant="ghost"
                                className="h-6 w-6 p-0 hover:bg-white/10"
                                onClick={() => setSelectedPOI(null)}
                            >
                                ×
                            </Button>
                        </div>
                    )}
                </div>
            </div>
        </div>
    )
}

export function XhsConfig({ data, onChange }: ConfigProps) {
    const [selectedPOI, setSelectedPOI] = useState<any>(null)

    return (
        <div className="space-y-4 p-5 bg-black rounded-2xl border border-white/10 animate-in fade-in slide-in-from-bottom-4 duration-500">
            <div className="flex items-center justify-between">
                <h3 className="text-sm font-medium text-white/80">小红书配置</h3>
                <Badge variant="outline" className="text-[10px] border-red-500/30 text-red-400">小红书</Badge>
            </div>

            <div className="grid gap-4">
                {/* 添加地点 */}
                <div className="space-y-2">
                    <Label className="text-xs text-white/60">添加地点</Label>
                    <POIDialog onSelect={setSelectedPOI} />
                    {selectedPOI && (
                        <div className="flex items-center gap-2 p-2 rounded-lg bg-primary/10 border border-primary/30">
                            <MapPin className="w-4 h-4 text-primary" />
                            <span className="text-xs text-white truncate">{selectedPOI.name}</span>
                            <Button
                                size="sm"
                                variant="ghost"
                                className="ml-auto h-6 w-6 p-0 hover:bg-white/10"
                                onClick={() => setSelectedPOI(null)}
                            >
                                ×
                            </Button>
                        </div>
                    )}
                </div>

                {/* 话题标签 */}
                <div className="space-y-2">
                    <Label className="text-xs text-white/60">话题标签</Label>
                    <Input
                        placeholder="输入话题，用空格分隔"
                        className="bg-black/20 border-white/10 text-xs"
                    />
                    <p className="text-[10px] text-white/40">例如：#美食 #探店 #生活分享</p>
                </div>
            </div>
        </div>
    )
}

export function BilibiliConfig({ data, onChange }: ConfigProps) {
    const [selectedGame, setSelectedGame] = useState<MountableItem | null>(null)

    // B站专属游戏列表
    const bilibiliGames: MountableItem[] = [
        { id: 101, name: "原神", type: "游戏", icon: "⚔️", description: "开放世界冒险游戏" },
        { id: 102, name: "英雄联盟", type: "游戏", icon: "🎮", description: "MOBA竞技游戏" },
        { id: 103, name: "王者荣耀", type: "游戏", icon: "👑", description: "移动端MOBA" },
        { id: 104, name: "我的世界", type: "游戏", icon: "🧱", description: "沙盒建造游戏" },
        { id: 105, name: "崩坏：星穹铁道", type: "游戏", icon: "🚂", description: "回合制RPG" },
    ]

    return (
        <div className="space-y-4 p-5 bg-black rounded-2xl border border-white/10 animate-in fade-in slide-in-from-bottom-4 duration-500">
            <div className="flex items-center justify-between">
                <h3 className="text-sm font-medium text-white/80">B站配置</h3>
                <Badge variant="outline" className="text-[10px] border-pink-500/30 text-pink-400">B站</Badge>
            </div>

            <div className="space-y-4">
                {/* 挂载游戏 */}
                <div className="space-y-2">
                    <Label className="text-xs text-white/60 flex items-center gap-2">
                        <Gamepad2 className="w-3 h-3" />
                        挂载游戏
                    </Label>
                    <Dialog>
                        <DialogTrigger asChild>
                            <Button variant="outline" className="w-full justify-start text-white/50 border-white/10 bg-black/20 h-9 hover:bg-white/5 hover:text-white">
                                <Gamepad2 className="w-3 h-3 mr-2" />
                                <span className="text-xs">选择游戏</span>
                            </Button>
                        </DialogTrigger>
                        <DialogContent className="bg-[#0A0A0A] border-white/10 text-white max-w-2xl">
                            <DialogHeader>
                                <DialogTitle>选择游戏</DialogTitle>
                            </DialogHeader>
                            <ScrollArea className="h-[400px]">
                                <div className="grid grid-cols-2 gap-3">
                                    {bilibiliGames.map(game => (
                                        <div
                                            key={game.id}
                                            onClick={() => setSelectedGame(game)}
                                            className="flex items-center gap-3 p-3 rounded-lg border border-white/10 bg-black hover:bg-white/10 cursor-pointer transition-all"
                                        >
                                            <span className="text-2xl">{game.icon}</span>
                                            <div className="flex-1 min-w-0">
                                                <div className="text-sm font-medium truncate">{game.name}</div>
                                                <div className="text-xs text-white/50 truncate">{game.description}</div>
                                            </div>
                                        </div>
                                    ))}
                                </div>
                            </ScrollArea>
                        </DialogContent>
                    </Dialog>
                    {selectedGame && (
                        <div className="flex items-center gap-2 p-3 rounded-lg bg-gradient-to-r from-pink-500/10 to-purple-500/10 border border-pink-500/30">
                            <span className="text-2xl">{selectedGame.icon}</span>
                            <div className="flex-1 min-w-0">
                                <div className="text-xs font-medium text-white">{selectedGame.name}</div>
                                <div className="text-[10px] text-white/50">{selectedGame.description}</div>
                            </div>
                            <Button
                                size="sm"
                                variant="ghost"
                                className="h-6 w-6 p-0 hover:bg-white/10 shrink-0"
                                onClick={() => setSelectedGame(null)}
                            >
                                ×
                            </Button>
                        </div>
                    )}
                </div>

                {/* 分区选择 */}
                <div className="space-y-2">
                    <Label className="text-xs text-white/60">分区</Label>
                    <div className="flex flex-wrap gap-2">
                        <Badge variant="secondary" className="cursor-pointer">生活</Badge>
                        <Badge variant="outline" className="cursor-pointer border-white/10 text-white/60 hover:bg-white/10">游戏</Badge>
                        <Badge variant="outline" className="cursor-pointer border-white/10 text-white/60 hover:bg-white/10">娱乐</Badge>
                        <Badge variant="outline" className="cursor-pointer border-white/10 text-white/60 hover:bg-white/10">知识</Badge>
                        <Badge variant="outline" className="cursor-pointer border-white/10 text-white/60 hover:bg-white/10">科技</Badge>
                    </div>
                </div>

                {/* 标签 */}
                <div className="space-y-2">
                    <Label className="text-xs text-white/60">标签</Label>
                    <Input
                        placeholder="按回车键输入标签"
                        className="bg-black/20 border-white/10 text-xs"
                        value={data.tags ? (Array.isArray(data.tags) ? data.tags.join(' ') : data.tags) : ""}
                        onChange={(e) => onChange({ ...data, tags: e.target.value.split(' ') })}
                    />
                    <p className="text-[10px] text-white/40">使用空格分隔多个标签</p>
                </div>
            </div>
        </div>
    )
}

export function VideoChannelConfig({ data, onChange }: ConfigProps) {
    const [selectedArticle, setSelectedArticle] = useState<any>(null)
    const [selectedMiniProgram, setSelectedMiniProgram] = useState<MountableItem | null>(null)
    const [selectedLocation, setSelectedLocation] = useState<any>(null)

    // 视频号专属小程序列表
    const wechatMiniPrograms: MountableItem[] = [
        { id: 201, name: "微信小商店", type: "小程序", icon: "🛍️", description: "官方电商小程序" },
        { id: 202, name: "京东购物", type: "小程序", icon: "🛒", description: "京东官方小程序" },
        { id: 203, name: "拼多多", type: "小程序", icon: "🎁", description: "拼单购物小程序" },
        { id: 204, name: "美团外卖", type: "小程序", icon: "🍔", description: "在线订餐服务" },
        { id: 205, name: "滴滴出行", type: "小程序", icon: "🚗", description: "出行服务平台" },
    ]

    // 公众号文章列表（示例）
    const articles = [
        { id: 1, title: "如何提升视频播放量", date: "2024-01-15", cover: "📄" },
        { id: 2, title: "短视频运营技巧分享", date: "2024-01-10", cover: "📄" },
        { id: 3, title: "视频号变现指南", date: "2024-01-05", cover: "📄" },
    ]

    return (
        <div className="space-y-4 p-5 bg-black rounded-2xl border border-white/10 animate-in fade-in slide-in-from-bottom-4 duration-500">
            <div className="flex items-center justify-between">
                <h3 className="text-sm font-medium text-white/80">视频号配置</h3>
                <Badge variant="outline" className="text-[10px] border-green-500/30 text-green-400">视频号</Badge>
            </div>

            <div className="grid gap-4">
                {/* 挂载公众号文章 */}
                <div className="space-y-2">
                    <Label className="text-xs text-white/60 flex items-center gap-2">
                        <FileText className="w-3 h-3" />
                        挂载公众号文章
                    </Label>
                    <Dialog>
                        <DialogTrigger asChild>
                            <Button variant="outline" className="w-full justify-start text-white/50 border-white/10 bg-black/20 h-9 hover:bg-white/5 hover:text-white">
                                <FileText className="w-3 h-3 mr-2" />
                                <span className="text-xs">选择公众号文章</span>
                            </Button>
                        </DialogTrigger>
                        <DialogContent className="bg-[#0A0A0A] border-white/10 text-white max-w-2xl">
                            <DialogHeader>
                                <DialogTitle>选择公众号文章</DialogTitle>
                            </DialogHeader>
                            <ScrollArea className="h-[400px]">
                                <div className="space-y-2">
                                    {articles.map(article => (
                                        <div
                                            key={article.id}
                                            onClick={() => setSelectedArticle(article)}
                                            className="flex items-center gap-3 p-3 rounded-lg border border-white/10 bg-black hover:bg-white/10 cursor-pointer transition-all"
                                        >
                                            <span className="text-2xl">{article.cover}</span>
                                            <div className="flex-1 min-w-0">
                                                <div className="text-sm font-medium truncate">{article.title}</div>
                                                <div className="text-xs text-white/50">{article.date}</div>
                                            </div>
                                        </div>
                                    ))}
                                </div>
                            </ScrollArea>
                        </DialogContent>
                    </Dialog>
                    {selectedArticle && (
                        <div className="flex items-center gap-2 p-3 rounded-lg bg-gradient-to-r from-green-500/10 to-emerald-500/10 border border-green-500/30">
                            <FileText className="w-4 h-4 text-green-400" />
                            <div className="flex-1 min-w-0">
                                <div className="text-xs font-medium text-white truncate">{selectedArticle.title}</div>
                                <div className="text-[10px] text-white/50">{selectedArticle.date}</div>
                            </div>
                            <Button
                                size="sm"
                                variant="ghost"
                                className="h-6 w-6 p-0 hover:bg-white/10 shrink-0"
                                onClick={() => setSelectedArticle(null)}
                            >
                                ×
                            </Button>
                        </div>
                    )}
                </div>

                {/* 挂载小程序 */}
                <div className="space-y-2">
                    <Label className="text-xs text-white/60 flex items-center gap-2">
                        <Smartphone className="w-3 h-3" />
                        挂载小程序
                    </Label>
                    <Dialog>
                        <DialogTrigger asChild>
                            <Button variant="outline" className="w-full justify-start text-white/50 border-white/10 bg-black/20 h-9 hover:bg-white/5 hover:text-white">
                                <Smartphone className="w-3 h-3 mr-2" />
                                <span className="text-xs">选择小程序</span>
                            </Button>
                        </DialogTrigger>
                        <DialogContent className="bg-[#0A0A0A] border-white/10 text-white max-w-2xl">
                            <DialogHeader>
                                <DialogTitle>选择小程序</DialogTitle>
                            </DialogHeader>
                            <ScrollArea className="h-[400px]">
                                <div className="grid grid-cols-2 gap-3">
                                    {wechatMiniPrograms.map(mini => (
                                        <div
                                            key={mini.id}
                                            onClick={() => setSelectedMiniProgram(mini)}
                                            className="flex items-center gap-3 p-3 rounded-lg border border-white/10 bg-black hover:bg-white/10 cursor-pointer transition-all"
                                        >
                                            <span className="text-2xl">{mini.icon}</span>
                                            <div className="flex-1 min-w-0">
                                                <div className="text-sm font-medium truncate">{mini.name}</div>
                                                <div className="text-xs text-white/50 truncate">{mini.description}</div>
                                            </div>
                                        </div>
                                    ))}
                                </div>
                            </ScrollArea>
                        </DialogContent>
                    </Dialog>
                    {selectedMiniProgram && (
                        <div className="flex items-center gap-2 p-3 rounded-lg bg-gradient-to-r from-blue-500/10 to-cyan-500/10 border border-blue-500/30">
                            <span className="text-2xl">{selectedMiniProgram.icon}</span>
                            <div className="flex-1 min-w-0">
                                <div className="text-xs font-medium text-white">{selectedMiniProgram.name}</div>
                                <div className="text-[10px] text-white/50">{selectedMiniProgram.description}</div>
                            </div>
                            <Button
                                size="sm"
                                variant="ghost"
                                className="h-6 w-6 p-0 hover:bg-white/10 shrink-0"
                                onClick={() => setSelectedMiniProgram(null)}
                            >
                                ×
                            </Button>
                        </div>
                    )}
                </div>

                {/* 所在位置 */}
                <div className="space-y-2">
                    <Label className="text-xs text-white/60 flex items-center gap-2">
                        <MapPin className="w-3 h-3" />
                        所在位置
                    </Label>
                    <POIDialog onSelect={setSelectedLocation} />
                    {selectedLocation && (
                        <div className="flex items-center gap-2 p-3 rounded-lg bg-gradient-to-r from-green-500/10 to-emerald-500/10 border border-green-500/30">
                            <MapPin className="w-4 h-4 text-green-400" />
                            <div className="flex-1 min-w-0">
                                <div className="text-xs text-white truncate">{selectedLocation.name}</div>
                                <div className="text-[10px] text-white/50 truncate">{selectedLocation.address}</div>
                            </div>
                            <Button
                                size="sm"
                                variant="ghost"
                                className="h-6 w-6 p-0 hover:bg-white/10"
                                onClick={() => setSelectedLocation(null)}
                            >
                                ×
                            </Button>
                        </div>
                    )}
                </div>
            </div>
        </div>
    )
}
