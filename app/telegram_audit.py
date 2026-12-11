"""Audit Telegram operations without retaining request bodies or credentials."""
import asyncio
from contextvars import ContextVar
from collections.abc import Mapping

from telegram.request import HTTPXRequest

from app.audit import audit


ADMIN_ACTOR = ContextVar("telegram_admin_actor", default=None)
ACTION_NAMES = {
    "sendMessage": "发送消息",
    "editMessageText": "编辑消息",
    "editMessageReplyMarkup": "更新消息按钮",
    "deleteMessage": "删除消息",
    "answerCallbackQuery": "回应按钮操作",
    "banChatMember": "封禁用户",
    "unbanChatMember": "解除封禁",
    "restrictChatMember": "设置成员权限",
    "mute_member": "禁言成员",
    "unmute_member": "解除禁言",
    "approveChatJoinRequest": "批准入群申请",
    "declineChatJoinRequest": "拒绝入群申请",
    "leaveChat": "退出群组",
    "setMyCommands": "设置机器人命令菜单",
    "remove_member": "移出群组",
}


def audit_telegram(method, params, success, result=None):
    admin = ADMIN_ACTOR.get()
    chat_id = params.get("chat_id")
    user_id = params.get("user_id")
    message_id = params.get("message_id")
    if isinstance(result, Mapping):
        message_id = message_id or result.get("message_id")
    if method == "restrictChatMember":
        permissions = params.get("permissions") or {}
        if permissions.get("can_send_messages") is False:
            method = "mute_member"
        elif permissions.get("can_send_messages") is True:
            method = "unmute_member"
    details = ["成功" if success else "失败"]
    if isinstance(chat_id, int):
        details.append(f"群组或会话编号：{chat_id}")
    if isinstance(message_id, int):
        details.append(f"消息编号：{message_id}")
    audit("tg_admin" if admin is not None else "bot", admin if admin is not None else "bot",
          method, user_id if isinstance(user_id, int) else "", " · ".join(details))


class AuditedTelegramRequest(HTTPXRequest):
    async def post(self, url, request_data=None, **kwargs):
        method = url.rsplit("/", 1)[-1]
        if method not in ACTION_NAMES:
            return await super().post(url, request_data=request_data, **kwargs)

        params = request_data.parameters if request_data else {}
        try:
            result = await super().post(url, request_data=request_data, **kwargs)
        except Exception:
            await asyncio.to_thread(audit_telegram, method, params, False)
            raise

        await asyncio.to_thread(audit_telegram, method, params, result is not False, result)
        return result
