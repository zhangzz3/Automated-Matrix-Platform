import { NextRequest, NextResponse } from "next/server"

const DEFAULT_USER_ACCOUNT_API_BASE = "https://erp.zzhglm.cn/prod-api/auto/autoUserAccount"
const AUTOMATION_ACCOUNT_PLAT_TYPE = 0
const WINDOWS_PLATFORM = 1

function getUserAccountApiBase() {
  const raw =
    process.env.USER_ACCOUNT_API_BASE ||
    process.env.NEXT_PUBLIC_USER_ACCOUNT_API_BASE ||
    DEFAULT_USER_ACCOUNT_API_BASE
  return raw.trim().replace(/\/+$/, "")
}

function isAllowedAction(action: string) {
  return action === "login" || action === "checkToken"
}

export async function POST(request: NextRequest, context: { params: Promise<{ action: string }> }) {
  const { action } = await context.params
  if (!isAllowedAction(action)) {
    return NextResponse.json({ code: 404, msg: "接口不存在", data: null }, { status: 404 })
  }

  let payload: Record<string, unknown>
  try {
    const rawPayload = await request.json()
    if (!rawPayload || typeof rawPayload !== "object" || Array.isArray(rawPayload)) {
      throw new Error("invalid payload")
    }
    payload = {
      ...(rawPayload as Record<string, unknown>),
      platType: AUTOMATION_ACCOUNT_PLAT_TYPE,
      platform: WINDOWS_PLATFORM,
    }
  } catch {
    return NextResponse.json({ code: 400, msg: "请求参数错误", data: null }, { status: 400 })
  }

  try {
    const response = await fetch(`${getUserAccountApiBase()}/${action}`, {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "application/json" },
      body: JSON.stringify(payload),
      cache: "no-store",
    })
    const text = await response.text()
    let data: unknown
    try {
      data = text ? JSON.parse(text) : null
    } catch {
      data = { code: response.ok ? 0 : response.status, msg: text || response.statusText, data: null }
    }
    return NextResponse.json(data, { status: response.status })
  } catch (error) {
    const message = error instanceof Error ? error.message : "登录服务连接失败"
    return NextResponse.json({ code: 500, msg: `登录服务连接失败：${message}`, data: null }, { status: 502 })
  }
}
