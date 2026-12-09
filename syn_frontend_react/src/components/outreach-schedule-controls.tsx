"use client"

import { useState } from "react"
import { Clock } from "lucide-react"

import { Button } from "@/components/ui/button"
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { useToast } from "@/components/ui/use-toast"
import { formatBeijingDateTime } from "@/lib/time"

export type OutreachSchedule = {
  scheduled_at?: string | null
  schedule_error?: string | null
  schedule_wait_reason?: string | null
}

export function outreachTaskStatus(task: OutreachSchedule & { status: string }) {
  if (task.scheduled_at) return task.schedule_wait_reason ? "waiting_account" : "scheduled"
  if (task.schedule_error) return "schedule_failed"
  return task.status
}

export function OutreachScheduleInfo({ task }: { task: OutreachSchedule }) {
  if (task.scheduled_at) {
    return (
      <>
        <p className="mt-1 text-xs text-cyan-100">定时启动 {formatBeijingDateTime(task.scheduled_at)}（北京时间）</p>
        {task.schedule_wait_reason && <p className="mt-1 text-xs text-amber-200">所选账号有其他引流任务正在运行，账号空闲后将自动启动。</p>}
      </>
    )
  }
  if (task.schedule_error) {
    return <p className="mt-1 text-xs text-red-200">定时启动失败 · {task.schedule_error}</p>
  }
  return null
}

export function OutreachScheduleControls({ task, disabled, save }: {
  task: OutreachSchedule
  disabled: boolean
  save: (scheduledAt: string | null) => Promise<void>
}) {
  const { toast } = useToast()
  const [open, setOpen] = useState(false)
  const [value, setValue] = useState("")
  const [saving, setSaving] = useState(false)
  const selected = value ? `${value}+08:00` : ""

  const changeSchedule = async (scheduledAt: string | null) => {
    if (scheduledAt && !(Date.parse(scheduledAt) > Date.now())) {
      toast({ title: "请选择将来的启动时间", variant: "destructive" })
      return
    }
    setSaving(true)
    try {
      await save(scheduledAt)
      setOpen(false)
      toast({ title: scheduledAt ? "定时启动已设置" : "已取消定时启动" })
    } catch (error) {
      toast({ title: "定时设置失败", description: error instanceof Error ? error.message : String(error), variant: "destructive" })
    } finally {
      setSaving(false)
    }
  }

  return (
    <>
      <Button size="sm" variant="outline" disabled={disabled || saving} onClick={() => {
        // The input displays the selected wall-clock time in UTC+8.
        setValue(task.scheduled_at ? new Date(Date.parse(task.scheduled_at) + 8 * 3600000).toISOString().slice(0, 16) : "")
        setOpen(true)
      }}><Clock className="mr-1 h-4 w-4" />{task.scheduled_at ? "修改定时" : "定时启动"}</Button>
      <Dialog open={open} onOpenChange={(next) => { if (!saving) setOpen(next) }}>
        <DialogContent className="max-w-md">
          <DialogHeader>
            <DialogTitle>定时启动</DialogTitle>
            <DialogDescription>到点自动启动一次。账号被其他引流任务占用时会自动等待，等待期间可以取消定时。电脑或后台停机时，到期的计划会在服务恢复后处理。</DialogDescription>
          </DialogHeader>
          <div className="space-y-2">
            <Label htmlFor="outreach-scheduled-start">启动时间（北京时间）</Label>
            <Input id="outreach-scheduled-start" type="datetime-local" value={value} disabled={saving} onChange={(event) => setValue(event.target.value)} />
          </div>
          <DialogFooter>
            {task.scheduled_at && <Button variant="outline" disabled={saving} onClick={() => void changeSchedule(null)}>取消定时</Button>}
            <Button disabled={saving || !selected} onClick={() => void changeSchedule(selected)}>保存定时</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </>
  )
}
