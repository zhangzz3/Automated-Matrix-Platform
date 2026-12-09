"use client"

import * as React from "react"

import type { ToastActionElement, ToastProps } from "@/components/ui/toaster"

const TOAST_LIMIT = 5
const TOAST_REMOVE_DELAY = 1000

type ToasterToast = ToastProps & {
  id: string
  title?: React.ReactNode
  description?: React.ReactNode
  action?: ToastActionElement
}

const actionTypes = {
  ADD_TOAST: "ADD_TOAST",
  UPDATE_TOAST: "UPDATE_TOAST",
  DISMISS_TOAST: "DISMISS_TOAST",
  REMOVE_TOAST: "REMOVE_TOAST",
} as const

type ActionType = typeof actionTypes

type Action =
  | { type: ActionType["ADD_TOAST"]; toast: ToasterToast }
  | { type: ActionType["UPDATE_TOAST"]; toast: Partial<ToasterToast> & Pick<ToasterToast, "id"> }
  | { type: ActionType["DISMISS_TOAST"]; toastId?: ToasterToast["id"] }
  | { type: ActionType["REMOVE_TOAST"]; toastId?: ToasterToast["id"] }

interface State {
  toasts: ToasterToast[]
}

const toastTimeouts = new Map<string, ReturnType<typeof setTimeout>>()

const addToRemoveQueue = (toastId: string) => {
  if (toastTimeouts.has(toastId)) {
    return
  }

  const timeout = setTimeout(() => {
    toastTimeouts.delete(toastId)
    dispatch({
      type: "REMOVE_TOAST",
      toastId,
    })
  }, TOAST_REMOVE_DELAY)

  toastTimeouts.set(toastId, timeout)
}

const reducer = (state: State, action: Action): State => {
  switch (action.type) {
    case actionTypes.ADD_TOAST:
      return {
        ...state,
        toasts: [action.toast, ...state.toasts].slice(0, TOAST_LIMIT),
      }
    case actionTypes.UPDATE_TOAST:
      return {
        ...state,
        toasts: state.toasts.map((toast) =>
          toast.id === action.toast.id ? { ...toast, ...action.toast } : toast
        ),
      }
    case actionTypes.DISMISS_TOAST:
      return {
        ...state,
        toasts: state.toasts.map((toast) =>
          toast.id === action.toastId || action.toastId === undefined ? { ...toast, open: false } : toast
        ),
      }
    case actionTypes.REMOVE_TOAST:
      if (action.toastId === undefined) {
        return { ...state, toasts: [] }
      }
      return {
        ...state,
        toasts: state.toasts.filter((toast) => toast.id !== action.toastId),
      }
    default:
      return state
  }
}

const listeners = new Set<(state: State) => void>()
let memoryState: State = { toasts: [] }

function dispatch(action: Action) {
  memoryState = reducer(memoryState, action)
  listeners.forEach((listener) => listener(memoryState))
}

type Toast = Omit<ToasterToast, "id">

const messageTranslations: Array<[RegExp, string]> = [
  [/^Task resubmitted to Celery from Redis$/i, "任务已重新提交到后台队列"],
  [/^Task resubmitted to Celery from SQLite history$/i, "任务已从历史记录重新提交到后台队列"],
  [/^Task data rebuilt from individual fields \(may be incomplete\)$/i, "任务数据由历史字段重建，可能不完整"],
  [/^Campaign executed$/i, "计划已执行"],
  [/^Status check failed$/i, "状态检测失败"],
  [/^Status check error$/i, "状态检测出错"],
  [/^Status check done$/i, "状态检测完成"],
  [/^Failed to fetch campaigns$/i, "获取计划列表失败"],
  [/^Failed to execute$/i, "执行失败"],
  [/^Failed to pause$/i, "暂停失败"],
  [/^Failed to resume$/i, "恢复失败"],
  [/^Failed to fetch manual tasks$/i, "获取人工处理任务失败"],
  [/^Failed to fetch stats$/i, "获取统计数据失败"],
  [/^Failed to retry task$/i, "重试任务失败"],
  [/^Failed to delete task$/i, "删除任务失败"],
  [/^Failed to fetch campaign$/i, "获取计划失败"],
  [/^Failed to fetch tasks$/i, "获取任务列表失败"],
  [/^Failed to fetch accounts$/i, "获取账号列表失败"],
  [/^Failed to fetch analytics$/i, "获取数据分析失败"],
  [/^Failed to load accounts$/i, "加载账号失败"],
  [/^Failed to delete account$/i, "删除账号失败"],
  [/^Failed to create preset$/i, "创建预设失败"],
  [/^Failed to load publish presets$/i, "加载发布预设失败"],
  [/^Failed to create publish preset$/i, "创建发布预设失败"],
  [/^Failed to update publish preset$/i, "更新发布预设失败"],
  [/^Failed to delete publish preset$/i, "删除发布预设失败"],
  [/^Failed to update preset usage$/i, "更新预设使用记录失败"],
  [/^Failed to dispatch publish tasks$/i, "提交发布任务失败"],
  [/^Failed to proxy batch publish$/i, "提交批量发布失败"],
  [/^Failed to fetch plans$/i, "获取计划列表失败"],
  [/^Failed to get plan$/i, "获取计划失败"],
  [/^Failed to create plan$/i, "创建计划失败"],
  [/^Failed to update plan$/i, "更新计划失败"],
  [/^Failed to delete plan$/i, "删除计划失败"],
  [/^Failed to sync files$/i, "同步文件失败"],
  [/^Failed to upload file$/i, "上传文件失败"],
  [/^Failed to rename group$/i, "重命名分组失败"],
  [/^Failed to delete group$/i, "删除分组失败"],
  [/^Failed to query models$/i, "查询模型失败"],
  [/^Failed to generate QR code$/i, "生成二维码失败"],
  [/^Failed to fetch videos$/i, "获取视频列表失败"],
  [/^Failed to delete$/i, "删除失败"],
  [/^Publish failed$/i, "发布失败"],
  [/^Export failed$/i, "导出失败"],
  [/^Sync failed.*$/i, "同步失败"],
  [/^update failed$/i, "更新失败"],
  [/^delete failed$/i, "删除失败"],
  [/^check login status failed$/i, "检测登录状态失败"],
  [/^models request failed$/i, "模型列表请求失败"],
  [/^generate failed$/i, "生成失败"],
  [/^messages is required$/i, "缺少消息内容"],
  [/^tasks array is required$/i, "缺少任务列表"],
  [/^task_id is required$/i, "缺少任务 ID"],
  [/^task id is required$/i, "缺少任务 ID"],
  [/^Proxy error$/i, "代理请求失败"],
  [/^AI generation failed$/i, "AI 生成失败"],
  [/^Upload failed$/i, "上传失败"],
  [/^Unknown error$/i, "未知错误"],
  [/^API request failed$/i, "接口请求失败"],
  [/^Data validation failed$/i, "数据校验失败"],
  [/^Failed to fetch$/i, "网络请求失败，请检查服务或网络连接"],
  [/^fetch failed$/i, "网络请求失败，请检查服务或网络连接"],
  [/^NetworkError.*$/i, "网络异常，请检查服务或网络连接"],
  [/^Load failed$/i, "加载失败"],
  [/^Unauthorized$/i, "登录状态已失效"],
  [/^Forbidden$/i, "没有权限执行此操作"],
  [/^Not Found$/i, "请求的内容不存在"],
  [/^Internal Server Error$/i, "服务器内部错误"],
]

const textReplacements: Array<[RegExp, string]> = [
  [/\bError:\s*/gi, ""],
  [/Backend responded with\s+(\d+)/gi, "后端服务返回异常（状态码 $1）"],
  [/Request failed with status\s+(\d+)/gi, "请求失败（状态码 $1）"],
  [/Request failed with\s+(\d+)/gi, "请求失败（状态码 $1）"],
  [/Backend API error:\s*/gi, "后端接口异常："],
  [/HTTP\s+(\d+)/gi, "HTTP $1"],
  [/Page\.wait_for_timeout:\s*Target page, context or browser has been closed/gi, "页面等待时浏览器或页面已关闭"],
  [/Target page, context or browser has been closed/gi, "浏览器页面已关闭"],
  [/Target closed/gi, "浏览器页面已关闭"],
  [/Page\.goto:\s*net::ERR_NAME_NOT_RESOLVED/gi, "页面打开失败：域名解析失败"],
  [/Page\.goto:\s*net::ERR_CONNECTION_CLOSED/gi, "页面打开失败：连接被关闭"],
  [/Page\.[\w_]+:\s*/gi, "浏览器操作失败："],
  [/net::ERR_NAME_NOT_RESOLVED/gi, "域名解析失败"],
  [/net::ERR_CONNECTION_CLOSED/gi, "连接被关闭"],
  [/net::ERR_CONNECTION_REFUSED/gi, "连接被拒绝"],
  [/net::ERR_PROXY_CONNECTION_FAILED/gi, "代理连接失败"],
  [/net::ERR_TIMED_OUT/gi, "连接超时"],
  [/Timeout waiting for/gi, "等待超时："],
  [/Cannot connect to host/gi, "无法连接到服务"],
  [/Connection test timed out/gi, "连接测试超时"],
  [/Connection failed/gi, "连接失败"],
  [/HTTP 403/gi, "HTTP 403（无权限或登录态失效）"],
  [/official comment API/gi, "官方评论接口"],
  [/creator center/gi, "创作者中心"],
  [/browser state reply/gi, "浏览器登录态回复"],
  [/browser has been closed/gi, "浏览器已关闭"],
  [/context or browser/gi, "上下文或浏览器"],
  [/access_token/gi, "访问令牌"],
  [/access token/gi, "访问令牌"],
  [/open_id/gi, "账号授权 ID"],
  [/open id/gi, "账号授权 ID"],
  [/item\.comment/gi, "评论管理权限"],
  [/Celery/gi, "后台任务队列"],
  [/Redis/gi, "任务缓存服务"],
  [/SQLite history/gi, "本地历史记录"],
  [/Call log:\s*[\s\S]*$/gi, ""],
  [/\s*-\s*navigating to\s+"[^"]+".*$/gim, ""],
  [/\s*-\s*waiting until\s+"[^"]+".*$/gim, ""],
]

const normalizeErrorText = (value: string): string => {
  let text = value.trim()

  for (const [pattern, replacement] of messageTranslations) {
    if (pattern.test(text)) return replacement
  }

  for (const [pattern, replacement] of textReplacements) {
    text = text.replace(pattern, replacement)
  }

  text = text
    .replace(/\s*;\s*/g, "；")
    .replace(/\s*；\s*；+/g, "；")
    .replace(/\s{2,}/g, " ")
    .trim()

  if (/^[\w\s.,:()/-]+$/.test(text) && /failed|error|timeout|closed|connect|unauthorized|forbidden/i.test(text)) {
    return "操作失败，请检查服务状态、网络连接或账号登录状态"
  }

  return text || value
}

const translateMessage = <T extends React.ReactNode>(value: T): T => {
  if (typeof value !== "string") return value
  if (!value.trim()) return value
  return normalizeErrorText(value) as T
}

const normalizeToast = (props: Toast): Toast => ({
  ...props,
  title: translateMessage(props.title),
  description: translateMessage(props.description),
})

function toast({ ...props }: Toast) {
  const id = Math.random().toString(36).slice(2, 9)
  const normalizedProps = normalizeToast(props)

  const update = (props: ToasterToast) =>
    dispatch({
      type: actionTypes.UPDATE_TOAST,
      toast: { ...normalizeToast(props), id },
    })

  const dismiss = (toastId?: string) => {
    dispatch({ type: actionTypes.DISMISS_TOAST, toastId: toastId ?? id })
    addToRemoveQueue(toastId ?? id)
  }

  dispatch({
    type: actionTypes.ADD_TOAST,
    toast: {
      ...normalizedProps,
      id,
      duration: normalizedProps.duration ?? 4000,
      open: true,
      onOpenChange: (open) => {
        if (!open) dismiss(id)
      },
    },
  })

  return {
    id,
    dismiss: () => dismiss(id),
    update,
  }
}

function useToast() {
  const [state, setState] = React.useState<State>(memoryState)

  React.useEffect(() => {
    listeners.add(setState)
    return () => {
      listeners.delete(setState)
    }
  }, [])

  return {
    ...state,
    toast,
    dismiss: (toastId?: string) => {
      dispatch({ type: actionTypes.DISMISS_TOAST, toastId })
      if (toastId) {
        addToRemoveQueue(toastId)
      } else {
        state.toasts.forEach((toastItem) => addToRemoveQueue(toastItem.id))
      }
    },
  }
}

export { toast, useToast }
