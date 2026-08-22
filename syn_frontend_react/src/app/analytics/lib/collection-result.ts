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
    return failures ? `${summary}\n失败详情：\n${failures}` : summary
}

export function collectionErrorMessage(error: unknown): string {
    return error instanceof Error ? error.message : String(error)
}
