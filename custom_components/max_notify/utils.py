"""Pure helpers (no Home Assistant imports) — easy to unit test."""

from __future__ import annotations

from html import escape
from typing import Any

from .const import (
    FORMAT_HTML,
    FORMAT_MARKDOWN,
    MAX_TEXT_LENGTH,
    RCPT_CHAT,
    RCPT_USER,
)

KB_MAX_ROWS = 30
KB_MAX_PER_ROW = 7
KB_MAX_PER_ROW_LINK = 3
KB_MAX_TOTAL = 210
MAX_IMAGES = 12


def recipient_key(rtype: str, rid: int) -> str:
    return f"{rtype}:{rid}"


def user_display_name(user: dict[str, Any] | None) -> str:
    if not user:
        return "?"
    name = " ".join(
        p for p in (user.get("first_name"), user.get("last_name")) if p
    ).strip() or user.get("name") or ""
    if user.get("username"):
        name = f"{name} (@{user['username']})" if name else f"@{user['username']}"
    return name or str(user.get("user_id"))


def parse_target(value: Any) -> tuple[str, int] | None:
    """Parse 'user:123', 'chat:-456' or a bare number into (type, id)."""
    text = str(value).strip()
    if ":" in text:
        rtype, _, rid = text.partition(":")
        rtype = rtype.strip().lower()
        if rtype in (RCPT_USER, RCPT_CHAT):
            try:
                return rtype, int(rid.strip())
            except ValueError:
                return None
        return None
    try:
        rid = int(text)
    except ValueError:
        return None
    # Group chats in MAX have negative IDs
    return (RCPT_CHAT if rid < 0 else RCPT_USER), rid


def parse_command(text: str | None) -> str | None:
    """'/Status@bot now' -> '/status'."""
    text = (text or "").strip()
    if not text.startswith("/"):
        return None
    return text.split(maxsplit=1)[0].split("@")[0].lower()


def split_text(text: str, limit: int = MAX_TEXT_LENGTH) -> list[str]:
    """Split long text into chunks no longer than ``limit``, preferring newlines."""
    if len(text) <= limit:
        return [text]
    parts: list[str] = []
    rest = text
    while len(rest) > limit:
        cut = rest.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = rest.rfind(" ", 0, limit)
        if cut < limit // 2:
            cut = limit
        parts.append(rest[:cut])
        rest = rest[cut:].lstrip("\n")
    if rest:
        parts.append(rest)
    return parts


def compose_text(message: str, title: str | None, fmt: str | None) -> str:
    message = message or ""
    if not title:
        return message
    if fmt == FORMAT_HTML:
        head = f"<b>{escape(title)}</b>"
    elif fmt == FORMAT_MARKDOWN:
        head = f"**{title}**"
    else:
        head = title
    return f"{head}\n{message}" if message else head


def build_keyboard(buttons: Any) -> dict[str, Any] | None:
    """Convert user-friendly buttons into an inline_keyboard attachment.

    Accepts a list of rows (each a list of buttons) or a flat list of buttons
    (each on its own row). Button: {text, url} -> link, {text, callback|payload}
    -> callback, plain string -> callback with the same payload.
    Raises ValueError with a readable message on invalid input.
    """
    if not buttons:
        return None
    if isinstance(buttons, dict):
        buttons = [buttons]
    if not isinstance(buttons, list):
        raise ValueError("buttons: ожидается список кнопок")
    rows: list[list[dict[str, Any]]] = []
    total = 0
    for row in buttons:
        items = row if isinstance(row, list) else [row]
        out_row: list[dict[str, Any]] = []
        for btn in items:
            if isinstance(btn, str):
                btn = {"text": btn, "callback": btn}
            if not isinstance(btn, dict) or not btn.get("text"):
                raise ValueError(f"buttons: у кнопки нужен text: {btn}")
            text = str(btn["text"])
            if len(text) > 128:
                raise ValueError(f"buttons: текст кнопки длиннее 128 символов: {text[:20]}…")
            if btn.get("url"):
                url = str(btn["url"])
                if len(url) > 2048:
                    raise ValueError("buttons: url длиннее 2048 символов")
                out_row.append({"type": "link", "text": text, "url": url})
            else:
                payload = str(btn.get("callback") or btn.get("payload") or text)
                if len(payload) > 1024:
                    raise ValueError("buttons: callback длиннее 1024 символов")
                out_row.append({"type": "callback", "text": text, "payload": payload})
        if not out_row:
            continue
        has_link = any(b["type"] == "link" for b in out_row)
        limit = KB_MAX_PER_ROW_LINK if has_link else KB_MAX_PER_ROW
        if len(out_row) > limit:
            raise ValueError(
                f"buttons: в ряду не больше {limit} кнопок"
                + (" (если в ряду есть ссылка)" if has_link else "")
            )
        total += len(out_row)
        rows.append(out_row)
    if not rows:
        return None
    if len(rows) > KB_MAX_ROWS:
        raise ValueError(f"buttons: не больше {KB_MAX_ROWS} рядов")
    if total > KB_MAX_TOTAL:
        raise ValueError(f"buttons: не больше {KB_MAX_TOTAL} кнопок")
    return {"type": "inline_keyboard", "payload": {"buttons": rows}}


def plan_messages(
    text: str,
    images: list[dict[str, Any]],
    files: list[dict[str, Any]],
    keyboard: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    """Split one logical notification into MAX messages.

    MAX rules: text <= 4000 chars, <= 12 images per message, a file may only be
    combined with a keyboard. Returns [{"text": str|None, "attachments": [...]}].
    """
    if len(images) > MAX_IMAGES:
        raise ValueError(f"Не больше {MAX_IMAGES} изображений в одном сообщении")
    chunks = split_text(text) if text else []
    msgs: list[dict[str, Any]] = [{"text": c, "attachments": []} for c in chunks]
    if images:
        if not msgs:
            msgs.append({"text": None, "attachments": []})
        msgs[-1]["attachments"].extend(images)
    for f in files:
        msgs.append({"text": None, "attachments": [f]})
    if not msgs:
        msgs.append({"text": None, "attachments": []})
    if keyboard:
        msgs[-1]["attachments"].append(keyboard)
    if all(m["text"] is None and not m["attachments"] for m in msgs):
        raise ValueError("Пустое сообщение")
    return msgs


def extract_chat(update: dict[str, Any], bot_id: int | None = None) -> tuple[str, int, str] | None:
    """Return (type, id, name) of the conversation an update came from."""
    utype = update.get("update_type")
    if utype == "bot_started":
        user = update.get("user") or {}
        if user.get("user_id") is not None:
            return RCPT_USER, int(user["user_id"]), user_display_name(user)
        return None
    if utype == "bot_added":
        if update.get("chat_id") is not None:
            return RCPT_CHAT, int(update["chat_id"]), f"Чат {update['chat_id']}"
        return None
    if utype == "message_created":
        msg = update.get("message") or {}
        sender = msg.get("sender") or {}
        rcpt = msg.get("recipient") or {}
    elif utype == "message_callback":
        msg = update.get("message") or {}
        sender = (update.get("callback") or {}).get("user") or {}
        rcpt = msg.get("recipient") or {}
        if not rcpt:
            return None
    else:
        return None
    if sender.get("is_bot"):
        return None
    if (rcpt.get("chat_type") or "dialog") == "dialog":
        uid = sender.get("user_id")
        if uid is None or uid == bot_id:
            return None
        return RCPT_USER, int(uid), user_display_name(sender)
    if rcpt.get("chat_id") is not None:
        return RCPT_CHAT, int(rcpt["chat_id"]), f"Чат {rcpt['chat_id']}"
    return None


def id_reply_text(chat_type: str, user_id: int | None, chat_id: int | None) -> str:
    lines = ["🏠 Бот оповещений Home Assistant."]
    if chat_type == "dialog" and user_id is not None:
        lines.append(f"Ваш ID: user:{user_id}")
    elif chat_id is not None:
        lines.append(f"ID этого чата: chat:{chat_id}")
        if user_id is not None:
            lines.append(f"Ваш ID: user:{user_id}")
    lines.append(
        "Добавьте его в Home Assistant: Настройки → Устройства и службы → "
        "MAX Notify → Настроить → Добавить получателя."
    )
    return "\n".join(lines)


def is_authorized(
    recipients: dict[str, Any],
    allowed_users: list[int],
    user_id: int | None,
    chat_id: int | None,
    chat_type: str,
) -> bool:
    """Decide whether a sender may trigger HA automations.

    Dialog: the user must be a recipient. Group chat: the chat must be a
    recipient AND the sender must be a personal recipient or listed in
    allowed_users (so guests in a family chat can't open the gate).
    Unknown chat (callback with no message): only trusted users.
    """
    trusted_user = user_id is not None and (
        recipient_key(RCPT_USER, user_id) in recipients or user_id in allowed_users
    )
    if chat_type == "dialog":
        return user_id is not None and recipient_key(RCPT_USER, user_id) in recipients
    if chat_type in ("chat", "channel"):
        return (
            chat_id is not None
            and recipient_key(RCPT_CHAT, chat_id) in recipients
            and trusted_user
        )
    return trusted_user
