import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from app import database
from app.handlers.group_messages import is_spam, sanitize_reason


class WarningDecayTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(database, "DB_PATH", str(Path(directory) / "bot.db")))

    def warning_count(self, user_id=1):
        with closing(database.get_conn()) as conn, conn:
            return conn.execute(
                "SELECT warning_count FROM users WHERE user_id = ?", (user_id,)
            ).fetchone()[0]

    def test_legacy_counts_catch_up_and_survive_log_cleanup(self):
        with closing(database.get_conn()) as conn, conn:
            conn.executescript("""
                CREATE TABLE users (
                    user_id INTEGER PRIMARY KEY, username TEXT,
                    first_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    passed_verification INTEGER DEFAULT 0, warning_count INTEGER DEFAULT 0
                );
                CREATE TABLE violations (
                    id INTEGER PRIMARY KEY, user_id INTEGER, chat_id INTEGER,
                    message_text TEXT, reason TEXT, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
                INSERT INTO users (user_id, passed_verification, warning_count) VALUES (1, 1, 4), (2, 0, 2);
                INSERT INTO violations (user_id, chat_id, created_at)
                VALUES (1, -123, datetime('now', '-15 days'));
            """)
        database.init_db()
        database.decay_warnings()
        self.assertEqual(self.warning_count(), 4)

        database.set_setting("warning_decay_days", "7")
        with closing(database.get_conn()) as conn, conn:
            conn.execute("DELETE FROM violations")
        database.decay_warnings()
        database.init_db()
        database.decay_warnings()
        self.assertEqual(self.warning_count(), 2)
        self.assertEqual(self.warning_count(2), 2)

        warnings = database.record_violation(1, "new_name", -123, "message", "reason")
        self.assertEqual(warnings, 3)
        with closing(database.get_conn()) as conn, conn:
            user = conn.execute("SELECT * FROM users WHERE user_id = 1").fetchone()
            self.assertEqual(user["passed_verification"], 1)

    def test_new_violation_applies_due_decay_before_increment(self):
        database.init_db()
        database.set_setting("warning_decay_days", "7")
        database.record_violation(1, None, -123, "message", "reason")
        with closing(database.get_conn()) as conn, conn:
            conn.execute("UPDATE users SET warning_decay_anchor = warning_decay_anchor - 30 * 86400")
        self.assertEqual(database.record_violation(1, None, -123, "message", "reason"), 1)
        database.decay_warnings()
        self.assertEqual(self.warning_count(), 1)

    def test_link_reasons_omit_original_addresses(self):
        database.init_db()
        database.set_setting("link_filter_all_url", "1")
        self.assertEqual(is_spam("https://bit.ly/example"), (True, "本群禁止任何链接"))
        self.assertEqual(
            is_spam("点击这里", entity_urls=("https://example.org/path",)),
            (True, "本群禁止任何链接"),
        )
        database.set_setting("link_filter_all_url", "0")
        self.assertEqual(is_spam("https://bit.ly/example"), (True, "短链接 [链接已隐藏]"))
        self.assertEqual(
            sanitize_reason("关键词拦截: <b> arena.ai/leaderboard"),
            "关键词拦截: &lt;b&gt; [链接已隐藏]",
        )


if __name__ == "__main__":
    unittest.main()
