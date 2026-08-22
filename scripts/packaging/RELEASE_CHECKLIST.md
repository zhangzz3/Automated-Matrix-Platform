# 数智自动化平台固定打包清单

本文件是安装包的固定交付标准。机器可执行清单位于同目录的
`release-manifest.json`，`audit-release.ps1` 会在构建目录和安装包载荷中逐项检查。
任何必需项缺失或发现本机数据，构建必须失败，不允许交付。

## 一、必须打包

1. 桌面程序
   - Electron 主程序、`app.asar`、Preload 和窗口管理逻辑。
2. 前端
   - Next.js standalone `server.js`、`.next/static`、`public` 平台图标和公共资源。
3. Python 运行时
   - 独立 Python、FastAPI、Uvicorn、Celery、Playwright、Patchright 及项目依赖。
4. 后端核心与 API
   - 账号、Cookie、素材、仪表盘、系统设置、发布、任务、人工处理、养号、数据采集、IP 池 API。
5. 数据库结构与迁移脚本
   - 只打包建表和迁移代码，不打包任何实际数据库文件。
6. 任务队列与发布调度
   - Redis 状态、Celery 任务、并发控制、计划任务、发布历史和任务清理逻辑。
7. 平台发布模块
   - 抖音、小红书、快手、视频号、B站、TikTok 的 platform 和 uploader 实现。
8. 养号与数据采集
   - 视频浏览、点赞/收藏/关注/评论流程、账号采集、数据回传、Playwright Worker。
9. Cookie、稳定指纹和账号隔离代码
   - Cookie 管理、登录校验、指纹策略、浏览器 profile 管理、账号级上下文工厂。
10. 代理 IP、VMess 和 Xray
    - IP 池服务、账号绑定、VMess 适配服务、Xray、geoip、geosite、Wintun。
11. 本地运行组件
    - 根资源 Redis、后端实际启动路径中的 Redis、Supervisor、Chromium、FFmpeg、7-Zip。
12. 默认配置
    - 可公开的默认配置和示例配置，不包含密钥或本机配置。

## 二、绝对不能打包

- 账号列表、账号快照、用户昵称和账号标识。
- Cookie 文件、Cookie 数据库和浏览器登录状态。
- SQLite/MySQL 导出、Redis `dump.rdb`、AOF 和任务历史。
- 浏览器 profile、指纹结果和账号级浏览器数据。
- IP 池实际节点、账号代理绑定、VMess/Xray 动态适配配置。
- 素材、上传文件、视频、图片、封面和截图。
- 日志、调试截图、备份、缓存和测试数据。
- `.env`、API Key、Hermes 私有配置及其他密钥。
- 本机运行生成的 `data`、`cookiesFile`、`fingerprints`、`xray_adapters` 等目录。

## 三、每次打包必须通过

1. 前端生产构建成功并生成 standalone。
2. `win-unpacked` 必须通过 `audit-release.ps1`。
3. 最终安装包必须被解压后再次通过同一份清单审计。
4. 必需文件必须非空，关键代码标记必须存在。
5. 使用独立安装目录、独立 `APPDATA` 和空数据目录完成首次启动验证。
6. 前端返回 HTTP 200，后端 `/health` 正常，Playwright Worker 正常，Celery ready。
7. 新安装账号、Cookie、IP 池、素材和发布任务数量必须为 0。
8. 记录最终安装包大小和 SHA-256。
9. 删除中间构建目录，只保留 `dist-out/v<构建号>` 的交付文件。
10. 复核原系统数据目录和正式服务未被修改。
11. 固定保持 `appId=com.synapse.automation`、产品名 `数智自动化平台`，保证重装后仍识别同一个用户数据目录。
12. 固定保持 `deleteAppDataOnUninstall=false`，卸载程序不得删除 `%APPDATA%\数智自动化平台`。

## 四、本地数据保留规则

- 正式安装版的运行数据固定保存在 `%APPDATA%\数智自动化平台\data`，不保存在安装目录。
- 账号、Cookie、数据库、浏览器 profile、稳定指纹、IP 池绑定、素材和任务记录均应从该目录读取。
- 删除或覆盖程序安装目录不会删除上述数据；安装同一 `appId` 和产品名的新版本后会继续复用。
- 用户主动删除 `%APPDATA%\数智自动化平台`、使用清理软件清除此目录，或 Windows 用户账户发生变化时，数据无法自动恢复。
- 卸载器必须默认保留数据；用户选择删除数据时必须二次确认，并在卸载前关闭主程序、Supervisor、Redis、Playwright Worker 和 Celery 等后台进程。
- 对外安装包不得包含开发者本机的该目录内容；打包审计仍必须拒绝所有本机数据。

## 五、固定入口

正式打包统一运行：

```bat
scripts\packaging\build-package.bat
```

禁止绕过最终审计直接发送 `dist-build`、`win-unpacked` 或临时候选目录中的 EXE。
对外只发送通过审计后位于 `desktop-electron\dist-out\v<构建号>` 的安装程序。
