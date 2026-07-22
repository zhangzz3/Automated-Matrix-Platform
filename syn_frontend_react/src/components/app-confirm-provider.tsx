"use client"

import { createContext, useCallback, useContext, useMemo, useState, type ReactNode } from "react"
import { AlertTriangle } from "lucide-react"

import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog"

type ConfirmOptions = {
  title?: string
  description: string
  confirmText?: string
  cancelText?: string
  destructive?: boolean
}

type ConfirmState = ConfirmOptions & {
  open: boolean
  resolve?: (confirmed: boolean) => void
}

const AppConfirmContext = createContext<((options: string | ConfirmOptions) => Promise<boolean>) | null>(null)

export function AppConfirmProvider({ children }: { children: ReactNode }) {
  const [state, setState] = useState<ConfirmState>({
    open: false,
    title: "请确认操作",
    description: "",
    confirmText: "确认",
    cancelText: "取消",
  })

  const confirm = useCallback((options: string | ConfirmOptions) => {
    const nextOptions = typeof options === "string" ? { description: options } : options
    return new Promise<boolean>((resolve) => {
      setState({
        open: true,
        title: nextOptions.title || "请确认操作",
        description: nextOptions.description,
        confirmText: nextOptions.confirmText || "确认",
        cancelText: nextOptions.cancelText || "取消",
        destructive: nextOptions.destructive,
        resolve,
      })
    })
  }, [])

  const close = useCallback((confirmed: boolean) => {
    setState((current) => {
      current.resolve?.(confirmed)
      return { ...current, open: false, resolve: undefined }
    })
  }, [])

  const contextValue = useMemo(() => confirm, [confirm])

  return (
    <AppConfirmContext.Provider value={contextValue}>
      {children}
      <AlertDialog open={state.open}>
        <AlertDialogContent className="border-white/12 bg-[#07090d]/95 text-white shadow-[0_24px_80px_rgba(0,0,0,0.72)]">
          <AlertDialogHeader>
            <div className="mb-1 flex h-11 w-11 items-center justify-center rounded-2xl border border-cyan-300/20 bg-cyan-400/10 text-cyan-200">
              <AlertTriangle className="h-5 w-5" />
            </div>
            <AlertDialogTitle className="text-xl">{state.title}</AlertDialogTitle>
            <AlertDialogDescription className="leading-6 text-white/62">{state.description}</AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel onClick={() => close(false)}>{state.cancelText}</AlertDialogCancel>
            <AlertDialogAction
              onClick={() => close(true)}
              className={
                state.destructive
                  ? "bg-red-500 text-white hover:bg-red-400"
                  : "bg-white text-black hover:bg-white/90"
              }
            >
              {state.confirmText}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </AppConfirmContext.Provider>
  )
}

export function useAppConfirm() {
  const confirm = useContext(AppConfirmContext)
  if (!confirm) {
    throw new Error("useAppConfirm must be used within AppConfirmProvider")
  }
  return confirm
}
