import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from werkzeug.security import generate_password_hash

from app import database


class LoginLockoutTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(database, "DB_PATH", str(Path(directory) / "bot.db")))
        database.init_db()
        database.set_setting("admin_password_hash", generate_password_hash("test-only password"))
        from app.web.server import app

        self.client = app.test_client()
        with self.client.session_transaction() as session:
            session["_csrf_token"] = "test-csrf-token"

    def wrong_password(self):
        response = self.client.post(
            "/login", data={"password": "wrong", "_csrf_token": "test-csrf-token"}
        )
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    def assert_first_failure(self):
        page = self.wrong_password()
        self.assertIn("密码错误，还剩 4 次机会", page)
        self.assertNotIn("登录已被锁定", page)

    def test_fifth_failure_locks_and_expired_lock_resets_counter(self):
        for remaining in range(4, 0, -1):
            page = self.wrong_password()
            self.assertIn(f"密码错误，还剩 {remaining} 次机会", page)
            self.assertNotIn("登录已被锁定", page)
        self.assertIn("登录已被锁定", self.wrong_password())

        with closing(database.get_conn()) as conn, conn:
            conn.execute("UPDATE login_attempts SET locked_until = ?", ((datetime.now() - timedelta(seconds=1)).isoformat(" "),))
        self.assert_first_failure()

    def test_old_partial_failure_count_expires(self):
        self.assert_first_failure()
        with closing(database.get_conn()) as conn, conn:
            conn.execute(
                "UPDATE login_attempts SET attempts = 4, last_attempt = ?",
                ((datetime.now() - timedelta(minutes=16)).isoformat(" "),),
            )
        self.assert_first_failure()
