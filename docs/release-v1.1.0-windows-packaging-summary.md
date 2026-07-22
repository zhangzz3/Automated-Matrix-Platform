# v1.1.0 Windows 桌面版改造与验证总结

## 1. 概述

本次工作基于 `release/v1.1.0` 创建 `dev_wh` 分支，目标是完成 Windows 桌面版正式打包、缩减安装包体积、恢复本地 Redis、提升接口响应和桌面启动速度，并完善登录认证、桌面外壳及养号管理交互。最新代码已同步到 `dev` 和 `master` 分支。

最终产物为 NSIS 安装包：

- 产品名称：数智自动化平台
- 出品公司：数智AI
- 应用版本：1.1.0
- 文件版本：1.1.0.1
- 安装包大小：381,923,768 字节（364.23 MiB）
- 安装包位置：`desktop-electron/dist-out/v1/数智自动化平台-1.1.0-setup.exe`
- 生成时间：2026-07-22 10:30:39
- SHA256：`93D53D9585931A3E0D95DD79433963182DCEE2D5FD94E22BCA8A873FAEFD117C`

> `dist-build` 和 `dist-out` 是构建产物目录，默认不会提交到 Git。正式交付前应以最新构建生成的文件和校验值为准。

## 2. 打包体积优化

### 2.1 独立生产运行时

新增 `requirements-runtime.txt`，只保留桌面正式运行需要的 Python 依赖。打包时不再直接复制完整开发虚拟环境，而是通过 `scripts/packaging/prepare_runtime.ps1` 生成隔离运行时：

- Python 本体位于 `resources/synenv/_python`
- 第三方依赖位于 `resources/synenv/Lib/site-packages`
- 排除测试、开发目录、缓存、PDB 和字节码等非运行文件
- 打包前自动验证 `fastapi`、`celery`、`patchright` 和 `redis` 等核心模块

### 2.2 移除重复服务运行时

后端、Playwright Worker 和 Celery Worker 不再分别携带一套 PyInstaller Python 运行时，统一使用共享的嵌入式 Python 环境启动。

打包后的 `resources/services` 重复目录会被移除，Supervisor 根据服务名称启动对应 Python 脚本。

### 2.3 排除运行数据与敏感配置

正式包不会包含：

- `syn_backend/.env`
- Cookie、浏览器档案和指纹
- 日志、备份和调试截图
- SQLite 运行数据库及其临时文件
- Redis 的 `dump.rdb`、AOF、日志和 PDB 文件

用户数据统一写入应用数据目录，而不是作为安装资源发布。

### 2.4 当前主要体积构成

| 组件 | 解压后体积（约） |
| --- | ---: |
| Python 运行时及依赖 | 524 MB |
| 内置 Chromium | 355 MB |
| Electron 与基础文件 | 275 MB |
| 前端 standalone | 44 MB |
| 后端代码 | 28 MB |
| Supervisor | 9 MB |
| 本地 Redis 最小运行时 | 2.43 MB |

后续若继续缩减体积，优先考虑将 Chromium 改为首次使用时下载，以及评估 Playwright/Patchright 两套运行库能否统一。

## 3. 本地 Redis

桌面版已恢复使用本地 Redis：

- 地址：`127.0.0.1:6379`
- 数据库：`0`
- 安装后由 Supervisor 自动启动
- 用户不需要单独安装 Redis

`scripts/packaging/prepare_redis.ps1` 会从构建机器查找 Redis，并只复制以下必要文件：

- `redis-server.exe`
- `redis-cli.exe`
- `EventLog.dll`
- `redis.windows.conf`

完整 Redis 安装目录约 53 MB，其中大部分是调试符号、日志和历史数据；正式包内只保留约 2.43 MB 的最小运行文件。

### 3.1 Redis 兼容性修复

打包测试发现 Redis Server 5.0.14 与 redis-py 8 默认的 RESP3 握手不兼容，日志中会持续出现：

```text
unknown command `HELLO`, with args beginning with: `3`
```

处理方式：

- 将运行时依赖固定为 `redis>=5.0,<6.0`
- 应用 Redis 客户端显式使用 RESP2
- 设置 1 秒连接和读写超时
- 验证码 Redis 操作移到工作线程，避免阻塞 FastAPI 主事件循环

最终运行时使用 redis-py 5.3.1，本地 Redis PING 和 Celery Broker 连接均验证成功。

## 4. 接口性能优化

### 4.1 问题现象

养号管理中的人设列表、概览等接口曾出现约 11～13 秒的响应时间。

排查确认数据量不是原因：

- 人设存储文件约 19.7 KB
- 人设数量为 2 条（测试时）
- JSON 读取平均约 0.34 ms
- 人设规则转换平均约 1.97 ms

### 4.2 根因

1. Redis 协议不兼容导致每次访问都握手失败。
2. 全局验证码组件每 2 秒轮询一次，并在 FastAPI 异步接口中执行同步 Redis I/O。
3. 人设页面一次请求概览、人设、账号、关联和记录 5 个接口。
4. `loadAll` 依赖自身会修改的状态，首次进入页面会重复执行整组请求。
5. Supervisor 过去只检查进程是否存在，端口失效时仍会报告服务正常。

### 4.3 修复内容

- Redis 使用 RESP2 兼容模式
- 验证码 Redis 操作使用 `asyncio.to_thread`
- 验证码轮询间隔由 2 秒调整为 5 秒
- 禁止验证码请求重叠
- 修复人设页面 `loadAll` 依赖，消除首次重复请求
- Supervisor 增加后端和 Playwright Worker 健康检查
- 连续 3 次健康检查失败后自动重启服务
- Supervisor 状态接口区分 `managed`、`unhealthy`、`external` 和 `stopped`

### 4.4 修复后实测

隔离测试后端使用与正式包一致的 Python 运行时和本地 Redis。

| 接口 | 平均耗时 |
| --- | ---: |
| 验证码事件 | 48.2 ms |
| 养号概览 | 37.4 ms |
| 人设列表 | 11.3 ms |
| 账号列表 | 7.7 ms |
| 账号关联 | 15.1 ms |
| 养号记录 | 8.4 ms |

## 5. 养号管理侧边栏修复

### 5.1 原因

原来的侧边栏同时使用完整地址和 `pathname` 判断选中状态。

例如访问：

```text
/account-warmup?section=bindings
```

其 `pathname` 仍为 `/account-warmup`，因此“数据看板”和“账号关联”会同时高亮。

### 5.2 修复结果

侧边栏现在使用互斥匹配：

- `/account-warmup`：数据看板
- `section=personas`：人设管理
- `section=bindings`：账号关联
- `section=operate`：养号操作
- `section=records`：养号记录

选择其他标签后，“数据看板”的选中状态会立即移除。

## 6. 桌面启动速度优化

### 6.1 原始瓶颈

安装版原来会在创建主窗口前同步等待 Redis、Supervisor、后端、Playwright Worker、Celery Worker 和前端全部就绪。实测 Electron 内部从开始启动到主窗口可用约 35.5 秒，主要耗时包括：

- Windows CIM/PowerShell 同步扫描历史进程
- Supervisor 中 Redis 和服务之间的固定等待
- Python 后端及 Worker 的冷启动模块导入
- Electron 主进程等待全部后台服务完成

### 6.2 优化内容

- 优先启动轻量的 Next.js 前端并立即创建主窗口
- Redis、Supervisor 和 Python 服务改为后台预热，不再阻塞登录页
- 仅在受管端口被占用时执行昂贵的历史进程扫描
- Redis 固定等待改为 50 ms 间隔的端口就绪检测
- 后端优先启动，再依次启动 Playwright Worker 和 Celery Worker
- 避免后端与 Worker 冷启动时并行争抢 Windows 磁盘 I/O
- Supervisor 服务状态轮询间隔由 1.5 秒缩短为 750 ms

### 6.3 实测结果

| 指标 | 优化前 | 优化后 |
| --- | ---: | ---: |
| Electron 内部启动到主窗口可用 | 约 35.5 秒 | 约 2.56 秒 |
| 启动进程到主窗口可用 | — | 约 5.35 秒 |
| 首次冷启动后端可用 | 阻塞主界面 | 约 30～40 秒，后台完成 |

主界面现在会先显示；首次打开依赖后端的功能时，如果后台仍在预热，可能需要短暂等待。

## 7. 桌面外壳与登录认证

### 7.1 外壳精简

桌面外壳已移除：

- 顶部地址/搜索栏
- 左侧会话栏
- “新建会话”入口

业务 WebView 现在占满整个窗口。内部标签和地址状态仍保留为隐藏宿主，避免影响已有 WebView 管理逻辑。

### 7.2 系统设置显示规则

- 登录页默认不显示系统设置
- 登录成功后在左下角显示独立的系统设置按钮
- 退出登录、Token 失效或认证过期后立即隐藏按钮并关闭设置面板
- WebView 通过预加载桥向 Electron 外壳同步认证状态
- 重启服务、停止服务、数据清理、系统自检、日志导出及退出登录等原有设置功能未改动

## 8. 素材编辑 AI 功能暂时隐藏

素材编辑页面通过统一开关 `SHOW_MATERIAL_AI_FEATURES = false` 暂时隐藏以下内容：

- `AI Ready` 状态
- 标题 `AI 生成`
- 标签 `AI 推荐`
- AI 封面参考图上传
- AI 封面 Prompt、生成状态、预览和生成按钮

AI 请求、任务轮询和封面生成实现仍保留在源代码中，后续只需重新启用开关即可恢复界面。

## 9. 构建流程

正式构建入口：

```bat
scripts\packaging\build-package.bat
```

非交互构建可设置：

```powershell
$env:SYNAPSE_AUTO_YES = "1"
$env:SYNAPSE_PACKAGE_TYPE = "2"
$env:ELECTRON_MIRROR = "https://npmmirror.com/mirrors/electron/"
cmd /c scripts\packaging\build-package.bat
```

主要阶段：

1. 清理发布工作区中的运行数据。
2. 生成隔离 Python 运行时。
3. 准备最小本地 Redis。
4. 检查 Supervisor 和 Chromium。
5. 构建 Next.js standalone 前端。
6. 生成 Electron `win-unpacked`。
7. 使用 NSIS 或 Inno Setup 生成安装程序。

### 9.1 打包耗时说明

正式打包较慢主要不是代码编译，而是以下 I/O 和压缩阶段：

- 隔离 Python 运行时约 1.9 万个小文件的复制、依赖安装和杀毒扫描
- Chromium、Electron、后端及前端资源的重复整理
- Electron Builder 先生成 `win-unpacked`，再生成安装程序
- NSIS 使用最高压缩等级处理约 1 GB 的解压资源

构建机器未安装 Inno Setup 时，脚本会自动回退到 NSIS。

## 10. 验证清单

本次已完成：

- Python 文件语法检查
- Redis RESP2 PING
- Celery Broker 连接
- Next.js 生产构建（50 个页面/路由）
- Electron Windows x64 构建
- NSIS 安装包生成
- 打包后嵌入式 Python 核心依赖导入
- 打包后本地 Redis 启动与 PING
- 桌面程序启动烟雾测试
- `.env` 未进入安装包
- 重复 `resources/services` 未进入安装包
- 公司元数据为“数智AI”
- 主窗口非阻塞启动实测
- 登录前后系统设置入口状态同步
- 安装包内无可见顶部栏和侧边栏
- 素材编辑 AI 功能开关关闭
- 正式安装包 SHA256 校验

## 11. 后续建议

1. 为隔离 Python 运行时增加依赖哈希缓存，依赖未变化时直接复用，可节省约 5 分钟。
2. 避免正式脚本先执行 `--dir`、随后又执行完整 Electron Builder，减少重复复制和压缩。
3. 日常测试采用普通压缩，发布版再使用最大压缩。
4. Chromium 改为按需下载，可显著降低安装包体积。
5. 将养号工作区接口进一步合并或按标签页懒加载，降低接口数量。
6. 将运行日志从安装目录统一迁移到用户数据目录，提升权限兼容性。
