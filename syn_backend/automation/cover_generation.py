from __future__ import annotations

import base64
from dataclasses import dataclass
from typing import Any, Optional

import httpx
from openai import OpenAI

from fastapi_app.core.config import settings


def _data_url_png(image_bytes: bytes) -> str:
    b64 = base64.b64encode(image_bytes).decode("ascii")
    return f"data:image/png;base64,{b64}"


def aspect_ratio_to_image_size(aspect_ratio: str) -> str:
    # SiliconFlow `image_size` format varies by model; keep common WxH strings.
    mapping = {
        # SiliconFlow Qwen-Image-Edit currently supports these two defaults.
        "3:4": "1140x1472",
        "4:3": "1472x1140",
    }
    return mapping.get(aspect_ratio, "1140x1472")


def _normalize_images_base_url(value: Optional[str]) -> Optional[str]:
    if not value:
        return value
    s = str(value).strip().rstrip("/")
    if s.endswith("/images/generations"):
        s = s[: -len("/images/generations")].rstrip("/")
    return s


def _ark_size_for_aspect_ratio(aspect_ratio: str) -> str:
    # Ark image endpoints require at least 3686400 pixels.
    mapping = {
        "3:4": "1664x2496",
        "4:3": "2496x1664",
        "16:9": "2560x1440",
        "1:1": "1920x1920",
    }
    return mapping.get(aspect_ratio, "1664x2496")


def _openai_size_for_aspect_ratio(aspect_ratio: str) -> str:
    mapping = {
        "3:4": "1024x1792",
        "4:3": "1792x1024",
        "16:9": "1792x1024",
        "1:1": "1024x1024",
    }
    return mapping.get(aspect_ratio, "1024x1792")


def _get_cover_generation_config() -> dict[str, Any]:
    try:
        from fastapi_app.api.v1.ai.router import get_ai_config

        config = get_ai_config("cover_generation") or {}
        if config.get("api_key"):
            return {
                "provider": (config.get("provider") or "openai_compatible").strip().lower(),
                "api_key": config.get("api_key"),
                "base_url": _normalize_images_base_url(config.get("base_url")),
                "model": config.get("model_name"),
                "extra_config": config.get("extra_config") or {},
                "source": "ai_model_configs",
            }
    except Exception:
        pass

    if settings.SILICONFLOW_API_KEY:
        return {
            "provider": "siliconflow",
            "api_key": settings.SILICONFLOW_API_KEY,
            "base_url": settings.SILICONFLOW_BASE_URL,
            "model": settings.SILICONFLOW_IMAGE_MODEL,
            "extra_config": {},
            "source": "legacy_env",
        }

    raise RuntimeError("图片生成服务未配置：请在系统设置 -> 图片生成中保存配置")


def build_unified_cover_prompt(
    *,
    platform_name: str,
    aspect_ratio: str = "3:4",
    extra_style: str = "",
) -> str:
    # 该 prompt 用于图生图（输入首帧 + prompt），目标是做“封面海报化”而不是纯文生图。
    base = (
        f"基于输入图片（视频首帧），制作一张符合「{platform_name}」风格的短视频封面海报。\n"
        "要求：\n"
        "1) 保留画面主体与核心动作（不要换人、不要改服装风格到不一致），提升质感与清晰度；\n"
        f"2) 构图比例为 {aspect_ratio}，主体居中偏上，留出文字安全区（顶部/底部边距）；\n"
        "3) 画面风格“商业海报级”：色彩统一、高级感、对比度适中、光影自然、背景适度虚化且干净；\n"
        "4) 严格禁止新增原图不存在的人物、动物、建筑、车辆、服饰主体或无关道具；\n"
        "5) 不添加任何文字、标题、字幕、水印、平台 Logo、二维码、网址或乱码；\n"
        "6) 去除压缩块/噪点/锯齿/重影，边缘干净，细节自然，不要过曝、不要脏乱。\n"
        "输出：一张可直接用于发布的成品封面。"
    )
    if extra_style.strip():
        base += f"\n额外风格要求：{extra_style.strip()}"
    return base


def build_prompt_from_image(
    image_bytes: bytes,
    *,
    platform_name: str,
    aspect_ratio: str = "3:4",
    style_hint: str = "",
) -> str:
    """
    Use a vision-capable chat model to produce a high-quality generation prompt.
    Falls back to a deterministic template if the model is not configured.
    """
    model = (settings.SILICONFLOW_PROMPT_MODEL or "").strip()
    if not settings.SILICONFLOW_API_KEY or not model:
        return build_unified_cover_prompt(
            platform_name=platform_name,
            aspect_ratio=aspect_ratio,
            extra_style=style_hint,
        )

    client = OpenAI(api_key=settings.SILICONFLOW_API_KEY, base_url=settings.SILICONFLOW_BASE_URL)
    data_url = _data_url_png(image_bytes)

    sys_prompt = (
        "你是资深短视频封面海报的提示词工程师。"
        "请基于输入图片内容，输出一个适用于图生图（封面海报化）的中文 prompt。"
        "注意：不要生成长句文字/水印/平台logo；如需标题，最多 4-8 个汉字。"
        "只输出 prompt 本身，不要解释，不要加引号。"
    )
    user_prompt = (
        f"平台：{platform_name}\n"
        f"目标封面比例：{aspect_ratio}\n"
        f"风格补充：{style_hint or '无'}\n"
        "请输出：符合平台视觉趋势、清晰、主体突出、排版合理、可包含标题文字的封面prompt。"
    )

    resp = client.chat.completions.create(
        model=model,
        messages=[
            {"role": "system", "content": sys_prompt},
            {
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": data_url}},
                    {"type": "text", "text": user_prompt},
                ],
            },
        ],
    )
    return (resp.choices[0].message.content or "").strip() or build_unified_cover_prompt(
        platform_name=platform_name,
        aspect_ratio=aspect_ratio,
        extra_style=style_hint,
    )


@dataclass(frozen=True)
class ImageGenerationResult:
    prompt: str
    image_bytes: bytes
    content_type: str
    raw_url: Optional[str] = None


async def generate_cover_image(
    *,
    image_bytes: bytes,
    prompt: str,
    aspect_ratio: str,
    negative_prompt: str = "",
    seed: int = 499999999,
    num_inference_steps: int = 20,
    guidance_scale: float = 7.5,
    cfg: float = 10.05,
) -> ImageGenerationResult:
    config = _get_cover_generation_config()
    provider = (config.get("provider") or "").strip().lower()
    api_key = config["api_key"]
    base_url = (config.get("base_url") or "").rstrip("/")
    model = config.get("model")
    extra_config = config.get("extra_config") or {}
    url = base_url + "/images/generations"
    default_negative = (
        "低清晰度, 低分辨率, 模糊, 噪点, 锯齿, 压缩块, 重影, 过曝, 欠曝, "
        "水印, 平台logo, 二维码, 网址, 署名, 乱码文字, 长句字幕, 边框, "
        "畸形手, 多余肢体, 人脸崩坏, 变形, 裸露, NSFW"
    )

    if provider == "siliconflow" or "siliconflow" in base_url.lower():
        payload = {
            "model": model,
            "prompt": prompt,
            "negative_prompt": negative_prompt or default_negative,
            "image_size": aspect_ratio_to_image_size(aspect_ratio),
            "batch_size": 1,
            "seed": extra_config.get("seed", seed),
            "num_inference_steps": extra_config.get("num_inference_steps", num_inference_steps),
            "guidance_scale": extra_config.get("guidance_scale", guidance_scale),
            "cfg": extra_config.get("cfg", cfg),
            "image": _data_url_png(image_bytes),
        }
    elif provider in {"openai_compatible", "openai", "volcengine"}:
        is_ark = "volces.com" in base_url or "volcengine" in base_url
        if is_ark:
            size = _ark_size_for_aspect_ratio(aspect_ratio)
        else:
            size = _openai_size_for_aspect_ratio(aspect_ratio)
        final_prompt = prompt
        if is_ark:
            final_prompt = (
                "必须以输入参考图为基础进行封面化改造，保留参考图的主体、场景、构图关系、主要颜色和内容。"
                "严禁新增参考图中不存在的人物、动物、建筑、车辆或无关主体。"
                "严禁添加任何文字、标题、字幕、水印、平台 Logo、二维码、网址或乱码。"
                "如果用户要求与参考图冲突，优先服从参考图内容。\n"
                + prompt
            )
        payload = {
            "model": model,
            "prompt": final_prompt,
            "size": extra_config.get("size", size),
            "n": 1,
            "response_format": "url",
        }
        if is_ark:
            payload["image"] = _data_url_png(image_bytes)
            payload["watermark"] = False
        if "quality" in extra_config:
            payload["quality"] = extra_config["quality"]
    else:
        raise RuntimeError(f"不支持的图片生成提供商: {provider}")

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    async with httpx.AsyncClient(timeout=180.0) as client:
        resp = await client.post(url, headers=headers, json=payload)
        resp.raise_for_status()
        data = resp.json()

        # SiliconFlow returns images as urls in most cases.
        images = data.get("images") or data.get("data") or []
        first = images[0] if images else None
        if isinstance(first, dict):
            if first.get("b64_json"):
                img = base64.b64decode(first["b64_json"])
                return ImageGenerationResult(prompt=prompt, image_bytes=img, content_type="image/png")
            if first.get("url"):
                img_url = first["url"]
                r2 = await client.get(img_url)
                r2.raise_for_status()
                return ImageGenerationResult(
                    prompt=prompt,
                    image_bytes=r2.content,
                    content_type=r2.headers.get("content-type", "image/png"),
                    raw_url=img_url,
                )

        raise RuntimeError(f"Unexpected images response: keys={list(data.keys())}")
