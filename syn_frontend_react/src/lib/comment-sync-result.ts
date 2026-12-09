export type CommentSyncResult = {
  synced_count: number
  level1_count?: number
  level2_count?: number
  auto_reply_count?: number
  auto_delete_count?: number
  account_count?: number
  success_count?: number
  failed_count?: number
  sync_status?: "success" | "partial" | "failed"
  error_summary?: string | null
  accounts?: unknown[]
  errors?: { account_id: string; error: string }[]
  message?: string
}

export function commentSyncFeedback(result: CommentSyncResult) {
  const errors = result.errors || []
  const failedCount = result.failed_count ?? errors.length
  const hasErrors = failedCount > 0 || result.sync_status === "failed" || result.sync_status === "partial"
  const successCount = result.success_count ?? result.accounts?.length ?? Math.max(0, (result.account_count || 0) - failedCount)
  const allFailed = result.sync_status === "failed" || (hasErrors && successCount === 0)
  const counts = `一级 ${result.level1_count || 0} 条，回复 ${result.level2_count || 0} 条，规则自动回复 ${result.auto_reply_count || 0} 条，自动删除 ${result.auto_delete_count || 0} 条`
  const errorSummary = result.error_summary || (hasErrors
    ? `成功 ${successCount} 个账号，失败 ${failedCount} 个账号：${errors.slice(0, 3).map((item) => item.error).join("；")}`
    : "")
  return {
    title: allFailed ? "同步失败" : hasErrors ? "部分同步失败" : "同步完成",
    description: [counts, errorSummary || result.message].filter(Boolean).join("。"),
    variant: hasErrors ? "destructive" as const : "default" as const,
  }
}
