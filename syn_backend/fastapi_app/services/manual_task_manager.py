"""
人工任务管理服务
处理需要人工干预的发布任务（如短信验证）
"""
import sqlite3
import json
from contextlib import closing
from uuid import uuid4
from datetime import datetime
from pathlib import Path
from typing import List, Dict, Optional, Any
from fastapi_app.core.config import settings
from fastapi_app.core.logger import logger
from fastapi_app.core.timezone_utils import now_beijing_iso

DB_PATH = Path(settings.DATA_DIR) / "db" / "task_queue.db"


class ManualTaskRetryError(ValueError):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


class ManualTaskManager:
    """人工任务管理器"""
    
    def __init__(self):
        self.db_path = DB_PATH
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._ensure_table()
    def _ensure_table(self) -> None:
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS manual_tasks (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        task_id TEXT UNIQUE NOT NULL,
                        task_type TEXT NOT NULL,
                        platform TEXT NOT NULL,
                        account_id TEXT NOT NULL,
                        account_name TEXT,
                        material_id TEXT,
                        material_name TEXT,
                        title TEXT,
                        description TEXT,
                        reason TEXT NOT NULL,
                        status TEXT DEFAULT 'pending',
                        retry_count INTEGER DEFAULT 0,
                        max_retries INTEGER DEFAULT 3,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        last_error TEXT,
                        metadata TEXT
                    )
                """)
                cursor.execute("""
                    CREATE INDEX IF NOT EXISTS idx_manual_tasks_status
                    ON manual_tasks(status)
                """)
                cursor.execute("""
                    CREATE INDEX IF NOT EXISTS idx_manual_tasks_platform
                    ON manual_tasks(platform)
                """)
                cursor.execute("""
                    CREATE INDEX IF NOT EXISTS idx_manual_tasks_account
                    ON manual_tasks(account_id)
                """)
                conn.commit()
        except Exception as exc:
            logger.error(f"Failed to ensure manual_tasks table: {exc}")

    
    def _get_conn(self):
        """获取数据库连接"""
        return sqlite3.connect(self.db_path)
    
    def add_task(
        self,
        task_id: str,
        task_type: str,
        platform: str,
        account_id: str,
        reason: str,
        account_name: Optional[str] = None,
        material_id: Optional[str] = None,
        material_name: Optional[str] = None,
        title: Optional[str] = None,
        description: Optional[str] = None,
        metadata: Optional[Dict] = None
    ) -> bool:
        """
        添加人工任务
        
        Args:
            task_id: 任务ID
            task_type: 任务类型 (publish, verification, etc.)
            platform: 平台
            account_id: 账号ID
            reason: 需要人工处理的原因
            account_name: 账号名称
            material_id: 素材ID
            material_name: 素材名称
            title: 标题
            description: 描述
            metadata: 额外元数据
        """
        try:
            conn = self._get_conn()
            cursor = conn.cursor()
            
            metadata_json = json.dumps(metadata) if metadata else None
            
            cursor.execute("""
                INSERT OR REPLACE INTO manual_tasks (
                    task_id, task_type, platform, account_id, account_name,
                    material_id, material_name, title, description, reason,
                    status, metadata, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)
            """, (
                task_id, task_type, platform, account_id, account_name,
                material_id, material_name, title, description, reason,
                metadata_json, now_beijing_iso(), now_beijing_iso()
            ))
            
            conn.commit()
            conn.close()
            
            logger.info(f"✅ 人工任务已添加: {task_id} - {reason}")
            return True
            
        except Exception as e:
            logger.error(f"❌ 添加人工任务失败: {e}")
            return False
    
    def get_pending_tasks(
        self,
        platform: Optional[str] = None,
        limit: int = 100
    ) -> List[Dict[str, Any]]:
        """获取待处理的人工任务"""
        try:
            conn = self._get_conn()
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            
            query = """
                SELECT * FROM manual_tasks 
                WHERE status = 'pending'
            """
            params = []
            
            if platform:
                query += " AND platform = ?"
                params.append(platform)
            
            query += " ORDER BY created_at DESC LIMIT ?"
            params.append(limit)
            
            cursor.execute(query, params)
            rows = cursor.fetchall()
            conn.close()
            
            tasks = []
            for row in rows:
                task = dict(row)
                if task.get('metadata'):
                    task['metadata'] = json.loads(task['metadata'])
                tasks.append(task)
            
            return tasks
            
        except Exception as e:
            logger.error(f"❌ 获取人工任务失败: {e}")
            return []
    
    def get_task(self, task_id: str) -> Optional[Dict[str, Any]]:
        """获取单个任务详情"""
        try:
            conn = self._get_conn()
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            
            cursor.execute("SELECT * FROM manual_tasks WHERE task_id = ?", (task_id,))
            row = cursor.fetchone()
            conn.close()
            
            if row:
                task = dict(row)
                if task.get('metadata'):
                    task['metadata'] = json.loads(task['metadata'])
                return task
            return None
            
        except Exception as e:
            logger.error(f"❌ 获取任务详情失败: {e}")
            return None
    
    def update_status(
        self,
        task_id: str,
        status: str,
        error: Optional[str] = None
    ) -> bool:
        """更新任务状态"""
        try:
            conn = self._get_conn()
            cursor = conn.cursor()
            
            cursor.execute("""
                UPDATE manual_tasks
                SET status = ?, last_error = ?, updated_at = ?
                WHERE task_id = ?
            """, (status, error, now_beijing_iso(), task_id))
            
            conn.commit()
            conn.close()
            
            logger.info(f"✅ 任务状态已更新: {task_id} -> {status}")
            return True
            
        except Exception as e:
            logger.error(f"❌ 更新任务状态失败: {e}")
            return False
    
    def retry_task(self, task_id: str) -> Dict[str, Any]:
        """将人工任务的完整发布参数重新提交至 Celery，而非只重置人工记录。"""
        with closing(self._get_conn()) as conn:
            # 串行化同一数据库上的重试请求，防止双击同时生成两个发布任务。
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM manual_tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
            if not row:
                raise ManualTaskRetryError("人工任务不存在", 404)

            try:
                metadata = json.loads(row["metadata"] or "{}")
            except (TypeError, ValueError):
                raise ManualTaskRetryError("原任务数据损坏，请重新创建发布任务")
            if not isinstance(metadata, dict):
                raise ManualTaskRetryError("原任务数据不完整，请重新创建发布任务")

            previous_retry_id = metadata.get("_manual_retry_task_id")
            if row["status"] == "completed" and previous_retry_id:
                return {
                    "new_task_id": previous_retry_id,
                    "original_task_id": task_id,
                    "already_queued": True,
                }
            if row["status"] not in {"pending", "failed"}:
                raise ManualTaskRetryError("该人工任务已处理，请刷新任务列表", 409)
            if row["retry_count"] >= row["max_retries"]:
                raise ManualTaskRetryError("已达最大重试次数，请检查失败原因后重新创建任务")
            if row["task_type"] not in {"publish", "publish_failed"}:
                raise ManualTaskRetryError("该人工任务类型不支持发布重试")

            task_data = dict(metadata)
            task_data.pop("_manual_retry_task_id", None)
            if str(task_data.get("platform")) == "7":
                from platforms.instagram.publish_state import LEGACY_UNCONFIRMED, blocking_attempt

                if LEGACY_UNCONFIRMED in str(row["reason"] or "") or blocking_attempt(task_data):
                    raise ManualTaskRetryError("Instagram 发布待确认，请先核对原作品", 409)
            if not (task_data.get("platform") and task_data.get("account_id")
                    and (task_data.get("file_id") or task_data.get("video_path"))):
                raise ManualTaskRetryError("原任务缺少账号、平台或素材信息，请重新创建发布任务")

            from fastapi_app.tasks.publish_tasks import publish_single_task
            from fastapi_app.tasks.task_state_manager import task_state_manager

            original = task_state_manager.get_task_state(task_id)
            if original and original.get("status") not in {"failed", "error", "fail"}:
                raise ManualTaskRetryError("原任务不是失败状态，请先刷新确认，避免重复发布", 409)

            new_task_id = str(uuid4())
            priority = (original or {}).get("priority", 5)
            # 先建状态再入队，避免 Worker 已开始运行后又被覆盖为 pending。
            if not task_state_manager.create_task(
                task_id=new_task_id, task_type="publish", data=task_data, priority=priority
            ):
                task_state_manager.delete_task(new_task_id)
                raise ManualTaskRetryError("任务状态服务不可用，未提交重试，请稍后再试", 503)
            try:
                publish_single_task.apply_async(
                    kwargs={"task_data": task_data}, task_id=new_task_id,
                    priority=priority, retry=False,
                )
            except Exception:
                task_state_manager.delete_task(new_task_id)
                logger.exception("人工任务重试提交队列失败")
                raise ManualTaskRetryError("提交发布队列失败，请检查后端连接后重试", 503)

            metadata["_manual_retry_task_id"] = new_task_id
            # completed 表示人工处理已完成，不代表发布成功；发布结果由新任务记录。
            conn.execute("""
                UPDATE manual_tasks
                SET status = 'completed', retry_count = retry_count + 1,
                    updated_at = ?, last_error = NULL, metadata = ?
                WHERE task_id = ?
            """, (now_beijing_iso(), json.dumps(metadata, ensure_ascii=False), task_id))
            conn.commit()
            return {
                "new_task_id": new_task_id,
                "original_task_id": task_id,
                "already_queued": False,
            }
    
    def delete_task(self, task_id: str) -> bool:
        """删除任务"""
        try:
            conn = self._get_conn()
            cursor = conn.cursor()
            
            cursor.execute("DELETE FROM manual_tasks WHERE task_id = ?", (task_id,))
            conn.commit()
            conn.close()
            
            logger.info(f"✅ 任务已删除: {task_id}")
            return True
            
        except Exception as e:
            logger.error(f"❌ 删除任务失败: {e}")
            return False
    
    def get_stats(self) -> Dict[str, int]:
        """获取统计信息"""
        try:
            conn = self._get_conn()
            cursor = conn.cursor()
            
            cursor.execute("""
                SELECT 
                    COUNT(*) as total,
                    SUM(CASE WHEN status = 'pending' THEN 1 ELSE 0 END) as pending,
                    SUM(CASE WHEN status = 'processing' THEN 1 ELSE 0 END) as processing,
                    SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) as completed,
                    SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) as failed
                FROM manual_tasks
            """)
            
            row = cursor.fetchone()
            conn.close()
            
            return {
                "total": row[0] or 0,
                "pending": row[1] or 0,
                "processing": row[2] or 0,
                "completed": row[3] or 0,
                "failed": row[4] or 0
            }
            
        except Exception as e:
            logger.error(f"❌ 获取统计信息失败: {e}")
            return {
                "total": 0,
                "pending": 0,
                "processing": 0,
                "completed": 0,
                "failed": 0
            }

# 全局实例
manual_task_manager = ManualTaskManager()
