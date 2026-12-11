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

    def test_login_uses_forwarded_client_only_from_trusted_proxy(self):
        from waitress.adjustments import Adjustments
        from waitress.proxy_headers import proxy_headers_middleware

        from app.web.server import app, get_login_attempt_state, run_web

        with patch.dict("os.environ", {"TRUSTED_PROXY_IP": "172.20.0.1"}), patch("waitress.serve") as serve:
            run_web()
        options = Adjustments(**serve.call_args.kwargs)
        proxied_app = proxy_headers_middleware(
            app.wsgi_app,
            trusted_proxy=options.trusted_proxy,
            trusted_proxy_count=options.trusted_proxy_count,
            trusted_proxy_headers=options.trusted_proxy_headers,
            clear_untrusted=options.clear_untrusted_proxy_headers,
        )
        with patch.object(app, "wsgi_app", proxied_app):
            for peer in ("172.20.0.1", "192.0.2.10"):
                response = self.client.post(
                    "/login",
                    data={"password": "wrong", "_csrf_token": "test-csrf-token"},
                    headers={"X-Forwarded-For": "192.0.2.99, 198.51.100.7"},
                    environ_overrides={"REMOTE_ADDR": peer},
                )
                self.assertEqual(response.status_code, 200)

        self.assertEqual(get_login_attempt_state("198.51.100.7"), (1, 0))
        self.assertEqual(get_login_attempt_state("192.0.2.10"), (1, 0))
        self.assertEqual(get_login_attempt_state("172.20.0.1"), (0, 0))
        self.assertEqual(get_login_attempt_state("192.0.2.99"), (0, 0))

    def test_wildcard_proxy_is_rejected(self):
        from app.web.server import run_web

        with patch.dict("os.environ", {"TRUSTED_PROXY_IP": "*"}):
            with self.assertRaisesRegex(ValueError, "TRUSTED_PROXY_IP"):
                run_web()
