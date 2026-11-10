import { NextRequest, NextResponse } from "next/server"

import {
  defaultLoginLineId,
  getLoginLine,
  publicLoginLines,
  type LoginLine,
} from "@/lib/login-lines"
import { encryptSm4Password } from "@/lib/sm4-password"

const AUTOMATION_ACCOUNT_PLAT_TYPE = 0
const WINDOWS_PLATFORM = 1
const REQUEST_TIMEOUT_MS = 12_000

type JsonRecord = Record<string, unknown>

function ok(payload: unknown, status = 200) {
  return NextResponse.json(payload as JsonRecord, { status })
}

function serviceUnavailable(detail: string) {
  return ok({ code: 500, msg: `登录服务连接失败：${detail}`, data: null }, 502)
}

function describeFetchError(error: unknown) {
  if (!(error instanceof Error)) return "未知错误"
  const cause = (error as Error & { cause?: { code?: string } }).cause
  const code = cause?.code || (error as Error & { code?: string }).code
  return code ? `${error.message} (${code})` : error.message
}

async function postJson(url: string, body: JsonRecord, timeoutMs = REQUEST_TIMEOUT_MS) {
  const response = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json", Accept: "application/json" },
    body: JSON.stringify(body),
    cache: "no-store",
    signal: AbortSignal.timeout(timeoutMs),
  })
  const text = await response.text()
  let data: unknown = null
  try {
    data = text ? JSON.parse(text) : null
  } catch {
    data = { code: response.ok ? 0 : response.status, msg: text || response.statusText, data: null }
  }
  return { response, data }
}

function upstreamError(data: unknown, fallback: string) {
  const record = (data && typeof data === "object" ? data : {}) as JsonRecord
  return {
    code: Number(record.code ?? -1),
    msg: String(record.msg || record.message || fallback),
  }
}

async function loginLegacy(line: LoginLine, payload: JsonRecord, account: string, password: string) {
  const body: JsonRecord = {
    ...payload,
    account,
    password,
    platType: AUTOMATION_ACCOUNT_PLAT_TYPE,
    platform: WINDOWS_PLATFORM,
  }
  delete body.line
  try {
    const { response, data } = await postJson(`${line.base}/login`, body)
    return ok(data, response.status)
  } catch (error) {
    return serviceUnavailable(describeFetchError(error))
  }
}

async function loginSaToken(line: LoginLine, account: string, password: string) {
  try {
    const { data } = await postJson(`${line.base}/login`, {
      account,
      password: encryptSm4Password(password),
    })
    const record = (data && typeof data === "object" ? data : {}) as JsonRecord
    const token = String(((record.data as JsonRecord | null)?.token as string) || "").trim()
    if (Number(record.code) === 0 && record.ok !== false && token) {
      return ok({ code: 0, msg: String(record.msg || "操作成功"), data: { token } })
    }
    const failure = upstreamError(data, "登录失败")
    return ok({ code: Number.isFinite(failure.code) && failure.code !== 0 ? failure.code : 30001, msg: failure.msg, data: null })
  } catch (error) {
    return serviceUnavailable(describeFetchError(error))
  }
}

function tokenStatusMessage(status: string) {
  switch (String(status || "").toUpperCase()) {
    case "EXPIRED":
      return "登录已过期，请重新登录"
    case "REVOKED":
      return "登录已失效（已登出或被踢下线），请重新登录"
    case "INVALID_FORMAT":
      return "登录凭证格式无效，请重新登录"
    case "INVALID":
      return "登录凭证无效，请重新登录"
    default:
      return "登录已失效，请重新登录"
  }
}

async function checkLegacy(line: LoginLine, token: string) {
  try {
    const { response, data } = await postJson(`${line.base}/checkToken`, { token })
    return ok(data, response.status)
  } catch (error) {
    return serviceUnavailable(describeFetchError(error))
  }
}

async function checkSaToken(line: LoginLine, token: string) {
  try {
    const { data } = await postJson(`${line.base}/token/check`, { token })
    const record = (data && typeof data === "object" ? data : {}) as JsonRecord
    if (Number(record.code) !== 0) {
      const failure = upstreamError(data, "登录状态校验失败")
      return ok({ code: 401, msg: failure.msg, data: null })
    }
    const result = (record.data && typeof record.data === "object" ? record.data : {}) as JsonRecord
    if (result.valid === true) {
      return ok({ code: 0, msg: "操作成功", data: { token } })
    }
    return ok({ code: 401, msg: tokenStatusMessage(String(result.status || "")), data: null })
  } catch (error) {
    return serviceUnavailable(describeFetchError(error))
  }
}

export async function GET(
  _request: NextRequest,
  context: { params: Promise<{ action: string }> },
) {
  const { action } = await context.params
  if (action !== "lines") {
    return ok({ code: 404, msg: "接口不存在", data: null }, 404)
  }
  return ok({
    code: 0,
    msg: "操作成功",
    data: {
      lines: publicLoginLines(),
      default: defaultLoginLineId(),
    },
  })
}

export async function POST(
  request: NextRequest,
  context: { params: Promise<{ action: string }> },
) {
  const { action } = await context.params
  if (action !== "login" && action !== "checkToken") {
    return ok({ code: 404, msg: "接口不存在", data: null }, 404)
  }

  let payload: JsonRecord
  try {
    const raw = await request.json()
    if (!raw || typeof raw !== "object" || Array.isArray(raw)) throw new Error("invalid payload")
    payload = raw as JsonRecord
  } catch {
    return ok({ code: 400, msg: "请求参数错误", data: null }, 400)
  }

  const line = getLoginLine(String(payload.line || defaultLoginLineId()))
  if (!line) {
    return ok({ code: 404, msg: "登录线路不存在或未配置", data: null }, 404)
  }

  if (action === "login") {
    const account = String(payload.account || "").trim()
    const password = String(payload.password || "")
    if (!account || !password) {
      return ok({ code: 400, msg: "请输入账号和密码", data: null }, 400)
    }
    return line.protocol === "sa-token"
      ? loginSaToken(line, account, password)
      : loginLegacy(line, payload, account, password)
  }

  const token = String(payload.token || "").trim()
  if (!token) {
    return ok({ code: 400, msg: "缺少登录凭证", data: null }, 400)
  }
  return line.protocol === "sa-token" ? checkSaToken(line, token) : checkLegacy(line, token)
}
