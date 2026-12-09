// Run: node --test scripts/test-account-music-overview.cjs
// Exercise the actual component without loading real accounts or music APIs.
const assert = require("node:assert/strict")
const fs = require("node:fs")
const path = require("node:path")
const vm = require("node:vm")
const { test } = require("node:test")
const ts = require("typescript")

const source = fs.readFileSync(path.join(__dirname, "../src/app/publish/components/PlatformConfigs.tsx"), "utf8")
const output = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020, jsx: ts.JsxEmit.ReactJSX },
}).outputText
const exported = {}
const jsx = (type, props) => ({ type, props })
vm.runInNewContext(output, {
  exports: exported,
  require(name) {
    if (name === "react/jsx-runtime") return { jsx, jsxs: jsx }
    return new Proxy({}, { get: (_, key) => key })
  },
})

function nodes(node) {
  if (!node || typeof node !== "object") return []
  if (Array.isArray(node)) return node.flatMap(nodes)
  return [node, ...nodes(node.props?.children)]
}
function text(node) {
  if (node == null || typeof node === "boolean") return ""
  if (Array.isArray(node)) return node.map(text).join("")
  if (typeof node === "object") return text(node.props?.children)
  return String(node)
}
const accounts = [
  { id: "a", platform: "douyin", nickname: "测试账号甲" },
  { id: "b", platform: "douyin", nickname: "测试账号乙" },
  { id: "c", platform: "douyin", nickname: "测试账号丙" },
  { id: "other", platform: "kuaishou", nickname: "非抖音账号" },
]
const music = (name) => ({ music_id: name, music_name: name, music_author: "测试作者", duration: 60, source: "fav" })
function render(settings = {}, ids = ["a", "b", "c", "other"], accountRecords = accounts) {
  const changes = []
  const data = { accounts: ids, platformSettings: { douyin: settings } }
  const tree = exported.DouyinConfig({ data, onChange: (change) => changes.push(change), accountRecords })
  const all = nodes(tree)
  const dialog = all.find((node) => node.type === "DialogContent")
  return { tree, all, dialog, changes, data }
}

test("overview button and dialog show every selected Douyin account and its independent music", () => {
  const settings = { musicAccountId: "b", musicByAccount: { a: music("歌曲甲"), b: music("歌曲乙"), removed: music("旧歌曲") } }
  const before = JSON.stringify(settings)
  const h = render(settings)
  assert.ok(h.all.some((node) => node.type === "Button" && text(node).includes("查看所有账号音乐")))
  const content = text(h.dialog)
  for (const value of ["测试账号甲", "歌曲甲", "测试账号乙", "歌曲乙", "测试账号丙", "未选择音乐", "测试作者"]) assert.ok(content.includes(value), value)
  assert.ok(content.includes("共 3 个账号，已配置 2 个"))
  assert.ok(!content.includes("非抖音账号"))
  assert.ok(!content.includes("旧歌曲"))
  assert.equal(JSON.stringify(settings), before, "Viewing must not change music selections")
  assert.equal(h.changes.length, 0)
  let prevented = false
  h.dialog.props.onInteractOutside({ preventDefault() { prevented = true } })
  assert.ok(prevented, "Outside click must not dismiss the overview")
})

test("legacy single music appears only for its associated account", () => {
  const h = render({ musicAccountId: "b", music: music("兼容歌曲") })
  const content = text(h.dialog)
  assert.equal(content.split("兼容歌曲").length - 1, 1)
  assert.ok(content.includes("已配置 1 个"))
})

test("empty selection and ID-only callers remain supported", () => {
  assert.ok(text(render({}, []).dialog).includes("请先选择抖音账号"))
  const h = render({ musicByAccount: { a: music("歌曲甲") } }, ["a", "b"], [])
  assert.ok(text(h.dialog).includes("歌曲甲"))
  assert.ok(text(h.dialog).includes("未选择音乐"))
})

test("choosing or clearing the current account preserves other accounts' music", () => {
  const h = render({ musicAccountId: "b", musicByAccount: { a: music("歌曲甲"), b: music("歌曲乙") } })
  const picker = h.all.find((node) => typeof node.type === "function" && node.type.name === "DouyinMusicDialog")
  picker.props.onSelect(music("新歌曲乙"))
  assert.equal(h.changes[0].platformSettings.douyin.musicByAccount.a.music_name, "歌曲甲")
  assert.equal(h.changes[0].platformSettings.douyin.musicByAccount.b.music_name, "新歌曲乙")
  picker.props.onSelect(null)
  assert.equal(h.changes[1].platformSettings.douyin.musicByAccount.a.music_name, "歌曲甲")
  assert.equal(h.changes[1].platformSettings.douyin.musicByAccount.b, undefined)
  assert.equal(h.changes[1].platformSettings.douyin.musicMode, "account_recommendation")
  assert.equal(h.changes[1].platformSettings.douyin.music, null)
})

test("current-account card identifies the account and clears only its music", () => {
  const h = render({ musicAccountId: "b", musicByAccount: { a: music("歌曲甲"), b: music("歌曲乙") } })
  assert.ok(text(h.tree).includes("当前账号：测试账号乙"))
  h.all.find((node) => node.type === "Button" && text(node) === "清除当前账号").props.onClick()
  const settings = h.changes[0].platformSettings.douyin
  assert.equal(settings.musicByAccount.a.music_name, "歌曲甲")
  assert.equal(settings.musicByAccount.b, undefined)
})

test("overview row clears the specified account without changing the current account", () => {
  const h = render({ musicAccountId: "b", musicByAccount: { a: music("歌曲甲"), b: music("歌曲乙") } })
  const clear = nodes(h.dialog).find((node) => node.props?.["aria-label"] === "清除 测试账号甲 的音乐")
  clear.props.onClick()
  const settings = h.changes[0].platformSettings.douyin
  assert.equal(settings.musicByAccount.a, undefined)
  assert.equal(settings.musicByAccount.b.music_name, "歌曲乙")
  assert.equal(settings.music.music_name, "歌曲乙")
  assert.equal(settings.musicAccountId, "b")
  assert.equal(settings.musicMode, "account_recommendation")
})

test("legacy music is removed completely and does not reappear after rendering", () => {
  const h = render({ musicAccountId: "b", music: music("兼容歌曲") })
  nodes(h.dialog).find((node) => node.props?.["aria-label"] === "清除 测试账号乙 的音乐").props.onClick()
  const settings = h.changes[0].platformSettings.douyin
  assert.equal(Object.keys(settings.musicByAccount).length, 0)
  assert.equal(settings.music, null)
  assert.equal(settings.musicMode, "none")
  assert.ok(!text(render(settings).dialog).includes("兼容歌曲"))
})

test("clear-all requires its confirmation action and clears cached music without changing other settings", () => {
  const h = render({ musicAccountId: "b", untouched: "keep", music: music("旧兼容音乐"), musicByAccount: { a: music("歌曲甲"), b: music("歌曲乙"), removed: music("未勾选歌曲") } })
  const all = nodes(h.dialog)
  const trigger = all.find((node) => node.type === "Button" && text(node) === "清空全部音乐")
  assert.equal(trigger.props.disabled, false)
  assert.equal(trigger.props.onClick, undefined, "Opening confirmation must not clear music")
  assert.equal(all.find((node) => node.type === "AlertDialogCancel").props.onClick, undefined)
  assert.equal(h.changes.length, 0)
  all.find((node) => node.type === "AlertDialogAction" && text(node) === "确认清空").props.onClick()
  const settings = h.changes[0].platformSettings.douyin
  assert.equal(Object.keys(settings.musicByAccount).length, 0)
  assert.equal(settings.music, null)
  assert.equal(settings.musicMode, "none")
  assert.equal(settings.musicAccountId, "b")
  assert.equal(settings.untouched, "keep")
  const cleared = render(settings)
  assert.ok(text(cleared.tree).includes("已为 0 / 3 个抖音账号选择音乐"))
  assert.equal(nodes(cleared.dialog).find((node) => node.type === "Button" && text(node) === "清空全部音乐").props.disabled, true)
})
