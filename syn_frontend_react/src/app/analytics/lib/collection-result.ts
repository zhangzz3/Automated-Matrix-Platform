export interface CollectionFailure {
    platform?: string
    platform_label?: string
    account_id?: string
    account_name?: string
    reason?: string
}

interface CollectionResult {
    success?: number
    failed?: number
    failed_accounts?: CollectionFailure[]
    details?: Array<CollectionResult & { partial?: boolean }>
}

export function collectionFailureDescription(result: CollectionResult | null | undefined): string {
    const failures: CollectionFailure[] = Array.isArray(result?.failed_accounts)
        ? result.failed_accounts
        : []
    if (!failures.length) return ""

    return failures
        .map((failure) => {
            const platform = String(failure.platform_label || failure.platform || "").trim()
            const account = String(failure.account_name || failure.account_id || "未知账号").trim()
            const reason = String(failure.reason || "采集失败").trim()
            return `${platform ? `${platform} · ` : ""}${account}：${reason}`
        })
        .join("\n")
}

export function collectionResultDescription(result: CollectionResult | null | undefined): string {
    const successCount = Number(result?.success || 0)
    const failedCount = Number(result?.failed || 0)
    const summary = `成功 ${successCount} 个账号${failedCount ? `，失败 ${failedCount} 个账号` : ""}`
    const failures = collectionFailureDescription(result)
    const partial = result?.details?.some(item => item.partial || item.details?.some(account => account.partial))
    return [
        summary,
        partial ? "部分 Instagram 作品尚未读取，已同步本次可读取的作品。" : "",
        failures ? `失败详情\n${failures}` : "",
    ].filter(Boolean).join("\n")
}

export function collectionErrorMessage(error: unknown): string {
    return error instanceof Error ? error.message : String(error)
}
