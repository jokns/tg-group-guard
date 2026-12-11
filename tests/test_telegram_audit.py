import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from telegram import Bot, ChatPermissions
from telegram.error import Forbidden
from telegram.request import HTTPXRequest

from app import database
from app.telegram_audit import ADMIN_ACTOR, AuditedTelegramRequest


class TelegramAuditTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_bot_methods_write_safe_audit_fields(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(database, "DB_PATH", str(Path(directory) / "bot.db")))
        database.init_db()
        request = AuditedTelegramRequest()
        self.addAsyncCleanup(request.shutdown)
        bot = Bot(token="123:test-token", request=request)
        with patch.object(HTTPXRequest, "post", side_effect=[
            True, Forbidden("sensitive exception"), True, {"message_id": 64},
        ]):
            actor = ADMIN_ACTOR.set(3)
            try:
                await bot.ban_chat_member(-100, 42)
            finally:
                ADMIN_ACTOR.reset(actor)

            with self.assertRaises(Forbidden):
                await bot.unban_chat_member(-100, 42)
            await bot.restrict_chat_member(-100, 42, ChatPermissions(can_send_messages=False))
            # Exercise the request adapter directly so a complete Telegram Message response is unnecessary.
            await request.post(f"{bot.base_url}/sendMessage")

        with closing(database.get_conn()) as conn:
            rows = conn.execute(
                "SELECT category, actor, action, target, detail FROM audit_logs ORDER BY id"
            ).fetchall()
        self.assertEqual(tuple(rows[0]), ("tg_admin", "3", "banChatMember", "42", "成功 · 群组或会话编号：-100"))
        self.assertEqual(tuple(rows[1]), ("bot", "bot", "unbanChatMember", "42", "失败 · 群组或会话编号：-100"))
        self.assertEqual(rows[2]["action"], "mute_member")
        self.assertEqual(rows[3]["detail"], "成功 · 消息编号：64")
