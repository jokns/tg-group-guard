from app.audit import audit
from app.telegram_audit import audit_telegram
import random
import secrets
import time
import logging
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, ChatPermissions
from telegram.ext import ContextTypes, ChatMemberHandler, CallbackQueryHandler
from app.database import get_conn, get_setting
from app.config import Config
from app.math_verification import new_question, cooldown_remaining, start_cooldown
from app.verification_web import verification_mode, turnstile_ready

def _get_verify_timeout():
    val = get_setting("verify_timeout", "")
    return int(val) if val and val.isdigit() else Config.VERIFY_TIMEOUT

logger = logging.getLogger(__name__)

VERIFYING_USERS = {}

def _cancel_del_job(context, session_id):
    """取消验证消息的定时删除任务"""
    try:
        for job in context.job_queue.get_jobs_by_name(f"del_verify_{session_id}"):
            job.schedule_removal()
    except Exception:
        pass

def generate_question(session_id: int, user_mention: str = ""):
    question, answer, options = new_question()
    conn = get_conn()
    try:
        conn.execute("UPDATE verification_sessions SET question=?, answer=? WHERE id=? AND status='pending'",
                     (question, str(answer), session_id))
        conn.commit()
    finally:
        conn.close()
    mention_line = f"{user_mention} " if user_mention else ""
    text = f"🛡️ 入群验证\n\n{mention_line}为了确认你不是机器人，请在私聊中回答：\n{question} = ?"
    # callback_data 格式: verify:{session_id}:{selected_value}  ← 不含正确答案
    keyboard = [[InlineKeyboardButton(opt, callback_data=f"verify:{session_id}:{opt}")]
                for opt in options]
    return text, str(answer), keyboard

async def restrict_new_member(chat_id: int, user_id: int, context: ContextTypes.DEFAULT_TYPE):
    try:
        await context.bot.restrict_chat_member(
            chat_id=chat_id,
            user_id=user_id,
            permissions=ChatPermissions(
                can_send_messages=False,
                can_send_audios=False,
                can_send_documents=False,
                can_send_photos=False,
                can_send_videos=False,
                can_send_video_notes=False,
                can_send_voice_notes=False,
                can_send_polls=False,
                can_send_other_messages=False,
                can_add_web_page_previews=False,
            ),
            use_independent_chat_permissions=True,
        )
        logger.info("New member restricted: chat=%s user=%s", chat_id, user_id)
        return True
    except Exception as e:
        logger.exception("Restrict new member failed: chat=%s user=%s: %s", chat_id, user_id, e)
        return False

async def unrestrict_member(chat_id: int, user_id: int, context: ContextTypes.DEFAULT_TYPE):
    from app.observation import observation_plan, save_observation
    try:
        until, text_only = observation_plan()
        if text_only:
            permissions = ChatPermissions(can_send_messages=True)
        else:
            permissions = (await context.bot.get_chat(chat_id)).permissions or ChatPermissions(can_send_messages=True)
        await context.bot.restrict_chat_member(
            chat_id=chat_id, user_id=user_id, permissions=permissions,
            use_independent_chat_permissions=True, until_date=until if text_only else None,
        )
        save_observation(chat_id, user_id, until, text_only)
    except Exception as e:
        logger.warning(f"Unrestrict member failed: {e}")

async def kick_member(chat_id: int, user_id: int, context: ContextTypes.DEFAULT_TYPE):
    try:
        await context.bot.ban_chat_member(chat_id=chat_id, user_id=user_id)
        await context.bot.unban_chat_member(chat_id=chat_id, user_id=user_id)
        audit_telegram("remove_member", {"chat_id": chat_id, "user_id": user_id}, True)
    except Exception as e:
        logger.warning(f"Kick member failed: {e}")

def format_welcome_message(template: str, user) -> str:
    """替换欢迎语中的变量"""
    return template.replace("{mention}", user.mention_html()) \
                   .replace("{name}", user.full_name or "用户") \
                   .replace("{first_name}", user.first_name or "用户") \
                   .replace("{username}", f"@{user.username}" if user.username else user.full_name or "用户") \
                   .replace("{user_id}", str(user.id))

async def send_welcome(chat_id: int, user, context: ContextTypes.DEFAULT_TYPE):
    """发送群内欢迎语并定时删除；同一入群会话只发送一次。

    Claim is stored in SQLite so the web callback and chat_member update cannot
    both send a welcome. The claim is released on send failure for retry.
    """
    template = get_setting("welcome_message", "")
    if not template or not template.strip():
        return
    conn = get_conn()
    try:
        with conn:
            claimed = conn.execute(
                """INSERT OR IGNORE INTO welcome_delivery(chat_id,user_id,delivered_at)
                   VALUES(?,?,?)""", (chat_id, user.id, int(time.time()))
            ).rowcount
        if not claimed:
            return
    finally:
        conn.close()
    try:
        text = format_welcome_message(template, user)
        msg = await context.bot.send_message(chat_id=chat_id, text=text, parse_mode="HTML")
    except Exception:
        conn = get_conn()
        try:
            with conn:
                conn.execute("DELETE FROM welcome_delivery WHERE chat_id=? AND user_id=?",
                             (chat_id, user.id))
        finally:
            conn.close()
        logger.exception("Send welcome message failed chat=%s user=%s", chat_id, user.id)
        return
    try:
        delete_delay = int(get_setting("welcome_delete_delay", "60"))
        context.job_queue.run_once(
            auto_delete_welcome,
            when=max(1, delete_delay),
            data={"chat_id": chat_id, "message_id": msg.message_id},
            name=f"del_welcome_{msg.message_id}"
        )
    except Exception:
        logger.exception("Schedule welcome deletion failed chat=%s message=%s", chat_id, msg.message_id)

async def auto_delete_welcome(context: ContextTypes.DEFAULT_TYPE):
    """定时删除欢迎语消息"""
    job = context.job
    data = job.data
    chat_id = data["chat_id"]
    message_id = data["message_id"]
    try:
        await context.bot.delete_message(chat_id=chat_id, message_id=message_id)
        logger.info(f"Auto-deleted welcome message {message_id} in chat {chat_id}")
    except Exception as e:
        logger.warning(f"Failed to auto-delete welcome message {message_id}: {e}")

async def handle_my_chat_member(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Bot's own membership changes arrive as MY_CHAT_MEMBER, not CHAT_MEMBER."""
    event = update.my_chat_member
    if not event or event.chat.type not in ("group", "supergroup"):
        return
    from app.database import is_chat_allowed
    chat_id = event.chat.id
    if is_chat_allowed(chat_id):
        return
    # Ignore departure events; leave only when bot is actually a member/admin.
    new_status = event.new_chat_member.status
    if new_status not in ("member", "administrator", "creator", "restricted"):
        return
    try:
        await context.bot.leave_chat(chat_id)
        logger.warning("Bot left non-whitelisted group chat=%s status=%s", chat_id, new_status)
    except Exception:
        logger.exception("Bot failed to leave non-whitelisted group chat=%s", chat_id)


def is_present_member(member):
    """Whether a Telegram ChatMember represents a user currently in the group."""
    return member.status in ("member", "administrator", "creator") or (
        member.status == "restricted" and bool(getattr(member, "is_member", False))
    )


async def handle_chat_member(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.chat_member:
        return
    
    old = update.chat_member.old_chat_member
    new = update.chat_member.new_chat_member
    
    chat = update.chat_member.chat
    from app.database import is_chat_allowed
    if not is_chat_allowed(chat.id):
        # 如果 Bot 自己被加入非白名单群，自动离开
        if new.user.id == context.bot.id:
            try:
                await context.bot.leave_chat(chat.id)
                logger.warning(f"Left unauthorized chat: {chat.id}")
            except Exception as e:
                logger.warning(f"Failed to leave chat {chat.id}: {e}")
        return
    
    # Telegram represents membership using both status and restricted.is_member.
    # A restricted -> member transition is not a fresh join; left -> restricted(is_member=True) is.
    was_present = is_present_member(old)
    now_present = is_present_member(new)
    logger.info(
        "CHAT_MEMBER_EVENT chat=%s user=%s old=%s old_member=%s new=%s new_member=%s",
        chat.id, new.user.id, old.status, getattr(old, "is_member", None),
        new.status, getattr(new, "is_member", None),
    )

    if was_present and not now_present:
        # Only actual departures invalidate previous approvals and welcome claims.
        # Preserve user account and moderation history.
        conn = get_conn()
        try:
            with conn:
                conn.execute("DELETE FROM member_observation WHERE chat_id=? AND user_id=?", (chat.id, new.user.id))
                conn.execute("DELETE FROM join_requests WHERE chat_id=? AND user_id=?", (chat.id, new.user.id))
                conn.execute("DELETE FROM welcome_delivery WHERE chat_id=? AND user_id=?", (chat.id, new.user.id))
                conn.execute(
                    "UPDATE direct_join_verifications SET status='left' WHERE chat_id=? AND user_id=? AND status IN ('pending','approving')",
                    (chat.id, new.user.id),
                )
                conn.execute(
                    "UPDATE verification_sessions SET status='left' WHERE chat_id=? AND user_id=? AND status='pending'",
                    (chat.id, new.user.id),
                )
        finally:
            conn.close()
        VERIFYING_USERS.pop((chat.id, new.user.id), None)
        logger.info("Member left; join verification invalidated chat=%s user=%s", chat.id, new.user.id)
        return

    if was_present or not now_present:
        return
    
    user = new.user
    chat = update.chat_member.chat
    
    if user.is_bot:
        # 保留群管机器人自身
        if user.id == context.bot.id:
            return
        # 检查白名单
        from app.database import get_setting
        whitelist_str = get_setting("bot_whitelist", "")
        whitelist_ids = {int(x.strip()) for x in whitelist_str.split(",") if x.strip().isdigit()}
        if user.id in whitelist_ids:
            logger.info(f"Whitelisted bot joined: {user.id} ({user.username})")
            return
        # 自动踢出其他机器人
        try:
            await kick_member(chat.id, user.id, context)
            logger.info(f"Auto-kicked bot: {user.id} ({user.username}) from chat {chat.id}")
            await context.bot.send_message(
                chat_id=chat.id,
                text=f"🚫 机器人 @{user.username} 已被自动移出群组。",
            )
        except Exception as e:
            logger.warning(f"Failed to kick bot {user.id}: {e}")
        return
    
    try:
        member = await context.bot.get_chat_member(chat.id, user.id)
        if member.status in ("administrator", "creator"):
            return
    except Exception:
        pass
    
    logger.info(f"New member joined: user={user.id} chat={chat.id}")
    
    # 先限制权限（禁言）；失败则踢出，防止未经验证的账号发广告。
    if not await restrict_new_member(chat.id, user.id, context):
        logger.error("Cannot safely start verification without mute; removing member chat=%s user=%s", chat.id, user.id)
        await kick_member(chat.id, user.id, context)
        return
    from app.database import get_setting
    if get_setting('join_approval_enabled','1') == '1':
        # 申请入群验证通过的成员无需二次验证；非申请入群者拒绝直接进入。
        conn = get_conn()
        approved = conn.execute("SELECT status FROM join_requests WHERE chat_id=? AND user_id=?",(chat.id,user.id)).fetchone()
        conn.close()
        if approved and approved['status'] in ('approving','passed'):
            await unrestrict_member(chat.id,user.id,context)
            await send_welcome(chat.id,user,context)
            return
        # 未经申请批准而直接进入的成员，继续执行直接入群验证。

    if get_setting('direct_join_verify_enabled','1') != '1':
        # 无验证流程时不允许未经验证的成员停留在群中。
        await kick_member(chat.id,user.id,context)
        return

    conn = get_conn()
    c = conn.cursor()
    if cooldown_remaining(chat.id,user.id):
        await kick_member(chat.id,user.id,context)
        logger.warning("Direct join cooldown active chat=%s user=%s",chat.id,user.id)
        return
    mode=verification_mode()
    if mode == 'cloudflare' and not turnstile_ready():
        logger.error("Cloudflare verification not configured; rejecting direct join chat=%s user=%s",chat.id,user.id)
        await kick_member(chat.id,user.id,context)
        return
    # A fresh direct-join verification starts a new welcome lifecycle.
    c.execute("DELETE FROM welcome_delivery WHERE chat_id=? AND user_id=?", (chat.id, user.id))
    c.execute("INSERT INTO verification_sessions (user_id, chat_id, question, answer, verify_mode) VALUES (?, ?, ?, ?, ?)",
              (user.id, chat.id, "", "", mode))
    conn.commit()
    session_id = c.lastrowid
    conn.close()
    
    VERIFYING_USERS[(chat.id, user.id)] = session_id
    # 为每次直接入群创建不可猜测的深度链接令牌；不在群里泄露答案。
    token = secrets.token_urlsafe(16)
    try:
        ttl = max(60, min(900, int(get_setting('direct_verify_timeout','300'))))
    except ValueError:
        ttl = 300
    expires = int(time.time()) + ttl
    conn = get_conn()
    conn.execute("""INSERT INTO direct_join_verifications(chat_id,user_id,token,session_id,expires_at,status,message_id,verify_mode)
        VALUES(?,?,?,?,?,'pending',NULL,?) ON CONFLICT(chat_id,user_id) DO UPDATE SET
        token=excluded.token,session_id=excluded.session_id,expires_at=excluded.expires_at,
        status='pending',message_id=NULL,verify_mode=excluded.verify_mode""", (chat.id,user.id,token,session_id,expires,mode))
    conn.commit(); conn.close()
    try:
        bot_username = (await context.bot.get_me()).username
        link = f'https://t.me/{bot_username}?start=d_{session_id}_{token}'
        msg = await context.bot.send_message(
            chat_id=chat.id,
            text=f'🛡️ {user.full_name}，你已被临时禁言。请在 {ttl} 秒内点击按钮完成私聊验证；通过后自动解除禁言，超时将被移出群组。',
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton('🔐 前往私聊验证',url=link)]])
        )
        conn=get_conn()
        conn.execute("UPDATE direct_join_verifications SET message_id=? WHERE chat_id=? AND user_id=? AND session_id=?",
                     (msg.message_id,chat.id,user.id,session_id))
        conn.commit();conn.close()
        logger.info("Direct join verification sent: chat=%s user=%s session=%s ttl=%s", chat.id, user.id, session_id, ttl)
        audit("system", "bot", "verification_started", user.id, f"chat={chat.id}")
        context.job_queue.run_once(auto_kick,when=ttl,
            data={'user_id':user.id,'chat_id':chat.id,'session_id':session_id,'message_id':msg.message_id},
            name=f'verify_{session_id}')
    except Exception:
        logger.exception('发送直接入群验证入口失败，移出未验证成员')
        await kick_member(chat.id,user.id,context)
        conn=get_conn();conn.execute("UPDATE verification_sessions SET status='failed' WHERE id=?",(session_id,))
        conn.execute("UPDATE direct_join_verifications SET status='failed' WHERE chat_id=? AND user_id=?",(chat.id,user.id))
        conn.commit();conn.close()

async def auto_kick(context: ContextTypes.DEFAULT_TYPE):
    job = context.job
    data = job.data
    user_id = data["user_id"]
    chat_id = data["chat_id"]
    session_id = data["session_id"]
    
    conn = get_conn()
    c = conn.cursor()
    c.execute("SELECT status FROM verification_sessions WHERE id = ?", (session_id,))
    row = c.fetchone()
    
    if row and row["status"] == "pending":
        c.execute("UPDATE verification_sessions SET status = 'timeout' WHERE id = ?", (session_id,))
        c.execute("UPDATE direct_join_verifications SET status='timeout' WHERE session_id=? AND status='pending'", (session_id,))
        conn.commit()
        
        await kick_member(chat_id, user_id, context)
        audit("system", "bot", "verification_timeout", user_id, f"chat={chat_id}")
        
        # 删除验证消息
        message_id = data.get("message_id")
        if message_id:
            _cancel_del_job(context, session_id)
            try:
                await context.bot.delete_message(chat_id, message_id)
            except Exception:
                pass
        
        try:
            await context.bot.send_message(user_id, "⏰ 验证超时，你已被移出群组。可以重新申请加入。")
        except Exception:
            pass
        try:
            user_mention = f"<a href=\"tg://user?id={user_id}\">用户{user_id}</a>"
            await context.bot.send_message(chat_id, f"⏰ {user_mention} 验证超时，已被移出群组。", parse_mode="HTML")
        except Exception:
            pass
        
        VERIFYING_USERS.pop((chat_id, user_id), None)
    
    conn.close()

async def verification_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    
    data = query.data.split(":")
    if len(data) != 3 or data[0] != "verify":
        return
    
    try:
        session_id = int(data[1])
    except ValueError:
        return
    selected = data[2]  # 用户点击的选项文本，不含正确答案
    user_id = query.from_user.id
    
    conn = get_conn()
    c = conn.cursor()
    c.execute("SELECT * FROM verification_sessions WHERE id = ? AND status = 'pending'", (session_id,))
    session = c.fetchone()
    
    if not session or session['verify_mode'] != 'math':
        await query.edit_message_text("⚠️ 验证已过期或验证方式不匹配，请重新加入群组。")
        conn.close()
        return
    
    # 只允许本人回答
    if user_id != session["user_id"]:
        await query.answer("这不是你的验证问题", show_alert=True)
        conn.close()
        return
    
    chat_id = session["chat_id"]
    correct_answer = str(session["answer"]) if session["answer"] else ""
    
    # 只接受仍处于有效期的直接入群私聊验证。
    direct = c.execute("SELECT expires_at,status,message_id,verify_mode FROM direct_join_verifications WHERE session_id=? AND user_id=?",(session_id,user_id)).fetchone()
    if direct and (direct['status'] != 'pending' or direct['verify_mode'] != 'math' or direct['expires_at'] < int(time.time())):
        conn.close()
        await query.answer('验证已过期，请重新入群',show_alert=True)
        return
    if cooldown_remaining(chat_id,user_id):
        conn.close()
        await query.answer("验证冷却中，请 10 分钟后再试",show_alert=True)
        return
    if selected == correct_answer:
        c.execute("UPDATE verification_sessions SET status = 'passed' WHERE id = ?", (session_id,))
        c.execute("UPDATE direct_join_verifications SET status='passed' WHERE session_id=? AND status='pending'", (session_id,))
        c.execute("INSERT INTO users (user_id, username, passed_verification) VALUES (?, ?, 1) ON CONFLICT(user_id) DO UPDATE SET username=excluded.username, passed_verification=1",
                  (user_id, update.effective_user.username))
        conn.commit()
        conn.close()
        
        audit("system", "bot", "verification_passed", user_id, f"chat={chat_id}")
        await query.answer("验证成功")
        await query.edit_message_text("✅ 验证通过！你现在可以在群里正常发言了。")
        await unrestrict_member(chat_id, user_id, context)
        if direct and direct['message_id']:
            try: await context.bot.delete_message(chat_id,direct['message_id'])
            except Exception: pass
        # 发送群内欢迎语
        await send_welcome(chat_id, update.effective_user, context)
        VERIFYING_USERS.pop((chat_id, user_id), None)
        # 3 秒后删除验证消息
        _cancel_del_job(context, session_id)
        context.job_queue.run_once(
            auto_delete_welcome,
            when=3,
            data={"chat_id": query.message.chat_id, "message_id": query.message.message_id},
            name=f"del_verify_done_{session_id}"
        )
    else:
        attempts = session['attempts'] + 1
        if attempts < 2:
            c.execute("UPDATE verification_sessions SET attempts=? WHERE id=? AND status='pending'",(attempts,session_id))
            conn.commit();conn.close()
            await query.answer("答案错误，还剩 1 次机会",show_alert=True)
            return
        c.execute("UPDATE verification_sessions SET status='failed',attempts=? WHERE id=?",(attempts,session_id))
        c.execute("UPDATE direct_join_verifications SET status='failed' WHERE session_id=? AND status='pending'",(session_id,))
        conn.commit();conn.close()
        start_cooldown(chat_id,user_id)
        audit("system", "bot", "verification_failed", user_id, f"chat={chat_id}")
        await query.edit_message_text("❌ 两次回答错误，验证失败。10 分钟后可重新加入再试。")
        await kick_member(chat_id,user_id,context)
        if direct and direct['message_id']:
            try: await context.bot.delete_message(chat_id,direct['message_id'])
            except Exception: pass
        VERIFYING_USERS.pop((chat_id,user_id),None)

chat_member_handler = ChatMemberHandler(handle_chat_member, ChatMemberHandler.CHAT_MEMBER)
my_chat_member_handler = ChatMemberHandler(handle_my_chat_member, ChatMemberHandler.MY_CHAT_MEMBER)
verification_callback_handler = CallbackQueryHandler(verification_callback, pattern=r"^verify:")
