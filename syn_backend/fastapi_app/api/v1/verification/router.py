"""
OTP验证码路由（FastAPI版）
"""
import asyncio

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from typing import Optional
import sys
from pathlib import Path
from loguru import logger

# 添加platforms模块到路径
sys.path.insert(0, str(Path(__file__).parent.parent.parent.parent.parent))

from platforms.verification import verification_manager

router = APIRouter(prefix="/verification", tags=["验证码"])


class SubmitCodeRequest(BaseModel):
    """提交验证码请求"""
    account_id: str
    code: str


@router.get("/otp-events")
async def get_otp_events():
    """
    获取待输入验证码事件
    前端定时轮询该接口，拿到事件后弹出验证码输入框
    """
    # VerificationManager currently uses the synchronous redis client. Keep
    # that I/O off FastAPI's event loop so a Redis reconnect cannot stall all
    # unrelated endpoints (for example, account-warmup/personas).
    events = await asyncio.to_thread(verification_manager.get_pending_events)
    return {
        "success": True,
        "events": events
    }




@router.post("/submit-code")
async def submit_verification_code(request: SubmitCodeRequest):
    """
    提交验证码
    前端用户输入验证码后调用此接口
    """
    success = await asyncio.to_thread(
        verification_manager.submit_code,
        account_id=request.account_id,
        code=request.code,
    )

    if success:
        return {
            "success": True,
            "message": "验证码已提交"
        }
    else:
        raise HTTPException(
            status_code=400,
            detail="提交验证码失败"
        )
