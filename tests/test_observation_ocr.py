import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app import database
from app.handlers.join_request import unrestrict_member
from app.handlers.smart_ocr import candidates
from app.observation import end_observation, observation_plan


def box(x, y, word, score=0.99):
    return [[[x, y], [x+20, y], [x+20, y+20], [x, y+20]], word, score]


class SmartOCRTests(unittest.TestCase):
    def test_only_confident_neighbours_are_joined(self):
        first = box(0, 0, "博")
        for second in (box(22, 0, "彩"), box(0, 22, "彩")):
            self.assertIn("博彩", candidates([first, second]))
        for second in (box(22, 22, "彩"), box(50, 0, "彩"), box(22, 0, "彩", 0.65)):
            self.assertNotIn("博彩", candidates([first, second]))
        self.assertEqual(candidates([box(0, 0, "博彩", 0.7)]), [])


class ObservationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(database, "DB_PATH", str(Path(directory) / "db")))
        database.init_db()

    async def test_timed_permissions_and_manual_release(self):
        database.set_setting("observation_hours", "72")
        bot = AsyncMock()
        with patch("app.observation.time.time", return_value=1750000000):
            await unrestrict_member(-1, 2, SimpleNamespace(bot=bot))
            params = bot.restrict_chat_member.await_args.kwargs
            self.assertEqual(params["permissions"].to_dict(), {"can_send_messages": True})
            self.assertTrue(params["use_independent_chat_permissions"])
            self.assertEqual(params["until_date"], 1750000000 + 72*3600)
            with patch("app.verification_web.telegram_api", side_effect=[
                {"status": "restricted", "can_send_messages": True, "until_date": params["until_date"]},
                {"permissions": {"can_send_messages": True, "can_send_photos": True}}, True,
            ]) as api:
                self.assertEqual(end_observation(2), 1)
                self.assertTrue(api.call_args.kwargs["permissions"]["can_send_photos"])

    def test_observation_disabled(self):
        database.set_setting("observation_hours", "0")
        self.assertEqual(observation_plan(), (0, False))

    async def test_restore_after_mute(self):
        from datetime import datetime, timezone
        from app.observation import resume_observations, save_observation, track_mute

        bot = AsyncMock()
        bot.get_chat_member.return_value = SimpleNamespace(status="member")
        with patch("app.observation.time.time", return_value=1750000000):
            save_observation(-1, 2, 1750003600, True)
            track_mute(-1, 2, datetime.fromtimestamp(1749999999, timezone.utc))
            await resume_observations(SimpleNamespace(bot=bot))
            await resume_observations(SimpleNamespace(bot=bot))
        bot.restrict_chat_member.assert_awaited_once()
        self.assertEqual(bot.restrict_chat_member.await_args.kwargs["until_date"], 1750003600)
