# 发布系统外部接口

这个接口供视频创作系统调用。发布系统继续负责账号、浏览器、发布队列、验证码弹窗和任务状态，视频创作系统只需要上传成片并创建发布任务。

## 基础地址

本机调用：

```text
http://127.0.0.1:7000/api/v1/integrations/publisher
```

局域网或服务器调用时，把 `127.0.0.1` 换成发布系统所在机器的 IP 或域名。

## 鉴权

默认 `PUBLISH_API_KEY` 为空时不校验密钥。对外开放时建议在 `syn_backend/.env` 配置：

```env
PUBLISH_API_KEY=change-this-to-a-long-random-key
```

调用时带请求头：

```text
X-Synapse-Api-Key: change-this-to-a-long-random-key
```

## 调用流程

1. 查询可用账号：`GET /accounts`
2. 上传视频：`POST /videos`
3. 创建发布任务：`POST /publish-jobs`
4. 查询任务状态：`GET /publish-jobs/{task_id}`

验证码、人工任务、浏览器自动化仍由发布系统内部处理。

## 健康检查

```bash
curl http://127.0.0.1:7000/api/v1/integrations/publisher/health
```

## 查询账号

```bash
curl "http://127.0.0.1:7000/api/v1/integrations/publisher/accounts?platform=douyin&limit=1000"
```

平台可用值：

- `douyin`
- `kuaishou`
- `xiaohongshu`
- `channels`
- `bilibili`

## 上传视频

```bash
curl -X POST "http://127.0.0.1:7000/api/v1/integrations/publisher/videos" ^
  -F "file=@D:\videos\demo.mp4" ^
  -F "title=测试标题" ^
  -F "description=测试描述" ^
  -F "tags=风景,生活" ^
  -F "group=video-creator"
```

成功后会返回：

```json
{
  "success": true,
  "data": {
    "file_id": 123,
    "filename": "demo.mp4",
    "cover_path": "covers/first_frame_123.png"
  }
}
```

后续创建发布任务时使用 `file_id`。

## 创建发布任务

```bash
curl -X POST "http://127.0.0.1:7000/api/v1/integrations/publisher/publish-jobs" ^
  -H "Content-Type: application/json" ^
  -d "{\"file_ids\":[123],\"accounts\":[\"account_abc\"],\"platform\":\"douyin\",\"title\":\"测试标题\",\"description\":\"测试描述\",\"topics\":[\"风景\",\"生活\"],\"assignment_strategy\":\"all_per_account\"}"
```

常用分配策略：

- `all_per_account`：每个账号发布所有视频。
- `one_per_account`：每个账号只发布一个视频。
- `cross_platform_all`：跨平台账号全覆盖发布。
- `per_platform_custom`：按平台自定义策略。

成功后会返回 `task_ids`，用于查询状态。

## 查询发布状态

```bash
curl "http://127.0.0.1:7000/api/v1/integrations/publisher/publish-jobs/publish_xxx"
```

常见状态：

- `pending`：等待执行。
- `running`：正在发布。
- `success`：发布流程成功。
- `failed` / `error`：发布失败。
- 需要验证码时，发布系统会进入原有验证码/人工处理流程。

## 数据回收接口

这些接口供视频创作系统回收已发布作品的数据。当前外部同步入口支持 `douyin`、`xiaohongshu`、`kuaishou`，底层复用发布系统已有的作品采集逻辑和 `video_analytics` 数据表。

### 手动同步作品数据

```bash
curl.exe -X POST "http://127.0.0.1:7000/api/v1/integrations/publisher/works/sync" ^
  -H "Content-Type: application/json" ^
  -d "{\"platform\":\"douyin\",\"account_id\":\"account_1783306135527\",\"limit\":20}"
```

小红书：

```bash
curl.exe -X POST "http://127.0.0.1:7000/api/v1/integrations/publisher/works/sync" ^
  -H "Content-Type: application/json" ^
  -d "{\"platform\":\"xiaohongshu\",\"account_id\":\"account_1783474621824\",\"limit\":20}"
```

快手：

```bash
curl.exe -X POST "http://127.0.0.1:7000/api/v1/integrations/publisher/works/sync" ^
  -H "Content-Type: application/json" ^
  -d "{\"platform\":\"kuaishou\",\"account_id\":\"account_1783046267084\",\"limit\":20}"
```

返回示例：

```json
{
  "success": true,
  "message": "作品数据同步完成",
  "data": {
    "account_id": "account_1783306135527",
    "platform": "douyin",
    "synced_count": 20,
    "matched_publish_jobs": 1,
    "last_sync_at": "2026-07-07T16:30:00+08:00"
  }
}
```
```

### 查询作品列表

```bash
curl.exe "http://127.0.0.1:7000/api/v1/integrations/publisher/works?platform=douyin&account_id=account_1783306135527&limit=20"
```

把 `platform` 和 `account_id` 换成小红书或快手账号即可：

```bash
curl.exe "http://127.0.0.1:7000/api/v1/integrations/publisher/works?platform=xiaohongshu&account_id=account_1783474621824&limit=20"
curl.exe "http://127.0.0.1:7000/api/v1/integrations/publisher/works?platform=kuaishou&account_id=account_1783046267084&limit=20"
```

返回字段包括：

```json
{
  "success": true,
  "data": {
    "total": 20,
    "items": [
      {
        "platform_video_id": "765xxxx",
        "title": "抖音202676-137970",
        "account_id": "account_1783306135527",
        "play_count": 0,
        "like_count": 0,
        "comment_count": 0,
        "share_count": 0,
        "publish_time": "2026-07-07",
        "last_sync_at": "2026-07-07T16:30:00+08:00",
        "source_task_id": "publish_batch_xxx"
      }
    ]
  }
}
```

### 查询发布任务作品数据

```bash
curl.exe "http://127.0.0.1:7000/api/v1/integrations/publisher/publish-jobs/publish_batch_eee0cd90a594_22_account_1783306135527/metrics"
```

接口会先按发布任务已回写的 `video_id` 查找作品；如果没有回写，则按账号、平台、标题和最近作品做保守匹配。

### 查询账号指标汇总

```bash
curl.exe "http://127.0.0.1:7000/api/v1/integrations/publisher/metrics?platform=douyin&account_id=account_1783306135527"
```

小红书和快手同样使用这个接口：

```bash
curl.exe "http://127.0.0.1:7000/api/v1/integrations/publisher/metrics?platform=xiaohongshu&account_id=account_1783474621824"
curl.exe "http://127.0.0.1:7000/api/v1/integrations/publisher/metrics?platform=kuaishou&account_id=account_1783046267084"
```

返回示例：

```json
{
  "success": true,
  "data": {
    "account_id": "account_1783306135527",
    "platform": "douyin",
    "total_works": 20,
    "total_play": 1000,
    "total_like": 50,
    "total_comment": 5,
    "total_share": 3,
    "last_sync_at": "2026-07-07T16:30:00+08:00"
  }
}
