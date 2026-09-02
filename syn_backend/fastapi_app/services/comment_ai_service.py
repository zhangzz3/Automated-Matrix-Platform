import base64
import hashlib
import json
import re
import sqlite3
import subprocess
import tempfile
import urllib.request
from urllib.parse import urlparse
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

import asyncio
from contextlib import contextmanager
from fastapi_app.core.config import settings
from fastapi_app.core.timezone_utils import now_beijing_iso
from utils.video_frames import find_ffmpeg
from utils.video_probe import probe_video_metadata


class CommentAIUnavailable(RuntimeError):
    """Raised when the configured AI service cannot be used for comment analysis."""


class CommentAIService:
    """AI analysis for product context and first-level Douyin comments."""

    _HARD_REVIEW_TERMS = (
        "退款",
        "退货",
        "售后",
        "投诉",
        "差评",
        "价格",
        "多少钱",
        "优惠",
        "折扣",
        "发货",
        "物流",
        "联系方式",
        "微信",
        "电话",
        "手机号",
        "隐私",
        "治愈",
        "治疗",
        "疗效",
        "保证",
    )

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.ensure_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def ensure_schema(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS comment_ai_profiles (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    platform TEXT NOT NULL,
                    account_id TEXT NOT NULL,
                    video_id TEXT NOT NULL,
                    source_hash TEXT NOT NULL,
                    profile_json TEXT NOT NULL,
                    model_name TEXT,
                    analyzed_at TEXT NOT NULL,
                    last_error TEXT,
                    UNIQUE(platform, account_id, video_id)
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_comment_ai_profiles_video
                ON comment_ai_profiles(platform, video_id, account_id)
                """
            )
            conn.commit()

    def _load_config(self, service_types: List[str]) -> Optional[Dict[str, Any]]:
        try:
            from fastapi_app.db.runtime import mysql_enabled, sa_connection

            rows: List[Dict[str, Any]] = []
            if mysql_enabled():
                from sqlalchemy import bindparam, text

                statement = text(
                    """
                    SELECT * FROM ai_model_configs
                    WHERE service_type IN :service_types AND is_active = 1
                    """
                ).bindparams(bindparam("service_types", expanding=True))
                with sa_connection() as conn:
                    rows = [dict(row) for row in conn.execute(statement, {"service_types": service_types}).mappings().all()]
            else:
                with self._connect() as conn:
                    tables = {
                        str(row[0])
                        for row in conn.execute(
                            "SELECT name FROM sqlite_master WHERE type = 'table'"
                        ).fetchall()
                    }
                    if "ai_model_configs" in tables:
                        placeholders = ", ".join("?" for _ in service_types)
                        rows = [
                            dict(row)
                            for row in conn.execute(
                                f"""
                                SELECT * FROM ai_model_configs
                                WHERE service_type IN ({placeholders}) AND is_active = 1
                                """,
                                service_types,
                            ).fetchall()
                        ]

            for service_type in service_types:
                config = next(
                    (row for row in rows if str(row.get("service_type") or "") == service_type),
                    None,
                )
                if not config:
                    continue
                extra_config = config.get("extra_config")
                if isinstance(extra_config, str) and extra_config:
                    try:
                        config["extra_config"] = json.loads(extra_config)
                    except json.JSONDecodeError:
                        config["extra_config"] = {}
                return config
        except Exception:
            pass

        api_key = (settings.AI_API_KEY or settings.SILICONFLOW_API_KEY or "").strip()
        if not api_key:
            return None
        is_vision = "vision" in service_types[0]
        return {
            "provider": "openai_compatible",
            "api_key": api_key,
            "base_url": (
                settings.AI_BASE_URL
                or settings.SILICONFLOW_BASE_URL
                or "https://api.siliconflow.cn/v1"
            ).strip(),
            "model_name": (
                settings.SILICONFLOW_PROMPT_MODEL
                if is_vision
                else (settings.AI_MODEL or "deepseek-ai/DeepSeek-V3")
            ),
            "extra_config": {},
        }

    def _config_for(self, purpose: str) -> Dict[str, Any]:
        if purpose == "vision":
            config = self._load_config(["comment_reply_vision", "comment_reply_text", "chat"])
        elif purpose == "audio":
            # Prefer a dedicated speech service. If it is not configured,
            # reuse the configured vision model when it supports audio input.
            config = self._load_config(
                ["speech_recognition", "comment_reply_vision", "comment_reply_text", "chat"]
            )
        else:
            config = self._load_config(["comment_reply_text", "chat"])
        if not config or not str(config.get("api_key") or "").strip():
            if purpose == "audio":
                raise CommentAIUnavailable("语音转写 AI 未配置，请先配置 speech_recognition 或多模态模型")
            raise CommentAIUnavailable("评论 AI 未配置，请先配置 comment_reply_text 或 chat 模型")
        return config

    @staticmethod
    def _safe_json(content: Any) -> Dict[str, Any]:
        text = str(content or "").strip()
        if text.startswith("```"):
            text = text.strip("`").strip()
            if text.lower().startswith("json"):
                text = text[4:].strip()
        try:
            value = json.loads(text)
            return value if isinstance(value, dict) else {}
        except json.JSONDecodeError:
            start = text.find("{")
            end = text.rfind("}")
            if start >= 0 and end > start:
                try:
                    value = json.loads(text[start : end + 1])
                    return value if isinstance(value, dict) else {}
                except json.JSONDecodeError:
                    return {}
            return {}

    @staticmethod
    def _coerce_profile_list(value: Any) -> List[Any]:
        """Normalize list-like AI fields so legacy records cannot break clients."""
        if isinstance(value, list):
            return value
        if isinstance(value, tuple):
            return list(value)
        if value is None:
            return []
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return []
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError:
                parsed = None
            if isinstance(parsed, list):
                return parsed
            return [item.strip() for item in re.split(r"[\r\n]+", text) if item.strip()]
        return [value]

    @classmethod
    def _normalize_profile_shape(cls, profile: Any) -> Dict[str, Any]:
        normalized = dict(profile) if isinstance(profile, dict) else {}
        for key in ("facts", "faq", "forbidden_claims", "missing_facts", "analysis_warnings"):
            normalized[key] = cls._coerce_profile_list(normalized.get(key))
        return normalized

    @staticmethod
    def _model_name(config: Dict[str, Any]) -> str:
        return str(config.get("model_name") or "deepseek-ai/DeepSeek-V3").strip()

    async def _complete(self, config: Dict[str, Any], messages: List[Dict[str, Any]]) -> Dict[str, Any]:
        from openai import AsyncOpenAI

        client = AsyncOpenAI(
            api_key=str(config["api_key"]),
            base_url=str(config.get("base_url") or "https://api.siliconflow.cn/v1"),
        )
        try:
            response = await client.chat.completions.create(
                model=self._model_name(config),
                messages=messages,
                temperature=0.2,
                stream=False,
            )
            content = response.choices[0].message.content if response.choices else ""
            return {
                "content": content,
                "model_name": self._model_name(config),
            }
        finally:
            await client.close()

    @staticmethod
    def _http_image_url(value: Any) -> Optional[str]:
        text = str(value or "").strip()
        return text if text.startswith(("http://", "https://")) else None

    @staticmethod
    def _decode_raw_data(value: Any) -> Dict[str, Any]:
        if isinstance(value, str) and value.strip():
            try:
                value = json.loads(value)
            except json.JSONDecodeError:
                return {}
        return value if isinstance(value, dict) else {}

    @classmethod
    def _collect_video_candidates(cls, value: Any, key: str = "") -> List[str]:
        """Collect only explicit video paths/playback URLs.

        Analytics records also contain cover, avatar, music and page URLs. A
        generic recursive HTTP scan can therefore feed an image or an HTML
        page to FFmpeg, which makes full-video analysis unreliable.
        """
        candidates: List[str] = []
        normalized_key = str(key or "").lower().replace("-", "_")
        allowed_keys = {
            "video_url",
            "local_video_path",
            "video_path",
            "file_path",
            "download_url",
            "download_urls",
            "play_addr",
            "playaddr",
            "url_list",
            "url",
            "base_url",
            "baseurl",
            "nwm_video_url",
            "nwm_video_url_hq",
            "wm_video_url",
            "wm_video_url_hq",
        }
        container_keys = {
            "video",
            "raw",
            "raw_data",
            "download_info",
            "bit_rate",
            "bitrate_info",
        }
        if isinstance(value, dict):
            for child_key, child_value in value.items():
                child_key_normalized = str(child_key).lower().replace("-", "_")
                if child_key_normalized in allowed_keys or child_key_normalized in container_keys:
                    candidates.extend(cls._collect_video_candidates(child_value, child_key_normalized))
        elif isinstance(value, (list, tuple)):
            if normalized_key in allowed_keys or normalized_key in container_keys:
                for child_value in value:
                    candidates.extend(cls._collect_video_candidates(child_value, normalized_key))
        elif isinstance(value, str):
            text = value.strip()
            if normalized_key in {"raw", "raw_data"} and text.startswith(("{", "[")):
                try:
                    return cls._collect_video_candidates(json.loads(text), normalized_key)
                except json.JSONDecodeError:
                    pass
            if text and cls._is_video_candidate(text, normalized_key):
                candidates.append(text)
        return list(dict.fromkeys(candidates))

    @staticmethod
    def _is_video_candidate(value: str, key: str = "") -> bool:
        text = str(value or "").strip()
        if not text:
            return False
        if not text.startswith(("http://", "https://")):
            return key in {"local_video_path", "video_path", "file_path"}

        parsed = urlparse(text)
        path = parsed.path.lower()
        query = parsed.query.lower()
        if any(token in path for token in ("/avatar", "/cover", "/thumbnail", "/image/", "/images/")):
            return False
        if any(path.endswith(ext) or f"{ext}?" in text.lower() for ext in (".jpg", ".jpeg", ".png", ".webp", ".heic", ".gif", ".mp3", ".m4a", ".wav")):
            return False
        if "/video/" in path and parsed.hostname and parsed.hostname.lower().endswith(("douyin.com", "tiktok.com")):
            return False
        if parsed.hostname and parsed.hostname.lower().endswith(("douyin.com", "tiktok.com")):
            if any(marker in path for marker in ("/tiktokstudio", "/user/", "/@")):
                return False
            if key == "video_url" and not any(
                marker in path or marker in query
                for marker in ("/play", ".mp4", ".mov", ".mkv", ".webm", ".m4v")
            ):
                return False
        if key in {
            "local_video_path",
            "video_url",
            "download_url",
            "download_urls",
            "play_addr",
            "playaddr",
            "url_list",
            "url",
            "base_url",
            "baseurl",
            "nwm_video_url",
            "nwm_video_url_hq",
            "wm_video_url",
            "wm_video_url_hq",
        }:
            return True
        return any(token in path or token in query for token in ("/play", "video", ".mp4", ".mov", ".mkv", ".webm", ".m4v"))

    @staticmethod
    def _find_local_video(value: str) -> Optional[Path]:
        raw = str(value or "").strip()
        if not raw or raw.startswith(("http://", "https://")):
            return None
        candidates = [Path(raw)]
        if not Path(raw).is_absolute():
            candidates.append(Path(settings.VIDEO_FILES_DIR) / raw)
        for candidate in candidates:
            try:
                resolved = candidate.resolve()
                if resolved.is_file() and resolved.suffix.lower() in {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"}:
                    return resolved
            except OSError:
                continue
        return None

    @staticmethod
    def _ffmpeg_required() -> str:
        ffmpeg = find_ffmpeg()
        if not ffmpeg:
            raise CommentAIUnavailable("完整视频解析需要 FFmpeg，但当前环境未找到 FFmpeg")
        return str(ffmpeg)

    @classmethod
    def _fallback_duration(cls, video_path: Path) -> Optional[float]:
        proc = subprocess.run(
            [cls._ffmpeg_required(), "-hide_banner", "-i", str(video_path)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        match = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", proc.stderr or "")
        if not match:
            return None
        hours, minutes, seconds = match.groups()
        return int(hours) * 3600 + int(minutes) * 60 + float(seconds)

    @classmethod
    def _download_video(cls, url: str, target: Path) -> None:
        request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(request, timeout=60) as response, target.open("wb") as output:
            content_type = str(response.headers.get_content_type() or "").lower()
            if content_type.startswith(("image/", "audio/", "text/html")):
                raise ValueError(f"视频地址返回了非视频内容: {content_type}")
            total = 0
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > 320 * 1024 * 1024:
                    raise ValueError("视频文件超过 320MB，已停止完整解析")
                output.write(chunk)
        if total < 1024:
            raise ValueError("视频下载结果过小，可能是错误页面或失效地址")
        header = target.read_bytes()[:64]
        if header.lstrip().lower().startswith((b"<!doctype html", b"<html", b"{", b"[")):
            raise ValueError("下载结果是网页或 JSON 错误响应，不是视频")
        is_known_video = (
            b"ftyp" in header[4:]
            or header.startswith(b"\x1a\x45\xdf\xa3")
            or (header.startswith(b"RIFF") and b"AVI" in header[8:16])
        )
        if not is_known_video and not content_type.startswith(("video/", "application/octet-stream")):
            raise ValueError("下载结果不是可识别的视频文件")

    @classmethod
    def _validate_video_file(cls, target: Path, content_type: str = "") -> None:
        total = target.stat().st_size if target.exists() else 0
        if total < 1024:
            raise ValueError("视频下载结果过小，可能是错误页面或失效地址")
        header = target.read_bytes()[:64]
        if header.lstrip().lower().startswith((b"<!doctype html", b"<html", b"{", b"[")):
            raise ValueError("下载结果是网页或 JSON 错误响应，不是视频")
        normalized_type = str(content_type or "").split(";", 1)[0].strip().lower()
        is_known_video = (
            b"ftyp" in header[4:]
            or header.startswith(b"\x1a\x45\xdf\xa3")
            or (header.startswith(b"RIFF") and b"AVI" in header[8:16])
        )
        if not is_known_video and not normalized_type.startswith(("video/", "application/octet-stream")):
            raise ValueError("下载结果不是可识别的视频文件")

    async def _download_video_with_browser(
        self,
        url: str,
        target: Path,
        account: Dict[str, Any],
    ) -> None:
        """Download a playback URL through the account browser context."""
        account_id = str(account.get("account_id") or "").strip()
        if not account_id:
            raise ValueError("账号上下文缺少 account_id")

        storage_state = account.get("cookie")
        if not storage_state:
            from myUtils.cookie_manager import cookie_manager

            storage_state = cookie_manager._read_cookie_file(account.get("cookie_file") or "")
        if not storage_state:
            raise ValueError("账号 storage_state 不存在")

        from myUtils.account_network import resolve_account_network
        from myUtils.playwright_context_factory import create_context_with_policy
        from utils.playwright_provider import async_playwright

        network = resolve_account_network(
            account_id,
            account_file=account.get("cookie_file"),
            platform="douyin",
        )
        network_mode = str(network.get("mode") or "unbound_direct")
        launch_kwargs: Dict[str, Any] = {
            "headless": True,
            "args": ["--disable-quic", "--disable-http2"],
        }
        if network_mode == "bound_proxy":
            launch_kwargs["proxy"] = network.get("proxy")

        playwright = await async_playwright().start()
        browser = None
        context = None
        response = None
        try:
            browser, context, _, _ = await create_context_with_policy(
                playwright,
                platform="douyin",
                account_id=account_id,
                headless=True,
                storage_state=storage_state,
                force_ephemeral=True,
                disable_proxy=network_mode in {"unbound_direct", "bound_direct"},
                ignore_policy_proxy=True,
                launch_kwargs=launch_kwargs,
                enable_fingerprint_init_script=False,
                enable_stealth_init_script=False,
            )
            response = await context.request.get(
                url,
                headers={
                    "Accept": "video/mp4,video/*;q=0.9,*/*;q=0.8",
                    "Referer": "https://creator.douyin.com/",
                    "Origin": "https://creator.douyin.com",
                },
                timeout=60_000,
            )
            status = int(response.status)
            if status < 200 or status >= 300:
                raise ValueError(f"视频地址返回 HTTP {status}")
            content_type = str(response.headers.get("content-type") or "")
            body = await response.body()
            if len(body) > 320 * 1024 * 1024:
                raise ValueError("视频文件超过 320MB，已停止完整解析")
            target.write_bytes(body)
            self._validate_video_file(target, content_type)
        finally:
            if response is not None:
                try:
                    await response.dispose()
                except Exception:
                    pass
            if context is not None:
                try:
                    await context.close()
                except Exception:
                    pass
            if browser is not None:
                try:
                    await browser.close()
                except Exception:
                    pass
            try:
                await playwright.stop()
            except Exception:
                pass

    @classmethod
    def _extract_frames(cls, video_path: Path, work_dir: Path, duration: Optional[float]) -> List[Dict[str, Any]]:
        ffmpeg = cls._ffmpeg_required()
        safe_duration = max(float(duration or 0), 1.0)
        interval = max(1.0, safe_duration / 16.0)
        pattern = work_dir / "frame-%03d.jpg"
        proc = subprocess.run(
            [
                ffmpeg,
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(video_path),
                "-vf",
                f"fps=1/{interval:.3f},scale=768:-2:force_original_aspect_ratio=decrease",
                "-frames:v",
                "16",
                "-q:v",
                "5",
                str(pattern),
                "-y",
            ],
            capture_output=True,
            text=True,
            timeout=180,
        )
        if proc.returncode != 0:
            raise ValueError(f"关键帧提取失败: {proc.stderr[-500:]}")
        frames: List[Dict[str, Any]] = []
        for index, frame_path in enumerate(sorted(work_dir.glob("frame-*.jpg"))):
            data = frame_path.read_bytes()
            frames.append(
                {
                    "index": index,
                    "sha256": hashlib.sha256(data).hexdigest(),
                    "content": {
                        "type": "image_url",
                        "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(data).decode("ascii")},
                    },
                }
            )
        if not frames:
            raise ValueError("视频没有提取到有效关键帧")
        return frames

    @staticmethod
    def _uses_chat_audio(config: Dict[str, Any]) -> bool:
        extra_config = config.get("extra_config")
        if isinstance(extra_config, dict):
            mode = str(extra_config.get("audio_input_mode") or "").strip().lower()
            if mode in {"chat", "chat_completions", "multimodal"}:
                return True
            if mode in {"transcription", "audio_transcriptions", "whisper"}:
                return False
        base_url = str(config.get("base_url") or "").lower()
        return "volces.com" in base_url or "volcengine" in base_url

    async def _transcribe_audio(self, video_path: Path, work_dir: Path, config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        ffmpeg = self._ffmpeg_required()
        audio_path = work_dir / "audio.mp3"
        proc = subprocess.run(
            [ffmpeg, "-hide_banner", "-loglevel", "error", "-i", str(video_path), "-vn", "-ac", "1", "-ar", "16000", "-b:a", "64k", str(audio_path), "-y"],
            capture_output=True,
            text=True,
            timeout=180,
        )
        if proc.returncode != 0:
            error = (proc.stderr or "").strip()
            if "does not contain any stream" in error.lower() or "stream map" in error.lower():
                return {"text": "", "status": "no_audio"}
            return {"text": "", "status": "failed", "error": f"音频提取失败: {error[-300:]}"}
        if not audio_path.exists() or audio_path.stat().st_size == 0:
            return {"text": "", "status": "no_audio"}
        if not config:
            return {"text": "", "status": "unavailable", "error": "未配置语音转写模型"}

        model = str((config.get("extra_config") or {}).get("audio_model") or config.get("model_name") or "whisper-1")
        from openai import AsyncOpenAI

        client = None
        try:
            if self._uses_chat_audio(config):
                audio_data = base64.b64encode(audio_path.read_bytes()).decode("ascii")
                result = await self._complete(
                    config,
                    [
                        {
                            "role": "system",
                            "content": (
                                "你是中文音频转写助手。请完整听取这段音频，准确转写其中的语音内容。"
                                "只返回转写文字，不要解释，不要补充不存在的内容。没有人声时返回空字符串。"
                            ),
                        },
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": "请将这段音频完整转写为简体中文。"},
                                {
                                    "type": "input_audio",
                                    "input_audio": {"data": audio_data, "format": "mp3"},
                                },
                            ],
                        },
                    ],
                )
                text = str(result.get("content") or "").strip()
                if not text:
                    return {"text": "", "status": "completed", "model": model}
                return {"text": text, "status": "completed", "model": model}

            client = AsyncOpenAI(
                api_key=str(config["api_key"]),
                base_url=str(config.get("base_url") or "https://api.openai.com/v1"),
            )
            with audio_path.open("rb") as audio_file:
                response = await client.audio.transcriptions.create(model=model, file=audio_file)
            return {"text": str(getattr(response, "text", "") or "").strip(), "status": "completed", "model": model}
        except Exception as exc:  # noqa: BLE001
            return {"text": "", "status": "failed", "error": str(exc)[:300], "model": model}
        finally:
            if client is not None:
                await client.close()

    async def _prepare_video_evidence(self, video: Dict[str, Any]) -> Dict[str, Any]:
        raw_data = self._decode_raw_data(video.get("raw_data"))
        candidates = []
        for field in ("local_video_path", "video_path", "file_path", "video_url"):
            candidates.extend(self._collect_video_candidates(video.get(field), field))
        candidates.extend(self._collect_video_candidates(raw_data, "raw_data"))
        video_path = next((self._find_local_video(item) for item in candidates), None)
        with tempfile.TemporaryDirectory(prefix="synapse-video-analysis-") as temp_name:
            work_dir = Path(temp_name)
            downloaded = False
            if video_path is None:
                remote_urls = [item for item in candidates if item.startswith(("http://", "https://"))]
                if not remote_urls:
                    raise ValueError("未找到该作品的视频文件或可下载的视频地址，无法完整解析")
                download_errors: List[str] = []
                account = video.get("account_context")
                if not isinstance(account, dict):
                    account = None
                for index, remote_url in enumerate(remote_urls):
                    candidate_path = work_dir / f"source-video-{index}"
                    try:
                        if account:
                            await self._download_video_with_browser(remote_url, candidate_path, account)
                        else:
                            self._download_video(remote_url, candidate_path)
                        video_path = candidate_path
                        downloaded = True
                        break
                    except Exception as exc:  # noqa: BLE001
                        download_errors.append(f"{urlparse(remote_url).hostname or 'unknown'}: {str(exc)[:160]}")
                if video_path is None:
                    detail = "；".join(download_errors[-3:])
                    raise ValueError(f"所有视频播放地址均下载失败，无法完整解析{(': ' + detail) if detail else ''}")
            metadata = probe_video_metadata(str(video_path))
            if not metadata.get("duration"):
                metadata["duration"] = await asyncio.to_thread(self._fallback_duration, video_path)
            frames = await asyncio.to_thread(
                self._extract_frames,
                video_path,
                work_dir,
                metadata.get("duration"),
            )
            try:
                audio_config = self._config_for("audio")
            except CommentAIUnavailable:
                audio_config = None
            transcript = await self._transcribe_audio(video_path, work_dir, audio_config)
            return {
                "source": "downloaded_video" if downloaded else "local_video",
                "duration": metadata.get("duration"),
                "width": metadata.get("width"),
                "height": metadata.get("height"),
                "frame_count": len(frames),
                "frame_hashes": [item["sha256"] for item in frames],
                "transcript": transcript.get("text", ""),
                "transcript_status": transcript.get("status"),
                "transcript_error": transcript.get("error"),
                "frames": [item["content"] for item in frames],
            }

    def _profile_source(self, video: Dict[str, Any]) -> Dict[str, Any]:
        raw_data = video.get("raw_data")
        if isinstance(raw_data, str) and raw_data:
            try:
                raw_data = json.loads(raw_data)
            except json.JSONDecodeError:
                raw_data = {}
        raw_data = raw_data if isinstance(raw_data, dict) else {}
        allowed_raw_keys = (
            "desc",
            "description",
            "caption",
            "text",
            "tags",
            "transcript",
            "ocr_text",
            "product_name",
            "商品名称",
            "商品信息",
        )
        safe_raw = {
            key: raw_data.get(key)
            for key in allowed_raw_keys
            if raw_data.get(key) not in (None, "", [])
        }
        return {
            "platform": str(video.get("platform") or "douyin"),
            "video_id": str(video.get("video_id") or ""),
            "title": str(video.get("title") or video.get("video_title") or "").strip(),
            "video_url": str(video.get("video_url") or "").strip(),
            "cover_url": str(
                video.get("cover_url") or video.get("thumbnail") or ""
            ).strip(),
            "content": safe_raw,
        }

    def get_profile(self, *, platform: str, account_id: str, video_id: str) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT source_hash, profile_json, model_name, analyzed_at, last_error
                FROM comment_ai_profiles
                WHERE platform = ? AND account_id = ? AND video_id = ?
                LIMIT 1
                """,
                (platform, account_id, video_id),
            ).fetchone()
        if not row:
            return None
        profile = self._normalize_profile_shape(self._safe_json(row["profile_json"]))
        profile["source_hash"] = row["source_hash"]
        profile["model_name"] = row["model_name"]
        profile["analyzed_at"] = row["analyzed_at"]
        profile["last_error"] = row["last_error"]
        return profile

    def save_profile(
        self,
        *,
        platform: str,
        account_id: str,
        video_id: str,
        profile: Dict[str, Any],
    ) -> Dict[str, Any]:
        now = now_beijing_iso()
        with self._connect() as conn:
            existing_row = conn.execute(
                """
                SELECT source_hash, profile_json, model_name, analyzed_at
                FROM comment_ai_profiles
                WHERE platform = ? AND account_id = ? AND video_id = ?
                LIMIT 1
                """,
                (platform, account_id, video_id),
            ).fetchone()
        existing_profile = (
            self._normalize_profile_shape(self._safe_json(existing_row["profile_json"]))
            if existing_row
            else {}
        )
        clean_profile = {
            "summary": str(profile.get("summary") or "").strip(),
            "facts": self._coerce_profile_list(profile.get("facts")),
            "faq": self._coerce_profile_list(profile.get("faq")),
            "forbidden_claims": self._coerce_profile_list(profile.get("forbidden_claims")),
            "missing_facts": self._coerce_profile_list(profile.get("missing_facts")),
            "confidence": self._confidence(profile.get("confidence")),
            "approval_status": str(profile.get("approval_status") or "draft").strip().lower(),
            "source_text": str(profile.get("source_text") or "").strip(),
        }
        # The UI save request only contains editable fields. Preserve the
        # generated evidence metadata and model identity during confirmation.
        for key in (
            "analysis_scope",
            "video_duration",
            "frame_count",
            "transcript_status",
            "transcript",
            "analysis_warnings",
            "cached",
        ):
            if key in profile:
                clean_profile[key] = profile[key]
            elif key in existing_profile:
                clean_profile[key] = existing_profile[key]
        model_name = (
            str(profile.get("model_name") or "").strip()
            or str(existing_row["model_name"] if existing_row else "").strip()
            or str(existing_profile.get("model_name") or "").strip()
            or None
        )
        if clean_profile["approval_status"] not in {"draft", "review", "ready"}:
            clean_profile["approval_status"] = "draft"
        if clean_profile["approval_status"] == "ready":
            clean_profile["confirmed_at"] = now
        else:
            clean_profile.pop("confirmed_at", None)
        source_hash = (
            str(existing_row["source_hash"] or "").strip()
            if existing_row and str(existing_row["source_hash"] or "").strip()
            else hashlib.sha256(
                json.dumps(clean_profile, ensure_ascii=False, sort_keys=True).encode("utf-8")
            ).hexdigest()
        )
        analyzed_at = (
            str(existing_row["analyzed_at"] or "").strip()
            if existing_row and str(existing_row["analyzed_at"] or "").strip()
            else now
        )
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO comment_ai_profiles (
                    platform, account_id, video_id, source_hash, profile_json,
                    model_name, analyzed_at, last_error
                ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL)
                ON CONFLICT(platform, account_id, video_id) DO UPDATE SET
                    source_hash = excluded.source_hash,
                    profile_json = excluded.profile_json,
                    model_name = excluded.model_name,
                    analyzed_at = excluded.analyzed_at,
                    last_error = NULL
                """,
                (
                    platform,
                    account_id,
                    video_id,
                    source_hash,
                    json.dumps(clean_profile, ensure_ascii=False),
                    model_name,
                    analyzed_at,
                ),
            )
            conn.commit()
            persisted_row = conn.execute(
                """
                SELECT source_hash, profile_json, model_name, analyzed_at, last_error
                FROM comment_ai_profiles
                WHERE platform = ? AND account_id = ? AND video_id = ?
                LIMIT 1
                """,
                (platform, account_id, video_id),
            ).fetchone()
        if not persisted_row:
            raise RuntimeError("画像保存后无法读取已持久化记录")
        persisted_profile = self._normalize_profile_shape(self._safe_json(persisted_row["profile_json"]))
        if persisted_profile.get("approval_status") != clean_profile["approval_status"]:
            raise RuntimeError(
                "画像确认状态持久化失败："
                f"期望 {clean_profile['approval_status']}，实际 {persisted_profile.get('approval_status')}"
            )
        persisted_profile["source_hash"] = persisted_row["source_hash"]
        persisted_profile["model_name"] = persisted_row["model_name"]
        persisted_profile["analyzed_at"] = persisted_row["analyzed_at"]
        persisted_profile["last_error"] = persisted_row["last_error"]
        return persisted_profile

    async def analyze_product_profile(
        self,
        video: Dict[str, Any],
        *,
        force: bool = False,
    ) -> Dict[str, Any]:
        evidence = await self._prepare_video_evidence(video)
        source = self._profile_source(video)
        source["content"]["transcript"] = evidence.get("transcript", "")
        source["video_analysis"] = {
            key: evidence.get(key)
            for key in (
                "source",
                "duration",
                "width",
                "height",
                "frame_count",
                "frame_hashes",
                "transcript_status",
            )
        }
        source_hash = hashlib.sha256(
            json.dumps(source, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()
        platform = source["platform"]
        account_id = str(video.get("account_id") or "").strip()
        video_id = source["video_id"]
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT source_hash, profile_json, model_name, analyzed_at
                FROM comment_ai_profiles
                WHERE platform = ? AND account_id = ? AND video_id = ?
                LIMIT 1
                """,
                (platform, account_id, video_id),
            ).fetchone()
        if not force and row and row["source_hash"] == source_hash:
            profile = self._normalize_profile_shape(self._safe_json(row["profile_json"]))
            profile["source_hash"] = row["source_hash"]
            profile["cached"] = True
            profile["model_name"] = row["model_name"]
            profile["analyzed_at"] = row["analyzed_at"]
            return profile

        config = self._config_for("vision")
        content: List[Dict[str, Any]] = [
            {
                "type": "text",
                "text": (
                    "请分析下面这条抖音作品内容，生成可用于评论回复的商品/内容画像。"
                    "输入包含整段视频的时间采样画面和音频转写。必须综合整个视频证据，"
                    "不能只根据第一帧或封面下结论。只能使用输入中明确出现的事实，"
                    "不得猜测价格、库存、效果或售后承诺。"
                    "summary、facts、faq、forbidden_claims、missing_facts 中的所有自然语言内容必须使用简体中文，"
                    "必须只返回 JSON，字段为 summary、facts、faq、forbidden_claims、"
                    "missing_facts、confidence。\n"
                    + json.dumps(source, ensure_ascii=False)
                ),
            }
        ]
        content.extend(evidence.get("frames") or [])
        result = await self._complete(
            config,
            [
                {
                    "role": "system",
                    "content": "你是电商内容事实审查助手。所有自然语言内容必须使用简体中文，输出必须是合法 JSON。",
                },
                {"role": "user", "content": content},
            ],
        )
        profile = self._normalize_profile_shape(self._safe_json(result.get("content")))
        profile.setdefault("summary", "")
        profile.setdefault("facts", [])
        profile.setdefault("faq", [])
        profile.setdefault("forbidden_claims", [])
        profile.setdefault("missing_facts", [])
        profile["confidence"] = self._confidence(profile.get("confidence"))
        profile["source_hash"] = source_hash
        profile["approval_status"] = "review"
        profile["cached"] = False
        profile["model_name"] = result.get("model_name")
        profile["analysis_scope"] = "full_video"
        profile["video_duration"] = evidence.get("duration")
        profile["frame_count"] = evidence.get("frame_count", 0)
        profile["transcript_status"] = evidence.get("transcript_status")
        profile["transcript"] = evidence.get("transcript", "")
        profile["analysis_warnings"] = [
            evidence["transcript_error"]
            for _ in [0]
            if evidence.get("transcript_error")
        ]
        now = now_beijing_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO comment_ai_profiles (
                    platform, account_id, video_id, source_hash, profile_json,
                    model_name, analyzed_at, last_error
                ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL)
                ON CONFLICT(platform, account_id, video_id) DO UPDATE SET
                    source_hash = excluded.source_hash,
                    profile_json = excluded.profile_json,
                    model_name = excluded.model_name,
                    analyzed_at = excluded.analyzed_at,
                    last_error = NULL
                """,
                (
                    platform,
                    account_id,
                    video_id,
                    source_hash,
                    json.dumps(profile, ensure_ascii=False),
                    result.get("model_name"),
                    now,
                ),
            )
            conn.commit()
        profile["analyzed_at"] = now
        return profile

    @staticmethod
    def _confidence(value: Any) -> float:
        try:
            return max(0.0, min(float(value), 1.0))
        except (TypeError, ValueError):
            return 0.0

    def _local_risk_flags(self, comment_text: str) -> List[str]:
        return [term for term in self._HARD_REVIEW_TERMS if term in comment_text]

    async def analyze_comment(
        self,
        comment: Dict[str, Any],
        product_profile: Dict[str, Any],
    ) -> Dict[str, Any]:
        comment_text = str(comment.get("comment_text") or "").strip()
        if int(comment.get("comment_level") or 1) != 1:
            return {
                "decision": "ignore",
                "intent": "secondary_comment",
                "confidence": 1.0,
                "reply": "",
                "risk_flags": ["secondary_comment"],
                "facts_used": [],
                "reason": "仅处理一级评论",
                "model_name": None,
            }
        if bool(comment.get("is_author_comment")):
            return {
                "decision": "ignore",
                "intent": "author_comment",
                "confidence": 1.0,
                "reply": "",
                "risk_flags": ["author_comment"],
                "facts_used": [],
                "reason": "作者评论不自动回复",
                "model_name": None,
            }

        config = self._config_for("text")
        prompt = {
            "comment": {
                "text": comment_text,
                "nickname": str(comment.get("commenter_name") or "").strip(),
                "video_title": str(comment.get("video_title") or "").strip(),
            },
            "product_profile": product_profile,
        }
        result = await self._complete(
            config,
            [
                {
                    "role": "system",
                    "content": (
                        "你是评论审核和客服回复助手。只处理作品的一级评论。"
                        "回复必须基于商品画像中的事实，不知道就转人工。"
                        "价格、优惠、库存、物流、退款、售后、联系方式、隐私、医疗和效果承诺"
                        "必须转人工。只返回 JSON，字段为 decision、intent、confidence、reply、"
                        "risk_flags、facts_used、reason。除固定枚举值和 JSON 字段名外，所有内容必须使用简体中文。"
                        "decision 只能是 auto_reply、manual_review、ignore。"
                    ),
                },
                {"role": "user", "content": json.dumps(prompt, ensure_ascii=False)},
            ],
        )
        payload = self._safe_json(result.get("content"))
        decision = str(payload.get("decision") or "manual_review").strip().lower()
        if decision not in {"auto_reply", "manual_review", "ignore"}:
            decision = "manual_review"
        confidence = self._confidence(payload.get("confidence"))
        reply = str(payload.get("reply") or "").strip()
        risk_flags = [
            str(item).strip()
            for item in self._coerce_profile_list(payload.get("risk_flags"))
            if str(item).strip()
        ]
        risk_flags.extend(flag for flag in self._local_risk_flags(comment_text) if flag not in risk_flags)
        if confidence < 0.82 and decision == "auto_reply":
            decision = "manual_review"
            risk_flags.append("low_confidence")
        if risk_flags and decision == "auto_reply":
            decision = "manual_review"
        if decision == "auto_reply" and not reply:
            decision = "manual_review"
            risk_flags.append("empty_reply")
        return {
            "decision": decision,
            "intent": str(payload.get("intent") or "unknown").strip(),
            "confidence": confidence,
            "reply": reply,
            "risk_flags": list(dict.fromkeys(risk_flags)),
            "facts_used": [
                str(item).strip()
                for item in self._coerce_profile_list(payload.get("facts_used"))
                if str(item).strip()
            ],
            "reason": str(payload.get("reason") or "").strip(),
            "model_name": result.get("model_name"),
        }

    async def analyze_traffic_comment(
        self,
        comment: Dict[str, Any],
        task_context: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Analyze an external-video comment and produce a reviewable draft."""
        comment_text = str(comment.get("comment_text") or "").strip()
        if int(comment.get("comment_level") or 1) != 1:
            return {
                "decision": "ignore",
                "intent": "secondary_comment",
                "confidence": 1.0,
                "reply": "",
                "risk_flags": ["secondary_comment"],
                "facts_used": [],
                "reason": "仅处理一级评论",
                "model_name": None,
            }
        if bool(comment.get("is_author_comment")):
            return {
                "decision": "ignore",
                "intent": "author_comment",
                "confidence": 1.0,
                "reply": "",
                "risk_flags": ["author_comment"],
                "facts_used": [],
                "reason": "作者评论不进入引流回复候选",
                "model_name": None,
            }

        config = self._config_for("text")
        prompt = {
            "comment": {
                "text": comment_text,
                "nickname": str(comment.get("commenter_name") or "").strip(),
                "like_count": int(comment.get("like_count") or 0),
            },
            "target_video": {
                "aweme_id": str(comment.get("aweme_id") or "").strip(),
                "title": str(comment.get("title") or "").strip(),
            },
            "traffic_task": {
                "keywords": [str(item).strip() for item in task_context.get("keywords") or [] if str(item).strip()],
                "allowed_reply_templates": [
                    str(item).strip()
                    for item in task_context.get("comment_templates") or []
                    if str(item).strip()
                ],
            },
        }
        result = await self._complete(
            config,
            [
                {
                    "role": "system",
                    "content": (
                        "你是抖音引流评论的审核助手，只分析外部视频下的一级非作者评论。"
                        "判断该评论是否与任务关键词或目标视频内容相关，是否适合进行自然、克制、提供价值的公开回复。"
                        "回复只能作为人工审核草稿，不能直接发布。禁止输出联系方式、外链、价格、优惠、库存、物流、"
                        "退款、售后、医疗或夸大效果承诺，也不要诱导加微信、私信或规避平台规则。"
                        "如果评论是投诉、争议、交易咨询、敏感内容、广告、无关内容或信息不足，必须人工复核或忽略。"
                        "允许参考任务文案，但不能机械重复广告，也不能编造任务文案以外的产品事实。"
                        "只返回合法 JSON，字段为 decision、intent、confidence、reply、risk_flags、facts_used、reason。"
                        "decision 只能是 auto_reply、manual_review、ignore；所有自然语言内容使用简体中文。"
                    ),
                },
                {"role": "user", "content": json.dumps(prompt, ensure_ascii=False)},
            ],
        )
        payload = self._safe_json(result.get("content"))
        decision = str(payload.get("decision") or "manual_review").strip().lower()
        if decision not in {"auto_reply", "manual_review", "ignore"}:
            decision = "manual_review"
        confidence = self._confidence(payload.get("confidence"))
        reply = str(payload.get("reply") or "").strip()[:300]
        risk_flags = [
            str(item).strip()
            for item in self._coerce_profile_list(payload.get("risk_flags"))
            if str(item).strip()
        ]
        risk_flags.extend(flag for flag in self._local_risk_flags(comment_text) if flag not in risk_flags)
        if confidence < 0.82 and decision == "auto_reply":
            decision = "manual_review"
            risk_flags.append("low_confidence")
        if risk_flags and decision == "auto_reply":
            decision = "manual_review"
        if decision == "auto_reply" and not reply:
            decision = "manual_review"
            risk_flags.append("empty_reply")
        return {
            "decision": decision,
            "intent": str(payload.get("intent") or "unknown").strip(),
            "confidence": confidence,
            "reply": reply,
            "risk_flags": list(dict.fromkeys(risk_flags)),
            "facts_used": [
                str(item).strip()
                for item in self._coerce_profile_list(payload.get("facts_used"))
                if str(item).strip()
            ],
            "reason": str(payload.get("reason") or "").strip(),
            "model_name": result.get("model_name"),
        }
