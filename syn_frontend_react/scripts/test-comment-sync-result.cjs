// Run with: node scripts/test-comment-sync-result.cjs
const assert = require("node:assert/strict")
const fs = require("node:fs")
const path = require("node:path")
const vm = require("node:vm")
const { test } = require("node:test")
const ts = require("typescript")

const source = fs.readFileSync(path.join(__dirname, "../src/lib/comment-sync-result.ts"), "utf8")
const output = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 },
}).outputText
const exportsObject = {}
vm.runInNewContext(output, { exports: exportsObject })
const { commentSyncFeedback } = exportsObject

test("successful sync with zero comments is not a failure", () => {
  const result = commentSyncFeedback({ synced_count: 0, sync_status: "success", success_count: 1 })
  assert.equal(result.title, "同步完成")
  assert.equal(result.variant, "default")
})

test("partial failure is never shown as completed", () => {
  const result = commentSyncFeedback({
    synced_count: 3, sync_status: "partial", success_count: 1, failed_count: 1,
    error_summary: "test account unavailable",
  })
  assert.equal(result.title, "部分同步失败")
  assert.equal(result.variant, "destructive")
  assert.match(result.description, /test account unavailable/)
})

test("all failed sync is shown as failure", () => {
  const result = commentSyncFeedback({ synced_count: 0, sync_status: "failed", success_count: 0, failed_count: 2 })
  assert.equal(result.title, "同步失败")
  assert.equal(result.variant, "destructive")
})

test("legacy backend errors are displayed without new status fields", () => {
  const result = commentSyncFeedback({
    synced_count: 2, accounts: [{}], errors: [{ account_id: "test-account", error: "test sync error" }],
  })
  assert.equal(result.title, "部分同步失败")
  assert.match(result.description, /test sync error/)
})

test("legacy backend all-account failure is not mistaken for empty comments", () => {
  const result = commentSyncFeedback({
    synced_count: 0, account_count: 1, accounts: [], errors: [{ account_id: "test-account", error: "test sync error" }],
  })
  assert.equal(result.title, "同步失败")
  assert.equal(result.variant, "destructive")
})

test("no-video message from single-account sync stays visible", () => {
  const result = commentSyncFeedback({ synced_count: 0, message: "No local videos found" })
  assert.match(result.description, /No local videos found/)
})
