import { NextResponse } from "next/server"
import crypto from "crypto"

import { backendBaseUrl } from "@/lib/env"
import type { TaskRecord, TaskStatus } from "./tasks-store"

const platformDisplay: Record<string, string> = {
  "1": "小红书",
  "2": "视频号",
  "3": "抖音",
  "4": "快手",
  "5": "B站",
  "6": "TikTok",
  "7": "Instagram",
}

const normalizeScheduleValue = (value: unknown): string | undefined => {
  if (value === null || value === undefined) return undefined
  const text = String(value).trim()
  if (!text || text === "0" || text.toLowerCase() === "null" || text.toLowerCase() === "undefined") {
    return undefined
  }
  return text
}

const resolveSchedule = (...values: unknown[]): string | undefined => {
  for (const value of values) {
    const schedule = normalizeScheduleValue(value)
    if (schedule) return schedule
  }
  return undefined
}

const parseScheduleTime = (value?: string): number | undefined => {
  if (!value) return undefined
  const normalized = value.includes("T") ? value : value.replace(" ", "T")
  const time = new Date(normalized).getTime()
  return Number.isFinite(time) ? time : undefined
}

const isFutureSchedule = (value?: string) => {
  const scheduleTime = parseScheduleTime(value)
  return typeof scheduleTime === "number" && scheduleTime > Date.now()
}

const parseJsonRecord = (value: unknown): Record<string, unknown> => {
  if (!value) return {}
  if (typeof value === "object") return value as Record<string, unknown>
  if (typeof value !== "string") return {}
  try {
    const parsed = JSON.parse(value)
    return parsed && typeof parsed === "object" ? parsed as Record<string, unknown> : {}
  } catch {
    return {}
  }
}

const normalizeStatus = (value: unknown, schedule?: string): TaskStatus => {
  const raw = typeof value === "string" ? value.toLowerCase() : ""
  if (raw === "pending_confirmation") return raw
  if (raw === "error" || raw === "failed" || raw === "fail") return "error"
  if (raw === "cancelled") return "cancelled"
  if (raw === "success" || raw === "published" || raw === "done") {
    return isFutureSchedule(schedule) ? "scheduled" : "success"
  }
  if (raw === "running") return "running"
  if (raw === "scheduled") return "scheduled"
  return "pending"
}

const instagramTaskDetails = (platform: string, status: TaskStatus, result: unknown, error: unknown) => {
  const data = parseJsonRecord(result)
  const diagnostic = parseJsonRecord(data.diagnostic)
  const errorText = typeof error === "string" ? error : undefined
  if (platform !== "Instagram") return { status, result: errorText }
  const pending = status === "pending_confirmation" || errorText?.includes("Instagram 已进入分享步骤，但未确认发布结果")
  const url = typeof data.video_url === "string" && /^https:\/\/www\.instagram\.com\/(p|reel)\/[A-Za-z0-9_-]+\/$/.test(data.video_url)
    ? data.video_url : undefined
  return {
    status: pending ? "pending_confirmation" as const : status,
    result: pending ? String(data.message || "分享结果待确认，请核对 Instagram 主页") : errorText,
    publishUrl: url,
    diagnostic: data.diagnostic ? {
      stage: typeof diagnostic.stage === "string" ? diagnostic.stage : undefined,
      page_message: typeof diagnostic.page_message === "string" ? diagnostic.page_message : undefined,
      screenshot: typeof diagnostic.screenshot === "string" ? diagnostic.screenshot : undefined,
    } : undefined,
  }
}

const resolvePlatformName = (value: unknown): string => {
  const key = typeof value === "number" ? String(value) : String(value || "").trim()
  if (platformDisplay[key]) return platformDisplay[key]
  const lower = key.toLowerCase()
  if (lower.includes("douyin")) return "抖音"
  if (lower.includes("kuaishou")) return "快手"
  if (lower.includes("hongshu") || lower.includes("redbook") || lower.includes("xhs")) return "小红书"
  if (lower.includes("bili")) return "B站"
  if (lower.includes("tiktok") || lower === "tk") return "TikTok"
  if (lower.includes("video") || lower.includes("channel") || lower.includes("shipin")) return "视频号"
  return key || "未知平台"
}

type MaterialInfo = {
  filename: string
  filePath?: string
  mediaType: "video" | "image"
  coverImage?: string
  imagePaths: string[]
}

type WarmupFailureAlert = {
  id: string
  title: string
  platform: string
  account: string
  result: string
  createdAt: string
  source: "warmup"
}

const parseStringList = (value: unknown): string[] => {
  if (Array.isArray(value)) return value.map(String).filter(Boolean)
  if (typeof value !== "string" || !value.trim()) return []
  try {
    const parsed = JSON.parse(value)
    return Array.isArray(parsed) ? parsed.map(String).filter(Boolean) : []
  } catch {
    return []
  }
}

const normalizeMaterialType = (value: unknown): "video" | "image" => (
  String(value || "").toLowerCase() === "image" ? "image" : "video"
)



const buildSummaryFromTasks = (tasks: TaskRecord[]) => {
  const summary = { scheduled: 0, success: 0, error: 0, pending: 0, total: tasks.length, cancelled: 0 }
  tasks.forEach((task) => {
    if (task.status === "success") summary.success += 1
    else if (task.status === "error") summary.error += 1
    else if (task.status === "cancelled") summary.cancelled += 1
    else if (task.status === "scheduled") summary.scheduled += 1
    else summary.pending += 1
  })
  return summary
}

// 获取账号映射 Map<id, name>
const fetchAccountsMap = async () => {
  try {
    const response = await fetch(`${backendBaseUrl}/api/v1/accounts/`, { cache: "no-store" })
    if (!response.ok) return new Map<string, string>()
    const payload = await response.json().catch(() => ({}))
    const items = Array.isArray(payload?.items) ? payload.items : []
    const map = new Map<string, string>()
    items.forEach((item: {
      account_id?: string | number
      id?: string | number
      accountId?: string | number
      user_id?: string | number
      userId?: string | number
      original_name?: string
      name?: string
      nickname?: string
      note?: string
    }) => {
      const rawId = item.account_id ?? item.id ?? item.accountId
      const userId = item.user_id ?? item.userId
      if (!rawId && !userId) return
      const displayName =
        item.original_name ||
        item.name ||
        item.nickname ||
        item.note ||
        `账号 ${rawId ?? userId ?? ""}`
      if (rawId) {
        map.set(String(rawId), String(displayName))
      }
      if (userId) {
        map.set(String(userId), String(displayName))
      }
    })
    return map
  } catch (e) {
    console.error("Failed to fetch accounts map", e)
    return new Map<string, string>()
  }
}

// 获取素材映射，任务列表用它同时显示文件名和封面/首图。
const fetchMaterialsMap = async () => {
  try {
    const response = await fetch(`${backendBaseUrl}/api/v1/files/`, { cache: "no-store" })
    if (!response.ok) return new Map<string, MaterialInfo>()
    const payload = await response.json().catch(() => ({}))
    const items = Array.isArray(payload?.items) ? payload.items : []
    const map = new Map<string, MaterialInfo>()
    items.forEach((item: {
      id?: string | number
      filename?: string
      file_path?: string
      media_type?: string
      cover_image?: string
      image_paths?: unknown
    }) => {
      if (!item.id) return
      map.set(String(item.id), {
        filename: item.filename || "未知文件",
        filePath: item.file_path || undefined,
        mediaType: normalizeMaterialType(item.media_type),
        coverImage: item.cover_image || undefined,
        imagePaths: parseStringList(item.image_paths),
      })
    })
    return map
  } catch (e) {
    console.error("Failed to fetch materials map", e)
    return new Map<string, MaterialInfo>()
  }
}

const formatTaskQueueRow = (row: any, accountMap: Map<string, string>, materialMap: Map<string, MaterialInfo>): TaskRecord => {
  const payload = row?.data && typeof row.data === "object" ? (row.data as Record<string, unknown>) : {}
  const schedule = resolveSchedule(
    payload.schedule_time,
    payload.scheduleTime,
    payload.scheduled_at,
    payload.scheduledAt,
    payload.not_before,
    payload.publish_date,
    payload.publishDate
  )
  const status = normalizeStatus(row?.status, schedule)
  const platformRaw = payload.platform ?? payload.platform_code ?? payload.platformCode ?? row?.task_type

  const materialId = String(payload.material_id ?? payload.file_id ?? payload.video_path ?? payload.file_path ?? payload.material ?? "")
  const accountId = String(payload.account_id ?? payload.account ?? payload.user_id ?? "")

  // 尝试从映射获取，如果失败则尝试解析文件名
  const materialInfo = materialMap.get(materialId)
  let materialName = materialInfo?.filename
  if (!materialName && materialId) {
    materialName = materialId.split('\\').pop()?.split('/').pop() || "-"
  }

  const payloadType = normalizeMaterialType(payload.content_type ?? payload.material_type)
  const materialType = materialInfo?.mediaType || payloadType
  const payloadImages = parseStringList(payload.image_paths)
  const previewPath = String(
    payload.thumbnail_path ||
    payload.cover_image ||
    materialInfo?.coverImage ||
    (materialType === "image" ? (payloadImages[0] || materialInfo?.imagePaths[0] || materialInfo?.filePath) : "") ||
    ""
  )

  return {
    id: String(row?.task_id ?? crypto.randomUUID()),
    title: ((payload.title as string) ?? (payload.name as string) ?? (row?.task_type as string) ?? "任务").trim() || "任务",
    platform: resolvePlatformName(platformRaw),
    account: accountMap.get(accountId) || accountId || "-",
    material: materialName || "-",
    materialId: materialId || undefined,
    materialType,
    previewPath: previewPath || undefined,
    createdAt: (row?.created_at as string) ?? new Date().toISOString(),
    scheduledAt: schedule ? String(schedule) : undefined,
    ...instagramTaskDetails(resolvePlatformName(platformRaw), status, row?.result, row?.error_message),
    source: "queue" as const,
  }
}

const fetchTaskQueueRecords = async (accountMap: Map<string, string>, materialMap: Map<string, MaterialInfo>) => {
  try {
    console.log("[fetchTaskQueueRecords] Fetching from:", `${backendBaseUrl}/api/v1/tasks/`)
    const response = await fetch(`${backendBaseUrl}/api/v1/tasks/`, { cache: "no-store" })
    console.log("[fetchTaskQueueRecords] Response status:", response.status, response.ok)

    if (!response.ok) {
      console.log("[fetchTaskQueueRecords] Response not ok, returning null")
      return null
    }

    const payload = await response.json().catch(() => ({}))
    console.log("[fetchTaskQueueRecords] Raw payload:", JSON.stringify(payload).slice(0, 500))
    console.log("[fetchTaskQueueRecords] Payload keys:", Object.keys(payload))
    console.log("[fetchTaskQueueRecords] payload.data type:", Array.isArray(payload?.data), "length:", payload?.data?.length)

    const rows: any[] = Array.isArray(payload?.data) ? payload.data : []
    console.log("[fetchTaskQueueRecords] Rows count:", rows.length)

    if (rows.length > 0) {
      console.log("[fetchTaskQueueRecords] First row sample:", JSON.stringify(rows[0]).slice(0, 300))
    }

    const tasks = rows.map(row => formatTaskQueueRow(row, accountMap, materialMap))
    console.log("[fetchTaskQueueRecords] Formatted tasks count:", tasks.length)

    const summary = buildSummaryFromTasks(tasks)

    console.log("[fetchTaskQueueRecords] Final summary:", summary)
    return { tasks, summary }
  } catch (error) {
    console.error("Failed to load task queue records", error)
    return null
  }
}

const fetchPublishHistory = async (accountMap: Map<string, string>, materialMap: Map<string, MaterialInfo>) => {
  try {
    console.log("[fetchPublishHistory] Fetching from:", `${backendBaseUrl}/api/v1/publish/history?limit=200`)
    const response = await fetch(`${backendBaseUrl}/api/v1/publish/history?limit=200`, { cache: "no-store" })
    console.log("[fetchPublishHistory] Response status:", response.status, response.ok)

    if (!response.ok) {
      console.log("[fetchPublishHistory] Response not ok, returning null")
      return null
    }

    const payload = await response.json().catch(() => ({}))
    console.log("[fetchPublishHistory] Success:", payload.success, "Data count:", payload.data?.length)

    if (!payload.success || !Array.isArray(payload.data)) {
      console.log("[fetchPublishHistory] Invalid payload format")
      return null
    }

    const rows: any[] = payload.data

    const tasks: TaskRecord[] = rows.map((row) => {
      const platform = String(row?.platform ?? "")
      const platformName = platformDisplay[platform] || platform || "未知平台"
      const taskData = parseJsonRecord(row?.task_data)
      const schedule = resolveSchedule(
        row?.schedule_time,
        row?.scheduleTime,
        row?.scheduled_at,
        row?.scheduledAt,
        row?.not_before,
        row?.publish_date,
        row?.publishDate,
        taskData.schedule_time,
        taskData.scheduleTime,
        taskData.scheduled_at,
        taskData.scheduledAt,
        taskData.not_before,
        taskData.publish_date,
        taskData.publishDate
      )
      const status = normalizeStatus(row?.status, schedule)

      const accountId = String(row?.account_id ?? "")
      const materialId = String(row?.material_id ?? "")

      // 改进素材显示：如果找不到映射，显示友好提示
      const materialInfo = materialMap.get(materialId)
      let materialDisplay = materialInfo?.filename
      if (!materialDisplay && materialId) {
        // 如果素材ID不在映射中，可能是已删除的素材
        materialDisplay = `素材 #${materialId} (已删除)`
      }
      if (!materialDisplay) {
        materialDisplay = "-"
      }

      return {
        id: String(row?.celery_task_id ?? row?.task_id ?? crypto.randomUUID()),
        title: (String(row?.title ?? "发布任务").trim() || "发布任务"),
        platform: platformName,
        account: accountMap.get(accountId) || accountId || "-",
        material: materialDisplay,
        materialId: materialId || undefined,
        materialType: materialInfo?.mediaType || normalizeMaterialType(taskData.content_type),
        previewPath: String(
          taskData.thumbnail_path ||
          taskData.cover_image ||
          materialInfo?.coverImage ||
          ((materialInfo?.mediaType || normalizeMaterialType(taskData.content_type)) === "image"
            ? (parseStringList(taskData.image_paths)[0] || materialInfo?.imagePaths[0] || materialInfo?.filePath)
            : "") ||
          ""
        ) || undefined,
        createdAt: (row?.created_at as string) ?? new Date().toISOString(),
        scheduledAt: schedule,
        ...instagramTaskDetails(platformName, status, row?.result_metrics, row?.error_message),
        source: "history" as const,
      }
    })

    console.log("[fetchPublishHistory] Formatted tasks count:", tasks.length)
    return { tasks, summary: buildSummaryFromTasks(tasks) }
  } catch (error) {
    console.error("[fetchPublishHistory] Failed to load publish history", error)
    return null
  }
}

const fetchWarmupFailures = async (accountMap: Map<string, string>): Promise<WarmupFailureAlert[]> => {
  try {
    const response = await fetch(`${backendBaseUrl}/api/v1/account-warmup/records?status=failed`, { cache: "no-store" })
    if (!response.ok) return []

    const payload = await response.json().catch(() => ({}))
    if (!payload.success || !Array.isArray(payload.data)) return []

    return payload.data
      .filter((record: any) => String(record?.status || "").toLowerCase() === "failed")
      .map((record: any) => {
        const accountId = String(record?.account_id ?? "")
        const platform = resolvePlatformName(record?.platform || "douyin")
        const account = String(record?.account_name || accountMap.get(accountId) || accountId || "-")
        const reason = String(record?.content_note || record?.summary || "养号任务执行失败").trim()

        return {
          id: String(record?.id || crypto.randomUUID()),
          title: `${platform} · ${account}`,
          platform,
          account,
          result: reason || "养号任务执行失败",
          createdAt: String(record?.finished_at || record?.updated_at || record?.created_at || new Date().toISOString()),
          source: "warmup" as const,
        }
      })
  } catch (error) {
    console.error("Failed to load warmup failures", error)
    return []
  }
}

const isSameTaskRecord = (left: TaskRecord, right: TaskRecord) => {
  if (left.id === right.id) return true

  // Some historical backends expose only the SQLite numeric task_id, while Redis
  // exposes the Celery task id. Fall back to the immutable publish dimensions.
  if (
    left.platform !== right.platform ||
    left.account !== right.account ||
    left.materialId !== right.materialId
  ) {
    return false
  }

  const leftTime = new Date(left.createdAt).getTime()
  const rightTime = new Date(right.createdAt).getTime()
  return Number.isFinite(leftTime) && Number.isFinite(rightTime) && Math.abs(leftTime - rightTime) < 1000
}

export async function GET() {
  try {
    console.log("[/api/tasks] ========== START ==========")
    console.log("[/api/tasks] Backend URL:", backendBaseUrl)

    // 并行获取辅助数据
    const [accountMap, materialMap] = await Promise.all([
      fetchAccountsMap(),
      fetchMaterialsMap()
    ])
    console.log("[/api/tasks] AccountMap size:", accountMap.size)
    console.log("[/api/tasks] MaterialMap size:", materialMap.size)

    const [queueData, historyData, warmupFailures] = await Promise.all([
      fetchTaskQueueRecords(accountMap, materialMap),
      fetchPublishHistory(accountMap, materialMap),
      fetchWarmupFailures(accountMap),
    ])
    console.log("[/api/tasks] Queue data fetched:", queueData ? "success" : "failed")
    if (queueData) {
      console.log("[/api/tasks] Queue data tasks count:", queueData.tasks.length)
    }

    console.log("[/api/tasks] History data fetched:", historyData ? "success" : "failed")
    if (historyData) {
      console.log("[/api/tasks] History data tasks count:", historyData.tasks.length)
    }

    // 实时 Redis 记录优先，历史表只补充 Redis 已过期的任务，避免重复显示。
    const historyRecords = historyData?.tasks ?? []
    const queueTasks = (queueData?.tasks ?? []).map(task => {
      if (task.platform !== "Instagram" || task.status === "success") return task
      return historyRecords.find(record => isSameTaskRecord(task, record)
        && ["pending_confirmation", "success"].includes(record.status)) ?? task
    })
    const historyTasks = (historyData?.tasks ?? []).filter(
      (historyTask) => !queueTasks.some((queueTask) => isSameTaskRecord(queueTask, historyTask))
    )
    const tasks = [...queueTasks, ...historyTasks].sort((a, b) => {
      const left = new Date(a.createdAt).getTime()
      const right = new Date(b.createdAt).getTime()
      return (Number.isFinite(right) ? right : 0) - (Number.isFinite(left) ? left : 0)
    })
    const finalSummary = buildSummaryFromTasks(tasks)

    console.log(`[/api/tasks] ========== Returned ${tasks.length} tasks ==========`)
    console.log(`[/api/tasks] Final summary:`, finalSummary)

    return NextResponse.json({
      code: 200,
      msg: null,
      data: tasks,
      total: tasks.length,
      summary: finalSummary,
      warmupFailures,
      updatedAt: Date.now(),
    })
  } catch (error) {
    console.error("[/api/tasks] ========== ERROR ==========", error)
    return NextResponse.json({ code: 500, msg: "加载任务列表失败", data: [] }, { status: 500 })
  }
}

export async function POST() {
  return NextResponse.json({ code: 405, msg: "不支持该操作" }, { status: 405 })
}
