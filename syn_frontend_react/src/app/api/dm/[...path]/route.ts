import { NextRequest, NextResponse } from "next/server"

import { backendBaseUrl } from "@/lib/env"

async function proxy(request: NextRequest, context: { params: Promise<{ path?: string[] }> }) {
  try {
    const params = await context.params
    const path = (params.path || []).join("/")
    const query = request.nextUrl.searchParams.toString()
    const configuredDmBackend = process.env.NODE_ENV === "development"
      ? process.env.SYN_DM_BACKEND_URL?.trim().replace(/\/+$/, "")
      : undefined
    const target = `${configuredDmBackend || backendBaseUrl}/api/v1/dm/${path}${query ? `?${query}` : ""}`
    const method = request.method.toUpperCase()
    const body = method === "GET" || method === "HEAD" ? undefined : await request.text()

    const response = await fetch(target, {
      method,
      headers: {
        "Content-Type": request.headers.get("Content-Type") || "application/json",
      },
      body,
      cache: "no-store",
    })
    const payload = await response.json().catch(() => ({}))
    return NextResponse.json(payload, { status: response.status })
  } catch (error) {
    return NextResponse.json(
      { success: false, message: error instanceof Error ? error.message : String(error) },
      { status: 500 },
    )
  }
}

export const GET = proxy
export const POST = proxy
export const PATCH = proxy
export const DELETE = proxy
