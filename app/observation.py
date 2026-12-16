"""Apply native Telegram restrictions and track their expiration across restarts."""
import time
from contextlib import closing

from app.database import get_conn, get_setting


def observation_plan():
    hours = max(0, min(720, int(get_setting("observation_hours", "24"))))
    if not hours or get_setting("observation_enabled", "1") != "1":
        return 0, False
    return int(time.time()) + hours * 3600, get_setting("observation_block_images", "1") == "1"


def save_observation(chat_id, user_id, until, text_only):
    with closing(get_conn()) as conn, conn:
        conn.execute("""
            INSERT OR REPLACE INTO member_observation (chat_id,user_id,until_ts,text_only)
            VALUES (?,?,?,?)
        """, (chat_id, user_id, until, int(text_only)))


def end_observation(user_id):
    from app.verification_web import telegram_api

    with closing(get_conn()) as conn:
        rows = conn.execute("SELECT * FROM member_observation WHERE user_id=?", (user_id,)).fetchall()
        for row in rows:
            chat_id = row["chat_id"]
            if row["text_only"] and row["until_ts"] > time.time():
                member = telegram_api("getChatMember", chat_id=chat_id, user_id=user_id)
                if (member["status"] == "restricted" and member.get("can_send_messages")
                        and member.get("until_date") == row["until_ts"]):
                    permissions = telegram_api("getChat", chat_id=chat_id)["permissions"]
                    telegram_api("restrictChatMember", chat_id=chat_id, user_id=user_id,
                                 permissions=permissions, use_independent_chat_permissions=True)
            with conn:
                conn.execute("DELETE FROM member_observation WHERE user_id=? AND chat_id=? AND until_ts=?",
                             (user_id, chat_id, row["until_ts"]))
        return len(rows)


def track_mute(chat_id, user_id, until_date):
    with closing(get_conn()) as conn, conn:
        conn.execute("""
            UPDATE member_observation SET resume_at=?
            WHERE chat_id=? AND user_id=? AND text_only=1 AND until_ts>?
        """, (int(until_date.timestamp()), chat_id, user_id, int(time.time())))


async def resume_observations(context):
    """A temporary moderation mute replaces the previous Telegram restriction."""
    from telegram import ChatPermissions
    from telegram.error import TelegramError
    import logging

    now = int(time.time())
    with closing(get_conn()) as conn:
        rows = conn.execute("""
            SELECT * FROM member_observation
            WHERE resume_at > 0 AND resume_at <= ? AND until_ts > ?
        """, (now, now + 35)).fetchall()
        for row in rows:
            chat_id, user_id = row["chat_id"], row["user_id"]
            try:
                member = await context.bot.get_chat_member(chat_id, user_id)
                if member.status == "restricted":
                    continue
                if member.status == "member":
                    remaining = row["until_ts"] - time.time()
                    if remaining < 35:
                        continue
                    active = conn.execute("""
                        SELECT 1 FROM member_observation WHERE chat_id=? AND user_id=?
                        AND until_ts=? AND resume_at=?
                    """, (chat_id, user_id, row["until_ts"], row["resume_at"])).fetchone()
                    if not active:
                        continue
                    await context.bot.restrict_chat_member(
                        chat_id, user_id, permissions=ChatPermissions(can_send_messages=True),
                        until_date=row["until_ts"], use_independent_chat_permissions=True,
                    )
            except TelegramError:
                logging.getLogger(__name__).exception("恢复观察期权限失败 chat=%s user=%s", chat_id, user_id)
                continue
            with conn:
                conn.execute("""
                    UPDATE member_observation SET resume_at=0
                    WHERE chat_id=? AND user_id=? AND resume_at=?
                """, (chat_id, user_id, row["resume_at"]))
