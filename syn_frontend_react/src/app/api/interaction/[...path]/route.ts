import { NextRequest } from "next/server"

async function proxy(request: NextRequest, context: { params: Promise<{ path?: string[] }> }) {
  const { path = [] } = await context.params
  const backendBaseUrl = process.env.BACKEND_URL || process.env.NEXT_PUBLIC_BACKEND_URL || "http://127.0.0.1:8000"
  const query = request.nextUrl.search
  const target = `${backendBaseUrl}/api/v1/interaction/${path.join("/")}${query}`
  const headers = new Headers(request.headers)
  headers.delete("host")
  const init: Parameters<typeof fetch>[1] = {
    method: request.method,
    headers,
    cache: "no-store",
  }
  if (!["GET", "HEAD"].includes(request.method)) init.body = await request.arrayBuffer()
  try {
    const response = await fetch(target, init)
    return new Response(response.body, { status: response.status, headers: response.headers })
  } catch (error) {
    return Response.json({ success: false, detail: `互动服务不可用: ${String(error)}` }, { status: 502 })
  }
}

export const GET = proxy
export const POST = proxy
export const PUT = proxy
export const PATCH = proxy
