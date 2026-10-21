# AGENT.md

## Release SOP

- 每次正式发版必须执行 [正式发版 SOP](docs/正式发版SOP.md)，逐项核对前后端代码、数据库字段、前端菜单、菜单权限、按钮配置及枚举更新，并在正式发布后测试最终产物。
- 发版需保留检查和验收结果；不涉及的项目必须注明原因，不得以源码检查或开发环境正常代替正式版本验证。
- 仅在用户明确要求后打包或正式发布；普通修复不自动打包，不删除用户数据代替数据库升级。

## Repo Hygiene

- GitHub only carries source code, docs, sanitized examples, and build scripts.
- Never commit or push real account data, cookies, browser profiles, fingerprints, proxy/IP pool data, logs, local databases, or other runtime artifacts.
- Do not include raw account identifiers, cookie values, proxy IPs, or local-only paths in commit messages, PR descriptions, screenshots, or copied debug output.

## Local-Only Data

The following are local runtime data and must stay out of GitHub:

- `.env`
- `syn_backend/cookiesFile/`
- `config/cookiesFile/`
- `syn_backend/browser_profiles/`
- `config/browser_profiles/`
- `syn_backend/fingerprints/`
- `syn_backend/data/ip_pool*.json`
- `syn_backend/data/account_stats*.json`
- `syn_backend/data/campaigns.json`
- `syn_backend/data/published_works.json`
- `syn_backend/logs/`
- `logs/`
- `tmp-runtime-data/`
- `data/analytics/`
- `data/crawler_output/`
- `data/videos/`
- `*.db`
- `*.sqlite*`
- `dump.rdb`

## Push Rules

- Before commit or push, run `git status --short`.
- If a runtime or sensitive file appears in Git tracking, remove it from the index with `git rm --cached <path>` and add or fix the ignore rule.
- If an example file is required for documentation or onboarding, create a sanitized template such as `*.example.*` instead of pushing real data.
