"""私信发送结果模型：四态 + 平台提示分类。

设计来自对阿里山私信模块的逆向（`douyinDmSendResult` / `classifyDouyinDmPlatformHint`）：
发送结果不能只有成功/失败，必须把「发出去了但无法确认送达」单独拎出来，
否则转化率统计会失真。

四态
----
- ``sent``      确认成功：新气泡出现且内容匹配
- ``uncertain`` 已派发但未见回执（可能送达）
- ``blocked``   被平台限制：互关不满足 / 隐私设置 / 账号被限制 / 需验证
- ``failed``    明确失败，可重试（输入未清空、目标消失、页面异常）
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, Optional


class DmStatus(str, Enum):
    SENT = "sent"
    UNCERTAIN = "uncertain"
    BLOCKED = "blocked"
    FAILED = "failed"


class DmReason(str, Enum):
    # blocked
    NOT_MUTUAL = "not_mutual"                  # 对方未回关 / 需要互关
    PRIVACY_BLOCKED = "privacy_blocked"        # 对方隐私设置不接收
    ACCOUNT_RESTRICTED = "account_restricted"  # 本账号被限制私信
    NEED_VERIFICATION = "need_verification"    # 需要验证码/滑块
    FOLLOW_GATE = "follow_gate"                # 需先关注对方
    DAILY_LIMIT = "daily_limit"                # 已达当日发送上限
    ROUND_LIMIT = "round_limit"                # 已达本轮发送上限
    # failed
    INPUT_NOT_CLEARED = "input_not_cleared"    # 发送后输入框还有字
    TARGET_GONE = "target_gone"                # 目标用户/会话不存在
    IDENTITY_MISMATCH = "identity_mismatch"    # 打开的会话不是目标人
    PAGE_ERROR = "page_error"                  # 页面异常
    TIMEOUT = "timeout"
    API_REJECTED = "api_rejected"              # 发送接口明确返回失败
    # uncertain
    NO_CONFIRMATION = "no_confirmation"        # 未见回执气泡


# 平台提示文案 → 原因。顺序敏感：更具体的规则放前面。
_HINT_RULES: tuple[tuple[str, DmReason], ...] = (
    (r"互相关注|互关", DmReason.NOT_MUTUAL),
    (r"关注.*才能.*(私信|发送)|请先关注", DmReason.FOLLOW_GATE),
    (r"隐私设置|对方设置|不接收.*消息|无法接收", DmReason.PRIVACY_BLOCKED),
    (r"频繁|太快|稍后再试|操作过频|发送过多", DmReason.ACCOUNT_RESTRICTED),
    (r"限制|封禁|异常|违规", DmReason.ACCOUNT_RESTRICTED),
    (r"验证|滑块|安全验证|人机", DmReason.NEED_VERIFICATION),
    (r"不存在|已注销|用户不存在|会话不存在", DmReason.TARGET_GONE),
)


def classify_platform_hint(text: Optional[str]) -> Optional[DmReason]:
    """把页面上的提示文案归类成原因；无法识别时返回 None。"""
    if not text:
        return None
    for pattern, reason in _HINT_RULES:
        if re.search(pattern, str(text)):
            return reason
    return None


@dataclass
class DmResult:
    status: DmStatus
    reason: Optional[DmReason] = None
    detail: str = ""
    meta: Dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.status is DmStatus.SENT

    @property
    def counts_as_delivered(self) -> bool:
        """统计口径：确认成功算送达；uncertain 单独统计，不进送达率。"""
        return self.status is DmStatus.SENT

    def as_dict(self) -> Dict[str, Any]:
        return {
            "status": self.status.value,
            "reason": self.reason.value if self.reason else None,
            "detail": self.detail,
            "meta": self.meta,
        }

    # ---- 便捷构造 ----
    @classmethod
    def sent(cls, detail: str = "", **meta: Any) -> "DmResult":
        return cls(DmStatus.SENT, None, detail, meta)

    @classmethod
    def uncertain(cls, reason: DmReason = DmReason.NO_CONFIRMATION, detail: str = "", **meta: Any) -> "DmResult":
        return cls(DmStatus.UNCERTAIN, reason, detail, meta)

    @classmethod
    def blocked(cls, reason: DmReason, detail: str = "", **meta: Any) -> "DmResult":
        return cls(DmStatus.BLOCKED, reason, detail, meta)

    @classmethod
    def failed(cls, reason: DmReason, detail: str = "", **meta: Any) -> "DmResult":
        return cls(DmStatus.FAILED, reason, detail, meta)

    @classmethod
    def from_hint(cls, hint: Optional[str], detail: str = "", **meta: Any) -> Optional["DmResult"]:
        reason = classify_platform_hint(hint)
        if reason is None:
            return None
        if reason in {
            DmReason.NOT_MUTUAL,
            DmReason.PRIVACY_BLOCKED,
            DmReason.ACCOUNT_RESTRICTED,
            DmReason.NEED_VERIFICATION,
            DmReason.FOLLOW_GATE,
        }:
            return cls.blocked(reason, detail or (hint or ""), **meta)
        return cls.failed(reason, detail or (hint or ""), **meta)
