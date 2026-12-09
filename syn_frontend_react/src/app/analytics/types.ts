export interface VideoAnalytics {
    id: number
    videoId: string
    title: string
    platform: string
    accountId?: string
    accountName?: string
    thumbnail: string
    videoUrl?: string
    publishDate: string | null
    playCount: number | null
    likeCount: number | null
    commentCount: number | null
    collectCount: number | null
    lastUpdated: string
}

export interface AnalyticsSummary {
    totalVideos: number
    totalPlays: number
    totalLikes: number
    totalComments: number
    totalCollects: number
    avgPlayCount: number
}
