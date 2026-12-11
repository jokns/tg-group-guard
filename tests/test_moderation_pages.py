import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from werkzeug.security import generate_password_hash

from app import database
from app.audit import audit


class ModerationPageTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(database, "DB_PATH", str(Path(directory) / "bot.db")))
        database.init_db()
        database.set_setting("admin_password_hash", generate_password_hash("test-only password"))
        from app.web.server import app

        self.client = app.test_client()
        with self.client.session_transaction() as session:
            session["logged_in"] = True

    def test_violation_dates_combine_with_search_and_pagination(self):
        with closing(database.get_conn()) as conn, conn:
            conn.executemany(
                "INSERT INTO violations (user_id, chat_id, reason, created_at) VALUES (1, -100, ?, ?)",
                [("历史关键词", "2020-01-02 03:00:00")] * 21
                + [("历史关键词已过期", "2020-01-01 23:59:59"), ("其他内容", "2020-01-02 10:00:00")],
            )
        response = self.client.get("/violations?date=2020-01-02&search=历史关键词")
        self.assertEqual(response.status_code, 200)
        page = response.get_data(as_text=True)
        self.assertIn("共 21 条记录", page)
        self.assertIn("历史日期", page)
        self.assertIn("2020-01-01", page)
        self.assertIn(datetime.now(timezone.utc).date().isoformat(), page)
        self.assertIn("1 / 2", page)
        self.assertNotIn("历史关键词已过期", page)
        self.assertNotIn("其他内容", page)
        next_page = self.client.get("/violations?date=2020-01-02&search=历史关键词&page=2")
        self.assertIn("2 / 2", next_page.get_data(as_text=True))

    def test_audit_translates_stored_events_and_details(self):
        audit("system", "bot", "verification_started", 42, "chat=-100")
        audit("tg_admin", 8, "reset_warnings", 42, "rows=1")
        audit("web_admin", "127.0.0.1", "verification_settings_changed", "cloudflare")
        database.set_setting("log_retention_days", "30")
        response = self.client.get("/audit")
        self.assertEqual(response.status_code, 200)
        page = response.get_data(as_text=True)
        for message in ("开始入群验证", "机器人", "群组编号：-100", "影响记录数：1", "网页人机验证", "最近 30 天"):
            self.assertIn(message, page)
        for message in ("verification_started", "chat=-100", "rows=1", ">bot<"):
            self.assertNotIn(message, page)

    def test_audit_filters_bot_operations_by_chinese_action_label(self):
        for user_id in range(51):
            audit("bot", "bot", "banChatMember", user_id, "成功 · 群组或会话编号：-100")
        audit("violation", "bot", "flood_violation", 100, "群组编号：-100")
        response = self.client.get("/audit", query_string={"category": "bot", "search": "封禁", "page": 2})
        self.assertEqual(response.status_code, 200)
        page = response.get_data(as_text=True)
        self.assertIn("共 51 条日志", page)
        self.assertIn("2 / 2", page)
        self.assertIn("封禁用户", page)
        self.assertNotIn("刷屏违规", page)
