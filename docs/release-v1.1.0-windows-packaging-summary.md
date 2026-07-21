# v1.1.0 Windows 桌面版改造与验证总结

## 1. 概述

本次工作基于 `release/v1.1.0` 创建 `dev_wh` 分支，目标是完成 Windows 桌面版正式打包、缩减安装包体积、恢复本地 Redis、提升接口响应速度，并修复养号管理侧边栏的选中状态。

最终产物为 NSIS 安装包：

- 产品名称：数智自动化平台
- 出品公司：数智AI
- 应用版本：1.1.0
- 文件版本：1.1.0.1
- 安装包大小：约 364.3 MB
- 安装包位置：`desktop-electron/dist-build/数智自动化平台-1.1.0-setup.exe`

> `dist-build` 是构建产物目录，默认不会提交到 Git。正式交付前应以最新构建生成的文件和校验值为准。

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

## 6. 构建流程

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

## 7. 验证清单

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

## 8. 后续建议

1. 为隔离 Python 运行时增加依赖哈希缓存，依赖未变化时直接复用，可节省约 5 分钟。
2. 避免正式脚本先执行 `--dir`、随后又执行完整 Electron Builder，减少重复复制和压缩。
3. 日常测试采用普通压缩，发布版再使用最大压缩。
4. Chromium 改为按需下载，可显著降低安装包体积。
5. 将养号工作区接口进一步合并或按标签页懒加载，降低接口数量。
6. 将运行日志从安装目录统一迁移到用户数据目录，提升权限兼容性。
