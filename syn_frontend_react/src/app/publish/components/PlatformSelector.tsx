import { cn } from "@/lib/utils"
import Image from "next/image"
import { Instagram } from "lucide-react"

export const PLATFORMS = [
    { key: "douyin", name: "抖音", code: 3, icon: "/douYin.svg", desc: "抖音矩阵多元组合", disabled: false },
    { key: "kuaishou", name: "快手", code: 4, icon: "/kuaiShou.svg", desc: "快手矩阵多元组合", disabled: false },
    { key: "channels", name: "视频号", code: 2, icon: "/shiPingHao.svg", desc: "视频号矩阵多元组合", disabled: false },
    { key: "xiaohongshu", name: "小红书", code: 1, icon: "/xiaoHongShu.svg", desc: "小红书矩阵多元组合", disabled: false },
    { key: "bilibili", name: "B站", code: 5, icon: "/bilibili.svg", desc: "B站矩阵多元组合", disabled: false },
    { key: "tiktok", name: "TikTok", code: 6, icon: "/Tiktok.svg", desc: "TikTok矩阵多元组合", disabled: false },
    { key: "instagram", name: "Instagram", code: 7, icon: null, desc: "Instagram 图文和 Reels", disabled: false },
] as const

export type PlatformKey = typeof PLATFORMS[number]["key"]

interface PlatformSelectorProps {
    selected: PlatformKey[]
    onSelect: (key: PlatformKey) => void
    available?: readonly PlatformKey[]
    contentType?: "video" | "image"
}

export function PlatformSelector({ selected, onSelect, available, contentType = "video" }: PlatformSelectorProps) {
    const visiblePlatforms = available
        ? PLATFORMS.filter((platform) => available.includes(platform.key))
        : PLATFORMS

    return (
        <div className={cn(
            "grid grid-cols-1 gap-3 sm:grid-cols-2",
            visiblePlatforms.length > 3 ? "lg:grid-cols-3 2xl:grid-cols-6" : "lg:grid-cols-3"
        )}>
            {visiblePlatforms.map((platform) => {
                const isSelected = selected.includes(platform.key)
                return (
                    <button
                        key={platform.key}
                        onClick={() => !platform.disabled && onSelect(platform.key)}
                        disabled={platform.disabled}
                        className={cn(
                            "relative flex items-center gap-3 p-4 rounded-xl border text-left transition-all group",
                            isSelected
                                ? "border-primary bg-primary/10 ring-1 ring-primary"
                                : "border-white/10 bg-black hover:bg-white/10 hover:border-white/20",
                            platform.disabled && "opacity-50 cursor-not-allowed"
                        )}
                    >
                        {isSelected && (
                            <div className="absolute top-2 right-2 w-2 h-2 rounded-full bg-primary shadow-[0_0_8px_rgba(var(--primary),0.5)]" />
                        )}
                        <div className="w-10 h-10 relative shrink-0 transition-transform group-hover:scale-110">
                            {platform.icon ? <Image
                                src={platform.icon}
                                alt={platform.name}
                                fill
                                className="object-contain"
                            /> : <Instagram aria-hidden="true" className="h-full w-full p-1 text-pink-400" />}
                        </div>
                        <div className="min-w-0">
                            <div className="font-medium text-sm text-white">{platform.name}</div>
                            <div className="text-[10px] text-white/50 truncate">
                                {contentType === "image" ? "图文发布" : platform.key === "instagram" ? "发布 Reels" : "视频发布"}
                            </div>
                        </div>
                    </button>
                )
            })}
        </div>
    )
}
