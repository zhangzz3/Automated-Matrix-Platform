import { backendBaseUrl } from "@/lib/env"

export const dynamic = "force-dynamic"

// Resolve the backend inside the running frontend, not in build-time rewrites.
// Preserve streaming responses (QR/SSE) and multipart upload bodies.
async function proxy(request: Request): Promise<Response> {
  try {
    const incoming = new URL(request.url)
    const target = new URL(incoming.pathname + incoming.search, backendBaseUrl)
    const headers = new Headers(request.headers)
    for (const name of ["host", "connection", "content-length"]) headers.delete(name)
    const options: Parameters<typeof fetch>[1] & { duplex?: "half" } = {
      method: request.method,
      headers,
      redirect: "manual",
      cache: "no-store",
      signal: request.signal,
    }
    if (request.method !== "GET" && request.method !== "HEAD") {
      options.body = request.body
      options.duplex = "half"
    }
    const upstream = await fetch(target, options)
    const responseHeaders = new Headers(upstream.headers)
    // fetch decodes upstream content; the original wire length/encoding no longer apply.
    for (const name of ["connection", "transfer-encoding", "content-encoding", "content-length"]) {
      responseHeaders.delete(name)
    }
    return new Response(upstream.body, { status: upstream.status, headers: responseHeaders })
  } catch {
    return Response.json(
      { success: false, message: "本地后端暂时无法连接，请等待服务就绪后重试" },
      { status: 503 },
    )
  }
}

export const GET = proxy
export const HEAD = proxy
export const POST = proxy
export const PUT = proxy
export const PATCH = proxy
export const DELETE = proxy
export const OPTIONS = proxy
