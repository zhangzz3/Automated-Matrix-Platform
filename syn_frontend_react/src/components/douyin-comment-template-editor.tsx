"use client"

import { useEffect, useRef, useState, type Dispatch, type ReactNode, type SetStateAction } from "react"
import { ChevronLeft, ChevronRight, Eye, ImagePlus, LoaderCircle, Plus, Trash2, X } from "lucide-react"

import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog"
import { Button } from "@/components/ui/button"
import { Label } from "@/components/ui/label"
import { Textarea } from "@/components/ui/textarea"
import { useToast } from "@/components/ui/use-toast"
import { backendBaseUrl } from "@/lib/env"

const MAX_TEMPLATES = 20
const MAX_IMAGE_BYTES = 10 * 1024 * 1024
const ACCEPTED_IMAGE_TYPES = new Set(["image/jpeg", "image/png", "image/webp"])
const ACCEPTED_IMAGE_SUFFIXES = /\.(jpe?g|png|webp)$/i

export type DouyinCommentTemplateDraft = {
  id: number
  text: string
  image_paths: string[]
  image_name?: string
  image_preview_url?: string
}

export function createEmptyDouyinCommentTemplate(id = 1): DouyinCommentTemplateDraft {
  return { id, text: "", image_paths: [] }
}

type UploadResponse = {
  success?: boolean
  message?: string
  detail?: string
  data?: { file_path?: string }
}

type Props = {
  value: DouyinCommentTemplateDraft[]
  onChange: Dispatch<SetStateAction<DouyinCommentTemplateDraft[]>>
  onUploadingChange?: (uploading: boolean) => void
  disabled?: boolean
}

function fileNameFromPath(path: string) {
  return path.split(/[\\/]/).pop() || path
}

export function douyinCommentImageUrl(path: string) {
  const raw = String(path || "").trim()
  if (!raw) return ""
  if (/^(https?:|data:|blob:)/i.test(raw)) return raw
  if (raw.startsWith("/getFile")) return `${backendBaseUrl}${raw}`
  return `${backendBaseUrl}/getFile?filename=${encodeURIComponent(raw)}`
}

type ImagePreviewProps = {
  paths: string[]
  label?: string
  trigger?: ReactNode
}

export function DouyinCommentImagePreview({ paths, label, trigger }: ImagePreviewProps) {
  const imagePaths = paths.map((path) => String(path || "").trim()).filter(Boolean)
  const [open, setOpen] = useState(false)
  const [index, setIndex] = useState(0)
  const [failed, setFailed] = useState(false)

  useEffect(() => {
    if (index >= imagePaths.length) setIndex(0)
    setFailed(false)
  }, [imagePaths.length, index])

  if (!imagePaths.length) return null

  const currentPath = imagePaths[index] || imagePaths[0]
  const currentUrl = douyinCommentImageUrl(currentPath)

  return (
    <Dialog open={open} onOpenChange={setOpen}>
      <DialogTrigger asChild>
        {trigger || (
          <Button type="button" size="sm" variant="outline" title="查看评论图片">
            <Eye className="mr-1 h-4 w-4" />
            {label || `附图 ${imagePaths.length} 张`}
          </Button>
        )}
      </DialogTrigger>
      <DialogContent className="max-w-4xl border-white/10 bg-[#0A0A0A]">
        <DialogHeader>
          <DialogTitle>评论图片</DialogTitle>
          <DialogDescription>
            {imagePaths.length > 1 ? `第 ${index + 1} 张，共 ${imagePaths.length} 张` : "点击关闭按钮返回任务详情"}
          </DialogDescription>
        </DialogHeader>
        <div className="flex min-h-[280px] items-center justify-center overflow-hidden border border-white/10 bg-black p-3">
          {failed ? (
            <div className="max-w-full break-all text-center text-sm text-red-300">
              图片加载失败：{currentPath}
            </div>
          ) : (
            <img
              src={currentUrl}
              alt={`评论图片 ${index + 1}`}
              className="max-h-[70vh] max-w-full object-contain"
              onError={() => setFailed(true)}
            />
          )}
        </div>
        {imagePaths.length > 1 && (
          <div className="flex items-center justify-center gap-3">
            <Button
              type="button"
              size="icon"
              variant="outline"
              title="上一张"
              onClick={() => { setIndex((current) => (current - 1 + imagePaths.length) % imagePaths.length); setFailed(false) }}
            >
              <ChevronLeft className="h-4 w-4" />
            </Button>
            <Button
              type="button"
              size="icon"
              variant="outline"
              title="下一张"
              onClick={() => { setIndex((current) => (current + 1) % imagePaths.length); setFailed(false) }}
            >
              <ChevronRight className="h-4 w-4" />
            </Button>
          </div>
        )}
      </DialogContent>
    </Dialog>
  )
}

export function DouyinCommentTemplateEditor({ value, onChange, onUploadingChange, disabled = false }: Props) {
  const { toast } = useToast()
  const nextIdRef = useRef(2)
  const fileInputsRef = useRef<Record<number, HTMLInputElement | null>>({})
  const previewUrlsRef = useRef<Set<string>>(new Set())
  const [uploadingIds, setUploadingIds] = useState<number[]>([])

  useEffect(() => {
    onUploadingChange?.(uploadingIds.length > 0)
  }, [onUploadingChange, uploadingIds])

  useEffect(() => {
    const previewUrls = previewUrlsRef.current
    return () => {
      previewUrls.forEach((url) => URL.revokeObjectURL(url))
      previewUrls.clear()
    }
  }, [])

  const setUploading = (templateId: number, uploading: boolean) => {
    setUploadingIds((current) => {
      return uploading
        ? Array.from(new Set([...current, templateId]))
        : current.filter((id) => id !== templateId)
    })
  }

  const updateTemplate = (templateId: number, updates: Partial<DouyinCommentTemplateDraft>) => {
    onChange((current) => current.map((item) => item.id === templateId ? { ...item, ...updates } : item))
  }

  const revokePreviewUrl = (url?: string) => {
    if (!url) return
    URL.revokeObjectURL(url)
    previewUrlsRef.current.delete(url)
  }

  const uploadImage = async (templateId: number, file: File) => {
    if ((!ACCEPTED_IMAGE_TYPES.has(file.type) && !ACCEPTED_IMAGE_SUFFIXES.test(file.name)) || file.size <= 0) {
      toast({ title: "图片不可用", description: "请选择 JPG、JPEG、PNG 或 WEBP 图片。", variant: "destructive" })
      return
    }
    if (file.size > MAX_IMAGE_BYTES) {
      toast({ title: "图片过大", description: "单张评论图片不能超过 10MB。", variant: "destructive" })
      return
    }

    const previousTemplate = value.find((item) => item.id === templateId)
    const previousPreviewUrl = previousTemplate?.image_preview_url
    const previewUrl = URL.createObjectURL(file)
    previewUrlsRef.current.add(previewUrl)
    updateTemplate(templateId, { image_preview_url: previewUrl, image_name: file.name })
    setUploading(templateId, true)
    try {
      const formData = new FormData()
      formData.append("file", file)
      formData.append("group", "抖音评论图片")
      formData.append("note", "抖音引流评论图片")
      const response = await fetch("/api/files/upload-save", { method: "POST", body: formData })
      const payload = (await response.json().catch(() => ({}))) as UploadResponse
      const filePath = String(payload.data?.file_path || "").trim()
      if (!response.ok || payload.success === false || !filePath) {
        throw new Error(payload.detail || payload.message || `图片上传失败（HTTP ${response.status}）`)
      }
      revokePreviewUrl(previousPreviewUrl)
      updateTemplate(templateId, { image_paths: [filePath], image_preview_url: previewUrl, image_name: file.name })
      toast({ title: "评论图片已添加", description: file.name })
    } catch (error) {
      revokePreviewUrl(previewUrl)
      updateTemplate(templateId, {
        image_paths: previousTemplate?.image_paths || [],
        image_preview_url: previousPreviewUrl,
        image_name: previousTemplate?.image_name,
      })
      toast({ title: "图片上传失败", description: error instanceof Error ? error.message : String(error), variant: "destructive" })
    } finally {
      setUploading(templateId, false)
    }
  }

  const addTemplate = () => {
    onChange((current) => {
      if (current.length >= MAX_TEMPLATES) return current
      const nextId = nextIdRef.current++
      return [...current, createEmptyDouyinCommentTemplate(nextId)]
    })
  }

  const removeTemplate = (templateId: number) => {
    const removedTemplate = value.find((item) => item.id === templateId)
    revokePreviewUrl(removedTemplate?.image_preview_url)
    onChange((current) => current.length === 1
      ? [createEmptyDouyinCommentTemplate(current[0]?.id || 1)]
      : current.filter((item) => item.id !== templateId))
  }

  const removeImage = (templateId: number) => {
    const template = value.find((item) => item.id === templateId)
    revokePreviewUrl(template?.image_preview_url)
    updateTemplate(templateId, { image_paths: [], image_preview_url: undefined, image_name: undefined })
  }

  return (
    <div className="space-y-3">
      <div className="flex items-center justify-between gap-3">
        <Label>引流评论文案</Label>
        <Button type="button" size="sm" variant="outline" onClick={addTemplate} disabled={disabled || value.length >= MAX_TEMPLATES}>
          <Plus className="h-4 w-4" />新增文案
        </Button>
      </div>
      {value.map((template, index) => {
        const uploading = uploadingIds.includes(template.id)
        const imagePath = template.image_paths[0] || ""
        const imagePreviewUrl = template.image_preview_url || ""
        return (
          <div key={template.id} className="space-y-3 rounded-md border border-white/10 bg-white/[0.02] p-3">
            <div className="flex items-center justify-between gap-3">
              <span className="text-xs text-white/55">文案 {index + 1}</span>
              <Button type="button" size="icon" variant="ghost" title="删除这条文案" onClick={() => removeTemplate(template.id)} disabled={disabled || uploading}>
                <Trash2 className="h-4 w-4" />
              </Button>
            </div>
            <Textarea
              value={template.text}
              onChange={(event) => updateTemplate(template.id, { text: event.target.value })}
              maxLength={300}
              placeholder="填写一条评论文案"
              disabled={disabled}
            />
            <input
              ref={(element) => { fileInputsRef.current[template.id] = element }}
              className="hidden"
              type="file"
              accept=".jpg,.jpeg,.png,.webp,image/jpeg,image/png,image/webp"
              disabled={disabled || uploading}
              onChange={(event) => {
                const file = event.currentTarget.files?.[0]
                event.currentTarget.value = ""
                if (file) void uploadImage(template.id, file)
              }}
            />
            <div className="flex min-h-20 flex-wrap items-center gap-3">
              {imagePreviewUrl && (
                <DouyinCommentImagePreview
                  paths={[imagePreviewUrl]}
                  label={`查看文案 ${index + 1} 图片`}
                  trigger={
                    <button
                      type="button"
                      className="h-24 w-24 shrink-0 overflow-hidden rounded-md border border-white/15 bg-white/5"
                      title={`查看文案 ${index + 1} 图片`}
                    >
                      {/* Blob URL previews cannot use Next image optimization. */}
                      <img
                        src={imagePreviewUrl}
                        alt={`文案 ${index + 1} 的评论图片`}
                        className="h-full w-full object-cover"
                      />
                    </button>
                  }
                />
              )}
              <Button
                type="button"
                size="sm"
                variant="outline"
                onClick={() => fileInputsRef.current[template.id]?.click()}
                disabled={disabled || uploading}
              >
                {uploading ? <LoaderCircle className="h-4 w-4 animate-spin" /> : <ImagePlus className="h-4 w-4" />}
                {uploading ? "上传中" : imagePath ? "更换图片" : "添加图片"}
              </Button>
              {imagePath && (
                <span className="flex min-w-0 items-center gap-2 text-xs text-emerald-300">
                  <span className="max-w-64 truncate" title={template.image_name || imagePath}>已附图：{template.image_name || fileNameFromPath(imagePath)}</span>
                  <Button
                    type="button"
                    size="icon"
                    variant="ghost"
                    className="h-7 w-7"
                    title="移除这张图片"
                    onClick={() => removeImage(template.id)}
                    disabled={disabled || uploading}
                  >
                    <X className="h-4 w-4" />
                  </Button>
                </span>
              )}
            </div>
          </div>
        )
      })}
      <div className="text-xs text-white/45">每条文案最多附 1 张 JPG、PNG 或 WEBP 图片，图片不能超过 10MB。</div>
    </div>
  )
}
