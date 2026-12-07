import asyncio
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi_app.services.comment_reply_service import CommentReplyService


class CommentReplyHardeningTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.service = CommentReplyService(Path(self.temp_dir.name) / "database.db")
        with self.service._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS video_analytics (
                    platform TEXT,
                    account_id TEXT,
                    video_id TEXT,
                    thumbnail TEXT,
                    cover_url TEXT,
                    last_updated TEXT,
                    collected_at TEXT
                )
                """
            )

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_existing_rule_schema_is_migrated_to_global_scope(self):
        legacy_path = Path(self.temp_dir.name) / "legacy-rules.db"
        with closing(sqlite3.connect(legacy_path)) as conn:
            conn.execute(
                """
                CREATE TABLE auto_reply_rules (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    platform TEXT NOT NULL DEFAULT 'douyin',
                    name TEXT NOT NULL,
                    keywords TEXT NOT NULL DEFAULT '[]',
                    match_mode TEXT NOT NULL DEFAULT 'any',
                    reply_template TEXT NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    auto_reply INTEGER NOT NULL DEFAULT 0,
                    priority INTEGER NOT NULL DEFAULT 100,
                    reply_strategy TEXT NOT NULL DEFAULT 'random',
                    next_reply_index INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                INSERT INTO auto_reply_rules (
                    platform, name, keywords, match_mode, reply_template,
                    enabled, auto_reply, priority, reply_strategy,
                    next_reply_index, created_at, updated_at
                ) VALUES ('douyin', '旧规则', '["测试"]', 'any', '收到', 1, 1, 100, 'random', 0, 'now', 'now')
                """
            )
            conn.commit()

        migrated = CommentReplyService(legacy_path)
        rules = migrated.list_rules("douyin")

        self.assertEqual(len(rules), 1)
        self.assertIsNone(rules[0]["account_id"])
        self.assertEqual(rules[0]["scope"], "global")

    def test_account_scoped_reply_rule_only_matches_target_account(self):
        global_rule = self.service.create_rule(
            platform="douyin",
            account_id=None,
            name="全局规则",
            keywords=["咨询"],
            reply_template="全局回复",
        )
        account_rule = self.service.create_rule(
            platform="douyin",
            account_id="account-a",
            name="账号规则",
            keywords=["咨询"],
            reply_template="账号回复",
        )

        matched_a = self.service._match_rule("douyin", "想咨询一下", account_id="account-a")
        matched_b = self.service._match_rule("douyin", "想咨询一下", account_id="account-b")

        self.assertEqual(matched_a["id"], account_rule["id"])
        self.assertEqual(matched_b["id"], global_rule["id"])

    def test_account_scoped_delete_rule_does_not_leak_to_other_accounts(self):
        account_rule = self.service.create_delete_rule(
            platform="douyin",
            account_id="account-a",
            name="账号删除规则",
            keywords=["广告"],
            auto_delete=True,
        )

        matched_a = self.service._match_delete_rule("douyin", "广告合作", account_id="account-a")
        matched_b = self.service._match_delete_rule("douyin", "广告合作", account_id="account-b")

        self.assertEqual(matched_a["id"], account_rule["id"])
        self.assertIsNone(matched_b)

    def test_rule_scope_can_be_changed_back_to_global(self):
        rule = self.service.create_rule(
            platform="douyin",
            account_id="account-a",
            name="账号规则",
            keywords=["收到"],
            reply_template="好的",
        )

        updated = self.service.update_rule(rule["id"], {"account_id": None})

        self.assertIsNone(updated["account_id"])
        self.assertEqual(updated["scope"], "global")
        self.assertEqual(
            self.service._match_rule("douyin", "已经收到", account_id="account-b")["id"],
            rule["id"],
        )

    def test_legacy_comment_schema_adds_hierarchy_columns(self):
        legacy_path = Path(self.temp_dir.name) / "legacy-comments.db"
        with closing(sqlite3.connect(legacy_path)) as conn:
            conn.execute(
                """
                CREATE TABLE comment_items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    platform TEXT NOT NULL,
                    account_id TEXT NOT NULL,
                    account_name TEXT,
                    video_id TEXT NOT NULL,
                    video_title TEXT,
                    comment_id TEXT NOT NULL,
                    parent_comment_id TEXT,
                    commenter_id TEXT,
                    commenter_name TEXT,
                    comment_text TEXT NOT NULL,
                    like_count INTEGER DEFAULT 0,
                    comment_time TEXT,
                    collected_at TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'new',
                    matched_rule_id INTEGER,
                    suggested_reply TEXT,
                    reply_text TEXT,
                    replied_at TEXT,
                    reply_error TEXT,
                    raw_data TEXT,
                    UNIQUE(platform, account_id, video_id, comment_id)
                )
                """
            )
            conn.commit()

        CommentReplyService(legacy_path)
        with closing(sqlite3.connect(legacy_path)) as conn:
            columns = {
                row[1]: row[2]
                for row in conn.execute("PRAGMA table_info(comment_items)").fetchall()
            }

        self.assertEqual(columns["reply_to_reply_id"], "TEXT")
        self.assertEqual(columns["comment_level"], "INTEGER")
        self.assertEqual(columns["is_author_comment"], "INTEGER")

    def test_douyin_comment_normalization_keeps_level_and_parent_relationship(self):
        account = {
            "account_id": "account-a",
            "platform": "douyin",
            "user_id": "author-id",
            "name": "作者",
        }
        video = {"video_id": "video-a", "title": "测试作品"}

        level_one = self.service._normalize_douyin_comment(
            account,
            video,
            {"cid": "root-1", "reply_id": "0", "level": 1, "text": "一级"},
        )
        level_two = self.service._normalize_douyin_comment(
            account,
            video,
            {
                "cid": "reply-1",
                "reply_id": "root-1",
                "reply_to_reply_id": "reply-parent-1",
                "level": 2,
                "text": "二级",
            },
            parent_comment_id="root-1",
            comment_level=2,
        )

        self.assertEqual(level_one["comment_level"], 1)
        self.assertEqual(level_one["parent_comment_id"], "")
        self.assertEqual(level_two["comment_level"], 2)
        self.assertEqual(level_two["parent_comment_id"], "root-1")
        self.assertEqual(level_two["reply_to_reply_id"], "reply-parent-1")

    async def test_embedded_replies_are_enough_without_secondary_request(self):
        parent = {
            "cid": "root-1",
            "reply_comment_total": 1,
            "reply_comment": [{"cid": "reply-1", "text": "内嵌回复", "level": 2}],
        }
        crawler = MagicMock()
        crawler.fetch_video_comments_reply = AsyncMock()

        replies = await self.service._fetch_douyin_comment_replies(
            crawler,
            video_id="video-a",
            parent_comment=parent,
            count=10,
        )

        self.assertEqual([item["cid"] for item in replies], ["reply-1"])
        crawler.fetch_video_comments_reply.assert_not_awaited()

    async def test_secondary_replies_page_and_deduplicates_embedded_items(self):
        parent = {
            "cid": "root-1",
            "reply_comment_total": 3,
            "reply_comment": [{"cid": "reply-1", "text": "内嵌回复", "level": 2}],
        }
        crawler = MagicMock()
        crawler.fetch_video_comments_reply = AsyncMock(
            side_effect=[
                {"status_code": 0, "comments": [{"cid": "reply-1", "text": "重复"}, {"cid": "reply-2", "text": "第二条"}], "cursor": 10, "has_more": 1},
                {"status_code": 0, "comments": [{"cid": "reply-3", "text": "第三条"}], "cursor": 20, "has_more": 0},
            ]
        )

        replies = await self.service._fetch_douyin_comment_replies(
            crawler,
            video_id="video-a",
            parent_comment=parent,
            count=10,
        )

        self.assertEqual([item["cid"] for item in replies], ["reply-1", "reply-2", "reply-3"])
        self.assertEqual(
            crawler.fetch_video_comments_reply.await_args_list[0].kwargs,
            {"item_id": "video-a", "comment_id": "root-1", "cursor": 0, "count": 10},
        )
        self.assertEqual(
            crawler.fetch_video_comments_reply.await_args_list[1].kwargs,
            {"item_id": "video-a", "comment_id": "root-1", "cursor": 10, "count": 10},
        )

    async def test_author_comment_skips_reply_and_delete_rule_matching(self):
        rule = self.service.create_rule(
            platform="douyin",
            account_id=None,
            name="自动规则",
            keywords=["作者"],
            reply_template="收到",
            auto_reply=True,
        )
        delete_rule = self.service.create_delete_rule(
            platform="douyin",
            account_id=None,
            name="删除规则",
            keywords=["作者"],
            auto_delete=True,
        )
        normalized = self.service._normalize_douyin_comment(
            {
                "account_id": "account-a",
                "platform": "douyin",
                "uid": "author-uid",
                "user_id": "author-id",
                "name": "作者",
            },
            {"video_id": "video-a", "title": "测试作品"},
            {
                "cid": "author-reply",
                "text": "作者回复",
                "label_type": 1,
                "user": {"uid": "author-uid", "nickname": "作者"},
            },
            parent_comment_id="root-1",
            comment_level=2,
        )
        with (
            patch.object(self.service, "_match_rule", side_effect=AssertionError("author must not match reply rule")),
            patch.object(self.service, "_match_delete_rule", side_effect=AssertionError("author must not match delete rule")),
        ):
            saved, replied, deleted = await self.service._save_synced_douyin_comment(normalized, auto_reply=True)

        self.assertEqual(saved["comment_id"], "author-reply")
        self.assertTrue(saved["is_author_comment"])
        self.assertEqual(replied, 0)
        self.assertEqual(deleted, 0)
        self.assertIsNone(saved["matched_rule_id"])
        self.assertIsNone(saved["matched_delete_rule_id"])
        self.assertEqual(rule["platform"], "douyin")
        self.assertEqual(delete_rule["platform"], "douyin")

    async def test_visitor_secondary_comment_still_matches_reply_rule(self):
        rule = self.service.create_rule(
            platform="douyin",
            account_id=None,
            name="咨询规则",
            keywords=["咨询"],
            reply_template="收到",
        )
        normalized = self.service._normalize_douyin_comment(
            {"account_id": "account-a", "platform": "douyin", "name": "作者"},
            {"video_id": "video-a", "title": "测试作品"},
            {
                "cid": "visitor-reply",
                "text": "我想咨询价格",
                "reply_id": "root-1",
                "level": 2,
                "user": {"uid": "visitor-uid", "nickname": "访客"},
            },
            parent_comment_id="root-1",
            comment_level=2,
        )

        saved, replied, deleted = await self.service._save_synced_douyin_comment(normalized, auto_reply=False)

        self.assertEqual(saved["comment_level"], 2)
        self.assertEqual(saved["parent_comment_id"], "root-1")
        self.assertEqual(saved["matched_rule_id"], rule["id"])
        self.assertEqual(saved["status"], "suggested")
        self.assertEqual((replied, deleted), (0, 0))

    @staticmethod
    def _comment(**overrides):
        value = {
            "platform": "douyin",
            "account_id": "account-old",
            "account_uid": None,
            "account_sec_uid": None,
            "account_unique_id": "yzr01",
            "account_name": "Loch",
            "video_id": "7674583351902301641",
            "video_title": "测试作品",
            "comment_id": "7674841627068449562",
            "parent_comment_id": "",
            "commenter_id": "user-1",
            "commenter_name": "访客",
            "comment_text": "测试评论",
            "like_count": 0,
            "comment_time": "",
            "collected_at": "2026-08-18T10:00:00+08:00",
            "status": "new",
            "matched_rule_id": None,
            "matched_delete_rule_id": None,
            "suggested_reply": None,
            "raw_data": "{}",
        }
        value.update(overrides)
        return value

    def test_rebound_account_identity_keeps_historical_comments_visible(self):
        stored = self.service._upsert_comment(self._comment())
        current_account = {
            "account_id": "account-new",
            "platform": "douyin",
            "user_id": "yzr01",
            "name": "Loch",
        }
        with self.service._connect() as conn:
            conn.execute(
                """
                INSERT INTO video_analytics (
                    platform, account_id, video_id, thumbnail, cover_url, last_updated, collected_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "douyin",
                    "account-new",
                    "7674583351902301641",
                    "https://example.test/rebound-cover.webp",
                    "",
                    "2026-08-18T11:00:00+08:00",
                    "2026-08-18T11:00:00+08:00",
                ),
            )

        with patch.object(self.service, "_list_platform_accounts", return_value=[current_account]):
            result = self.service.list_comments(platform="douyin", account_id="account-new", limit=50)

        self.assertEqual(result["total"], 1)
        self.assertEqual(result["items"][0]["id"], stored["id"])
        self.assertEqual(
            result["items"][0]["video_cover_url"],
            "https://example.test/rebound-cover.webp",
        )

    def test_rebound_account_is_resolved_by_platform_identity(self):
        current_account = {
            "account_id": "account-new",
            "platform": "douyin",
            "user_id": "yzr01",
        }
        with (
            patch(
                "fastapi_app.services.comment_reply_service.cookie_manager.get_account_by_id",
                return_value=None,
            ),
            patch(
                "fastapi_app.services.comment_reply_service.cookie_manager.get_account_by_user_id",
                return_value=current_account,
            ) as by_user_id,
        ):
            resolved = self.service._find_account_for_comment(self._comment(), "douyin")

        self.assertEqual(resolved["account_id"], "account-new")
        by_user_id.assert_called_once_with("yzr01", platform="douyin")

    def test_platform_identity_wins_when_historical_account_id_still_exists(self):
        historical_account = {
            "account_id": "account-old",
            "platform": "douyin",
            "user_id": "old-user",
        }
        current_account = {
            "account_id": "account-new",
            "platform": "douyin",
            "user_id": "yzr01",
        }
        with (
            patch(
                "fastapi_app.services.comment_reply_service.cookie_manager.get_account_by_user_id",
                return_value=current_account,
            ) as by_user_id,
            patch(
                "fastapi_app.services.comment_reply_service.cookie_manager.get_account_by_id",
                return_value=historical_account,
            ) as by_id,
        ):
            resolved = self.service._find_account_for_comment(self._comment(), "douyin")

        self.assertEqual(resolved["account_id"], "account-new")
        by_user_id.assert_called_once_with("yzr01", platform="douyin")
        by_id.assert_not_called()

    async def test_ai_profile_uses_current_account_after_rebind(self):
        self.service._upsert_comment(self._comment())
        current_account = {
            "account_id": "account-new",
            "platform": "douyin",
            "user_id": "yzr01",
            "name": "Loch",
        }
        with (
            patch(
                "fastapi_app.services.comment_reply_service.cookie_manager.get_account_by_id",
                return_value=None,
            ),
            patch(
                "fastapi_app.services.comment_reply_service.cookie_manager.get_account_by_user_id",
                return_value=current_account,
            ),
            patch.object(
                self.service._comment_ai_service,
                "analyze_product_profile",
                new=AsyncMock(return_value={"summary": "已生成"}),
            ) as analyze,
        ):
            result = await self.service.analyze_ai_profile(
                account_id="account-old",
                video_id="7674583351902301641",
            )

        self.assertEqual(result["summary"], "已生成")
        self.assertEqual(analyze.await_args.args[0]["account_id"], "account-new")

    async def test_concurrent_reply_requests_send_only_once(self):
        stored = self.service._upsert_comment(self._comment())
        account = {
            "account_id": "account-new",
            "platform": "douyin",
            "user_id": "yzr01",
        }

        async def send_once(comment, reply_text):
            await asyncio.sleep(0.02)
            return {"provider": "douyin_creator_ui", "http_status": 200, "status_code": 0}

        with (
            patch.object(self.service, "_find_account_for_comment", return_value=account),
            patch.object(self.service, "_send_douyin_reply", new=AsyncMock(side_effect=send_once)) as send,
        ):
            first, second = await asyncio.gather(
                self.service.reply_to_comment(stored["id"], reply_text="谢谢", send=True),
                self.service.reply_to_comment(stored["id"], reply_text="谢谢", send=True),
            )

        self.assertTrue(first["sent"])
        self.assertTrue(second["sent"])
        self.assertEqual(send.await_count, 1)
        self.assertTrue(second["platform_response"].get("already_replied"))

    def test_ai_queue_requires_completed_analysis_and_confirmed_profile(self):
        stored = self.service._upsert_comment(self._comment())

        with self.assertRaisesRegex(ValueError, "AI 分析尚未完成"):
            self.service.enqueue_ai_reply(stored["id"], "测试回复")

        self.service._update_ai_result(
            stored["id"],
            ai_status="approved",
            payload={
                "decision": "auto_reply",
                "intent": "praise",
                "confidence": 0.9,
                "reply": "测试回复",
                "risk_flags": [],
                "facts_used": [],
                "reason": "测试",
                "model_name": "test-model",
            },
        )
        with self.assertRaisesRegex(ValueError, "画像尚未确认"):
            self.service.enqueue_ai_reply(stored["id"], "测试回复")

    async def test_ai_approval_requires_ai_analysis_state(self):
        stored = self.service._upsert_comment(self._comment())
        self.service._find_account = lambda account_id, platform: {
            "account_id": account_id,
            "platform": platform,
            "user_id": "yzr01",
        }

        with self.assertRaisesRegex(ValueError, "AI 分析尚未完成"):
            await self.service.approve_ai_reply(stored["id"], reply_text="测试回复", send_now=False)

    async def test_transient_ai_send_failure_is_delayed_and_retried(self):
        stored = self.service._upsert_comment(self._comment())
        account = {"account_id": "account-old", "platform": "douyin", "user_id": "yzr01"}
        self.service._find_account_for_comment = lambda comment, platform: account
        self.service._comment_ai_service.save_profile(
            platform="douyin",
            account_id="account-old",
            video_id=stored["video_id"],
            profile={"summary": "商品", "facts": ["事实"], "approval_status": "ready"},
        )
        self.service._update_ai_result(
            stored["id"],
            ai_status="approved",
            payload={
                "decision": "auto_reply",
                "intent": "usage_question",
                "confidence": 0.9,
                "reply": "测试回复",
                "risk_flags": [],
                "facts_used": ["事实"],
                "reason": "测试",
                "model_name": "test-model",
            },
        )
        self.service.enqueue_ai_reply(stored["id"], "测试回复")
        self.service._send_douyin_reply = AsyncMock(
            side_effect=[
                RuntimeError("network timeout"),
                {"provider": "test", "http_status": 200, "status_code": 0},
            ]
        )

        first = await self.service.process_ai_reply_jobs(limit=1)
        self.assertEqual(first["retry_scheduled"], 1)
        self.assertEqual(first["failed"], 0)
        self.assertEqual((await self.service.process_ai_reply_jobs(limit=1))["processed"], 0)

        with self.service._connect() as conn:
            conn.execute(
                "UPDATE comment_ai_reply_jobs SET next_attempt_at = ? WHERE comment_db_id = ?",
                ("2000-01-01T00:00:00+08:00", stored["id"]),
            )
            conn.commit()

        second = await self.service.process_ai_reply_jobs(limit=1)
        self.assertEqual(second, {"processed": 1, "sent": 1, "failed": 0})
        self.assertEqual(self.service._send_douyin_reply.await_count, 2)

    async def test_stale_sending_job_is_not_resent_automatically(self):
        stored = self.service._upsert_comment(self._comment())
        account = {"account_id": "account-old", "platform": "douyin", "user_id": "yzr01"}
        self.service._find_account_for_comment = lambda comment, platform: account
        self.service._comment_ai_service.save_profile(
            platform="douyin",
            account_id="account-old",
            video_id=stored["video_id"],
            profile={"summary": "商品", "facts": ["事实"], "approval_status": "ready"},
        )
        self.service._update_ai_result(
            stored["id"],
            ai_status="approved",
            payload={
                "decision": "auto_reply",
                "intent": "praise",
                "confidence": 0.9,
                "reply": "测试回复",
                "risk_flags": [],
                "facts_used": ["事实"],
                "reason": "测试",
                "model_name": "test-model",
            },
        )
        self.service.enqueue_ai_reply(stored["id"], "测试回复")
        with self.service._connect() as conn:
            conn.execute(
                """
                UPDATE comment_ai_reply_jobs
                SET status = 'sending', updated_at = ?
                WHERE comment_db_id = ?
                """,
                ("2000-01-01T00:00:00+08:00", stored["id"]),
            )
            conn.commit()
        self.service._send_douyin_reply = AsyncMock()

        result = await self.service.process_ai_reply_jobs(limit=1)

        self.assertEqual(result, {"processed": 0, "sent": 0, "failed": 0})
        self.service._send_douyin_reply.assert_not_awaited()
        with self.service._connect() as conn:
            job = conn.execute(
                "SELECT status, last_error FROM comment_ai_reply_jobs WHERE comment_db_id = ?",
                (stored["id"],),
            ).fetchone()
        self.assertEqual(job["status"], "failed")
        self.assertTrue(job["last_error"])
        self.assertEqual(self.service.get_comment(stored["id"])["ai_status"], "manual_review")

    async def test_auto_reply_config_is_restored_after_service_recreation(self):
        config = {
            "account_id": "account-a",
            "account_ids": ["account-a"],
            "all_accounts": False,
            "video_id": "video-a",
            "limit": 10,
            "interval_seconds": 60,
            "ai_reply": True,
            "started_at": "2026-08-28T10:00:00+08:00",
        }
        self.service._persist_auto_config(config, enabled=True)

        restored = CommentReplyService(self.service.db_path)

        self.assertEqual(restored._auto_config["account_id"], "account-a")
        self.assertTrue(restored._auto_config["enabled"])
        restored._find_account = lambda account_id, platform: {
            "account_id": account_id,
            "platform": platform,
        }
        restored._auto_reply_loop = AsyncMock()
        status = await restored.restore_persisted_auto_reply_worker()

        self.assertTrue(status["running"])
        self.assertIn("restored_at", restored._auto_config)
        await restored.stop_auto_reply_worker()
        with restored._connect() as conn:
            row = conn.execute(
                "SELECT enabled FROM comment_ai_auto_reply_config WHERE id = 1"
            ).fetchone()
        self.assertEqual(row["enabled"], 0)

    async def test_ai_reply_job_stats_report_queue_and_review_states(self):
        first = self.service._upsert_comment(self._comment(comment_id="stats-1"))
        second = self.service._upsert_comment(self._comment(comment_id="stats-2"))
        third = self.service._upsert_comment(self._comment(comment_id="stats-3"))
        fourth = self.service._upsert_comment(self._comment(comment_id="stats-4"))
        fifth = self.service._upsert_comment(self._comment(comment_id="stats-5"))

        with self.service._connect() as conn:
            now = "2026-08-28T10:00:00+08:00"
            conn.execute(
                "INSERT INTO comment_ai_reply_jobs (comment_db_id, reply_text, status, attempts, created_at, updated_at) VALUES (?, ?, 'pending', 0, ?, ?)",
                (first["id"], "待发送", now, now),
            )
            conn.execute(
                "INSERT INTO comment_ai_reply_jobs (comment_db_id, reply_text, status, attempts, next_attempt_at, created_at, updated_at) VALUES (?, ?, 'pending', 1, ?, ?, ?)",
                (second["id"], "重试", "2999-01-01T00:00:00+08:00", now, now),
            )
            conn.execute(
                "INSERT INTO comment_ai_reply_jobs (comment_db_id, reply_text, status, attempts, created_at, updated_at) VALUES (?, ?, 'sending', 1, ?, ?)",
                (third["id"], "发送中", now, now),
            )
            conn.execute(
                "INSERT INTO comment_ai_reply_jobs (comment_db_id, reply_text, status, attempts, created_at, updated_at) VALUES (?, ?, 'failed', 3, ?, ?)",
                (fourth["id"], "失败", now, now),
            )
            conn.execute(
                "INSERT INTO comment_ai_reply_jobs (comment_db_id, reply_text, status, attempts, created_at, updated_at) VALUES (?, ?, 'sent', 1, ?, ?)",
                (fifth["id"], "已发送", now, now),
            )
            conn.execute("UPDATE comment_items SET ai_status = 'manual_review' WHERE id = ?", (fourth["id"],))
            conn.execute("UPDATE comment_items SET ai_status = 'profile_required' WHERE id = ?", (third["id"],))
            conn.commit()

        stats = self.service.get_ai_reply_job_stats(account_id="account-old")

        self.assertEqual(stats["pending_count"], 1)
        self.assertEqual(stats["retry_waiting_count"], 1)
        self.assertEqual(stats["sending_count"], 1)
        self.assertEqual(stats["failed_count"], 1)
        self.assertEqual(stats["sent_count"], 1)
        self.assertEqual(stats["manual_review_count"], 1)
        self.assertEqual(stats["profile_required_count"], 1)

    async def test_ai_queue_deduplicates_sending_job_and_keeps_original_text(self):
        stored = self.service._upsert_comment(self._comment(comment_id="dedupe-1"))
        self.service._find_account_for_comment = lambda comment, platform: {
            "account_id": "account-old",
            "platform": platform,
            "user_id": "yzr01",
        }
        self.service._comment_ai_service.save_profile(
            platform="douyin",
            account_id="account-old",
            video_id=stored["video_id"],
            profile={"summary": "商品", "approval_status": "ready"},
        )
        self.service._update_ai_result(
            stored["id"],
            ai_status="approved",
            payload={
                "decision": "auto_reply",
                "intent": "praise",
                "confidence": 0.9,
                "reply": "第一版",
                "risk_flags": [],
                "facts_used": [],
                "reason": "测试",
                "model_name": "test-model",
            },
        )

        first = self.service.enqueue_ai_reply(stored["id"], "第一版")
        with self.service._connect() as conn:
            conn.execute(
                "UPDATE comment_ai_reply_jobs SET status = 'sending' WHERE comment_db_id = ?",
                (stored["id"],),
            )
            conn.execute(
                "UPDATE comment_items SET ai_status = 'approved' WHERE id = ?",
                (stored["id"],),
            )
            conn.commit()

        second = self.service.enqueue_ai_reply(stored["id"], "不应覆盖")

        self.assertEqual(first["status"], "pending")
        self.assertTrue(second["deduplicated"])
        self.assertEqual(second["status"], "sending")
        self.assertEqual(second["reply_text"], "第一版")
        with self.service._connect() as conn:
            rows = conn.execute(
                "SELECT COUNT(*) AS count, reply_text FROM comment_ai_reply_jobs WHERE comment_db_id = ?",
                (stored["id"],),
            ).fetchone()
        self.assertEqual(rows["count"], 1)
        self.assertEqual(rows["reply_text"], "第一版")

    async def test_ai_job_is_blocked_when_state_changes_before_platform_send(self):
        stored = self.service._upsert_comment(self._comment(comment_id="gate-1"))
        account = {"account_id": "account-old", "platform": "douyin", "user_id": "yzr01"}
        self.service._find_account_for_comment = lambda comment, platform: account
        self.service._comment_ai_service.save_profile(
            platform="douyin",
            account_id="account-old",
            video_id=stored["video_id"],
            profile={"summary": "商品", "approval_status": "ready"},
        )
        self.service._update_ai_result(
            stored["id"],
            ai_status="approved",
            payload={
                "decision": "auto_reply",
                "intent": "praise",
                "confidence": 0.9,
                "reply": "测试回复",
                "risk_flags": [],
                "facts_used": [],
                "reason": "测试",
                "model_name": "test-model",
            },
        )
        self.service.enqueue_ai_reply(stored["id"], "测试回复")
        self.service._update_ai_result(
            stored["id"],
            ai_status="manual_review",
            payload={
                "decision": "manual_review",
                "intent": "manual_review",
                "confidence": 0.2,
                "reply": "测试回复",
                "risk_flags": ["状态已变化"],
                "facts_used": [],
                "reason": "需要人工复核",
                "model_name": "test-model",
            },
        )
        self.service._send_douyin_reply = AsyncMock()

        result = await self.service.process_ai_reply_jobs(limit=1)

        self.assertEqual(result, {"processed": 1, "sent": 0, "failed": 1})
        self.service._send_douyin_reply.assert_not_awaited()
        with self.service._connect() as conn:
            job = conn.execute(
                "SELECT status, last_error FROM comment_ai_reply_jobs WHERE comment_db_id = ?",
                (stored["id"],),
            ).fetchone()
        self.assertEqual(job["status"], "failed")
        self.assertIn("发送前校验未通过", job["last_error"])
        self.assertEqual(self.service.get_comment(stored["id"])["ai_status"], "manual_review")
        audit = self.service.list_ai_audit_logs(comment_db_id=stored["id"], event_type="reply_blocked_before_send")
        self.assertEqual(audit["total"], 1)

    async def test_ai_audit_captures_analysis_queue_and_send_lifecycle(self):
        stored = self.service._upsert_comment(self._comment())
        profile = self.service._comment_ai_service.save_profile(
            platform="douyin",
            account_id="account-old",
            video_id=stored["video_id"],
            profile={
                "summary": "测试商品",
                "facts": ["事实一"],
                "approval_status": "ready",
            },
        )
        self.service._comment_ai_service.analyze_comment = AsyncMock(
            return_value={
                "decision": "auto_reply",
                "intent": "praise",
                "confidence": 0.95,
                "reply": "谢谢支持",
                "risk_flags": [],
                "facts_used": ["事实一"],
                "reason": "基于商品事实回复",
                "model_name": "test-model",
            }
        )

        analyzed = await self.service.analyze_comment_with_ai(stored["id"], queue_for_send=True)
        self.assertTrue(analyzed["queued"])

        self.service._find_account_for_comment = lambda comment, platform: {
            "account_id": "account-old",
            "platform": platform,
            "user_id": "yzr01",
        }
        self.service._send_douyin_reply = AsyncMock(
            return_value={"provider": "test", "http_status": 200, "status_code": 0}
        )
        result = await self.service.process_ai_reply_jobs(limit=1)
        self.assertEqual(result, {"processed": 1, "sent": 1, "failed": 0})

        audit = self.service.list_ai_audit_logs(comment_db_id=stored["id"], limit=20)
        event_types = [item["event_type"] for item in audit["items"]]
        self.assertEqual(audit["total"], 3)
        self.assertEqual(
            set(event_types),
            {"comment_analyzed", "reply_queued", "reply_sent"},
        )
        analyzed_event = next(item for item in audit["items"] if item["event_type"] == "comment_analyzed")
        sent_event = next(item for item in audit["items"] if item["event_type"] == "reply_sent")
        self.assertEqual(analyzed_event["ai_decision"], "auto_reply")
        self.assertEqual(analyzed_event["risk_flags"], [])
        self.assertEqual(analyzed_event["facts_used"], ["事实一"])
        self.assertEqual(analyzed_event["profile_hash"], profile["source_hash"])
        self.assertEqual(sent_event["send_status"], "sent")
        self.assertEqual(sent_event["metadata"]["provider"], "test")
        self.assertNotIn("cookie", sent_event["metadata"])

    def test_ai_audit_query_can_filter_event_type_and_normalize_legacy_lists(self):
        stored = self.service._upsert_comment(self._comment())
        self.service._record_ai_audit(
            event_type="comment_analyzed",
            comment=stored,
            payload={
                "decision": "manual_review",
                "risk_flags": "风险一\n风险二",
                "facts_used": "事实一\n事实二",
            },
            metadata={"force": True},
        )

        result = self.service.list_ai_audit_logs(
            comment_db_id=stored["id"],
            event_type="comment_analyzed",
            limit=1,
        )

        self.assertEqual(result["total"], 1)
        self.assertEqual(result["items"][0]["risk_flags"], ["风险一\n风险二"])
        self.assertEqual(result["items"][0]["facts_used"], ["事实一\n事实二"])
        self.assertEqual(result["items"][0]["metadata"], {"force": True})

    def test_reply_response_must_have_explicit_success_code(self):
        self.assertFalse(
            self.service._is_douyin_reply_success(
                {"provider": "douyin_creator_ui", "http_status": 200, "comment": {"cid": "1"}}
            )
        )
        self.assertTrue(
            self.service._is_douyin_reply_success(
                {"provider": "douyin_creator_ui", "http_status": 200, "status_code": 0}
            )
        )

    def test_reply_event_is_correlated_by_video_comment_and_text(self):
        comment = {"video_id": "111", "comment_id": "222"}
        matching = {
            "method": "POST",
            "url": (
                "https://creator.douyin.com/aweme/janus/creator/comment/aweme/v1/web/comment/"
                "multi_publish/?aweme_id=111&reply_to_comment_ids=222&text=%E8%B0%A2%E8%B0%A2"
            ),
            "post_data": "",
            "status": 200,
            "data": {"status_code": 0},
        }
        wrong_comment = {**matching, "url": matching["url"].replace("222", "333")}

        self.assertIsNone(
            self.service._pick_douyin_creator_publish_event([wrong_comment], comment, "谢谢")
        )
        self.assertEqual(
            self.service._pick_douyin_creator_publish_event([wrong_comment, matching], comment, "谢谢"),
            matching,
        )

    async def test_creator_comment_locator_prefers_comment_and_user_ids(self):
        page = MagicMock()
        blocks = MagicMock()
        target = MagicMock()
        target.scroll_into_view_if_needed = AsyncMock()
        blocks.count = AsyncMock(return_value=2)
        blocks.evaluate_all = AsyncMock(
            return_value=[
                {"index": 0, "text": "其他用户 不相关", "values": ["other-cid"]},
                {
                    "index": 1,
                    "text": "YuanYuan 你还发上了 回复",
                    "values": ["7449268548671062835", "2013904107476864"],
                },
            ]
        )
        blocks.nth.return_value = target
        page.locator.return_value = blocks

        result = await self.service._locate_douyin_creator_comment(
            page,
            {
                "comment_id": "7449268548671062835",
                "commenter_id": "2013904107476864",
                "commenter_name": "YuanYuan",
                "comment_text": "你还发上了",
            },
            scroll_to_match=False,
        )

        self.assertIs(result, target)
        blocks.nth.assert_called_with(1)
        target.scroll_into_view_if_needed.assert_awaited_once()

    async def test_creator_dom_confirmation_returns_verified_success(self):
        block = MagicMock()
        block.inner_text = AsyncMock(return_value="YuanYuan 你还发上了 作者：测试回复")
        page = MagicMock()
        page.wait_for_timeout = AsyncMock()

        result = await self.service._verify_creator_dom_reply(
            page,
            {"comment_id": "cid-1", "comment_text": "你还发上了"},
            "测试回复",
            block,
        )

        self.assertTrue(result["verified"])
        self.assertEqual(result["reply_method"], "creator_dom")
        self.assertTrue(self.service._is_douyin_reply_success(result))

    async def test_reply_browser_uses_bound_proxy_and_stable_fingerprint(self):
        account = {
            "account_id": "account-new",
            "platform": "douyin",
            "user_id": "yzr01",
        }
        bound_ip = SimpleNamespace(
            protocol="socks5",
            status="available",
            ip="127.0.0.1",
            port=1080,
        )
        ip_service = MagicMock()
        ip_service.get_ip_for_account.return_value = bound_ip
        ip_service.get_playwright_proxy_config.return_value = {
            "server": "socks5://127.0.0.1:1080"
        }
        browser = object()
        context = object()
        context_factory = AsyncMock(return_value=(browser, context, {"device_id": "fp-1"}, {}))

        with (
            patch(
                "fastapi_app.services.ip_pool_service.get_ip_pool_service",
                return_value=ip_service,
            ),
            patch(
                "myUtils.playwright_context_factory.create_context_with_policy",
                new=context_factory,
            ),
            patch.object(self.service, "_douyin_creator_launch_kwargs", return_value={}),
        ):
            result = await self.service._create_douyin_account_context(
                object(),
                account=account,
                storage_state={"cookies": []},
            )

        self.assertEqual(result, (browser, context))
        call = context_factory.await_args.kwargs
        self.assertEqual(call["launch_kwargs"]["proxy"]["server"], "socks5://127.0.0.1:1080")
        self.assertFalse(call["disable_proxy"])
        self.assertTrue(call["ignore_policy_proxy"])
        self.assertFalse(call["enable_fingerprint_init_script"])
        self.assertFalse(call["enable_stealth_init_script"])
        self.assertTrue(call["require_fingerprint"])

    async def test_creator_comment_route_failure_reopens_home(self):
        page = MagicMock()
        home_response = SimpleNamespace(status=200)
        comment_response = SimpleNamespace(status=403)
        page.goto = AsyncMock(side_effect=[home_response, comment_response, home_response])
        page.wait_for_timeout = AsyncMock()
        page.url = "https://creator.douyin.com/creator-micro/home"

        result = await self.service._open_douyin_creator_comment_page(page)

        self.assertTrue(result["home_loaded"])
        self.assertFalse(result["comment_loaded"])
        self.assertEqual(page.goto.await_count, 3)
        self.assertEqual(page.goto.await_args_list[0].args[0], "https://creator.douyin.com/creator-micro/home")
        self.assertEqual(page.goto.await_args_list[1].args[0], "https://creator.douyin.com/creator-micro/interactive/comment")
        self.assertEqual(page.goto.await_args_list[2].args[0], "https://creator.douyin.com/creator-micro/home")

    async def test_creator_home_failure_is_classified_as_navigation_failure(self):
        page = MagicMock()
        page.goto = AsyncMock(side_effect=RuntimeError("Page.goto: net::ERR_NAME_NOT_RESOLVED"))

        with self.assertRaisesRegex(RuntimeError, "creator_navigation_failed"):
            await self.service._open_douyin_creator_comment_page(page)


if __name__ == "__main__":
    unittest.main()
