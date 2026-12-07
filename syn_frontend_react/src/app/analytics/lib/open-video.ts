import { backendBaseUrl } from "@/lib/env"

export interface AccountVideoLink {
    accountId?: string
    platform?: string
    videoId?: string
    videoUrl?: string
}

const ACCOUNT_BROWSER_PLATFORMS = new Set([
    "douyin",
    "kuaishou",
    "xiaohongshu",
    "bilibili",
    "channels",
    "tiktok",
    "instagram",
])

function normalizePlatform(platform?: string): string {
    const value = String(platform || "").trim().toLowerCase()
    if (value === "tk") return "tiktok"
    if (value === "tencent") return "channels"
    return value
}

export function accountVideoKey(video: AccountVideoLink): string {
    return [video.accountId, video.videoId, video.videoUrl].filter(Boolean).join(":")
}

export function canOpenAnalyticsVideo(video: AccountVideoLink): boolean {
    const platform = normalizePlatform(video.platform)
    const videoUrl = String(video.videoUrl || "").trim()
    const videoId = String(video.videoId || "").trim()
    const hasVideoId = Boolean(videoId && videoId !== "-")

    return ACCOUNT_BROWSER_PLATFORMS.has(platform) && Boolean(videoUrl || (platform !== "instagram" && hasVideoId))
}

export async function openAnalyticsVideo(video: AccountVideoLink): Promise<void> {
    const videoUrl = String(video.videoUrl || "").trim()
    const videoId = String(video.videoId || "").trim()
    const platform = normalizePlatform(video.platform)
    const hasVideoId = Boolean(videoId && videoId !== "-")

    if (!ACCOUNT_BROWSER_PLATFORMS.has(platform)) {
        throw new Error("该平台暂不支持账号浏览器打开")
    }
    if (!videoUrl && !hasVideoId) {
        throw new Error("该视频没有可用的链接")
    }

    const accountId = String(video.accountId || "").trim()
    if (!accountId) {
        throw new Error("该视频缺少所属账号，无法加载对应 Cookie")
    }

    const response = await fetch(
        `${backendBaseUrl}/api/v1/accounts/${encodeURIComponent(accountId)}/video/open`,
        {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                platform,
                video_id: videoId,
                video_url: videoUrl,
            }),
        }
    )
    const result = await response.json().catch(() => null)
    if (!response.ok || !result?.success) {
        throw new Error(result?.detail || result?.message || "账号浏览器打开失败")
    }
}
