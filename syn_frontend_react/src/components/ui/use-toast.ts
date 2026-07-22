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
  [/^Failed to fetch manual tasks$/i, "获取人工处理任务失败"],
  [/^Failed to fetch stats$/i, "获取统计数据失败"],
  [/^Failed to retry task$/i, "重试任务失败"],
  [/^Failed to delete task$/i, "删除任务失败"],
  [/^Failed to fetch$/i, "网络请求失败，请检查服务或网络连接"],
  [/^fetch failed$/i, "网络请求失败，请检查服务或网络连接"],
  [/^NetworkError.*$/i, "网络异常，请检查服务或网络连接"],
  [/^Load failed$/i, "加载失败"],
  [/^Unauthorized$/i, "登录状态已失效"],
  [/^Forbidden$/i, "没有权限执行此操作"],
  [/^Not Found$/i, "请求的内容不存在"],
  [/^Internal Server Error$/i, "服务器内部错误"],
]

const translateMessage = (value: React.ReactNode): React.ReactNode => {
  if (typeof value !== "string") return value
  const text = value.trim()
  if (!text) return value

  for (const [pattern, replacement] of messageTranslations) {
    if (pattern.test(text)) return replacement
  }

  return value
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
