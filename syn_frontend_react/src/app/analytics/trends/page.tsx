"use client"

import { useMemo, useState, useCallback } from "react"
import { useQuery } from "@tanstack/react-query"
import { Play, Heart, MessageCircle, Bookmark, Calendar, TrendingUp, RefreshCw } from "lucide-react"

import { PageHeader } from "@/components/layout/page-scaffold"
import { Button } from "@/components/ui/button"
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card"
import { Badge } from "@/components/ui/badge"
import { AnalyticsChart } from "../components/analytics-chart"
import { StatsCard } from "../components/stats-card"
import { AnalyticsSummary, VideoAnalytics } from "../types"
import { useToast } from "@/components/ui/use-toast"
import { cn } from "@/lib/utils"
import { collectionErrorMessage, collectionFailureDescription, collectionResultDescription } from "../lib/collection-result"

const METRICS = {
    play: { label: "播放量", key: "playCount", color: "#3b82f6", icon: <Play className="h-4 w-4" /> },
    like: { label: "点赞", key: "likeCount", color: "#ec4899", icon: <Heart className="h-4 w-4" /> },
    comment: { label: "评论", key: "commentCount", color: "#06b6d4", icon: <MessageCircle className="h-4 w-4" /> },
    collect: { label: "收藏", key: "collectCount", color: "#22c55e", icon: <Bookmark className="h-4 w-4" /> },
}

const TREND_GRANULARITIES = [
    { value: "day", label: "日" },
    { value: "week", label: "周" },
    { value: "month", label: "月" },
    { value: "year", label: "年" },
] as const

export default function TrendsPage() {
    const { toast } = useToast()
    const [chartMetric, setChartMetric] = useState<keyof typeof METRICS>("play")
    const [chartMode, setChartMode] = useState<"published" | "daily_change">("published")
    const dailyChange = chartMode === "daily_change"
    const [chartGranularity, setChartGranularity] = useState<(typeof TREND_GRANULARITIES)[number]["value"]>("day")
    const [isCollecting, setIsCollecting] = useState(false)

    const accountIdOf = useCallback((account: any) => {
        const result = String(account?.id ?? account?.account_id ?? account?.accountId ?? "").trim()
        return result
    }, [])

    const { data: accountsData } = useQuery({
        queryKey: ["accounts"],
        queryFn: async () => {
            const res = await fetch("/api/accounts?limit=1000")
            if (!res.ok) throw new Error("获取账号列表失败")
            return res.json()
        },
        refetchInterval: 10000,
    })

    const accounts = useMemo(() => {
        if (Array.isArray(accountsData)) return accountsData
        if (Array.isArray((accountsData as any)?.data)) return (accountsData as any).data
        if (Array.isArray((accountsData as any)?.items)) return (accountsData as any).items
        return []
    }, [accountsData])

    const accountIds = useMemo<string[]>(() => {
        return accounts.map(accountIdOf).filter(Boolean)
    }, [accounts, accountIdOf])

    const platforms = useMemo(() => {
        return Array.from(new Set(accounts.map((account: any) => account?.platform).filter(Boolean)))
    }, [accounts])

    const { data: analyticsData, isLoading, refetch } = useQuery({
        queryKey: ["analytics-trends", accountIds, chartGranularity, chartMode],
        queryFn: async () => {
            const params = new URLSearchParams()
            accountIds.forEach((id) => params.append("accounts", id))
            params.append("granularity", dailyChange ? "day" : chartGranularity)
            params.append("chart_mode", chartMode)
            const res = await fetch(`/api/analytics?${params}`)
            if (!res.ok) throw new Error("获取趋势数据失败")
            return res.json()
        },
    })

    const summary: AnalyticsSummary = analyticsData?.summary || {
        totalVideos: 0,
        totalPlays: 0,
        totalLikes: 0,
        totalComments: 0,
        totalCollects: 0,
        avgPlayCount: 0,
    }

    const videos: VideoAnalytics[] = useMemo(() => analyticsData?.videos || [], [analyticsData?.videos])
    const chartData = useMemo(() => {
        return (analyticsData?.chartData || []).filter((item: any) => {
            const dateValue = item?.date
            return typeof dateValue === "string" && dateValue.trim() && !Number.isNaN(Date.parse(dateValue))
        })
    }, [analyticsData?.chartData])

    const topVideos = useMemo(() => {
        return [...videos]
            .sort((a, b) => (b.playCount || 0) - (a.playCount || 0))
            .slice(0, 6)
    }, [videos])

    const formatNumber = (num: number) => {
        if (num >= 10000) {
            return (num / 10000).toFixed(1) + "万"
        }
        return num.toLocaleString()
    }

    const handleCollect = async () => {
        if (accountIds.length === 0) {
            toast({ variant: "destructive", title: "没有可采集的账号" })
            return
        }

        setIsCollecting(true)
        try {
            const res = await fetch("/api/analytics/collect", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({
                    mode: "accounts",
                    platforms,
                    account_ids: accountIds,
                }),
            })
            const data = await res.json()
            const result = data?.data || {}
            const successCount = Number(result?.success || 0)

            if (!res.ok || data?.success === false || successCount === 0) {
                throw new Error(collectionFailureDescription(result) || data?.error || data?.message || "采集失败")
            }

            toast({
                title: "数据采集完成",
                description: collectionResultDescription(result),
                duration: Number(result?.failed || 0) > 0 ? 30000 : undefined,
            })
            await refetch()
        } catch (error) {
            toast({
                variant: "destructive",
                title: "采集失败",
                description: collectionErrorMessage(error),
                duration: 30000,
            })
        } finally {
            setIsCollecting(false)
        }
    }

    return (
        <div className="space-y-8 px-4 py-4 md:px-6 md:py-6">
            <PageHeader
                title="数据趋势"
                description="全账号实时指标概览。"
                actions={
                    <Button
                        variant="outline"
                        size="sm"
                        className="h-9 border-white/10 bg-white/5 hover:bg-white/10"
                        onClick={handleCollect}
                        disabled={isCollecting || accountIds.length === 0}
                    >
                        <RefreshCw className={cn("mr-2 h-4 w-4", isCollecting && "animate-spin")} />
                        刷新数据
                    </Button>
                }
            />

            <div className="grid grid-cols-2 md:grid-cols-3 lg:grid-cols-5 gap-4">
                <StatsCard
                    title="总播放量"
                    value={formatNumber(summary.totalPlays)}
                    icon={<Play className="h-4 w-4" />}
                    color="blue"
                    onClick={() => setChartMetric("play")}
                    isActive={chartMetric === "play"}
                />
                <StatsCard
                    title="点赞"
                    value={formatNumber(summary.totalLikes)}
                    icon={<Heart className="h-4 w-4" />}
                    color="pink"
                    onClick={() => setChartMetric("like")}
                    isActive={chartMetric === "like"}
                />
                <StatsCard
                    title="评论"
                    value={formatNumber(summary.totalComments)}
                    icon={<MessageCircle className="h-4 w-4" />}
                    color="cyan"
                    onClick={() => setChartMetric("comment")}
                    isActive={chartMetric === "comment"}
                />
                <StatsCard
                    title="收藏"
                    value={formatNumber(summary.totalCollects)}
                    icon={<Bookmark className="h-4 w-4" />}
                    color="green"
                    onClick={() => setChartMetric("collect")}
                    isActive={chartMetric === "collect"}
                />
                <StatsCard
                    title="视频数"
                    value={summary.totalVideos.toString()}
                    icon={<Calendar className="h-4 w-4" />}
                    color="orange"
                />
            </div>

            <Card className="border-white/10 bg-black/40">
                <CardHeader>
                    <div className="flex items-center justify-between gap-4">
                        <div>
                            <CardTitle>{METRICS[chartMetric].label}趋势</CardTitle>
                            <CardDescription>{dailyChange
                                ? "对比相邻两天同步到的 Instagram 作品指标"
                                : "按作品发布日期汇总累计指标"}</CardDescription>
                        </div>
                        <div className="flex flex-wrap items-center justify-end gap-2">
                            <div className="flex gap-1">
                                <Button size="sm" variant={dailyChange ? "ghost" : "outline"}
                                    onClick={() => setChartMode("published")}>按发布日期</Button>
                                <Button size="sm" variant={dailyChange ? "outline" : "ghost"} onClick={() => {
                                    setChartMode("daily_change")
                                    if (chartMetric === "collect") setChartMetric("play")
                                }}>Instagram 每日增量</Button>
                            </div>
                            {!dailyChange && <div className="flex items-center bg-black/40 rounded-lg p-1 border border-white/10">
                                {TREND_GRANULARITIES.map((item) => (
                                    <button
                                        key={item.value}
                                        onClick={() => setChartGranularity(item.value)}
                                        className={`px-3 py-1.5 text-xs font-medium rounded-md transition-all ${chartGranularity === item.value ? "bg-white/10 text-white shadow-sm" : "text-white/40 hover:text-white/80"}`}
                                    >
                                        {item.label}
                                    </button>
                                ))}
                            </div>}
                            <div className="flex items-center bg-black/40 rounded-lg p-1 border border-white/10">
                                {Object.entries(METRICS).filter(([key]) => !dailyChange || key !== "collect").map(([key, config]) => (
                                    <button
                                        key={key}
                                        onClick={() => setChartMetric(key as keyof typeof METRICS)}
                                        className={`px-3 py-1.5 text-xs font-medium rounded-md transition-all ${chartMetric === key ? "bg-white/10 text-white shadow-sm" : "text-white/40 hover:text-white/80"}`}
                                    >
                                        {config.label}
                                    </button>
                                ))}
                            </div>
                        </div>
                    </div>
                </CardHeader>
                <CardContent>
                        {dailyChange && !isLoading && !chartData.some((point: any) => point[METRICS[chartMetric].key] != null)
                            ? <p className="py-16 text-center text-sm text-white/60">相邻两天都有同步记录后，将显示该指标的每日增量。</p>
                            : <AnalyticsChart
                            data={chartData}
                            dataKey={METRICS[chartMetric].key}
                            color={METRICS[chartMetric].color}
                            title={METRICS[chartMetric].label}
                            granularity={dailyChange ? "day" : chartGranularity}
                        />}
                </CardContent>
            </Card>

            <div className="grid gap-4 md:grid-cols-2">
                <Card className="border-white/10 bg-black/40">
                    <CardHeader>
                        <div className="flex items-center gap-2">
                            <TrendingUp className="h-5 w-5 text-primary" />
                            <CardTitle>热门视频</CardTitle>
                        </div>
                        <CardDescription>按播放量排序。</CardDescription>
                    </CardHeader>
                    <CardContent>
                        {isLoading ? (
                            <div className="text-sm text-white/50">加载中...</div>
                        ) : topVideos.length === 0 ? (
                            <div className="text-sm text-white/50">暂无分析数据。</div>
                        ) : (
                            <div className="space-y-3">
                                {topVideos.map((video) => (
                                    <div key={video.id} className="flex items-center justify-between gap-3">
                                        <div className="min-w-0">
                                            <div className="text-sm text-white truncate">{video.title || "未命名"}</div>
                                            <div className="text-xs text-white/50">{video.platform}</div>
                                        </div>
                                        <Badge className="bg-white/10 text-white border-white/10">
                                            {formatNumber(video.playCount || 0)}
                                        </Badge>
                                    </div>
                                ))}
                            </div>
                        )}
                    </CardContent>
                </Card>

                <Card className="border-white/10 bg-black/40">
                    <CardHeader>
                        <CardTitle>表现汇总</CardTitle>
                        <CardDescription>近期活动概览。</CardDescription>
                    </CardHeader>
                    <CardContent>
                        <div className="grid grid-cols-2 gap-4">
                            {Object.entries(METRICS).map(([key, metric]) => (
                                <div key={key} className="rounded-lg border border-white/10 bg-black/30 p-4">
                                    <div className="flex items-center justify-between text-xs text-white/60 mb-2">
                                        <span>{metric.label}</span>
                                        {metric.icon}
                                    </div>
                                    <div className="text-xl font-semibold text-white">
                                        {formatNumber(
                                            key === "play"
                                                ? summary.totalPlays
                                                : key === "like"
                                                    ? summary.totalLikes
                                                    : key === "comment"
                                                        ? summary.totalComments
                                                        : summary.totalCollects
                                        )}
                                    </div>
                                </div>
                            ))}
                        </div>
                    </CardContent>
                </Card>
            </div>
        </div>
    )
}
