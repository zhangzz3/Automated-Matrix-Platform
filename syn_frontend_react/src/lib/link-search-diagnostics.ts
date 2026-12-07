type DiagnosticRun = {
  id: number
  task_id: number
  status: string
  total_count: number
  success_count: number
  failed_count: number
  stopped_reason?: string | null
  started_at: string
  finished_at?: string | null
}

type DiagnosticResult = {
  id: number
  run_id: number
  status: string
  last_error?: string | null
}

export type LinkSearchDiagnosticDetails = {
  status: "ok" | "unavailable" | "no_match" | "invalid_time"
  entries: string[]
  partial: boolean
  truncated: boolean
  failures: Array<{
    id: number
    updated_at: string
    signals: string[]
    screenshot_available: boolean
  }>
}

const failureCategories: Array<[RegExp, string]> = [
  [/^服务重启导致任务中断/, "服务重启导致任务中断"],
  [/^用户已停止链接搜索任务/, "用户已停止任务"],
  [/^未执行（任务提前结束）/, "任务提前结束，条目未执行"],
  [/^账号不存在/, "账号不存在"],
  [/^账号缺少有效登录状态/, "账号缺少有效登录状态"],
  [/^浏览器启动失败/, "浏览器启动或主页准备失败"],
  [/^打开链接失败/, "打开链接失败"],
  [/^打开的页面与目标视频不一致/, "打开的页面与目标作品不一致"],
  [/^视频加载失败或超时/, "视频加载失败或超时"],
  [/^评论区未加载完成/, "评论区未加载完成"],
  [/^人工验证未完成|^等待人工验证时浏览器页面被关闭/, "人工验证未完成"],
  [/^评论发送失败|^抖音评论未完成，未能确认评论已经发送/, "评论发送失败或未能确认"],
]

const terminalStatuses: Record<string, string> = {
  completed: "已完成",
  failed: "失败",
  cancelled: "已停止",
}

export function canCopyLinkSearchDiagnostics(run: DiagnosticRun): boolean {
  return run.status === "failed" || (
    (run.status === "completed" || run.status === "cancelled") && run.failed_count > 0
  )
}

function failureCategory(error?: string | null): string {
  const reason = error?.trim()
  if (!reason) return "未记录错误原因"
  // Only return fixed labels. Raw exceptions can include URLs, paths and credentials.
  return failureCategories.find(([pattern]) => pattern.test(reason))?.[1] ?? "其他错误（原始详情仅在本机查看）"
}

function reportTime(value?: string | null): string {
  return value && /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})?$/.test(value)
    ? value
    : "未记录"
}

const lifecycleLabels: Record<string, string> = {
  page_closed: "观察到作品页关闭",
  page_crashed: "观察到作品页崩溃",
  context_closed: "观察到浏览器上下文关闭",
  browser_disconnected: "观察到浏览器断开",
}

function explainFailure(events: string[], fallback: string): string {
  const clickIndex = events.lastIndexOf("publish_click_sent")
  if (clickIndex < 0) return fallback

  const afterClick = events.slice(clickIndex + 1)
  const failureIndex = afterClick.findIndex((event) =>
    event === "comment_result_failed" || event.startsWith("publish capture failed"),
  )
  const beforeFailure = failureIndex < 0 ? afterClick : afterClick.slice(0, failureIndex + 1)
  if (beforeFailure.some((event) => event === "captured" || /^publish_response .*status_code=0 .*cid_present=True$/.test(event))) {
    return "点击发送后已记录成功响应或捕获 CID，但条目仍标记失败。请核对作品页与本地结果记录。"
  }

  const closure = beforeFailure.map((event) => lifecycleLabels[event]).filter(Boolean)
  const appCleanup = failureIndex >= 0 && beforeFailure.includes("app_result_page_cleanup_requested")
  const closedError = beforeFailure.some((event) => event.includes("Target page, context or browser has been closed"))
  const observation = [
    ...new Set(closure),
    ...(closedError && !closure.length ? ["确认发布结果时，程序记录到页面、上下文或浏览器已关闭"] : []),
    ...(appCleanup ? ["故障前记录到应用请求关闭该作品页"] : []),
  ]
  if ((closedError || closure.length) && !appCleanup) observation.push("关闭来源未知")
  return [
    "已点击发送，发布结果未确认",
    ...observation,
    "请先核对作品页是否已有该评论，再决定是否重试",
  ].join("。") + "。"
}

export function formatLinkSearchDiagnostics(
  run: DiagnosticRun,
  results: DiagnosticResult[] | null,
  clientVersion?: string,
  details?: LinkSearchDiagnosticDetails | null,
): string {
  const version = clientVersion && /^\d+\.\d+\.\d+(?:[-+][\w.-]{1,40})?$/.test(clientVersion)
    ? clientVersion
    : "未知"
  const report = [
    "SynapseAutomation｜链接搜索诊断",
    `客户端版本：${version}`,
    `任务 ID：${run.task_id} · 运行 ID：${run.id}`,
    `运行状态：${terminalStatuses[run.status] ?? "未知"}`,
    `开始时间：${reportTime(run.started_at)}`,
    `结束时间：${reportTime(run.finished_at)}`,
    `计划 ${run.total_count} · 完成 ${run.success_count} · 失败 ${run.failed_count}`,
  ]
  if (run.stopped_reason?.trim()) {
    report.push(`运行中止原因：${failureCategory(run.stopped_reason)}`)
  }
  if (results === null) {
    report.push("失败明细未能读取。")
  }

  const counts = new Map<string, number>()
  const failureCategoriesById = new Map<number, string>()
  let loadedFailures = 0
  for (const item of results ?? []) {
    if (item.run_id !== run.id || item.status !== "failed") continue
    const category = failureCategory(item.last_error)
    failureCategoriesById.set(item.id, category)
    counts.set(category, (counts.get(category) ?? 0) + 1)
    loadedFailures += 1
  }
  if (results !== null && loadedFailures < run.failed_count) {
    report.push(`已读取失败明细：${loadedFailures}/${run.failed_count} 条`)
  }
  if (counts.size > 0) {
    report.push("失败原因摘要：")
    for (const [category, count] of counts) report.push(`- ${category} × ${count}`)
  } else if (results !== null) {
    report.push("无可用失败明细。")
  }

  if (details?.failures.length) {
    const eventsByResult = new Map<number, string[]>()
    for (const entry of details.entries) {
      const event = /^\S+ \S+ \S+ 条目 #(\d+) (.+)$/.exec(entry)
      if (!event) continue
      const id = Number(event[1])
      const events = eventsByResult.get(id) ?? []
      events.push(event[2])
      eventsByResult.set(id, events)
    }
    const conclusions = details.failures.slice(0, 5).map((item) => {
      const fallback = item.signals.join(" · ") || failureCategoriesById.get(item.id) || "未记录可转发的错误细节"
      return `- 条目 #${item.id}：${explainFailure(eventsByResult.get(item.id) ?? [], fallback)}`
    })
    if (details.failures.length > conclusions.length) {
      conclusions.push(`另有 ${details.failures.length - conclusions.length} 条失败，见下方明细。`)
    }
    report.splice(1, 0, "", "排查结论", ...conclusions, "")
    report.push("", "失败条目：")
    for (const item of details.failures) {
      const signals = item.signals.join(" · ") || failureCategoriesById.get(item.id) || "未记录可转发的错误细节"
      report.push(`- 条目 #${item.id} · ${reportTime(item.updated_at)} · ${signals}${item.screenshot_available ? " · 本机有报错截图" : ""}`)
    }
  }

  report.push("", "本次运行日志（节选）：")
  if (details?.entries.length) {
    report.push(...details.entries)
  } else if (details?.status === "no_match") {
    report.push("保留的日志中没有匹配本次运行的记录。")
  } else if (details?.status === "invalid_time") {
    report.push("运行时间无效，无法关联日志。")
  } else {
    report.push("未能读取运行日志。请确认后端已更新且日志仍在本机。")
  }
  if (details?.partial) report.push("部分日志或条目未读取，报告可能不完整。")
  if (details?.truncated) report.push("日志超过上限，仅显示最近 120 条匹配记录。")
  return report.join("\n")
}
