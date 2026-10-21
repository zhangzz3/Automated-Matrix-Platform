// Run with: node --test scripts/test-model-settings.cjs
const assert = require("node:assert/strict")
const fs = require("node:fs")
const path = require("node:path")
const vm = require("node:vm")
const { test } = require("node:test")
const ts = require("typescript")

function loadSource(relativePath, globals = {}, modules = {}, extra = "") {
  const source = fs.readFileSync(path.join(__dirname, "../src", relativePath), "utf8")
  const output = ts.transpileModule(source, {
    compilerOptions: {
      module: ts.ModuleKind.CommonJS,
      target: ts.ScriptTarget.ES2020,
      jsx: ts.JsxEmit.ReactJSX,
    },
  }).outputText
  const exports = {}
  vm.runInNewContext(output + extra, {
    exports, console, Response, URL, ...globals,
    require(name) {
      if (modules[name]) return modules[name]
      // UI primitives are rendered as inspectable nodes, not browser widgets.
      return new Proxy({}, { get: (_, key) => key })
    },
  })
  return exports
}

const jsonResponse = (data, status = 200) => new Response(JSON.stringify(data), {
  status, headers: { "Content-Type": "application/json" },
})

function storage(initial = {}) {
  const data = new Map(Object.entries(initial))
  return {
    getItem: (key) => data.get(key) ?? null,
    setItem: (key, value) => data.set(key, value),
    removeItem: (key) => data.delete(key),
  }
}

function authHarness(checkToken, businessResponse) {
  const events = []
  const calls = []
  const localStorage = storage({ "shuzhi:user-auth": JSON.stringify({ token: "test-system-token" }) })
  const window = {
    localStorage, sessionStorage: storage(), location: { origin: "http://localhost:3000" },
    dispatchEvent: (event) => events.push(event),
    fetch: async (url) => {
      calls.push(url)
      return url === "/api/user-account/checkToken" ? checkToken() : businessResponse()
    },
  }
  const loaded = loadSource("components/auth/auth-gate.tsx", {
    window, CustomEvent: class { constructor(type, init) { this.type = type; this.detail = init.detail } },
  }, {}, "\nexports.installInterceptor = installAuthFetchInterceptor;")
  loaded.installInterceptor()
  return { window, localStorage, events, calls }
}

const validToken = () => jsonResponse({ code: 0, data: { token: "test-system-token" } })

for (const status of [401, 403]) {
  test(`provider HTTP ${status} does not clear a valid system login`, async () => {
    const h = authHarness(validToken, () => jsonResponse({ detail: "Test provider rejected the API key" }, status))
    const response = await h.window.fetch("http://127.0.0.1:7000/api/v1/ai/test-connection")
    assert.equal(response.status, status)
    assert.match((await response.json()).detail, /provider/)
    assert.ok(h.localStorage.getItem("shuzhi:user-auth"))
    assert.equal(h.events.length, 0)
    assert.equal(h.calls.filter((url) => url === "/api/user-account/checkToken").length, 2)
  })
}

test("an ambiguous business JSON auth code is also rechecked before logout", async () => {
  const h = authHarness(validToken, () => jsonResponse({ code: 403, message: "Test provider permission error" }))
  await h.window.fetch("/api/v1/ai/test-connection")
  assert.equal(h.events.length, 0)
  assert.ok(h.localStorage.getItem("shuzhi:user-auth"))
})

test("genuine token expiration after a cached preflight still clears login", async () => {
  let checks = 0
  const h = authHarness(() => ++checks === 1 ? validToken() : jsonResponse({ code: 900014, msg: "Test token expired" }),
    () => jsonResponse({ detail: "Test unauthorized response" }, 401))
  await h.window.fetch("/api/v1/ai/test-connection")
  assert.equal(checks, 2)
  assert.equal(h.localStorage.getItem("shuzhi:user-auth"), null)
  assert.equal(h.events.length, 1)
  assert.equal(h.events[0].detail.reason, "Test token expired")
})

test("a genuinely invalid preflight blocks the business request", async () => {
  const h = authHarness(() => jsonResponse({ code: 900014, msg: "Test token expired" }), validToken)
  const response = await h.window.fetch("/api/v1/ai/test-connection")
  assert.equal(response.status, 401)
  assert.equal(h.calls.length, 1)
  assert.equal(h.events.length, 1)
})

test("temporary login-service outage after a provider failure retains login", async () => {
  let checks = 0
  const h = authHarness(() => ++checks === 1 ? validToken() : jsonResponse({ msg: "登录服务连接失败：test outage" }, 502),
    () => jsonResponse({ detail: "Test provider key invalid" }, 401))
  await h.window.fetch("/api/v1/ai/test-connection")
  assert.equal(h.events.length, 0)
  assert.ok(h.localStorage.getItem("shuzhi:user-auth"))
})

test("successful business calls retain the existing token-check cache", async () => {
  const h = authHarness(validToken, () => jsonResponse({ connected: true }))
  await h.window.fetch("/api/v1/ai/test-connection")
  await h.window.fetch("/api/v1/ai/test-connection")
  assert.equal(h.calls.filter((url) => url === "/api/user-account/checkToken").length, 1)
  assert.equal(h.events.length, 0)
})

test("concurrent provider failures share one forced system-token check", async () => {
  let checks = 0
  let releaseCheck
  const checkStarted = new Promise((resolveStarted) => {
    releaseCheck = { resolveStarted }
  })
  const h = authHarness(async () => {
    checks++
    if (checks > 1) {
      releaseCheck.resolveStarted()
      await new Promise((resolve) => { releaseCheck.finish = resolve })
    }
    return validToken()
  }, () => jsonResponse({ detail: "Test provider forbidden" }, 403))
  const first = h.window.fetch("/api/v1/ai/test-connection")
  const second = h.window.fetch("/api/v1/ai/test-connection")
  await checkStarted
  await new Promise((resolve) => setImmediate(resolve))
  assert.equal(checks, 2)
  releaseCheck.finish()
  await Promise.all([first, second])
  assert.equal(h.events.length, 0)
  assert.ok(h.localStorage.getItem("shuzhi:user-auth"))
})

test("missing system credentials still block requests without contacting any provider", async () => {
  const h = authHarness(validToken, validToken)
  h.localStorage.removeItem("shuzhi:user-auth")
  const response = await h.window.fetch("/api/v1/ai/test-connection")
  assert.equal(response.status, 401)
  assert.equal(h.calls.length, 0)
  assert.equal(h.events.length, 1)
})

function sameDeps(a, b) {
  return a && b && a.length === b.length && a.every((value, i) => Object.is(value, b[i]))
}

// Exercise the actual component handlers/effect dependencies with a small hook
// runner. All network calls are fixtures; no saved keys or live providers used.
function cardHarness({ saved = null, testStatus = 200 } = {}) {
  const hooks = []
  const effects = []
  const requests = []
  const toasts = []
  let index = 0
  let dirty = true
  let tree
  const makeProviders = () => [
    { value: "siliconflow", label: "SiliconFlow" },
    { value: "openai_compatible", label: "OpenAI Compatible" },
  ]
  const props = { serviceType: "comment_reply_text", title: "Test AI", description: "test", providerOptions: makeProviders() }
  const react = {
    useState(initial) {
      const slot = index++
      if (!hooks[slot]) hooks[slot] = { value: typeof initial === "function" ? initial() : initial }
      return [hooks[slot].value, (next) => {
        const value = typeof next === "function" ? next(hooks[slot].value) : next
        if (!Object.is(value, hooks[slot].value)) { hooks[slot].value = value; dirty = true }
      }]
    },
    useCallback(fn, deps) {
      const slot = index++
      if (!hooks[slot] || !sameDeps(hooks[slot].deps, deps)) hooks[slot] = { value: fn, deps }
      return hooks[slot].value
    },
    useEffect(fn, deps) {
      const slot = index++
      if (!hooks[slot] || !sameDeps(hooks[slot].deps, deps)) { hooks[slot] = { deps }; effects.push(fn) }
    },
  }
  const toast = (value) => {
    toasts.push(value)
    // SettingsPage subscribes to useToast and creates a fresh options array.
    props.providerOptions = makeProviders()
    dirty = true
  }
  const jsx = (type, props) => ({ type, props })
  const loaded = loadSource("components/settings/ai-service-provider-card.tsx", {
    fetch: async (url, init = {}) => {
      requests.push({ url, method: init.method || "GET", body: init.body && JSON.parse(init.body) })
      if (url === "/test") return jsonResponse(testStatus === 200 ? { connected: true, message: "Test connected" } : { detail: "Test key invalid" }, testStatus)
      if (init.method === "POST") { saved = JSON.parse(init.body); return jsonResponse({ status: "success" }) }
      if (init.method === "DELETE") { saved = null; return jsonResponse({ status: "success" }) }
      return jsonResponse({ data: saved })
    },
  }, {
    react, "react/jsx-runtime": { jsx, jsxs: jsx },
    "@/components/ui/use-toast": { useToast: () => ({ toast }) },
    "@/lib/env": { API_ENDPOINTS: { aiModelConfigs: "/configs", aiTestConnection: "/test" } },
    "@/lib/utils": { cn: (...values) => values.join(" ") },
  })

  function nodes(node) {
    if (!node || typeof node !== "object") return []
    if (Array.isArray(node)) return node.flatMap(nodes)
    return [node, ...nodes(node.props?.children)]
  }
  return {
    requests, toasts,
    async flush() {
      for (let turns = 0; turns < 20; turns++) {
        await new Promise((resolve) => setImmediate(resolve))
        if (!dirty && effects.length === 0) return
        if (dirty) { dirty = false; index = 0; tree = loaded.AIServiceProviderCard(props) }
        while (effects.length) effects.shift()()
      }
      throw new Error("Component hydration did not settle")
    },
    field(suffix) { return nodes(tree).find((node) => node.props?.id === `comment_reply_text-${suffix}`) },
    selectProvider(value) { nodes(tree).find((node) => node.props?.onValueChange).props.onValueChange(value) },
    click(label) {
      const button = nodes(tree).find((node) => node.type === "Button" &&
        [].concat(node.props.children).includes(label))
      assert.ok(button, `Missing button ${label}`)
      button.props.onClick()
    },
    parentRerender() { props.providerOptions = makeProviders(); dirty = true },
  }
}

async function fillCard(h) {
  await h.flush()
  h.selectProvider("openai_compatible")
  for (const [suffix, value] of [["model", "test-model"], ["base-url", "https://provider.example/v1"], ["api-key", "test-only-key"]]) {
    h.field(suffix).props.onChange({ target: { value } })
  }
  await h.flush()
}

for (const status of [200, 401, 403]) {
  test(`connection test HTTP ${status} and toast rerender preserve unsaved inputs`, async () => {
    const h = cardHarness({ testStatus: status })
    await fillCard(h)
    h.click("测试连接")
    await h.flush()
    assert.equal(h.field("model").props.value, "test-model")
    assert.equal(h.field("base-url").props.value, "https://provider.example/v1")
    assert.equal(h.field("api-key").props.value, "test-only-key")
    assert.equal(h.requests.filter((r) => r.method === "GET").length, 1)
    assert.equal(h.requests.filter((r) => r.method !== "GET").length, 1)
    assert.equal(h.requests.at(-1).url, "/test")
    assert.equal(h.toasts.length, 1)
  })
}

test("equivalent provider option arrays do not reload an edited saved configuration", async () => {
  const h = cardHarness({ saved: { provider: "siliconflow", model_name: "old-model", api_key: "old-test-key" } })
  await fillCard(h)
  h.parentRerender()
  await h.flush()
  assert.equal(h.field("model").props.value, "test-model")
  assert.equal(h.requests.length, 1)
})

test("explicit save persists edited fields and refresh reloads them", async () => {
  const h = cardHarness()
  await fillCard(h)
  h.click("保存配置")
  await h.flush()
  const save = h.requests.find((r) => r.method === "POST")
  assert.equal(save.body.model_name, "test-model")
  assert.equal(save.body.provider, "openai_compatible")
  h.field("model").props.onChange({ target: { value: "unsaved-change" } })
  await h.flush()
  h.click("刷新")
  await h.flush()
  assert.equal(h.field("model").props.value, "test-model")
})

test("explicit clear still removes the saved form", async () => {
  const h = cardHarness({ saved: { provider: "openai_compatible", model_name: "test-model", api_key: "test-only-key" } })
  await h.flush()
  h.click("清除")
  await h.flush()
  assert.equal(h.field("model").props.value, "")
  assert.equal(h.field("api-key").props.value, "")
  assert.equal(h.requests.filter((request) => request.method === "DELETE").length, 1)
})
