import re
import logging
from html import escape
from datetime import datetime, timezone, timedelta
from telegram import Update, ChatPermissions, MessageEntity
from telegram.ext import ContextTypes, MessageHandler, filters
from app.database import get_conn, get_setting, parse_warning_decay_days, record_violation
from app.config import Config
from app.audit import audit
from app.observation import track_mute
from app.telegram_audit import audit_telegram

def _get_max_warnings():
    val = get_setting("max_warnings", "")
    return int(val) if val and val.isdigit() else Config.MAX_WARNINGS

def _get_warning_limit_action():
    action = get_setting('warning_limit_action', 'ban')
    return action if action in ('ban', 'kick', 'ban_and_kick') else 'ban'

def _save_warning_message(chat_id: int, user_id: int, message_id: int):
    conn = get_conn()
    try:
        conn.execute("INSERT OR IGNORE INTO warning_messages (chat_id, user_id, message_id) VALUES (?, ?, ?)",
                     (chat_id, user_id, message_id))
        conn.commit()
    finally:
        conn.close()

async def _clear_warning_messages(context, chat_id: int, user_id: int):
    """仅清理本机器人记录的、该用户在当前群的警告通知；失败的 ID 留待下次重试。"""
    conn = get_conn()
    try:
        rows = conn.execute("SELECT message_id FROM warning_messages WHERE chat_id=? AND user_id=? ORDER BY message_id",
                            (chat_id, user_id)).fetchall()
    finally:
        conn.close()
    for row in rows:
        message_id = row["message_id"]
        try:
            await context.bot.delete_message(chat_id=chat_id, message_id=message_id)
        except Exception as exc:
            logger.warning("Could not remove old warning chat=%s user=%s msg=%s: %s",
                           chat_id, user_id, message_id, exc)
            continue
        conn = get_conn()
        try:
            conn.execute("DELETE FROM warning_messages WHERE chat_id=? AND user_id=? AND message_id=?",
                         (chat_id, user_id, message_id))
            conn.commit()
        finally:
            conn.close()

async def _delete_final_moderation_notice(context: ContextTypes.DEFAULT_TYPE):
    """Remove the final punishment notice after 60 seconds."""
    data = context.job.data
    try:
        await context.bot.delete_message(chat_id=data["chat_id"], message_id=data["message_id"])
    except Exception as exc:
        logger.warning("Failed to delete final punishment notice chat=%s message=%s: %s",
                       data["chat_id"], data["message_id"], exc)


def _get_mute_duration():
    val = get_setting("mute_duration", "")
    return int(val) if val and val.isdigit() else Config.MUTE_DURATION

logger = logging.getLogger(__name__)

URL_PATTERN = re.compile(r'https?://\S+|www\.\S+|t\.me/\S+|telegram\.me/\S+', re.IGNORECASE)
TG_INVITE_PATTERN = re.compile(r't\.me/\+?[a-zA-Z0-9_]+|telegram\.me/\+?[a-zA-Z0-9_]+', re.IGNORECASE)
SHORT_URLS = ["bit.ly", "t.cn", "goo.gl", "tinyurl.com", "short.link", "dlvr.it"]

def get_link_filter_settings():
    """读取链接过滤配置"""
    return {
        "enabled": get_setting("link_filter_enabled", "1") == "1",
        "tg_invite": get_setting("link_filter_tg_invite", "1") == "1",
        "short_url": get_setting("link_filter_short_url", "1") == "1",
        "all_url": get_setting("link_filter_all_url", "0") == "1",
    }

WECHAT_PATTERN = re.compile(r'(微信|vx|wechat|薇信|威信)[:\s]*[a-zA-Z0-9_\-]+', re.IGNORECASE)
PHONE_PATTERN = re.compile(r'[\+]?\d{11,}')
QQ_PATTERN = re.compile(r'[Qq][Qq][:\s]*\d{5,}')

def get_blocked_keywords():
    """从数据库读取启用的违禁词"""
    conn = get_conn()
    c = conn.cursor()
    c.execute("SELECT keyword FROM blocked_keywords WHERE enabled = 1")
    keywords = [row["keyword"] for row in c.fetchall()]
    conn.close()
    return keywords

def record_keyword_hit(keyword: str):
    """记录关键词命中次数"""
    conn = get_conn()
    c = conn.cursor()
    c.execute("UPDATE blocked_keywords SET hit_count = hit_count + 1 WHERE keyword = ?", (keyword,))
    conn.commit()
    conn.close()

LINKS_PROHIBITED_REASON = "本群禁止任何链接"


def sanitize_reason(reason: str) -> str:
    """遮盖链接并转义动态原因，供群内 HTML 警告使用。"""
    masked = URL_PATTERN.sub("[链接已隐藏]", reason)
    masked = re.sub(r"(?i)\b(?:[a-z0-9-]+\.)+[a-z]{2,}[^\s]*", "[链接已隐藏]", masked)
    return escape(masked)


def is_spam(text: str, *, entity_urls: tuple[str, ...] = ()) -> tuple[bool, str]:
    if not text and not entity_urls:
        return False, ""

    link_settings = get_link_filter_settings()
    urls = (entity_urls or URL_PATTERN.findall(text)) if link_settings["enabled"] else []
    if urls and link_settings["all_url"]:
        return True, LINKS_PROHIBITED_REASON

    # 动态读取数据库中的违禁词
    lower = text.lower()
    for kw in get_blocked_keywords():
        if kw.lower() in lower:
            record_keyword_hit(kw)
            return True, f"关键词拦截: {kw}"

    for url in urls:
        if link_settings["tg_invite"] and TG_INVITE_PATTERN.search(url):
            return True, "TG邀请链接 [链接已隐藏]"
        if link_settings["short_url"] and any(short in url.lower() for short in SHORT_URLS):
            return True, "短链接 [链接已隐藏]"
    if len(urls) >= 3:
        return True, "消息包含过多链接"

    if WECHAT_PATTERN.search(text):
        return True, "包含微信号"
    if PHONE_PATTERN.search(text):
        return True, "包含手机号"
    if QQ_PATTERN.search(text):
        return True, "包含QQ号"
    
    return False, ""

# ========== 防刷屏 ==========
# 内存中记录用户最近消息时间 { (chat_id, user_id): [timestamp1, timestamp2, ...] }
_USER_MESSAGE_LOGS = {}

def get_antiflood_settings():
    """读取防刷屏配置"""
    return {
        "enabled": get_setting("antiflood_enabled", "1") == "1",
        "seconds": int(get_setting("antiflood_seconds", "10")),
        "count": int(get_setting("antiflood_count", "5")),
        "action": get_setting("antiflood_action", "mute"),
    }

def check_antiflood(chat_id: int, user_id: int) -> tuple[bool, str]:
    """检查用户是否刷屏，返回 (是否刷屏, 原因)"""
    settings = get_antiflood_settings()
    if not settings["enabled"]:
        return False, ""
    import time
    key = (chat_id, user_id)
    now = time.time()
    window = settings["seconds"]
    limit = settings["count"]
    if key not in _USER_MESSAGE_LOGS:
        _USER_MESSAGE_LOGS[key] = []
    _USER_MESSAGE_LOGS[key] = [t for t in _USER_MESSAGE_LOGS[key] if now - t < window]
    _USER_MESSAGE_LOGS[key].append(now)
    if len(_USER_MESSAGE_LOGS[key]) >= limit:
        return True, f"防刷屏: {settings['seconds']}秒内发送{len(_USER_MESSAGE_LOGS[key])}条消息"
    return False, ""

def get_auto_replies():
    """从数据库读取启用的自动回复"""
    conn = get_conn()
    c = conn.cursor()
    c.execute("SELECT keyword, reply_text FROM auto_replies WHERE enabled = 1")
    rows = c.fetchall()
    conn.close()
    return [(row["keyword"], row["reply_text"]) for row in rows]

def match_auto_reply(text: str) -> str:
    """匹配自动回复，返回回复内容或空字符串"""
    if not text:
        return ""
    replies = get_auto_replies()
    for keyword, reply in replies:
        if keyword.lower() in text.lower():
            return reply
    return ""

async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.effective_chat:
        return
    if update.effective_chat.type not in ("group", "supergroup"):
        return
    
    from app.database import is_chat_allowed
    if not is_chat_allowed(update.effective_chat.id):
        return
    
    chat_id = update.effective_chat.id
    user = update.effective_user
    if not user:
        return

    # 频道消息转发(777000=Channel_Bot)和管理员豁免内容过滤
    is_admin = False
    # 777000 是 Telegram 频道转发消息的系统账号，视为管理员
    if user.id == 777000:
        is_admin = True
    else:
        try:
            member = await update.effective_chat.get_member(user.id)
            if member.status in ("administrator", "creator"):
                is_admin = True
        except Exception:
            pass

    # 用户白名单：豁免违禁词、链接等内容过滤
    user_whitelist_str = get_setting("user_whitelist", "")
    if user_whitelist_str:
        whitelist_ids = {int(x.strip()) for x in user_whitelist_str.split(",") if x.strip().lstrip("-").isdigit()}
        if user.id in whitelist_ids:
            is_admin = True
    
    text = update.message.text or update.message.caption or ""
    
    # 图片审核与观察期限制（管理员/白名单豁免）
    if not is_admin:
        from app.handlers.media_guard import check_media
        media_reason = await check_media(update, context, chat_id, user.id)
    else:
        media_reason = ''

    # 防刷屏检查
    flood_flag, flood_reason = check_antiflood(chat_id, user.id)
    if flood_flag:
        await handle_flood_violation(update, context, chat_id, user, flood_reason, is_admin)
        return
    
    # 管理员豁免内容过滤（消息不删、不记录违规）
    if is_admin:
        is_spam_flag, reason = False, ""
    else:
        link_types = (MessageEntity.URL, MessageEntity.TEXT_LINK)
        links = (update.message.parse_entities(link_types) if update.message.text
                 else update.message.parse_caption_entities(link_types))
        entity_urls = tuple(
            entity.url if entity.type == MessageEntity.TEXT_LINK else visible_text
            for entity, visible_text in links.items()
        )
        is_spam_flag, reason = is_spam(text, entity_urls=entity_urls)
        if media_reason and reason != LINKS_PROHIBITED_REASON:
            is_spam_flag, reason = True, media_reason
    if not is_spam_flag:
        # 检查自动回复
        reply = match_auto_reply(text)
        if reply and update.message:
            try:
                await context.bot.send_message(chat_id=chat_id, text=reply, reply_to_message_id=update.message.message_id)
            except Exception as e:
                logger.warning(f"Auto reply failed: {e}")
        return
    
    logger.info(f"Spam from {user.id}: {reason}")
    
    try:
        await update.message.delete()
    except Exception as e:
        logger.error(f"Delete msg failed: {e}")
    
    warnings = record_violation(user.id, user.username, chat_id, text, reason)
    audit(
        "violation", "bot", "content_violation", user.id,
        f"群组编号：{chat_id} · 消息编号：{update.message.message_id} · 警告次数：{warnings}",
    )

    mention = user.mention_html()
    
    if is_admin:
        # 管理员/群主：只删消息+记录，不封禁不禁言
        logger.info(f"Admin spam deleted (no ban): user={user.id} reason={reason}")
    elif warnings >= _get_max_warnings():
        try:
            action = _get_warning_limit_action()
            # Telegram ban_chat_member removes the member and blocks rejoining.
            await context.bot.ban_chat_member(chat_id=chat_id, user_id=user.id)
            if action == 'kick':
                # Only the kick mode unbans, allowing future rejoining.
                await context.bot.unban_chat_member(chat_id=chat_id, user_id=user.id, only_if_banned=True)

            # Check actual Telegram membership state before claiming success.
            try:
                member_after = await context.bot.get_chat_member(chat_id=chat_id, user_id=user.id)
            except Exception as verify_exc:
                logger.error("Cannot verify moderation chat=%s user=%s action=%s: %s",
                             chat_id, user.id, action, verify_exc)
                await context.bot.send_message(
                    chat_id,
                    f"⚠️ 用户 {mention} 已达到 {warnings} 次违规，处罚请求已提交，但无法核验成员状态，请管理员检查。",
                    parse_mode="HTML", disable_web_page_preview=True
                )
                return

            status = member_after.status
            is_member = status in ('creator', 'administrator', 'member') or (
                status == 'restricted' and getattr(member_after, 'is_member', False)
            )
            expected = status in ('left', 'kicked', 'banned') if action == 'kick' else status in ('kicked', 'banned')
            if is_member or not expected:
                logger.error("Moderation verification mismatch chat=%s user=%s action=%s status=%s is_member=%s",
                             chat_id, user.id, action, status, is_member)
                await context.bot.send_message(
                    chat_id,
                    f"⚠️ 用户 {mention} 已达到 {warnings} 次违规，但处罚后成员状态为 {status}，未确认成功移出/封禁，请管理员检查机器人权限。",
                    parse_mode="HTML", disable_web_page_preview=True
                )
                return

            if action == "kick":
                audit_telegram("remove_member", {"chat_id": chat_id, "user_id": user.id}, True)
            await _clear_warning_messages(context, chat_id, user.id)
            action_text = ('已被踢出群组（允许重新加入）' if action == 'kick'
                           else '已被永久封禁并移出群组（禁止重新加入）')
            # Keep the final notice visible to all admins for one minute.
            # Previous warning notifications have already been removed.
            notice = await context.bot.send_message(
                chat_id=chat_id,
                text=f"🚫 用户 {mention} 因累计 {warnings} 次违规{action_text}。\n此通知将在 1 分钟后自动删除。",
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
            context.job_queue.run_once(
                _delete_final_moderation_notice,
                when=60,
                data={"chat_id": chat_id, "message_id": notice.message_id},
                name=f"final-moderation-notice-{chat_id}-{notice.message_id}",
            )
            logger.info("Warning limit moderation complete chat=%s user=%s warnings=%s action=%s notice=%s",
                        chat_id, user.id, warnings, action, notice.message_id)
        except Exception as e:
            logger.error(f"Warning limit action failed: {e}")
    else:
        try:
            until_date = datetime.now(timezone.utc) + timedelta(seconds=_get_mute_duration())
            await context.bot.restrict_chat_member(
                chat_id, user.id,
                permissions=ChatPermissions(can_send_messages=False),
                until_date=until_date
            )
            track_mute(chat_id, user.id, until_date)
            decay_days = parse_warning_decay_days(get_setting("warning_decay_days", "0"))
            decay_notice = f"\n每连续 {decay_days} 天未新增违规警告，警告次数减少 1 次。" if decay_days else ""
            warning_message = await context.bot.send_message(
                chat_id,
                f"⚠️ {mention} 的违规消息已被删除。\n<b>原因：</b>{sanitize_reason(reason)}\n<b>警告：</b>{warnings}/{_get_max_warnings()}\n达到上限将被{'踢出群组' if _get_warning_limit_action() == 'kick' else ('永久封禁并禁止重新加入' if _get_warning_limit_action() == 'ban_and_kick' else '永久封禁')}。{decay_notice}",
                parse_mode="HTML", disable_web_page_preview=True
            )
            try:
                _save_warning_message(chat_id, user.id, warning_message.message_id)
            except Exception as exc:
                logger.error("Failed to store warning message ID: %s", exc)
        except Exception as e:
            logger.error(f"Restrict failed: {e}")

async def handle_flood_violation(update: Update, context: ContextTypes.DEFAULT_TYPE, chat_id: int, user, reason: str, is_admin: bool = False):
    """处理刷屏违规"""
    logger.info(f"Antiflood triggered by {user.id}: {reason}")
    audit(
        "violation", "bot", "flood_violation", user.id,
        f"群组编号：{chat_id} · 消息编号：{update.message.message_id} · {reason}",
    )
    try:
        await update.message.delete()
    except Exception as e:
        logger.error(f"Delete flood msg failed: {e}")
    
    if is_admin:
        logger.info(f"Admin flood deleted (no action): user={user.id}")
        return
    
    mention = user.mention_html()
    settings = get_antiflood_settings()
    action = settings["action"]
    if action == "kick":
        try:
            await context.bot.ban_chat_member(chat_id, user.id)
            await context.bot.unban_chat_member(chat_id, user.id)
            audit_telegram("remove_member", {"chat_id": chat_id, "user_id": user.id}, True)
            await context.bot.send_message(chat_id, f"🚫 {mention} 因刷屏已被移出群组。", parse_mode="HTML", disable_web_page_preview=True)
        except Exception as e:
            logger.error(f"Kick flood user failed: {e}")
    elif action == "mute":
        try:
            mute_sec = _get_mute_duration()
            until_date = datetime.now(timezone.utc) + timedelta(seconds=mute_sec)
            await context.bot.restrict_chat_member(
                chat_id, user.id,
                permissions=ChatPermissions(can_send_messages=False),
                until_date=until_date
            )
            track_mute(chat_id, user.id, until_date)
            await context.bot.send_message(
                chat_id,
                f"⚠️ {mention} 因刷屏消息已被删除并禁言 {mute_sec // 60} 分钟。",
                parse_mode="HTML", disable_web_page_preview=True
            )
        except Exception as e:
            logger.error(f"Mute flood user failed: {e}")
    else:
        try:
            await context.bot.send_message(
                chat_id,
                f"⚠️ {mention} 请注意，不要刷屏！",
                parse_mode="HTML", disable_web_page_preview=True
            )
        except Exception as e:
            logger.error(f"Warn flood user failed: {e}")

message_handler = MessageHandler(filters.TEXT | filters.CAPTION | filters.PHOTO | filters.Document.IMAGE | filters.Sticker.ALL | filters.ANIMATION, handle_message)
